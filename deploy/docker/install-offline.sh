#!/usr/bin/env bash
# Linux full 离线安装器（目标平台由交付包固定）；目标机须预装 Docker Engine，本包不包含 Docker Engine。
# 可配置 PORT、DATA_VOLUME、CONTAINER_NAME；数据仅写入指定的新 Docker 数据卷。
set -Eeuo pipefail
trap 'printf "安装失败（第 %s 行）。已有容器、数据卷均不会自动删除。\n" "$LINENO" >&2' ERR

PACKAGE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
IMAGE_TAG='@IMAGE_TAG@'
# 固定打包目标，禁止通过宿主环境变量改变安装平台。
readonly IMAGE_PLATFORM='@IMAGE_PLATFORM@'
IMAGE_TAR="$PACKAGE_DIR/@IMAGE_ARCHIVE@"
PORT="${PORT:-8088}"
# Bash 变量名区分大小写；明确拒绝本次现场误写，避免静默使用默认卷。
if [[ "${DATA_vOLUME+x}" == x ]]; then
    echo '变量 DATA_vOLUME 大小写错误，请改用 DATA_VOLUME（全部大写）。' >&2
    exit 1
fi
DATA_VOLUME="${DATA_VOLUME:-octop-data-@RUN_ID@}"
CONTAINER_NAME="${CONTAINER_NAME:-octop-@RUN_ID@}"

# 前置检查：严格校验输入与 Docker 平台，不安装软件、不访问镜像仓库。
command -v docker >/dev/null || { echo '请先安装并启动 Docker Engine。' >&2; exit 1; }
command -v sha256sum >/dev/null || { echo '缺少 sha256sum，请先安装 coreutils。' >&2; exit 1; }
[[ "$PORT" =~ ^[0-9]{1,5}$ ]] && (( 10#$PORT >= 1 && 10#$PORT <= 65535 )) || { echo 'PORT 必须为 1–65535 的整数。' >&2; exit 1; }
[[ "$DATA_VOLUME" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]+$ ]] || { echo 'DATA_VOLUME 必须是合法的 Docker 命名卷名称。' >&2; exit 1; }
[[ "$CONTAINER_NAME" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]*$ ]] || { echo 'CONTAINER_NAME 非法。' >&2; exit 1; }
[[ "$(docker version --format '{{.Server.Os}}/{{.Server.Arch}}')" == "$IMAGE_PLATFORM" ]] || { echo "本包仅支持 $IMAGE_PLATFORM Docker Engine。" >&2; exit 1; }
if docker container inspect "$CONTAINER_NAME" >/dev/null 2>&1; then
    printf '容器 %s 已存在，请改用其他 CONTAINER_NAME；不会覆盖或删除。\n' "$CONTAINER_NAME" >&2
    exit 1
fi
if docker volume inspect "$DATA_VOLUME" >/dev/null 2>&1; then
    printf '数据卷 %s 已存在，请改用新的 DATA_VOLUME；不会覆盖或删除。\n' "$DATA_VOLUME" >&2
    exit 1
fi
[[ -f "$IMAGE_TAR" ]] || { echo '缺少本包镜像 tar。' >&2; exit 1; }
# 清单必须逐行合法且覆盖两个安装必需文件；禁止重复或越界路径，不能只相信部分有效行。
CHECKSUMS="$PACKAGE_DIR/checksums.sha256"
[[ -s "$CHECKSUMS" ]] || { echo '校验清单缺失或为空。' >&2; exit 1; }
declare -A checksum_paths=()
checksum_pattern="^[[:xdigit:]]{64}  ([a-zA-Z0-9_.-]+(/[a-zA-Z0-9_.-]+)*)$"
while IFS= read -r checksum_line || [[ -n "$checksum_line" ]]; do
    [[ "$checksum_line" =~ $checksum_pattern ]] || { echo '校验清单包含空行或非法格式。' >&2; exit 1; }
    checksum_path="${BASH_REMATCH[1]}"
    case "/$checksum_path/" in
        */../*|*/./*) echo '校验清单包含不安全路径。' >&2; exit 1 ;;
    esac
    [[ -z "${checksum_paths[$checksum_path]+present}" ]] || { echo '校验清单包含重复条目。' >&2; exit 1; }
    checksum_paths["$checksum_path"]=1
done < "$CHECKSUMS"
[[ -n "${checksum_paths[${IMAGE_TAR##*/}]+present}" && -n "${checksum_paths[install.sh]+present}" ]] || { echo '校验清单必须包含本包镜像 tar 和 install.sh。' >&2; exit 1; }
(cd -- "$PACKAGE_DIR" && sha256sum --check --strict checksums.sha256)

# tar 完整性已由上面的 SHA256 校验保证；只加载本地归档并禁止联网拉取。
# 经典存储的 image ID 是 config 摘要，containerd 可返回 manifest/index 摘要，不能跨存储比较。
docker load --input "$IMAGE_TAR"
docker image inspect "$IMAGE_TAG" >/dev/null || { echo '导入后未找到本包镜像标签。' >&2; exit 1; }
[[ "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$IMAGE_TAG")" == "$IMAGE_PLATFORM" ]] || { echo '镜像平台不正确。' >&2; exit 1; }

# 不主动删除任何容器或卷；端口被占用时 Docker 会明确报错并保留现场。
docker run --detach --pull=never --platform "$IMAGE_PLATFORM" \
    --name "$CONTAINER_NAME" --restart unless-stopped \
    --shm-size=1g --ulimit nofile=65535:65535 \
    --publish "$PORT:8088" \
    --mount "type=volume,source=$DATA_VOLUME,target=/data/.octop" \
    --env HOME=/data --env OCTOP_BIND_HOST=0.0.0.0 --env OCTOP_PORT=8088 \
    --env LANGFUSE_TRACING_ENABLED=false \
    "$IMAGE_TAG"
printf '已提交容器启动，请使用下方命令确认健康状态：http://<服务器地址>:%s\n' "$PORT"
printf '首次设置口令：docker exec %q cat /data/.octop/octop-login.txt\n' "$CONTAINER_NAME"
printf '查看状态：docker inspect --format '\''{{.State.Health.Status}}'\'' %q\n' "$CONTAINER_NAME"
