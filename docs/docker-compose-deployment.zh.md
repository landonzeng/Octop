# Docker Compose 首次部署、升级与回滚操作规程

**归属：** Octop 主仓库 ｜ **维护角色：** 交付与运维团队 ｜ **更新日期：** 2026-12-02 ｜ **复核周期：** 每次发布前

## 1. 目的与适用范围

将完整离线交付包部署到 Linux 服务器，固定运行目录 `/opt/octop`、现场数据目录 `/data/octopData`、宿主端口 `8088`，提供可复核的停机升级和数据回滚步骤。适用于原生 `linux/amd64` 和 `linux/arm64` 的 **full** 交付包；ARM64 不是在 amd64 上自动模拟运行。

本规程不负责安装 Docker Engine、配置生产 HTTPS、防火墙或外部数据库，也不提供滚动发布、零停机升级。升级必须安排维护窗口、暂停入口和全部写入者。离线启动不代表 LLM、OAuth、连接器或未缓存模型可以断网使用。

> 所有命令均是供授权人员在目标 Linux 主机执行的操作说明，不代表已做实机演练。先审批、备份，再变更；逐段检查结果，任一步失败即停止。文中 `__替换为…__` 为必须人工替换的占位符，不可原样执行。

### 角色职责

| 环节 | 执行（R） | 批准（A） | 咨询／知会（C／I） |
| --- | --- | --- | --- |
| 交付包来源、版本与摘要确认 | 交付人员 | 发布负责人 | 运维／业务负责人 |
| 部署、停机备份、恢复 | 运维人员 | 变更负责人 | 交付人员／业务用户 |
| 外部数据库备份与恢复 | DBA | 数据负责人 | 运维／业务负责人 |
| 业务验收、回滚及数据损失确认 | 业务验收人员 | 业务负责人 | 运维／DBA |

### 流程与门禁

```text
可信 Actions 完整 ZIP → 解压且严格校验 → 核对 metadata／平台 → 本地 load
  ├─ 数据根不存在或确认为空、无既有实例 → 首次部署 → 健康与业务验收
  ├─ 已有 Compose 实例 → 备份旧部署 → 全部停写 → 完整数据备份 → 更新 → 验收
  └─ 旧 docker run → 盘点挂载／配置 → 停写备份／转存 → Compose 接管 → 验收
验收失败 → 停新实例 → 新空目录／独立空库恢复旧备份 → 旧配置与镜像启动 → 再验收
```

## 2. 前置条件与固定操作入口

- 准备 Bash、`unzip`、`jq`、`tar`、coreutils（含 `sha256sum`）、`curl`、Docker CLI/Engine 和现代 **Docker Compose plugin**（`docker compose`，不是旧 `docker-compose`）。下述命令在同一个经授权的 root Bash 会话中执行；Docker 权限等同高权限，应限制人员。
- 不宣称一个未经验证的精确 Compose 最低版本。插件需支持顶层 `name`、`pull_policy: never` 和 `bind.create_host_path: false`；以本机 `dc config` 成功且输出语义正确为门禁，不能删安全字段绕过兼容性错误。
- 确认 Docker 指向目标服务器而非其他 context；预留新旧镜像、ZIP、解压包、完整备份和恢复副本的空间。备份目录必须在真实数据根之外，并由受控存储保护，按现场制度加密和异地保留。
- 盘点已有容器、systemd/CLI 服务、定时任务、共享数据写入者及端口。**非空已有数据必须走升级或接管，不能当新装初始化。**

```bash
# 每个新 Bash 会话先启用失败即停；仍须人工核实每个门禁，不要整篇盲贴执行。
set -euo pipefail
# 只读取目标 Engine、插件、现有实例与容量；确认 context 正确后继续。
docker context show
docker version
docker compose version
docker ps -a
df -h /data /opt
ss -lnt

# 每个新终端都重新定义；不创建额外脚本。
DEPLOY=/opt/octop
# 子 shell 内清除五个同名变量，避免调用者的 shell 环境覆盖运行 .env。
dc() (
  unset OCTOP_IMAGE OCTOP_PLATFORM OCTOP_DATA_DIR OCTOP_HOST_PORT OCTOP_LISTEN_ADDRESS
  docker compose --project-directory /opt/octop --project-name octop \
    -f /opt/octop/docker-compose.yml --env-file /opt/octop/.env "$@"
)

# 首次部署、升级、回滚共用：每 5 秒检查一次，最多等待约 300 秒。
wait_healthy() {
  local cid state status health elapsed
  for ((elapsed = 0; elapsed <= 300; elapsed += 5)); do
    state='容器不存在或状态读取失败'
    if cid="$(dc ps -a -q octop)" && [ -n "$cid" ] &&
      state="$(docker inspect --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$cid")"; then
      read -r status health <<< "$state"
      if [ "$status" = running ] && [ "$health" = healthy ]; then
        printf '容器已健康：%s\n' "$state"
        return 0
      fi
      case "$status" in exited|dead) break ;; esac
    else
      state='容器不存在或状态读取失败'
    fi
    [ "$elapsed" -lt 300 ] || break
    sleep 5
  done
  printf '健康等待失败（容器退出或等待超时），最后状态：%s\n' "$state" >&2
  # 诊断失败也必须返回非零；日志仅在受控终端查看。
  dc ps -a || true
  dc logs --tail 100 octop || true
  return 1
}
```

后续 **所有 Compose 操作都使用 `dc`**，不在下载目录直接执行 `docker compose up`。`DEPLOY` 固定为上述绝对路径；换终端还需重新设置所用的 `PKG`、`BACKUP`、`DATA` 等变量，不能依赖先前会话。

### 五项部署变量与两类环境文件

| 运行文件 `/opt/octop/.env` 中的变量 | 含义与本现场值 |
| --- | --- |
| `OCTOP_IMAGE` | 本次包 metadata 的完整 `image_tag`，禁止 `latest`；Git tag 不等于镜像 tag |
| `OCTOP_PLATFORM` | 与 metadata、Engine、导入镜像一致的 `linux/amd64` 或 `linux/arm64` |
| `OCTOP_DATA_DIR` | 宿主真实绝对 bind 路径，首次部署为 `/data/octopData`；升级保持现场原值 |
| `OCTOP_HOST_PORT` | 宿主发布端口 `8088`，容器目标端口仍为 `8088` |
| `OCTOP_LISTEN_ADDRESS` | 默认 `0.0.0.0`，即所有 IPv4 网卡；本机反向代理可设 `127.0.0.1` |

默认映射 `/data/octopData` → 容器 `/data/.octop`，设置 `HOME=/data`，共享内存 1 GB，继承镜像用户和健康检查。**默认会开放所有网卡**：首次设置前先限制可信网段；公网必须经受控 HTTPS 入口、鉴权及 Docker 感知的防火墙策略，不得将未初始化 HTTP 服务直接暴露公网。

Compose `.env` **只用于模板插值**，不会自动把数据库变量注入应用。应用数据目录的 `env`（无点，例如 `/data/octopData/env`）是另一份文件，可能含数据库凭据/API key，启动时可覆盖同名进程配置；同时保留 `config.json`、`secrets` 和工作区设置。不要 `source` 任何 `.env`/`env`，不要用空数据库变量覆盖现场配置。外部 DB、自定义进程环境、自定义 `OCTOP_HOME` 或额外挂载，必须先审查映射和配置传递方式，不能盲套默认模板。

## 3. 取得并验证离线包（首次部署与升级共用）

**执行者：交付与运维。产出：可信、完整、未修改的交付原件，以及核实过的平台和镜像标签。**

1. 从批准的 GitHub Actions 运行的 Artifacts 下载 **`docker-offline-linux-{arch}-full-*` 完整 ZIP**；amd64 选 `amd64`，ARM64 选 `arm64`。记录仓库、commit、run ID/attempt、版本和交接渠道。不要误下载桌面包或历史三文件最小包。
2. 保留 ZIP 原件，解压到独立交付目录，不把原件作为运行目录。完整下载必须含隐藏 `.env`、`docker-compose.yml`、`metadata.json`、镜像 TAR、`checksums.sha256` 以及清单引用的全部报告等文件。不能使用会漏掉隐藏文件的 `cp *`。

```bash
# 以下会新建独立解压目录；两个占位路径必须换成现场实际值。
ZIP='/srv/releases/__替换为本次完整ZIP文件名__.zip'
UNPACK='/srv/releases/__替换为本次独立解压目录__'
test -f "$ZIP" && test ! -e "$UNPACK"
mkdir -m 700 "$UNPACK"
unzip "$ZIP" -d "$UNPACK"
```

3. ZIP 可能包有时间戳子目录。用解压输出定位 **真正含 `checksums.sha256` 的目录**，设置 `PKG`，先在该目录严格校验，退出码必须为 0、所有项目均为 OK，再读取部署材料。

```bash
PKG='/srv/releases/__替换为实际含checksums.sha256的目录__'
(cd "$PKG" && sha256sum --check --strict checksums.sha256)
# 上一步失败立刻停止；不得继续 load 或启动。
test -s "$PKG/.env" && test -s "$PKG/docker-compose.yml"
jq '{image_tag,archive,version,os,architecture,platform,variant}' "$PKG/metadata.json"
NEW_IMAGE="$(jq -er '.image_tag' "$PKG/metadata.json")"
NEW_PLATFORM="$(jq -er '.platform' "$PKG/metadata.json")"
ARCHIVE="$(jq -er '.archive' "$PKG/metadata.json")"
test "$(jq -r '.variant' "$PKG/metadata.json")" = full
case "$NEW_PLATFORM" in linux/amd64|linux/arm64) ;; *) exit 1 ;; esac
test "$(jq -r '.os + "/" + .architecture' "$PKG/metadata.json")" = "$NEW_PLATFORM"
# 核对包内 .env 的两个值与 metadata 一致，不执行 .env 中的内容。
sed -n '/^OCTOP_IMAGE=/p; /^OCTOP_PLATFORM=/p' "$PKG/.env"
printf 'IMAGE=%s\nPLATFORM=%s\nARCHIVE=%s\n' "$NEW_IMAGE" "$NEW_PLATFORM" "$ARCHIVE"
test "$(docker version --format '{{.Server.Os}}/{{.Server.Arch}}')" = "$NEW_PLATFORM"
```

核对实际 `archive` 是本目录内的普通镜像 TAR 文件名（无绝对路径、无 `../`），`image_tag` 是非 `latest` 的本轮唯一标签，与 `.env`、批准版本和交付记录一致。不要自己拼版本 tag，不把 Git tag 直接填成镜像 tag。SHA256 只证明与清单一致，不代替来源可信。任何缺项、摘要或平台不一致都应重新获取完整包；**不得修改交付包、删除清单项目或重算摘要绕过失败**。旧打包文档的“最小三文件包／重建最小清单”不适用于本 Compose 流程。

4. 导入本地镜像（会写入 Docker 镜像存储，不构建、不联网拉取）。若本轮标签已存在且来源不明，先保护旧镜像和记录，交付人员处理标签碰撞，不盲目覆盖唯一回滚镜像。

```bash
test -f "$PKG/$ARCHIVE"
docker load --input "$PKG/$ARCHIVE"
docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' "$NEW_IMAGE"
test "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$NEW_IMAGE")" = "$NEW_PLATFORM"
```

## 4. 首次部署

**触发：确认没有既有实例，数据根不存在或经过确认确实为空。已有非空目录转第 5／6 节。**

### 4.1 准备数据与固定运行副本

先确认 `/data` 对应预期磁盘已挂载，避免数据误写系统盘。下面检查已有数据时包括隐藏文件；只有新装允许创建数据目录。目录权限以实际镜像用户、文件系统和安全策略为准，不盲目改 UID/GID，不使用 `chmod 777`。

```bash
DATA=/data/octopData
if [ -d "$DATA" ]; then
  test -z "$(ls -A "$DATA")" || { echo '数据目录非空，转升级或接管流程'; exit 1; }
else
  test ! -e "$DATA" || exit 1
  mkdir -m 700 "$DATA"
fi
# 不覆盖已有部署；已有运行配置先走升级。
if [ -e "$DEPLOY/docker-compose.yml" ] || [ -e "$DEPLOY/.env" ]; then
  echo '运行配置已存在，停止首次部署，转升级或接管流程' >&2
  exit 1
fi
install -d -m 700 "$DEPLOY"
install -m 600 "$PKG/docker-compose.yml" "$DEPLOY/docker-compose.yml"
install -m 600 "$PKG/.env" "$DEPLOY/.env"
# 在运行副本中核对五项参数；新装默认 data=/data/octopData、port=8088。
vi "$DEPLOY/.env"
dc config
```

人工检查 `dc config`：正确的完整镜像 tag、platform、绝对数据路径、监听地址、`8088:8088`、`pull_policy: never`、bind 的 `create_host_path: false`。确认没有额外实例会写同一目录，再启动。

### 4.2 启动、健康、版本和首次登录

```bash
dc up -d --no-build --pull never
wait_healthy
dc ps -a
CID="$(dc ps -q octop)"
test -n "$CID"
docker inspect --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' "$CID"
dc logs --tail 100 octop
curl --fail --show-error http://127.0.0.1:8088/api/health
# 查询正在运行容器内实际安装的 Octop 版本，与 metadata.version 比对。
dc exec -T octop /app/.venv/bin/python -c 'from importlib.metadata import version; print(version("octop"))'
docker inspect --format '{{.Image}} {{json .Mounts}}' "$CID"
```

`up -d` 成功不等于 healthy。镜像 HEALTHCHECK 使用 `/api/health`，间隔 30 秒、启动宽限 90 秒、超时 10 秒、失败阈值 3 次；不是承诺 90 秒内完成。`wait_healthy` 仅在运行且健康状态明确为 `healthy` 时成功；容器 exited／dead 立即失败，其余状态（含 inspect 失败）最多等待约 300 秒，失败输出状态、`dc ps` 和日志并返回非零，在 `set -e` 下停止后续验收。若 starting 持续或 unhealthy，查日志、健康检查记录和配置，禁止带病开放业务。上述 curl 和浏览器地址使用默认宿主端口 `8088`；自定义端口时改用运行 `.env` 的 `OCTOP_HOST_PORT`，访问地址须符合 `OCTOP_LISTEN_ADDRESS` 的监听范围。

首次默认没有预置管理员，需在受控浏览器访问 `http://服务器可信地址:8088` 完成设置。**只有授权运维在本地无录屏、无会话采集的受控终端**，才执行下述敏感读取；向导口令不等于管理员密码。不要贴口令到工单、群聊、截图或公开日志，也不要公开 `credential.txt`、`env`、inspect 原始内容。

```bash
# 敏感操作：仅本地查看首次向导口令，不重定向、不留到公共日志。
dc exec -T octop cat /data/.octop/octop-login.txt
```

如现场已配置初始化管理员，按现场凭据管理流程登录，不依赖旧凭据文件代表当前密码。完成管理员创建、登录、模型连接及一条实际对话验证，再按第 8 节验收。

## 5. 已有 Compose 实例的后续升级

**执行者：运维；DBA 负责外部数据库。产出：受限的可恢复旧状态、新版本业务验收记录。全程维护窗停机，不支持滚动双写。**

### 5.1 先验证新包和加载镜像，再备份旧部署

先按第 3 节设置本轮新 `PKG`、`NEW_IMAGE`、`NEW_PLATFORM`，完成校验和 `docker load`。**此时不能覆盖旧运行配置**。新镜像标签必须取自新包，不能从旧 `.env` 读出旧 tag 充当升级目标。

```bash
umask 077
# 在 DATA 之外创建本轮独占备份目录；勿放在 /data/octopData 内。
BACKUP="/opt/octop-backups/$(date +%Y%m%d-%H%M%S)"
test ! -e "$BACKUP"
install -d -m 700 "$BACKUP"
cp -p "$DEPLOY/docker-compose.yml" "$BACKUP/docker-compose.yml"
cp -p "$DEPLOY/.env" "$BACKUP/.env"
dc config > "$BACKUP/compose.resolved.yml"
CID="$(dc ps -q octop)"
test -n "$CID"
# inspect 可能含密钥，只写受限备份，不对外公开。
docker inspect "$CID" > "$BACKUP/container.inspect.json"
OLD_ID="$(docker inspect --format '{{.Image}}' "$CID")"
OLD_IMAGE="$(docker inspect --format '{{.Config.Image}}' "$CID")"
printf '%s\n' "$OLD_ID" > "$BACKUP/old-image-id.txt"
printf '%s\n' "$OLD_IMAGE" > "$BACKUP/old-image-tag.txt"
docker image inspect "$OLD_ID" > "$BACKUP/image.inspect.json"
# 保留含旧标签的镜像归档；不要清理旧镜像。
test "$(docker image inspect --format '{{.Id}}' "$OLD_IMAGE")" = "$OLD_ID"
docker image save --output "$BACKUP/old-image.tar" "$OLD_IMAGE"
docker inspect --format '{{json .Mounts}}' "$CID"
```

核对 inspect 中 `/data/.octop` 的真实 Source、运行 `.env` 和任何 `OCTOP_HOME` 配置一致，再设置 `DATA` 为真实路径。若不是默认布局或有外部存储/额外挂载，补齐它们的一致性备份及恢复方案后再操作。保留未修改的交付 ZIP 与解压包。

### 5.2 停止全部写入者并备份完整数据

先暂停入口、任务和集成写入，通知业务停用；停止其他共享数据的服务或容器。`dc stop` 只停本项目，不会自动停外部写入者。确认全部停写后备份，不只复制 `octop.db`。

```bash
DATA=/data/octopData  # 若 inspect 显示其他真实目录，必须改为该目录。
test -d "$DATA"
printf '%s\n' "$DATA" > "$BACKUP/data-source.txt"
dc stop
dc ps -a
# 人工确认其他写入者也已停止后再执行；包含隐藏文件、SQLite WAL/SHM、工作区和凭据。
tar --acls --xattrs --numeric-owner -cpf "$BACKUP/data.tar" -C "$DATA" .
tar -tf "$BACKUP/data.tar" > "$BACKUP/data.contents.txt"
(cd "$BACKUP" && sha256sum data.tar old-image.tar docker-compose.yml .env > backup.sha256)
(cd "$BACKUP" && sha256sum --check --strict backup.sha256)
```

必须确认 `tar -tf` 成功并核对目录清单、文件规模、配置和工作区，摘要通过只是完整性校验，不等于已演练恢复。文件系统或 tar 不支持 ACL/xattr 时，由运维确认替代保真备份方案，不能忽略失败继续。

**PostgreSQL：目录 TAR 不包含外部数据库。** 全部应用写入者停止后，由 DBA 对真实数据库独立 `pg_dump`（例如 custom 格式）并核实可恢复性，记录数据库版本、角色、扩展、恢复目标及时间点，按凭据制度传递连接参数，避免密码出现在命令历史。需要同时备份其他外部存储。没有与目录同一停写窗口的数据库备份，不得继续；不能把复制数据目录当 PostgreSQL 备份。

### 5.3 更新运行模板，只修改旧 .env 的镜像与平台

复制新包 Compose 到运行副本，使用编辑器在 **原运行 `.env`** 中仅更新两行：`OCTOP_IMAGE=<新包 image_tag>`、`OCTOP_PLATFORM=<新包 platform>`。不得复制新包 `.env` 覆盖旧文件；保留原 data、端口、listen 及其他经审查的现场设置。外部 DB 的进程环境或额外挂载如通过旧模板传递，必须先把必要配置审查合并到新运行副本，不能丢掉它们后直接启动。

```bash
install -m 600 "$PKG/docker-compose.yml" "$DEPLOY/docker-compose.yml"
printf '本轮应填写 IMAGE=%s\nPLATFORM=%s\n' "$NEW_IMAGE" "$NEW_PLATFORM"
vi "$DEPLOY/.env"
# 预期 diff 仅 image、platform；差异输出仅在受控终端查看。
diff -u "$BACKUP/.env" "$DEPLOY/.env" || test "$?" -eq 1
dc config
docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' "$NEW_IMAGE"
dc up -d --no-build --pull never
wait_healthy
```

复核配置无误后才执行 `up`。按第 4.2 节检查 health、实际运行版本、镜像 ID、挂载和业务数据；重点验证旧账号、会话、Agent、工作区文件、定时任务、渠道与模型连接。验收前维持维护窗口；通过后再恢复入口和外部任务。保留旧配置、旧镜像、整目录备份和数据库备份至保留期结束，不自动清理。

## 6. 旧 docker run 实例接管

当前交付包 `install.sh` 是**新容器＋新命名卷的安装工具**，不是升级工具；它拒绝既有同名容器和卷。接管和升级不得重跑它，也不能把 `DATA_VOLUME=/data/octopData` 当成 bind 路径。

1. 按第 3 节准备镜像，在受限的 `BACKUP`（参照第 5.1 节创建）记录旧容器 inspect、原 restart 策略、旧镜像 ID/归档和启动参数。下述占位符必须替换为真实容器名。

```bash
OLD_CONTAINER='__替换为旧容器名__'
docker inspect "$OLD_CONTAINER" > "$BACKUP/legacy-container.inspect.json"
docker inspect --format '{{json .HostConfig.RestartPolicy}}' "$OLD_CONTAINER" > "$BACKUP/legacy-restart.json"
docker inspect --format '{{json .Mounts}} {{json .NetworkSettings.Networks}}' "$OLD_CONTAINER"
# Config.Env 可能含密钥，只在受限记录中审阅，尤其核对 HOME／OCTOP_HOME／数据库变量。
```

2. 逐一确认真实挂载类型、Source、Destination、`Config.Env`、自定义 `OCTOP_HOME`、端口、网络、所有额外挂载与外部 DB。默认接管只适用于应用数据确实映射到 `/data/.octop` 的布局；不同布局须先制定配置迁移方案，不能假定 inspect 中任意 Source 都是应用数据。
3. 暂停入口并停止**全部**写入者，保留旧容器但禁用自动重启，防止主机重启后与 Compose 双写。先记录原策略再改，之后不得手工启动旧容器。

```bash
docker update --restart=no "$OLD_CONTAINER"
docker stop "$OLD_CONTAINER"
```

4. **已有 bind：** 沿用 inspect 得到的真实宿主目录，按第 5.2 节整目录备份，在运行 `.env` 写该路径，不为了改成 `/data/octopData` 而漏数据。外部 DB 同时由 DBA 备份。
5. **已有命名卷：** 卷名不是 bind 路径，不能填到 `OCTOP_DATA_DIR`。先 `volume inspect` 核准存在，停止所有挂载它的写入者，再只读备份到 `BACKUP`，恢复到一个新空 bind 目录。下面使用已验证的本轮本地镜像中 `tar`，覆盖 entrypoint，不启动应用、不拉取镜像：

```bash
VOLUME='__替换为inspect确认的真实卷名__'
docker volume inspect "$VOLUME" > "$BACKUP/legacy-volume.inspect.json"
# 上一步若失败必须停止，避免错拼卷名被后续 mount 创建为空卷。
docker ps -a --filter "volume=$VOLUME"
# 人工确认所有相关写入者停止，再执行只读归档。
docker run --rm --pull=never --platform "$NEW_PLATFORM" --network none \
  --entrypoint /bin/tar \
  --mount "type=volume,source=$VOLUME,target=/source,readonly" \
  --mount "type=bind,source=$BACKUP,target=/backup" \
  "$NEW_IMAGE" --acls --xattrs --numeric-owner -cpf /backup/data.tar -C /source .
tar -tf "$BACKUP/data.tar" > "$BACKUP/data.contents.txt"
(cd "$BACKUP" && sha256sum data.tar > legacy-data.sha256 && sha256sum --check --strict legacy-data.sha256)
# 仅恢复到从未存在的新目录；若 /data/octopData 已有内容，停止并另选明确的新目录。
DATA=/data/octopData
test ! -e "$DATA" || exit 1
mkdir -m 700 "$DATA"
tar --acls --xattrs --numeric-owner -xpf "$BACKUP/data.tar" -C "$DATA"
```

6. 保留原卷、原容器和备份。按照第 4.1 节创建不存在的 `/opt/octop` 运行配置副本（**跳过新装创建／检查空数据目录步骤**，不删除已恢复数据），填写真实 data、原端口/listen、本轮镜像和平台。将旧容器必要的应用进程配置／网络／额外挂载逐项审查后映射到运行副本或应用配置；外部 DB 不能仅写进 Compose `.env` 就算完成。`dc config` 复核后按第 4.2 节启动验收。旧镜像也可能触发迁移，接管同样需要完整回滚方案。

## 7. 回滚（恢复旧镜像与匹配的旧数据）

**触发：升级验收失败，经业务负责人批准。升级后已产生的新写入不在旧备份内，恢复会丢失这些写入；先确认恢复时间点、数据损失和必要的数据导出。** 不得仅换旧镜像、不得将旧 docker run 容器直接指向已经迁移的数据启动。

### 7.1 停新实例，在新空目录恢复

先暂停入口及所有其他写入者，停止新实例；保留已迁移目录作为故障现场，绝不原地解包覆盖它。`BACKUP` 必须指向已验证的升级前备份。

```bash
BACKUP='/opt/octop-backups/__替换为升级前备份目录__'
dc stop
(cd "$BACKUP" && sha256sum --check --strict backup.sha256)
tar -tf "$BACKUP/data.tar" > /dev/null
RESTORE="/data/octopData-restore-$(date +%Y%m%d-%H%M%S)"
test ! -e "$RESTORE" || exit 1
mkdir -m 700 "$RESTORE"
tar --acls --xattrs --numeric-owner -xpf "$BACKUP/data.tar" -C "$RESTORE"
# 导入保留的旧镜像，并核实旧标签实际指向记录的旧 ID。
docker load --input "$BACKUP/old-image.tar"
OLD_IMAGE="$(cat "$BACKUP/old-image-tag.txt")"
OLD_ID="$(cat "$BACKUP/old-image-id.txt")"
test "$(docker image inspect --format '{{.Id}}' "$OLD_IMAGE")" = "$OLD_ID"
cp -p "$BACKUP/docker-compose.yml" "$DEPLOY/docker-compose.yml"
cp -p "$BACKUP/.env" "$DEPLOY/.env"
vi "$DEPLOY/.env"
```

只在恢复后的运行 `.env` 将 `OCTOP_DATA_DIR` 改成上面 `RESTORE` 的实际绝对路径，确认镜像／platform 是备份的旧值，端口与 listen 保持原值。不要改备份原件。若旧数据布局不是默认路径，按原布局另选恢复目录，不覆盖源目录。

**PostgreSQL：** DBA 将对应停写时间点的备份恢复到**独立空库**，核对权限、扩展和完整性；同步修改恢复目录中的 `config.json`／应用 `env` 及必要的进程环境，使旧应用连接恢复库而非已迁移库。先核查 `env` 对 config/进程的覆盖关系，禁止只恢复目录却继续连接新库。外部工作区/对象存储也要恢复匹配状态。数据库恢复未经 DBA 确认不得启动。

```bash
dc config
docker version --format '{{.Server.Os}}/{{.Server.Arch}}'
docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' "$OLD_IMAGE"
# 人工确认平台、镜像、恢复目录和数据库目标后启动。
dc up -d --no-build --pull never
wait_healthy
```

按第 4.2 和第 8 节复验旧版本、旧数据、健康及业务，再恢复流量。不要在回滚成功后立刻删除迁移后目录，它可能需要用于核对或补偿新写入。

### 7.2 docker run 接管失败的差异

第 6 节的备份结构须另行记录旧启动参数，不能直接假定具有第 5 节的 `backup.sha256`／Compose 备份。使用它对应的 `legacy-data.sha256` 和旧镜像档案核验；将升级前数据恢复到新空 bind 目录或经 DBA 确认的独立空库，按旧启动配置审查创建恢复实例。旧原容器只保留作证据，**不直接 `docker start`**。待恢复实例健康且确认只有一个写入者后，再按记录的原 restart 策略设置新恢复实例；不把 `restart=no` 的旧实例重新放开造成双写。

## 8. 异常处理与验收

| 异常／边界 | 必须采取的处理 |
| --- | --- |
| 缺 `.env`、缺清单文件、SHA256 不匹配 | 停止；检查 ZIP 完整性、隐藏文件和实际校验目录；重新获取可信完整包，不改包、不重算清单掩盖问题 |
| Engine／镜像／metadata 平台不一致、exec format error | 停止，取得与目标 Engine 匹配的 amd64 或 ARM64 full 包；不依赖隐式跨架构模拟 |
| Compose 不识别字段 | 更新经审批的 plugin 后重新 `dc config`；不删 pull_policy／create_host_path 等安全字段 |
| image not found／意外尝试拉取 | 核对新 metadata tag、load 结果和运行 `.env`；始终 `--no-build --pull never`，不改用 latest |
| 数据目录不存在／看见空白全新系统 | 不继续初始化；检查磁盘挂载、真实 Source、OCTOP_HOME、路径拼写及应用配置；旧实例转升级处理 |
| 权限、SELinux、只读文件系统错误 | 检查镜像实际 User、目录属主、挂载和宿主安全策略；按审批修复最小权限，不盲改 UID、不 chmod 777 |
| 端口占用／重复实例 | 核对旧容器和宿主服务，确认停写及固定项目身份；不通过换随机端口启动第二写入者 |
| starting／unhealthy／持续重启 | 查看受控日志、`docker inspect` 的 State.Health、磁盘与 DB 连接；健康成功仍需业务验收；失败按审批回滚 |
| 数据库迁移失败／旧版不兼容 | 保留现场，停止写入，用旧镜像＋匹配停机备份恢复；不只降级镜像 |
| 外部 DB、定制 mount／network／env | 先补齐 DBA、网络与存储恢复方案；默认模板不可盲目覆盖定制配置 |
| ARM full 健康但 OCR／本地向量异常 | 检查 CPU 特性和受控日志，按现场业务专项验收；HTTP healthy 不证明所有本地模型可用 |

**全程禁止：** `docker compose down -v`／`dc down -v`、`docker volume prune`、删除生产数据以“修复”启动、将备份放在 DATA 内、两个实例同时写同一份数据、公开 secret。不要为节省空间删除唯一旧镜像或唯一备份。

### 验收清单与记录

- [ ] 可信 run、commit、架构、完整 ZIP 原件与解压目录已记录；严格 SHA256 全部成功。
- [ ] Engine、metadata、镜像 inspect、运行 `.env` 的 platform 一致；完整镜像 tag 与实际镜像 ID、容器内 Octop 版本均与批准版本一致。
- [ ] `dc config` 可解析；固定项目 `octop`，真实 bind、8088、listen、防火墙与 HTTPS 访问边界正确。
- [ ] `dc ps` 正常且容器明确 `healthy`；`/api/health` 成功，无持续重启或迁移错误。
- [ ] 首次部署完成受控设置／登录；升级或回滚保留预期账号、会话、Agent、工作区、模型、定时任务与渠道；至少一条真实业务对话通过。
- [ ] 应用 `env`／config、外部数据库与额外挂载已复核；不存在指错数据库或空数据根。
- [ ] 升级前配置、inspect、旧 ID／镜像归档、全数据目录及外部 DB 备份完整、摘要正确且可恢复；访问权限和保留期落实。
- [ ] 所有旧写入者已停，旧 docker run 容器为 restart=no；业务批准后才开放入口／任务，并记录操作者角色、时间、结果与异常。

放行目标为清单全部通过、单写入者、版本符合预期、核心业务验证成功；缺项即不放行，不把静态检查或命令返回码写成实机验收证据。

## 9. 相关文件与说明边界

- [离线 Compose 源模板](../deploy/docker/docker-compose.offline.yml)：实际离线运行约定，打包后名为 `docker-compose.yml`。
- [离线打包入口](../deploy/docker/package-offline.py)：metadata、完整标签、架构、隐藏 `.env` 与摘要生成。
- [Actions 工作流](../.github/workflows/octop-desktop.yml)：`docker-offline-linux-{arch}-full-*` artifact 与隐藏文件上传。
- [离线新装安装器模板](../deploy/docker/install-offline.sh)：仅命名卷新装，不能当升级／接管工具。
- [Dockerfile](../deploy/docker/Dockerfile) 与 [容器入口](../deploy/docker/docker-entrypoint.sh)：full、默认身份、健康检查与首次设置约定。
- [应用配置说明](configuration.md)：应用数据根、`env` 与数据库配置。
- [历史打包与离线部署说明](packaging-offline-deployment.zh.md)：包含旧 amd64／最小包／命名卷说明；本规程使用完整 Actions 包和 bind Compose，不采用其精简清单或历史路径限制。

本规程仅针对文档做 Bash 代码块语法、仓库本地链接和差异静态检查；没有实际运行 Docker、load 镜像、安装器、数据库迁移、升级或恢复。目标环境和每次交付仍须按本规程完成维护窗口验证。
