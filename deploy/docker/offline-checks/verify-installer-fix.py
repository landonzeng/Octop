"""在唯一临时目录模拟 Docker，验证安装器兼容性和篡改、冲突保护，不操作 Docker 资源。"""

import hashlib
import json
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import tempfile

DIRECTORY = Path(__file__).resolve().parent
METADATA = json.loads((DIRECTORY / 'metadata.json').read_text(encoding='utf-8'))
ARCHIVE = METADATA['archive']
TAG = METADATA['image_tag']
# 旧交付包缺失平台字段时沿用 linux/amd64 full；显式字段必须一致。
TARGET_OS = METADATA.get('os', 'linux')
ARCHITECTURE = METADATA.get('architecture', 'amd64')
PLATFORM = METADATA.get('platform', f'{TARGET_OS}/{ARCHITECTURE}')
VARIANT = METADATA.get('variant', 'full')
assert TARGET_OS == 'linux', f'Unsupported OS: {TARGET_OS}'
assert ARCHITECTURE in ('amd64', 'arm64'), f'Unsupported architecture: {ARCHITECTURE}'
assert f'{TARGET_OS}/{ARCHITECTURE}' == PLATFORM, f'Contradictory platform: {PLATFORM}'
assert VARIANT == 'full', f'Unsupported variant: {VARIANT}'
# 错误平台用例始终模拟相反架构，防止 ARM64 交付包产生假阳性。
WRONG_PLATFORM = 'linux/arm64' if ARCHITECTURE == 'amd64' else 'linux/amd64'
BASH = shutil.which("bash") if os.name != "nt" else r"C:\Program Files\Git\bin\bash.exe"
MOCK = r'''#!/usr/bin/env bash
# 仅记录命令并返回受控结果，绝不调用真实 Docker。
docker() {
    printf '%s\n' "$*" >> "$MOCK_LOG"
    case "$1 $2" in
        'version --format')
            if [[ "${MOCK_CASE:-}" == server-wrong-platform ]]; then echo "$MOCK_WRONG_PLATFORM"; else echo "$MOCK_PLATFORM"; fi ;;
        'container inspect') [[ "${MOCK_CASE:-}" == existing-container ]] ;;
        'volume inspect') [[ "${MOCK_CASE:-}" == existing-volume ]] ;;
        'load --input') [[ "${MOCK_CASE:-}" != load-failed ]] ;;
        'image inspect')
            [[ "${MOCK_CASE:-}" != missing-tag ]] || return 1
            if [[ "${3:-}" == --format ]]; then
                case "$4" in
                    '{{.Id}}') echo sha256:23e90376aba1a936724ce304a10ba6579740174d38f40fd53ed6bf7b6a3f6c16 ;;
                    '{{.Os}}/{{.Architecture}}')
                        if [[ "${MOCK_CASE:-}" == wrong-platform ]]; then echo "$MOCK_WRONG_PLATFORM"; else echo "$MOCK_PLATFORM"; fi ;;
                    *) return 91 ;;
                esac
            else
                echo '[]'
            fi ;;
        'run --detach') echo mock-container-id ;;
        *) return 92 ;;
    esac
}
source "$1"
'''


def checksum(path):
    """计算单个文件的完整 SHA256。"""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def run_case(root, name, changes=None, tamper=None, manifest_case=None):
    """使用真实 sha256sum 和模拟 Docker 执行单个隔离用例。"""
    case = root / name
    case.mkdir()
    installer = DIRECTORY / "install.sh"
    shutil.copyfile(installer, case / "install.sh")
    (case / ARCHIVE).write_bytes(b"controlled archive fixture\n")
    (case / "image-id.txt").write_text("sha256:" + "f" * 64 + "\n", encoding="utf-8", newline="\n")
    files = sorted(case.iterdir())
    (case / "checksums.sha256").write_text("".join(f"{checksum(path)}  {path.name}\n" for path in files), encoding="utf-8", newline="\n")
    if manifest_case:
        # 保留真实摘要，只改变清单结构，验证必须在 load/run 前拒绝。
        manifest = case / "checksums.sha256"
        lines = manifest.read_text(encoding="utf-8").splitlines()
        invalid_paths = {"parent-path": "../outside", "nested-parent-path": "delivery-entrypoint/../outside", "dot-path": "./install.sh", "nested-dot-path": "delivery-entrypoint/./install.sh", "absolute-path": "/outside", "backslash-path": r"delivery-entrypoint\outside"}
        if manifest_case == "empty-manifest":
            lines = []
        elif manifest_case in ("missing-tar", "missing-install"):
            omitted = ARCHIVE if manifest_case == "missing-tar" else "install.sh"
            lines = [line for line in lines if line[66:] != omitted]
        elif manifest_case == "mixed-bad-line":
            lines.append("not a checksum")
        elif manifest_case == "blank-line":
            lines.append("")
        elif manifest_case == "duplicate-entry":
            lines.append(lines[0])
        elif manifest_case == "single-space":
            lines.append("0" * 64 + "  unsafe".replace("  ", " "))
        elif manifest_case in invalid_paths:
            lines.append("0" * 64 + "  " + invalid_paths[manifest_case])
        elif manifest_case == "nested-valid":
            nested = case / "delivery-entrypoint" / "fixture.sh"
            nested.parent.mkdir()
            nested.write_bytes(b"controlled nested fixture\n")
            lines.append(f"{checksum(nested)}  delivery-entrypoint/fixture.sh")
        else:
            raise AssertionError(manifest_case)
        manifest.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8", newline="\n")
    if tamper:
        with (case / tamper).open("ab") as stream:
            stream.write(b"tampered\n")
    runner = root / "mock-runner.sh"
    # Windows 环境表不区分大小写；在 Bash 内设置变量，才能模拟 Linux 的独立变量名。
    assignments = "\n".join(f"export {key}={shlex.quote(value)}" for key, value in (changes or {}).items())
    runner.write_text(MOCK.replace('source "$1"', assignments + '\nsource "$1"'), encoding="utf-8", newline="\n")
    environment = dict(os.environ)
    for key in ("DATA_VOLUME", "DATA_vOLUME", "CONTAINER_NAME", "PORT"):
        environment.pop(key, None)
    environment.update(MOCK_LOG=(case / "docker.log").as_posix(), MOCK_CASE=name, MOCK_PLATFORM=PLATFORM, MOCK_WRONG_PLATFORM=WRONG_PLATFORM, MSYS_NO_PATHCONV="1")
    result = subprocess.run([BASH, runner.as_posix(), (case / "install.sh").as_posix()], env=environment, capture_output=True, text=True, encoding="utf-8")
    log = (case / "docker.log").read_text(encoding="utf-8") if (case / "docker.log").exists() else ""
    return result, log


def main():
    """执行成功与失败路径，并输出可追溯的 JSON 验证报告。"""
    results = {}
    with tempfile.TemporaryDirectory(prefix="octop-installer-" + METADATA['verification_run'] + "-", dir=DIRECTORY) as temporary:
        root = Path(temporary)
        cases = [
            ("manifest-id-accepted", {}, None, True, None),
            ("valid-uppercase-volume", {"DATA_VOLUME": "Octop-data_01.test"}, None, True, "source=Octop-data_01.test"),
            ("typo", {"DATA_vOLUME": "octop-data"}, None, False, "DATA_vOLUME"),
            ("empty-typo", {"DATA_vOLUME": ""}, None, False, "DATA_vOLUME"),
            ("conflicting-typo", {"DATA_vOLUME": "wrong", "DATA_VOLUME": "correct"}, None, False, "DATA_vOLUME"),
            ("bad-volume", {"DATA_VOLUME": "bad/name"}, None, False, "DATA_VOLUME"),
            ("tampered-tar", {}, ARCHIVE, False, None),
            ("tampered-installer", {}, "install.sh", False, None),
            ("load-failed", {}, None, False, None),
            ("missing-tag", {}, None, False, "未找到"),
            ("wrong-platform", {}, None, False, "平台不正确"),
            ("server-wrong-platform", {}, None, False, "Docker Engine"),
            ("existing-container", {}, None, False, "已存在"),
            ("existing-volume", {}, None, False, "已存在"),
        ]
        # 保留原有用例，追加服务端平台闸门、清单闸门及合法嵌套路径回归。
        manifest_cases = ("empty-manifest", "missing-tar", "missing-install", "mixed-bad-line", "blank-line", "duplicate-entry", "single-space", "parent-path", "nested-parent-path", "dot-path", "nested-dot-path", "absolute-path", "backslash-path", "nested-valid")
        cases.extend((name, {}, None, name == "nested-valid", None) for name in manifest_cases)
        for name, changes, tamper, success, expected in cases:
            result, log = run_case(root, name, changes, tamper, name if name in manifest_cases else None)
            assert (result.returncode == 0) == success, (name, result.stdout, result.stderr)
            assert ("run --detach" in log) == success, (name, log)
            if expected:
                assert expected in log + result.stderr, (name, log, result.stderr)
            if tamper or "typo" in name or name == "server-wrong-platform" or (name in manifest_cases and not success):
                assert "load --input" not in log, (name, log)
            if success:
                assert "--pull=never" in log and f"--platform {PLATFORM}" in log
                assert "image inspect " + TAG in log
                assert ARCHIVE in log
                assert "{{.Id}}" not in log
            results[name] = {"passed": True, "exit_code": result.returncode, "docker_load_called": "load --input" in log, "docker_run_called": "run --detach" in log}
    report = {"verification_run": METADATA['verification_run'], "mode": "real Bash and sha256sum; mocked Docker; no Docker resources touched", "cases": results, "all_passed": True}
    (DIRECTORY / "installer-fix-verification.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
