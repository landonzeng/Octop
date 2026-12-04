"""启动本任务专属临时容器，验证断网运行与随机端口访问，结束时只清理自己创建的容器。"""

import json
from pathlib import Path
import secrets
import subprocess
import time
import urllib.request

DIRECTORY = Path(__file__).resolve().parent
METADATA = json.loads((DIRECTORY / 'metadata.json').read_text(encoding='utf-8'))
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
PREFIX = 'octop-offline-check-' + METADATA['verification_run']


def docker(*arguments, check=True):
    """调用 Docker 并捕获输出，错误不得静默忽略。"""
    result = subprocess.run(["docker", *arguments], check=False, text=True, encoding='utf-8', capture_output=True)
    if check and result.returncode:
        raise RuntimeError(f"Docker command failed: {arguments[0]}: {result.stderr}")
    return result


def wait_healthy(name):
    """等待容器 HEALTHCHECK 通过，失败时给出状态与不含凭据的错误。"""
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        state = json.loads(docker("inspect", "--format", "{{json .State}}", name).stdout)
        if state.get("Health", {}).get("Status") == "healthy":
            return state
        if state["Status"] in {"exited", "dead"}:
            raise RuntimeError(f"Temporary container exited: {name}: {state}")
        time.sleep(3)
    raise TimeoutError(f"Container did not become healthy: {name}")


created = []
report = {"image_tag": TAG, "verification_run": METADATA['verification_run']}
try:
    password = "Offline" + secrets.token_urlsafe(18) + "93"
    for suffix, network_args in (("none", ["--network", "none"]), ("port", ["--publish", "127.0.0.1::8088"])):
        name = PREFIX + "-" + suffix
        assert docker("container", "inspect", name, check=False).returncode != 0, f"Existing container: {name}"
        docker("run", "--detach", "--pull=never", "--platform", PLATFORM, "--name", name, "--shm-size=1g", "--tmpfs", "/data/.octop:rw,size=256m", "--env", "LANGFUSE_TRACING_ENABLED=false", "--env", "OCTOP_ENABLE_API_DOCS=true", "--env", "OCTOP_DEFAULT_PASSWORD=" + password, *network_args, TAG)
        created.append(name)
        wait_healthy(name)
        details = json.loads(docker("inspect", name).stdout)[0]
        assert details["Image"] == docker("image", "inspect", "--format", "{{.Id}}", TAG).stdout.strip()
        assert "/data/.octop" in details["HostConfig"]["Tmpfs"]
        assert not any(m["Type"] in {"bind", "volume"} for m in details["Mounts"])
        if suffix == "none":
            assert details["HostConfig"]["NetworkMode"] == "none"
            docker("cp", str(DIRECTORY / "metadata.json"), name + ":/tmp/octop-metadata.json")
            docker("cp", str(DIRECTORY / "verify-in-container.py"), name + ":/tmp/octop-verify.py")
            docker("cp", str(DIRECTORY / "source-state.json"), name + ":/tmp/octop-source-state.json")
            docker("cp", str(DIRECTORY / METADATA.get('build_context', 'build-context') / "pyproject.toml"), name + ":/tmp/expected-pyproject.toml")
            docker("cp", str(DIRECTORY / METADATA.get('build_context', 'build-context') / "uv.lock"), name + ":/tmp/expected-uv.lock")
            result = docker("exec", name, "python", "/tmp/octop-verify.py")
            report["network_none"] = json.loads(result.stdout)
            report["network_none"]["docker_health"] = "healthy"
            report["network_none"]["container_id"] = details["Id"]
        else:
            bindings = details["NetworkSettings"]["Ports"]["8088/tcp"]
            port = int(bindings[0]["HostPort"])
            assert port != 8088 and bindings[0]["HostIp"] == "127.0.0.1"
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f"http://127.0.0.1:{port}/api/health", timeout=30) as response:
                report["random_loopback_port"] = {"port": port, "status": response.status, "health": json.load(response)}
        print(f"Runtime check passed: {suffix}", flush=True)
finally:
    for name in reversed(created):
        docker("rm", "--force", name)
    report["temporary_containers_removed"] = created
    (DIRECTORY / "runtime-verification.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(json.dumps(report, ensure_ascii=False, indent=2))
