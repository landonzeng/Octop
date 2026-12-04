"""核验 docker save 的 tar 全量可读性、镜像清单与层 SHA256，不解压大型镜像。"""

import hashlib
import json
from pathlib import Path
import subprocess
import tarfile

DIRECTORY = Path(__file__).resolve().parent
PREVIOUS = json.loads((DIRECTORY / 'metadata.json').read_text(encoding='utf-8'))
ARCHIVE = DIRECTORY / PREVIOUS['archive']
TAG = PREVIOUS['image_tag']
# 旧交付包缺失平台字段时沿用 linux/amd64 full；显式字段必须一致。
TARGET_OS = PREVIOUS.get('os', 'linux')
ARCHITECTURE = PREVIOUS.get('architecture', 'amd64')
PLATFORM = PREVIOUS.get('platform', f'{TARGET_OS}/{ARCHITECTURE}')
VARIANT = PREVIOUS.get('variant', 'full')
assert TARGET_OS == 'linux', f'Unsupported OS: {TARGET_OS}'
assert ARCHITECTURE in ('amd64', 'arm64'), f'Unsupported architecture: {ARCHITECTURE}'
assert f'{TARGET_OS}/{ARCHITECTURE}' == PLATFORM, f'Contradictory platform: {PLATFORM}'
assert VARIANT == 'full', f'Unsupported variant: {VARIANT}'


def sha256_stream(stream):
    """分块读取字节流，避免将多 GB 的镜像层载入内存。"""
    digest = hashlib.sha256()
    while chunk := stream.read(8 * 1024 * 1024):
        digest.update(chunk)
    return digest.hexdigest()


inspect = json.loads(subprocess.check_output(["docker", "image", "inspect", TAG], text=True, encoding="utf-8"))[0]
assert inspect["Os"] == TARGET_OS and inspect["Architecture"] == ARCHITECTURE, inspect
with ARCHIVE.open("rb") as stream:
    archive_hash = sha256_stream(stream)
with tarfile.open(ARCHIVE, "r:") as archive:
    members = archive.getmembers()
    member_names = {member.name for member in members}
    assert "manifest.json" in member_names
    manifest = json.load(archive.extractfile("manifest.json"))
    matching = [entry for entry in manifest if TAG in (entry.get("RepoTags") or [])]
    assert len(matching) == 1 and len(manifest) == 1
    entry = matching[0]
    (DIRECTORY / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8', newline='\n')
    config_bytes = archive.extractfile(entry["Config"]).read()
    config = json.loads(config_bytes)
    config_id = "sha256:" + hashlib.sha256(config_bytes).hexdigest()
    # 本地 image ID 随镜像存储而异；核验归档配置摘要和导入镜像的有序层内容。
    assert entry["Config"] in (config_id[7:] + ".json", "blobs/sha256/" + config_id[7:])
    assert config["rootfs"]["diff_ids"] == inspect["RootFS"]["Layers"]
    assert config["os"] == TARGET_OS and config["architecture"] == ARCHITECTURE, config
    assert len(entry["Layers"]) == len(config["rootfs"]["diff_ids"])
    layers = []
    for name, expected in zip(entry["Layers"], config["rootfs"]["diff_ids"]):
        assert name in member_names
        with archive.extractfile(name) as stream:
            actual = "sha256:" + sha256_stream(stream)
        assert actual == expected, f"Layer hash mismatch: {name}"
        layers.append({"name": name, "sha256": actual, "bytes": archive.getmember(name).size})
        print(f"Verified layer {len(layers)}/{len(entry['Layers'])}", flush=True)
    # 读取其他归档成员，确认不曾截断；层文件已在上面完整读取并核验。
    skip = set(entry["Layers"])
    for member in members:
        if member.isfile() and member.name not in skip:
            with archive.extractfile(member) as stream:
                sha256_stream(stream)

metadata = {"image_tag": TAG, "image_id": inspect["Id"], "os": TARGET_OS, "architecture": ARCHITECTURE, "platform": PLATFORM, "variant": VARIANT, "version": PREVIOUS['version'], "image_size_bytes": inspect["Size"], "archive": ARCHIVE.name, "archive_format": "uncompressed docker save tar", "archive_size_bytes": ARCHIVE.stat().st_size, "archive_sha256": archive_hash, "archive_full_read_verified": True, "manifest_verified": True, "layers": layers, "requires_preinstalled_docker_engine": True, "includes_docker_engine": False, "llm_provider_access_required_for_inference": True}
# 保留修复包溯源信息；image_id 仅记录生成主机观察值，不能用于跨主机安装断言。
previous_metadata = PREVIOUS
metadata = {**previous_metadata, **metadata}
metadata["image_config_digest"] = config_id
metadata["image_id_usage"] = "build-host observation only; not a portable installation identity"
metadata["installation_validation"] = f"checksums.sha256 including archive; loaded tag exists; {PLATFORM}"
for key in ("build_method", "base_image", "base_image_id", "source_state", "verification_run"):
    metadata[key] = previous_metadata[key]
# 仓库 full 构建没有业务基础镜像；派生路径只核验已记录的不可变 ID。
if metadata.get("base_image_id"):
    base = json.loads(subprocess.check_output(["docker", "image", "inspect", metadata["base_image_id"]], text=True, encoding="utf-8"))[0]
    assert inspect["RootFS"]["Layers"][:len(base["RootFS"]["Layers"])] == base["RootFS"]["Layers"]
    for key in ("Entrypoint", "Cmd", "Healthcheck", "Env", "ExposedPorts", "User"):
        assert inspect["Config"].get(key) == base["Config"].get(key), key
    metadata["base_layers_and_runtime_contract_preserved"] = True
if "installer_fix" in previous_metadata:
    metadata["installer_fix"] = previous_metadata["installer_fix"]
(DIRECTORY / "image-id.txt").write_text(inspect["Id"] + "\n", encoding="utf-8", newline="\n")
(DIRECTORY / "image-inspect.json").write_text(json.dumps(inspect, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
(DIRECTORY / "metadata.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
print(json.dumps(metadata, ensure_ascii=False, indent=2))
