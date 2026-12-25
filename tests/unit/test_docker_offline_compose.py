"""离线 Compose 契约及交付产物回归，不连接 Docker。"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import io
import json
import os
import runpy
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
from contextlib import suppress
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "deploy" / "docker"


def test_offline_compose_preserves_runtime_and_data_contract() -> None:
    """准备离线模板，解析配置，断言不构建、不拉取且数据目录必须已存在。"""
    # Arrange：直接解析交付源模板，变量表达式保留用于检查默认值。
    source = SCRIPTS / "docker-compose.offline.yml"

    # Act：只读取 YAML，不调用 Docker 或创建数据目录。
    compose = yaml.safe_load(source.read_text(encoding="utf-8"))
    service = compose["services"]["octop"]

    # Assert：保留镜像健康检查和用户身份，不覆盖现场数据库/API 配置。
    assert compose["name"] == "octop"
    assert set(compose["services"]) == {"octop"}
    assert service["image"] == "${OCTOP_IMAGE:?请指定离线包的完整镜像标签}"
    assert service["pull_policy"] == "never"
    assert service["platform"] == "${OCTOP_PLATFORM:-linux/amd64}"
    assert service["restart"] == "unless-stopped"
    assert service["shm_size"] == "1gb"
    assert service["ulimits"]["nofile"] == {"soft": 65535, "hard": 65535}
    assert not {"build", "container_name", "healthcheck", "user"}.intersection(service)
    assert service["ports"] == ["${OCTOP_LISTEN_ADDRESS:-0.0.0.0}:${OCTOP_HOST_PORT:-8088}:8088"]
    assert service["environment"] == {
        "HOME": "/data",
        "OCTOP_BROWSER_START_URL": "${OCTOP_BROWSER_START_URL:-}",
        "OCTOP_BIND_HOST": "0.0.0.0",
        "OCTOP_PORT": "8088",
        "LANGFUSE_TRACING_ENABLED": "false",
    }
    assert service["volumes"] == [
        {
            "type": "bind",
            "source": "${OCTOP_DATA_DIR:-/data/octopData}",
            "target": "/data/.octop",
            "bind": {"create_host_path": False},
        }
    ]
    assert b"\r" not in source.read_bytes()
    assert "deploy/docker/docker-compose.offline.yml text eol=lf" in (
        ROOT / ".gitattributes"
    ).read_text(encoding="utf-8")


@pytest.fixture
def package_context(tmp_path, monkeypatch):
    """准备最小打包源码上下文，不接触工作区或现场数据。"""
    spec = importlib.util.spec_from_file_location("package_offline", SCRIPTS / "package-offline.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    root = tmp_path / "repository"
    root.mkdir()
    for name in ("src", "dashboard"):
        (root / name).mkdir()
        (root / name / "fixture.txt").write_text("fixture\n", encoding="utf-8")
    for name, text in {
        "pyproject.toml": '[project]\nversion = "1.2.3"\n',
        "uv.lock": '[[package]]\nname = "matplotlib"\nversion = "3.10.8"\n',
        "README.md": "fixture\n",
        "LICENSE": "fixture\n",
        ".env.example": "# fixture\n",
        "deploy/docker/docker-entrypoint.sh": "#!/bin/sh\n",
        "deploy/docker/bake-desktop.sh": "#!/bin/sh\n",
        "deploy/docker/docker-compose.offline.yml": (
            SCRIPTS / "docker-compose.offline.yml"
        ).read_text(encoding="utf-8"),
    }.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    tracked = ["pyproject.toml", "deploy/docker/docker-compose.offline.yml"]
    before = {name: (root / name).read_bytes() for name in tracked}
    monkeypatch.setattr(module, "ROOT", root)
    monkeypatch.setattr(module.shutil, "which", lambda name: name)
    return module, root, tracked, before


@pytest.mark.parametrize("base_image", [None, "octop:local-full"])
@pytest.mark.parametrize("arch", [None, "amd64", "arm64"])
def test_package_outputs_compose_env_and_checksums(
    tmp_path, monkeypatch, package_context, base_image, arch
) -> None:
    """执行双构建路径与双架构及默认值，核验平台、安装器和完整摘要一致。"""
    module, root, tracked, before = package_context
    target = arch or "amd64"
    platform = f"linux/{target}"
    argv = ["package-offline.py", "--output-root", str(tmp_path / "delivery")]
    if arch:
        argv.extend(["--arch", arch])
    if base_image:
        argv.extend(["--base-image", base_image])
    monkeypatch.setattr(sys, "argv", argv)
    commands = []

    def fake_output(command, **kwargs):
        """仅返回受控 Git 和镜像状态，未知调用立即失败。"""
        if command == ["git", "ls-files", "-z"]:
            return ("\0".join(tracked) + "\0").encode()
        if command[:2] == ("git", "status"):
            return ""
        if command[:2] == ("git", "rev-parse"):
            return "controlled-head"
        if command[:3] == ("docker", "image", "inspect"):
            return json.dumps([{"Id": "sha256:controlled", "Os": "linux", "Architecture": target}])
        if command in (
            ("docker", "ps", "-aq"),
            ("docker", "volume", "ls", "-q"),
            ("docker", "image", "ls", "--no-trunc", "--format", "{{.Repository}}:{{.Tag}} {{.ID}}"),
        ):
            return ""
        raise AssertionError(command)

    def fake_run(command, **kwargs):
        """记录外部调用并生成受控归档；最终清单在 Python 中真实校验。"""
        commands.append(command)
        if command[:2] == ["docker", "save"]:
            Path(command[3]).write_bytes(b"controlled image archive\n")
        if "ci" in command:
            (Path(kwargs["cwd"]) / "node_modules").mkdir()
        if "sha256sum --check --strict checksums.sha256" in command:
            directory = Path(kwargs["cwd"])
            for line in (directory / "checksums.sha256").read_text(encoding="utf-8").splitlines():
                expected, name = line.split("  ", 1)
                assert hashlib.sha256((directory / name).read_bytes()).hexdigest() == expected
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(module.subprocess, "check_output", fake_output)
    monkeypatch.setattr(module.subprocess, "run", fake_run)

    # Act：运行真实交付逻辑，所有 Docker、npm、Bash 和验证子进程均已替换。
    module.main()

    # Assert：实际镜像标签自动写入 .env，两个新增文件均包含在最终清单中。
    directory = next((tmp_path / "delivery").iterdir())
    metadata = json.loads((directory / "metadata.json").read_text(encoding="utf-8"))
    env = dict(
        line.split("=", 1)
        for line in (directory / ".env").read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    )
    assert env == {
        "OCTOP_IMAGE": metadata["image_tag"],
        "OCTOP_PLATFORM": platform,
        "OCTOP_DATA_DIR": "/data/octopData",
        "OCTOP_HOST_PORT": "8088",
        "OCTOP_LISTEN_ADDRESS": "0.0.0.0",
    }
    assert metadata["image_tag"].startswith(f"octop:1.2.3-full-{target}-")
    assert metadata["archive"] == f"octop-1.2.3-full-{target}-matplotlib.tar"
    assert metadata["os"] == "linux"
    assert metadata["architecture"] == target
    assert metadata["platform"] == platform
    assert metadata["variant"] == "full"
    installer = (directory / "install.sh").read_text(encoding="utf-8")
    assert f"IMAGE_TAG='{metadata['image_tag']}'" in installer
    assert f"readonly IMAGE_PLATFORM='{platform}'" in installer
    assert f'IMAGE_TAR="$PACKAGE_DIR/{metadata["archive"]}"' in installer
    assert "@IMAGE_" not in installer
    assert metadata["build_method"] == (
        "derived-image" if base_image else "repository-dockerfile-full"
    )
    assert "${" not in env["OCTOP_IMAGE"] and "@" not in env["OCTOP_IMAGE"]
    assert (directory / "docker-compose.yml").read_bytes() == (
        SCRIPTS / "docker-compose.offline.yml"
    ).read_bytes()
    manifest = (directory / "checksums.sha256").read_text(encoding="utf-8")
    names = {line.split("  ", 1)[1] for line in manifest.splitlines()}
    assert {
        "docker-compose.yml",
        ".env",
        "install.sh",
        "metadata.json",
        metadata["archive"],
    } <= names
    assert names == {
        path.relative_to(directory).as_posix()
        for path in directory.rglob("*")
        if path.is_file()
        and "build-artifacts" not in path.relative_to(directory).parts
        and path.name != "checksums.sha256"
    }
    for line in manifest.splitlines():
        expected, name = line.split("  ", 1)
        assert hashlib.sha256((directory / name).read_bytes()).hexdigest() == expected
    for name in ("docker-compose.yml", ".env"):
        assert b"\r" not in (directory / name).read_bytes()
    build = next(command for command in commands if command[:2] == ["docker", "build"])
    assert build[build.index("-t") + 1] == env["OCTOP_IMAGE"]
    assert build[build.index("--platform") + 1] == platform
    assert build[build.index("--build-arg") + 1] == "OCTOP_IMAGE_VARIANT=full"
    save = next(command for command in commands if command[:2] == ["docker", "save"])
    assert Path(save[3]) == directory / metadata["archive"]
    assert save[-1] == metadata["image_tag"]
    protection = json.loads((directory / "worktree-protection.json").read_text(encoding="utf-8"))
    assert protection["changed_since_snapshot"] == []
    assert before == {name: (root / name).read_bytes() for name in tracked}
    assert not (tmp_path / "octopData").exists()


def test_ci_upload_includes_offline_env() -> None:
    """解析现有离线 CI 上传配置，防止隐藏的 .env 被默认排除。"""
    # Arrange：读取 CI 源配置。
    path = ROOT / ".github" / "workflows" / "octop-desktop.yml"

    # Act：定位离线任务的上传步骤。
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    job = workflow["jobs"]["docker-offline"]
    assert job["strategy"]["fail-fast"] is False
    assert job["strategy"]["matrix"] == {
        "include": [
            {"arch": "amd64", "runner": "ubuntu-24.04"},
            {"arch": "arm64", "runner": "ubuntu-24.04-arm"},
        ]
    }
    assert job["runs-on"] == "${{ matrix.runner }}"
    assert "${{ matrix.arch }}" in job["name"]
    steps = job["steps"]
    build = next(step["run"] for step in steps if "package-offline.py" in step.get("run", ""))
    assert '--arch "${{ matrix.arch }}"' in build
    assert '--output-root "$OFFLINE_OUTPUT_ROOT"' in build
    setup = next(step["run"] for step in steps if "OFFLINE_OUTPUT_ROOT=" in step.get("run", ""))
    assert "${{ matrix.arch }}" in setup
    upload = next(
        step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@")
    )

    # Assert：完整上传交付目录及无凭据 .env，仍排除构建上下文。
    assert "${{ matrix.arch }}" in upload["with"]["name"]
    assert upload["with"]["include-hidden-files"] is True
    assert "${{ env.OFFLINE_OUTPUT_ROOT }}/" in upload["with"]["path"]
    assert "!${{ env.OFFLINE_OUTPUT_ROOT }}/**/build-artifacts/**" in upload["with"]["path"]


@pytest.mark.parametrize("arch", ["386", "aarch64", "linux/arm64"])
def test_package_rejects_unsupported_arch_before_commands(
    tmp_path, monkeypatch, package_context, arch
) -> None:
    """非法架构必须由参数解析拒绝，不能开始构建或创建交付目录。"""
    module, *_ = package_context
    monkeypatch.setattr(sys, "argv", ["package-offline.py", "--arch", arch])

    def unexpected(*args, **kwargs):
        """拦截并拒绝任何意外的外部命令。"""
        pytest.fail(f"非法架构不应调用外部命令：{args}")

    monkeypatch.setattr(module.subprocess, "run", unexpected)
    monkeypatch.setattr(module.subprocess, "check_output", unexpected)
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 2
    assert not (tmp_path / "delivery").exists()


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
@pytest.mark.parametrize("wrong_os", [False, True])
def test_base_image_mismatch_fails_before_npm_or_build(
    tmp_path, monkeypatch, package_context, arch, wrong_os
) -> None:
    """基础镜像平台不匹配时提前失败，且初始元数据仍记录完整目标平台。"""
    module, _, tracked, _ = package_context
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "package-offline.py",
            "--arch",
            arch,
            "--base-image",
            "octop:wrong",
            "--output-root",
            str(tmp_path / "delivery"),
        ],
    )

    def fake_output(command, **kwargs):
        """只允许快照和基础镜像检查，禁止继续执行构建流程。"""
        if command[:2] == ("git", "status"):
            return ""
        if command == ["git", "ls-files", "-z"]:
            return ("\0".join(tracked) + "\0").encode()
        if command[:3] == ("docker", "image", "inspect"):
            return json.dumps(
                [
                    {
                        "Id": "sha256:wrong",
                        "Os": "windows" if wrong_os else "linux",
                        "Architecture": arch
                        if wrong_os
                        else ("arm64" if arch == "amd64" else "amd64"),
                    }
                ]
            )
        pytest.fail(f"平台不匹配后仍调用命令：{command}")

    def unexpected_run(*args, **kwargs):
        """任何 npm 或构建子进程均应被平台前置闸门阻止。"""
        pytest.fail(f"不应运行 npm 或构建：{args}")

    monkeypatch.setattr(module.subprocess, "check_output", fake_output)
    monkeypatch.setattr(module.subprocess, "run", unexpected_run)
    with pytest.raises(RuntimeError, match=f"linux/{arch}"):
        module.main()
    directory = next((tmp_path / "delivery").iterdir())
    metadata = json.loads((directory / "metadata.json").read_text(encoding="utf-8"))
    assert {key: metadata[key] for key in ("os", "architecture", "platform", "variant")} == {
        "os": "linux",
        "architecture": arch,
        "platform": f"linux/{arch}",
        "variant": "full",
    }
    assert not (directory / "build-artifacts").exists()


def _write_check_fixture(directory, architecture="amd64", config_arch=None):
    """生成最小真实 Docker save TAR，包含清单、配置及真实层摘要。"""
    metadata = {
        "image_tag": f"octop:test-full-{architecture}",
        "archive": "image.tar",
        "os": "linux",
        "architecture": architecture,
        "platform": f"linux/{architecture}",
        "variant": "full",
        "version": "1.2.3",
        "build_method": "repository-dockerfile-full",
        "base_image": None,
        "base_image_id": None,
        "source_state": "source-state.json",
        "verification_run": "fixture",
    }
    layer = b"controlled layer content\n"
    layer_hash = "sha256:" + hashlib.sha256(layer).hexdigest()
    config = json.dumps(
        {
            "os": "linux",
            "architecture": config_arch or architecture,
            "rootfs": {"type": "layers", "diff_ids": [layer_hash]},
        }
    ).encode()
    config_name = hashlib.sha256(config).hexdigest() + ".json"
    manifest = [
        {"Config": config_name, "RepoTags": [metadata["image_tag"]], "Layers": ["layer.tar"]}
    ]
    with tarfile.open(directory / "image.tar", "w") as archive:
        for name, data in {
            "manifest.json": json.dumps(manifest).encode(),
            config_name: config,
            "layer.tar": layer,
        }.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    (directory / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    inspect = {
        "Id": "sha256:observed",
        "Os": "linux",
        "Architecture": architecture,
        "RootFS": {"Layers": [layer_hash]},
        "Size": len(layer),
        "Config": {},
    }
    return metadata, inspect


def _copy_check(directory, name):
    """复制待执行检查脚本到独立交付目录，确保脚本相对路径真实生效。"""
    target = directory / name
    shutil.copyfile(SCRIPTS / "offline-checks" / name, target)
    return target


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
@pytest.mark.parametrize("failure", [None, "inspect", "config"])
def test_archive_checks_real_tar_and_target_architecture(tmp_path, monkeypatch, arch, failure):
    """真实读取双架构 TAR，并分别拒绝 inspect 与归档配置中的错误架构。"""
    wrong_arch = "arm64" if arch == "amd64" else "amd64"
    metadata, inspect = _write_check_fixture(
        tmp_path, arch, wrong_arch if failure == "config" else None
    )
    if failure == "inspect":
        inspect["Architecture"] = wrong_arch
    script = _copy_check(tmp_path, "verify-archive.py")
    calls = []

    def fake_output(command, **kwargs):
        """仅模拟精确的镜像 inspect，TAR 解析与摘要计算均使用真实实现。"""
        assert command == ["docker", "image", "inspect", metadata["image_tag"]]
        calls.append(command)
        return json.dumps([inspect])

    monkeypatch.setattr(subprocess, "check_output", fake_output)
    if failure:
        with pytest.raises(AssertionError):
            runpy.run_path(str(script))
    else:
        runpy.run_path(str(script))
        report = json.loads((tmp_path / "metadata.json").read_text(encoding="utf-8"))
        assert report["archive_full_read_verified"] is True
        assert report["manifest_verified"] is True
        assert report["architecture"] == arch and report["platform"] == f"linux/{arch}"
        assert (
            report["archive_sha256"]
            == hashlib.sha256((tmp_path / "image.tar").read_bytes()).hexdigest()
        )
        assert report["layers"][0]["sha256"] == inspect["RootFS"]["Layers"][0]
    assert len(calls) == 1


@pytest.mark.parametrize(
    "name",
    [
        "verify-archive.py",
        "verify-runtime.py",
        "verify-in-container.py",
        "verify-installer-fix.py",
    ],
)
@pytest.mark.parametrize("case", ["legacy", "contradictory", "unsupported"])
def test_check_scripts_validate_metadata_before_side_effects(tmp_path, monkeypatch, name, case):
    """逐个运行检查脚本，验证旧包默认 amd64，且矛盾或非法架构在副作用前拒绝。"""
    metadata, _ = _write_check_fixture(tmp_path)
    if case == "legacy":
        for key in ("os", "architecture", "platform", "variant"):
            metadata.pop(key)
    elif case == "contradictory":
        metadata["platform"] = "linux/arm64"
    else:
        metadata.update(architecture="386", platform="linux/386")
    (tmp_path / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    script = _copy_check(tmp_path, name)
    original_read_text = Path.read_text
    captured = {}

    class StopCheck(Exception):
        """标记已经通过元数据校验、但尚未真正运行外部操作的测试边界。"""

    def read_text(path, *args, **kwargs):
        """把容器专用元数据路径映射到临时目录，不访问宿主 /tmp 内容。"""
        if path.as_posix() == "/tmp/octop-metadata.json":
            return json.dumps(metadata)
        return original_read_text(path, *args, **kwargs)

    def stop_external(*args, **kwargs):
        """捕获执行脚本的全局目标字段，并在 Docker 或 HTTP 调用之前终止。"""
        captured.update(sys._getframe(1).f_globals)
        raise StopCheck

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(subprocess, "check_output", stop_external)
    monkeypatch.setattr(subprocess, "run", stop_external)
    monkeypatch.setattr(urllib.request, "urlopen", stop_external)
    if case != "legacy":
        with pytest.raises(AssertionError, match="Contradictory platform|Unsupported architecture"):
            runpy.run_path(str(script))
        assert not captured
    else:
        with suppress(StopCheck):
            captured.update(runpy.run_path(str(script)))
        assert captured["ARCHITECTURE"] == "amd64"
        assert captured["PLATFORM"] == "linux/amd64"
        assert captured["TARGET_OS"] == "linux"
        assert captured["VARIANT"] == "full"


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
@pytest.mark.parametrize("failure", [None, "exec", "http"])
def test_runtime_main_uses_target_platform_and_cleans_up(tmp_path, monkeypatch, arch, failure):
    """运行双架构真实主流程，核验平台与元数据复制，并验证成功及失败后的清理。"""
    # Arrange：仅模拟 Docker、HTTP 和等待边界，脚本解析、控制流及报告写入保持真实。
    metadata, _ = _write_check_fixture(tmp_path, arch)
    metadata["build_context"] = "build-artifacts/context"
    (tmp_path / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    script = _copy_check(tmp_path, "verify-runtime.py")
    prefix = "octop-offline-check-" + metadata["verification_run"]
    names = [prefix + "-none", prefix + "-port"]
    commands = []
    health_polls = {}
    http_calls = []
    sleeps = []

    def fake_run(command, **kwargs):
        """严格模拟预期 Docker 边界，未知命令立即失败且不会调用真实 Docker。"""
        commands.append(command)
        assert command[0] == "docker"
        assert kwargs == {
            "check": False,
            "text": True,
            "encoding": "utf-8",
            "capture_output": True,
        }
        args = command[1:]
        stdout, stderr, returncode = "", "", 0
        if args[:2] == ["container", "inspect"]:
            assert args[2] in names
            returncode = 1
        elif args[0] == "run":
            assert args[args.index("--name") + 1] in names
        elif args[:3] == ["inspect", "--format", "{{json .State}}"]:
            name = args[3]
            health_polls[name] = health_polls.get(name, 0) + 1
            status = "starting" if health_polls[name] == 1 else "healthy"
            stdout = json.dumps({"Status": "running", "Health": {"Status": status}})
        elif args[0] == "inspect":
            assert args[1] in names
            stdout = json.dumps(
                [
                    {
                        "Image": "sha256:controlled",
                        "Id": "id-" + args[1],
                        "HostConfig": {"Tmpfs": {"/data/.octop": "rw"}, "NetworkMode": "none"},
                        "Mounts": [],
                        "NetworkSettings": {
                            "Ports": {"8088/tcp": [{"HostPort": "18088", "HostIp": "127.0.0.1"}]}
                        },
                    }
                ]
            )
        elif args == ["image", "inspect", "--format", "{{.Id}}", metadata["image_tag"]]:
            stdout = "sha256:controlled\n"
        elif args[0] == "cp":
            assert len(args) == 3
        elif args == ["exec", names[0], "python", "/tmp/octop-verify.py"]:
            stdout = json.dumps({"network": "none", "full_imports": True})
            if failure == "exec":
                returncode, stderr = 1, "controlled exec failure"
        elif args[0] == "rm":
            assert args[1] == "--force" and args[2] in names
        else:
            pytest.fail(f"意外 Docker 调用：{command}")
        return subprocess.CompletedProcess(command, returncode, stdout=stdout, stderr=stderr)

    class FakeOpener:
        """模拟仅允许随机回环端口健康检查的 HTTP opener。"""

        def open(self, url, timeout):
            """记录真实脚本构造的 HTTP 请求，并按用例返回或抛出受控异常。"""
            http_calls.append((url, timeout))
            if failure == "http":
                raise RuntimeError("controlled HTTP failure")
            response = io.BytesIO(b'{"status": "ok"}')
            response.status = 200
            return response

    def fake_build_opener(*handlers):
        """核验生产流程显式禁用代理，不访问宿主代理或网络。"""
        assert len(handlers) == 1 and handlers[0].proxies == {}
        return FakeOpener()

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(urllib.request, "build_opener", fake_build_opener)
    monkeypatch.setattr(time, "sleep", sleeps.append)

    # Act：执行脚本完整主流程，包括真实 finally，不替换生产函数。
    if failure:
        with pytest.raises(RuntimeError, match="controlled .* failure"):
            runpy.run_path(str(script))
    else:
        runpy.run_path(str(script))

    # Assert：检查实际发出的命令与落盘报告，而非只检查元数据中的平台字段。
    runs = [command for command in commands if command[:2] == ["docker", "run"]]
    created = names[:1] if failure == "exec" else names
    assert len(runs) == len(created)
    for command, name in zip(runs, created, strict=True):
        assert command[command.index("--platform") + 1] == f"linux/{arch}"
        assert command[command.index("--name") + 1] == name
        assert command[-1] == metadata["image_tag"]
        assert "--pull=never" in command
    assert runs[0][-3:-1] == ["--network", "none"]
    if len(runs) == 2:
        assert runs[1][-3:-1] == ["--publish", "127.0.0.1::8088"]
    assert [command for command in commands if command[:2] == ["docker", "cp"]] == [
        ["docker", "cp", str(tmp_path / source), names[0] + ":/tmp/" + target]
        for source, target in (
            ("metadata.json", "octop-metadata.json"),
            ("verify-in-container.py", "octop-verify.py"),
            ("source-state.json", "octop-source-state.json"),
            ("build-artifacts/context/pyproject.toml", "expected-pyproject.toml"),
            ("build-artifacts/context/uv.lock", "expected-uv.lock"),
        )
    ]
    removals = [["docker", "rm", "--force", name] for name in reversed(created)]
    assert commands[-len(created) :] == removals
    assert [command for command in commands if command[:2] == ["docker", "rm"]] == removals
    assert health_polls == dict.fromkeys(created, 2)
    assert sleeps == [3] * len(created)
    assert http_calls == ([] if failure == "exec" else [("http://127.0.0.1:18088/api/health", 30)])
    report = json.loads((tmp_path / "runtime-verification.json").read_text(encoding="utf-8"))
    assert report["temporary_containers_removed"] == created
    assert report["image_tag"] == metadata["image_tag"]
    if failure != "exec":
        assert report["network_none"]["docker_health"] == "healthy"
        assert report["network_none"]["container_id"] == "id-" + names[0]
    if failure is None:
        assert report["random_loopback_port"] == {
            "port": 18088,
            "status": 200,
            "health": {"status": "ok"},
        }
    else:
        assert "random_loopback_port" not in report


@pytest.mark.parametrize("browser", [True, False])
@pytest.mark.parametrize(
    "case", ["primary", "fallback", "missing", "not_executable", "wrong_browser"]
)
def test_container_browser_check_executes_production_block(monkeypatch, browser, case):
    """执行生产 AST 浏览器校验块，覆盖 Chromium、Firefox、缺失与不可执行拒绝。"""
    # Arrange：提取组件读取到 Python 环境检查之前的完整生产块，不复制浏览器规则。
    script = SCRIPTS / "offline-checks" / "verify-in-container.py"
    tree = ast.parse(script.read_text(encoding="utf-8"), filename=str(script))
    start = next(
        index
        for index, node in enumerate(tree.body)
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "components" for target in node.targets
        )
    )
    end = next(
        index
        for index, node in enumerate(tree.body)
        if index > start
        and isinstance(node, ast.Assert)
        and isinstance(node.test, ast.Compare)
        and isinstance(node.test.left, ast.Attribute)
        and node.test.left.attr == "executable"
    )
    block = compile(ast.Module(body=tree.body[start:end], type_ignores=[]), str(script), "exec")
    chromium = ("/usr/bin/chromium", "/usr/bin/chromium-browser")
    firefox = ("/usr/bin/firefox-esr", "/usr/bin/firefox")
    expected_paths = chromium if browser else firefox
    available = {
        "primary": {expected_paths[0]},
        "fallback": {expected_paths[1]},
        "missing": set(),
        "not_executable": set(expected_paths),
        "wrong_browser": set(firefox if browser else chromium),
    }[case]
    file_checks = []
    access_checks = []

    def fake_read_text(path, *args, **kwargs):
        """只提供容器组件清单，其他文件读取立即失败。"""
        assert path.as_posix() == "/etc/octop/bundled-components.json"
        return json.dumps({"desktop": True, "browser": browser})

    def fake_is_file(path):
        """记录生产代码检测的路径，模拟文件是否实际存在。"""
        file_checks.append(path.as_posix())
        return path.as_posix() in available

    def fake_access(path, mode):
        """核验生产代码使用可执行权限探测，不依赖宿主文件系统权限语义。"""
        assert mode == os.X_OK
        access_checks.append(path)
        return path in available and case != "not_executable"

    monkeypatch.setattr(Path, "read_text", fake_read_text)
    monkeypatch.setattr(Path, "is_file", fake_is_file)
    monkeypatch.setattr(os, "access", fake_access)
    namespace = {"Path": Path, "json": json, "os": os}

    # Act：直接执行提取的生产断言，失败用例必须由原始断言拒绝。
    if case in {"primary", "fallback"}:
        exec(block, namespace)
    else:
        with pytest.raises(AssertionError):
            exec(block, namespace)

    # Assert：证明生产分支选择正确，且有文件时确实检查执行权限。
    assert namespace["browser_paths"] == expected_paths
    assert file_checks == list(expected_paths[:1] if case == "primary" else expected_paths)
    assert access_checks == [path for path in file_checks if path in available]


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
def test_installer_self_check_uses_real_bash_with_mock_docker(tmp_path, arch):
    """使用宿主 Git Bash 或原生 Bash 运行双架构安装器自检，Docker 始终为函数模拟。"""
    bash = r"C:\Program Files\Git\bin\bash.exe" if os.name == "nt" else shutil.which("bash")
    if not bash or not Path(bash).is_file():
        pytest.skip("宿主未安装 Git Bash 或原生 Bash，不使用 WSL")
    metadata, _ = _write_check_fixture(tmp_path, arch)
    template = (SCRIPTS / "install-offline.sh").read_text(encoding="utf-8")
    for token, value in {
        "@IMAGE_TAG@": metadata["image_tag"],
        "@IMAGE_ARCHIVE@": metadata["archive"],
        "@IMAGE_PLATFORM@": metadata["platform"],
        "@RUN_ID@": metadata["verification_run"],
    }.items():
        template = template.replace(token, value)
    (tmp_path / "install.sh").write_text(template, encoding="utf-8", newline="\n")
    script = _copy_check(tmp_path, "verify-installer-fix.py")
    result = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads((tmp_path / "installer-fix-verification.json").read_text(encoding="utf-8"))
    assert report["all_passed"] is True
    for case in ("wrong-platform", "server-wrong-platform", "tampered-tar", "tampered-installer"):
        assert report["cases"][case]["passed"] is True
        assert report["cases"][case]["exit_code"] != 0
        assert report["cases"][case]["docker_run_called"] is False
    assert report["cases"]["manifest-id-accepted"]["docker_run_called"] is True


@pytest.fixture
def release_splitter():
    """从真实工作流提取并执行内联 Python，不在测试中复制封装实现。"""
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/octop-desktop.yml").read_text(encoding="utf-8")
    )
    step = next(
        step
        for step in workflow["jobs"]["release"]["steps"]
        if step.get("name") == "Split offline Docker release assets"
    )
    script = step["run"].split("python3 <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    namespace = {"__name__": "workflow_test"}
    exec(compile(script, "octop-desktop.yml:inline-python", "exec"), namespace)
    return namespace["package_release"]


def _release_delivery(source, arch, attempt=1):
    """创建包含隐藏配置、内部摘要、报告和镜像的真实交付目录。"""
    directory = source / f"docker-offline-linux-{arch}-full-123-{attempt}" / f"delivery-{arch}"
    directory.mkdir(parents=True)
    contents = {
        ".env": f"OCTOP_PLATFORM=linux/{arch}\n".encode(),
        "metadata.json": json.dumps(
            {"version": "1.2.3b8", "architecture": arch, "variant": "full"}
        ).encode(),
        "image.tar": bytes(range(256)) * 40,
        "install.sh": b"#!/bin/bash\n",
        "docker-compose.yml": b"services: {}\n",
        "reports/verification.json": b'{"passed": true}\n',
    }
    for name, data in contents.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    contents["checksums.sha256"] = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in contents.items()
    ).encode()
    (directory / "checksums.sha256").write_bytes(contents["checksums.sha256"])
    return directory, contents


def test_release_streaming_parts_reassemble_complete_dual_archives(tmp_path, release_splitter):
    """用小阈值执行双架构封装，实际重组校验两级摘要和完整内部交付内容。"""
    source, output = tmp_path / "source", tmp_path / "assets"
    fixtures = {arch: _release_delivery(source, arch) for arch in ("amd64", "arm64")}
    release_splitter(source, output, limit=777)
    assert list(source.iterdir()) == []
    for arch, (directory, contents) in fixtures.items():
        name = f"octop-docker-offline-linux-{arch}-full-1.2.3b8.tar"
        parts = sorted(output.glob(f"{name}.part[0-9][0-9][0-9][0-9]"))
        assert len(parts) > 1
        assert [part.name for part in parts] == [
            f"{name}.part{number:04d}" for number in range(1, len(parts) + 1)
        ]
        assert all(part.stat().st_size == 777 for part in parts[:-1])
        assert 0 < parts[-1].stat().st_size <= 777
        lines = (output / f"{name}.parts.sha256").read_text(encoding="utf-8").splitlines()
        assert lines == [
            f"{hashlib.sha256(part.read_bytes()).hexdigest()}  {part.name}" for part in parts
        ]
        data = b"".join(part.read_bytes() for part in parts)
        assert (output / f"{name}.sha256").read_text(encoding="utf-8") == (
            f"{hashlib.sha256(data).hexdigest()}  {name}\n"
        )
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            actual = {
                member.name.removeprefix(directory.name + "/"): archive.extractfile(member).read()
                for member in archive.getmembers()
                if member.isfile()
            }
        assert actual == contents
        for line in actual["checksums.sha256"].decode().splitlines():
            expected, relative = line.split("  ", 1)
            assert hashlib.sha256(actual[relative]).hexdigest() == expected
        instructions = (output / f"{name}.重组说明.txt").read_text(encoding="utf-8")
        assert "完整离线交付重组说明" in instructions
        assert f"cat {name}.part[0-9][0-9][0-9][0-9] > {name}" in instructions
        assert f"sha256sum --check {name}.sha256" in instructions
        assert "sha256sum --check --strict checksums.sha256" in instructions
    assert not list(output.glob("*.tar"))
    assert all(path.is_file() for path in output.iterdir())


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
@pytest.mark.parametrize("count", [0, 2])
def test_release_rejects_missing_or_duplicate_artifacts(tmp_path, release_splitter, arch, count):
    """每架构零份或多个运行尝试必须失败，且不可留下任何可上传分片。"""
    source, output = tmp_path / "source", tmp_path / "assets"
    for target in ("amd64", "arm64"):
        for attempt in range(count if target == arch else 1):
            _release_delivery(source, target, attempt)
    with pytest.raises(ValueError, match=f"{arch} 必须恰有一份 artifact，实际 {count} 份"):
        release_splitter(source, output, limit=777)
    assert not output.exists()
    assert len(list(source.iterdir())) == count + 1


def test_release_stream_failure_cleans_all_partial_outputs(tmp_path, monkeypatch, release_splitter):
    """第二架构写入后失败时清理所有暂存分片，保留既有桌面附件。"""
    source, output = tmp_path / "source", tmp_path / "assets"
    for arch in ("amd64", "arm64"):
        _release_delivery(source, arch)
    output.mkdir()
    desktop = output / "Octop-desktop.zip"
    desktop.write_bytes(b"desktop")
    original = tarfile.TarFile.add

    def fail_second(self, name, *args, **kwargs):
        """让第二架构真实写入 TAR 后抛错，验证 finally 和暂存目录清理。"""
        result = original(self, name, *args, **kwargs)
        if Path(name).name == "delivery-arm64":
            raise OSError("模拟磁盘写入失败")
        return result

    monkeypatch.setattr(tarfile.TarFile, "add", fail_second)
    with pytest.raises(OSError, match="模拟磁盘写入失败"):
        release_splitter(source, output, limit=777)
    assert list(output.iterdir()) == [desktop]
    assert desktop.read_bytes() == b"desktop"
    assert not list(tmp_path.glob("docker-release-*"))
    assert not list(source.glob("*amd64*"))
    assert len(list(source.glob("*arm64*"))) == 1


def test_release_workflow_requires_desktop_and_docker_from_same_run():
    """锁定发布依赖、复用跳过、下载隔离及仅上游执行 COS 上传的契约。"""
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/octop-desktop.yml").read_text(encoding="utf-8")
    )
    jobs = workflow["jobs"]
    release = jobs["release"]
    assert release["needs"] == ["package", "docker-offline"]
    assert "github.event.inputs.attach_from_run == ''" in jobs["docker-offline"]["if"]
    condition = release["if"]
    assert (
        "needs.package.result == 'success' && needs.docker-offline.result == 'success'" in condition
    )
    assert "github.event.inputs.attach_from_run != ''" in condition
    assert "needs.docker-offline.result == 'skipped'" in condition
    downloads = [
        step["with"]
        for step in release["steps"]
        if step.get("uses", "").startswith("actions/download-artifact@")
    ]
    desktop, docker = downloads
    desktop_guard = next(
        step for step in release["steps"] if step.get("name") == "Require desktop release assets"
    )
    assert 'test "${#desktop_assets[@]}" -gt 0' in desktop_guard["run"]
    assert 'test -f "$asset"' in desktop_guard["run"]
    assert release["steps"].index(desktop_guard) < next(
        index
        for index, step in enumerate(release["steps"])
        if step.get("name") == "Download offline Docker deliveries"
    )
    assert desktop == {
        "pattern": "Octop-*",
        "path": "release-assets",
        "merge-multiple": True,
        "skip-decompress": True,
        "repository": "${{ github.repository }}",
        "run-id": "${{ github.event.inputs.attach_from_run || github.run_id }}",
        "github-token": "${{ secrets.GITHUB_TOKEN }}",
    }
    assert docker == {
        "pattern": "docker-offline-linux-*-full-*",
        "path": "docker-release-source",
        "merge-multiple": False,
        "repository": desktop["repository"],
        "run-id": desktop["run-id"],
        "github-token": desktop["github-token"],
    }
    # PyYAML 的 YAML 1.1 将 on 解析为 True，兼容两种加载行为。
    dispatch = workflow.get("on", workflow.get(True))["workflow_dispatch"]
    assert dispatch["inputs"]["platforms"]["default"] == "all"
    cos = jobs["upload-cos"]
    assert cos["needs"] == "release"
    assert cos["with"]["tag"] == "${{ needs.release.outputs.tag }}"
    assert cos["with"]["patterns"] == "Octop-portable-*,Octop-desktop-*"
    reusable_cos_condition = (
        "${{ always() && needs.release.result == 'success' && "
        "github.repository == 'TencentCloud/Octop' }}"
    )
    assert cos["if"] == reusable_cos_condition
    fnos_workflow = yaml.safe_load(
        (ROOT / ".github/workflows/fnos-build-fpk.yml").read_text(encoding="utf-8")
    )
    assert fnos_workflow["jobs"]["upload-cos"]["if"] == reusable_cos_condition
    upload_workflow = yaml.safe_load(
        (ROOT / ".github/workflows/upload-release-cos.yml").read_text(encoding="utf-8")
    )
    assert upload_workflow["jobs"]["upload"]["if"] == "github.repository == 'TencentCloud/Octop'"
    upload = next(
        step for step in release["steps"] if step.get("name") == "Upload to GitHub Release"
    )
    assert upload["uses"].startswith("softprops/action-gh-release@")
    assert upload["with"]["files"] == "release-assets/*"
    assert upload["with"]["fail_on_unmatched_files"] is True
    script = next(
        step["run"]
        for step in release["steps"]
        if step.get("name") == "Split offline Docker release assets"
    )
    assert "limit=1_900_000_000" in script
    assert 'mode="w|"' in script


def test_release_cleanup_only_removes_hosted_sdks_before_docker_download():
    """下载大体积 Docker 产物前，只清理既有构建任务同款预装 SDK 并报告磁盘。"""
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/octop-desktop.yml").read_text(encoding="utf-8")
    )
    steps = workflow["jobs"]["release"]["steps"]
    cleanup = next(
        step for step in steps if step.get("name") == "Free hosted release runner disk space"
    )
    download = next(
        step for step in steps if step.get("name") == "Download offline Docker deliveries"
    )
    assert steps.index(cleanup) < steps.index(download)
    assert cleanup["run"].splitlines() == [
        "set -euo pipefail",
        "df -h",
        "sudo rm -rf /usr/local/lib/android /opt/ghc /usr/share/dotnet",
        "df -h",
    ]


@pytest.mark.parametrize("available_delta", [-1, 0])
def test_release_disk_gate_uses_real_sizes_before_streaming(
    tmp_path, monkeypatch, release_splitter, capsys, available_delta
):
    """依据真实非等大目录校验空间边界；不足时保留所有源及桌面附件。"""
    source, output = tmp_path / "source", tmp_path / "assets"
    directories = [_release_delivery(source, arch)[0] for arch in ("amd64", "arm64")]
    (directories[1] / "extra.bin").write_bytes(b"x" * 8192)
    sizes = [
        sum(path.stat().st_size for path in directory.rglob("*") if path.is_file())
        for directory in directories
    ]
    overhead = sum(
        (1 + len(list(directory.rglob("*")))) * 4096 + 10240 for directory in directories
    )
    required = max(sizes) + overhead + 1024**3
    output.mkdir()
    desktop = output / "Octop-desktop.zip"
    desktop.write_bytes(b"desktop")
    usage = shutil.disk_usage(tmp_path)
    calls = []

    def disk_usage(path):
        """记录空间检查发生的位置，返回精确边界而不分配大文件。"""
        calls.append(path)
        return usage._replace(free=required + available_delta)

    monkeypatch.setattr(shutil, "disk_usage", disk_usage)
    if available_delta < 0:
        with pytest.raises(ValueError, match=f"磁盘空间不足：需要额外 {required} bytes"):
            release_splitter(source, output, limit=777)
        assert all(directory.is_dir() for directory in directories)
        assert list(output.iterdir()) == [desktop]
        assert not list(tmp_path.glob("docker-release-*"))
    else:
        release_splitter(source, output, limit=777)
        assert list(source.iterdir()) == []
        assert list(output.glob("*.part0001"))
    assert calls == [output.parent]
    assert desktop.read_bytes() == b"desktop"
    report = capsys.readouterr().out
    assert f"源目录总大小={sum(sizes)} bytes，最大单架构={max(sizes)} bytes" in report
    assert f"预计额外空间（含余量）={required} bytes" in report


@pytest.mark.parametrize("from_ref", [False, True])
@pytest.mark.parametrize(
    ("tag", "accepted"),
    [
        ("v1.0.3b8", True),
        ("v1.0.3-rc.1+build_8", True),
        ("", True),
        ('v1.0.3b8"; touch injected; #', False),
        ("v1.0.3b8$(touch injected)", False),
        ("v1.0.3b8`touch injected`", False),
        ("v1.0.3b8;touch injected", False),
        ("v1.0.3b8\ntag=injected", False),
        ("v1.0.3b8\r", False),
        ("v1.0.3b8 ", False),
        ("v1.0.3b8\t", False),
        ("v1.0.3b8/path", False),
        ("version", False),
        ("v", False),
        ("1.0.3b8", False),
    ],
)
def test_release_tag_is_passed_as_environment_not_shell_source(tmp_path, tag, accepted, from_ref):
    """真实 Bash 校验输入及 ref 回退：安全版本通过，恶意文本拒绝且不执行。"""
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/octop-desktop.yml").read_text(encoding="utf-8")
    )
    step = next(step for step in workflow["jobs"]["release"]["steps"] if step.get("id") == "rel")
    assert step["env"] == {"RELEASE_TAG": "${{ github.event.inputs.release_tag }}"}
    assert "${{" not in step["run"]
    bash = r"C:\Program Files\Git\bin\bash.exe" if os.name == "nt" else shutil.which("bash")
    if not bash or not Path(bash).is_file():
        pytest.skip("宿主未安装 Git Bash 或原生 Bash，不使用 WSL")
    result = subprocess.run(
        [bash, "-c", step["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "RELEASE_TAG": "" if from_ref else tag,
            "GITHUB_REF": f"refs/tags/{tag or 'v1.0.3b8'}" if from_ref else "refs/tags/v1.0.3b8",
            "GITHUB_REF_NAME": tag or "v1.0.3b8",
            "GITHUB_OUTPUT": (tmp_path / "output").as_posix(),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    if accepted:
        assert result.returncode == 0, result.stdout + result.stderr
        assert (tmp_path / "output").read_text() == f"tag={tag or 'v1.0.3b8'}\n"
    else:
        assert result.returncode != 0
        assert "Need a safe version tag" in result.stderr
        assert not (tmp_path / "output").exists()
    assert not (tmp_path / "injected").exists()


@pytest.mark.parametrize(
    ("tag", "existing", "status", "expected"),
    [
        ("v1.0.3b8", True, None, "true"),
        ("v1.0.3b8", False, None, "false"),
        ("v1.0.3", True, None, "true"),
        ("v1.0.3", False, None, "false"),
        ("v1.0.3b8", True, 404, "true"),
        ("v1.0.3b8", False, 404, "false"),
        ("v1.0.3", True, 404, "true"),
        ("v1.0.3b8", None, 404, "true"),
        ("v1.0.3-rc.1", None, 404, "true"),
        ("v1.0.3", None, 404, "false"),
        ("v1.0.3b8", None, 403, None),
    ],
)
def test_release_preserves_existing_prerelease_and_detects_new_beta(
    tag, existing, status, expected
):
    """执行真实 JavaScript：已有属性优先，仅新建按版本识别，权限错误不可吞掉。"""
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/octop-desktop.yml").read_text(encoding="utf-8")
    )
    steps = workflow["jobs"]["release"]["steps"]
    step = next(step for step in steps if step.get("id") == "release_status")
    assert step["env"] == {"RELEASE_TAG": "${{ steps.rel.outputs.tag }}"}
    assert "${{" not in step["with"]["script"]
    upload = next(step for step in steps if step.get("name") == "Upload to GitHub Release")
    assert upload["with"]["prerelease"] == "${{ steps.release_status.outputs.prerelease }}"
    node = shutil.which("node")
    if not node:
        pytest.skip("宿主没有 Node.js，无法执行工作流 JavaScript")
    harness = """
    const context = { repo: { owner: 'fixture', repo: 'fixture' } };
    const core = { setOutput: (key, value) => console.log(`${key}=${value}`) };
    const github = { rest: { repos: { getReleaseByTag: async ({tag}) => {
      if (tag !== process.env.RELEASE_TAG) throw new Error('标签未安全传入');
      if (process.env.STATUS) throw Object.assign(new Error('API failure'), {status: Number(process.env.STATUS)});
      return {data: {prerelease: process.env.EXISTING === 'true'}};
    } } }, paginate: async () => process.env.EXISTING === 'none' ? []
      : [{tag_name: process.env.RELEASE_TAG, prerelease: process.env.EXISTING === 'true'}] };
    """
    result = subprocess.run(
        [node, "--input-type=module", "-e", harness + step["with"]["script"]],
        env={
            **os.environ,
            "RELEASE_TAG": tag,
            "STATUS": str(status or ""),
            "EXISTING": str(existing).lower(),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    if expected is None:
        assert result.returncode != 0
        assert "API failure" in result.stderr
        assert not result.stdout
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == f"prerelease={expected}"
