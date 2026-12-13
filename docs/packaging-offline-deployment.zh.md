# Windows 打包与 Linux 离线部署

本文归属 **Octop 主仓库**，以当前工作树脚本为准，面向构建人员和现场部署人员。当前产品版本为 `pyproject.toml` 中的 **1.0.3b12**，不是 desktop manifest 的 `0.1.0`；后续版本应重新读取 manifest、锁文件和本次构建报告。

> 本文编写过程只做源码、现有目录和 ZIP 目录的只读核对，没有执行打包、安装、镜像加载或应用启动。下列操作命令是交付操作说明，不代表已经执行或全部通过验收。

## 1. 构建与部署边界

- **联网构建，离线部署**：构建可能下载 Node、pnpm、Electron、Python、wheel、npm 包、Docker 基础镜像和系统包；离线交付不等于全流程断网构建。
- Windows 交付是带 Python 运行时和前端的桌面 EXE；Linux 交付是 Docker `save` TAR 加安装脚本，目标机不需要源码、Node 或宿主 Python。
- Linux 目标机必须事先准备并启动 **Linux amd64 Docker Engine**。安装包不包含 Docker Engine，也不会替现场安装它。
- 服务断网可启动不等于所有业务断网可用。模型推理仍需可达的 LLM 服务；OAuth、连接器、联网技能及未缓存模型等功能另有网络条件。
- 产物、构建上下文、日志、数据库、密钥和含 secret 的配置不应提交 Git。仅将经过审查的源码或文档提交仓库。

## 2. 工具与前置条件

| 场景 | 准备事项与版本依据 |
| --- | --- |
| Windows 构建 | Windows x64、PowerShell、Git for Windows；入口按 `%ProgramFiles%\Git\bin\bash.exe` 定位 Git Bash。准备 Git、`uv`、可调用的 Node/npm 和 pnpm，以及可用的 `curl`、`tar` 等 Bash 工具。 |
| Node 分工 | dashboard 使用 Node **20**；当前 Windows 入口在隔离目录下载并校验 **20.20.0**。desktop 使用 Node **24**，入口下载并校验 **24.13.0**，仅切换当前脚本 PATH，不改全局 Node。 |
| desktop 包管理器 | `desktop/src/package.json` 的 `packageManager` 和 `devEngines` 均指定 **pnpm 12.15.0**；`engines` 为 Node `>=22.6`、pnpm `>=12 <13`。按 manifest 使用 pnpm，不用旧版 pnpm 覆盖锁文件。入口内部也安装隔离 pnpm 12.15.0。 |
| Python 与 uv | 项目要求 Python **>=3.12**。portable 目前默认 CPython **3.12.12**（`desktop/portable/_common.sh` 的 `PBS_PY`，可被环境覆盖），并捆绑 uv **0.12.22**；这是运行时/升级工具版本，不是 matplotlib 版本，也不代表宿主 uv 必须固定为该版本。宿主 uv 需支持脚本实际调用的 build、export、pip 命令。 |
| Linux 交付构建 | Bash、Git、Python 3.12+（入口使用 `tomllib` 等标准库）、可用 Docker CLI/daemon 和 `sha256sum`。Docker 必须能构建及运行 `linux/amd64`；Windows 上使用 Linux 容器模式。 |
| Docker 前端与运行时 | 默认 Dockerfile 的前端阶段为 `node:20-slim`，运行时为 `python:3.12-slim`，uv 来自 `ghcr.io/astral-sh/uv:0.7`；镜像标签不是精确 Python 补丁版本锁，应在本次镜像内核对实际版本。 |
| 可选派生构建 | 显式 `--base-image` 时在宿主执行 dashboard 的 npm 构建，宿主需备好 Node 20/npm。基础镜像须已存在于本地且为 Linux amd64，并具备 full 运行环境。 |
| Linux 目标机 | Bash（安装器使用关联数组）、coreutils/`sha256sum`、可用的 Linux amd64 Docker Engine；sudo 或相应 Docker 权限、足够镜像/卷磁盘空间以及空闲宿主端口。 |

构建前确认网络能访问实际下载源。Windows 入口无公开续建能力：时间戳目录已存在就拒绝，不能把旧 EXE、旧 ZIP 或旧源码当作新构建。可选 `CacheSource` 仅用于运行时和 wheel 缓存，不是跳过重建的凭据。

## 3. Windows 构建入口

在 **PowerShell** 中，从 desktop manifest 所在目录执行；该命令将下载依赖、写入仓库外的隔离构建目录，并生成安装包，耗时和空间占用取决于网络及缓存。

```powershell
# 当前机器源码位置；pnpm 已按 manifest 准备好
Set-Location 'E:\MyGit\Octop\desktop\src'
pnpm run package:windows
```

实际入口为 `desktop/src/scripts/package-windows.ps1`，不是仓库根目录的 `scripts/package-windows.ps1`。

- 默认输出：`D:\ReleasePackages\Octop\Windows\<yyyyMMdd-HHmmss-fff>`。
- 默认隔离工作区：若存在 F 盘，则为 `F:\Octop-builds\<时间戳>`，否则使用 `%TEMP%\Octop-builds\<时间戳>`。
- 输出和工作目录须在仓库外，且本轮时间戳目录必须不存在。通过 git 文件清单复制当前工作树，包含未被忽略的未跟踪文件及当前修改，不等于只构建 HEAD。
- dashboard 执行 npm ci 和含 TypeScript 检查的 build；desktop 执行 frozen-lockfile 安装、类型检查和 node:test，再构建 portable、Electron 和 NSIS。
- portable 导出 frozen 的 `browser`、`charts` 依赖并打入 ZIP，随后检查 ZIP CRC、锁定的 matplotlib 版本及中文 Agg PNG。Windows 字体验证使用 `%WINDIR%\Fonts\msyh.ttc`。
- 最终 EXE 使用 7z 静态检查并取出内嵌 ZIP/版本清单，与本轮新 ZIP 对比；**不是运行安装器，也不是桌面启动验收**。
- 测试门禁保留原始退出码和 JSON：当前脚本仅允许 `scripts/dev-process.test.mjs` 中两个精确命名的已知 Windows 失败，其他失败拒绝放行。存在白名单不能写成“全部测试通过”。
- 最后生成覆盖输出普通文件的 `SHA256SUMS.txt`，包含日志、报告、ZIP、EXE 等，默认不是“仅一个 EXE”的目录。

`desktop/portable/package.sh`、`bootstrap-runtime.sh` 和 `vendor-wheels.sh` 是底层便携打包工具。它们单独执行可能写仓库下 portable 目录；现场正常打 Windows 交付包应使用上述隔离入口。`OCTOP_GREEN_OFFLINE=1` 只限制 portable 依赖安装使用本地 wheel，不会自动让整个 Windows 构建断网。

## 4. Linux Docker 离线交付入口

### 4.1 Windows 构建机

在仓库根目录的 **Git Bash** 中执行。此命令会构建、save/load 镜像，并启动隔离临时容器进行校验，不是无副作用检查。

```bash
# Git Bash 中的当前机器仓库路径
cd /e/MyGit/Octop
bash deploy/docker/docker_build.sh --offline-delivery
```

由 `deploy/docker/package-offline.py` 执行离线交付，Windows Python 下默认输出：

```text
D:\ReleasePackages\Octop\Linux\<yyyyMMdd-HHmmss-ffffff>
```

注意：Windows 默认路径由 Python 的 `os.name == 'nt'` 判定，不仅取决于 shell 名称；WSL 中的 Linux Python 不会自动获得此默认值。

### 4.2 Linux 构建宿主

**非 Windows 必须显式传 `--output-root`**。应提供仓库外、当前用户可写且容量足够的绝对路径；脚本在其下创建独占微秒时间戳目录，已存在就失败。以下 `/srv/releases/Octop/Linux` 是需事先规划权限的示例，不是脚本的 Linux 默认路径。

```bash
# 在实际 Linux 源码仓库根目录执行；输出根须位于仓库外
bash deploy/docker/docker_build.sh --offline-delivery --output-root /srv/releases/Octop/Linux
```

### 4.3 默认 full 与可选派生构建

| 路径 | 实际行为 |
| --- | --- |
| 不传 `--base-image` | 使用仓库 `deploy/docker/Dockerfile` 的多阶段构建，显式传 `OCTOP_IMAGE_VARIANT=full` 和 `--platform linux/amd64`，不依赖某个现场旧业务镜像。 |
| 显式传 `--base-image` | 先 inspect 本地基础镜像，校验 Linux amd64；派生 Dockerfile 的 FROM 固定为检查得到的不可变 ID，重新复制当前后端、构建当前前端、同步 full + charts 依赖，保留基础层及运行约定。它不等于从仓库 Dockerfile 全量重建系统环境。 |

可选派生命令示例（先在本地准备、审核该 full 基础镜像）：

```bash
# 将标签替换为实际已存在的本地 full 基础镜像；该路径仍可能下载依赖
bash deploy/docker/docker_build.sh --offline-delivery --base-image octop:approved-full-base
```

在 Linux 宿主使用派生路径时，也必须追加实际的 `--output-root`。入口解析器只接收 `--output-root`、`--base-image`，不要把普通 `docker_build.sh` 模式的任意 docker build 参数直接套到 `--offline-delivery` 后。

`--pull=false` 不代表断网构建：缺失基础镜像、uv/npm/apt 下载仍可能访问网络。派生路径也不是绕过依赖检查的纯离线镜像拼装。

### 4.4 构建校验与证据

入口生成唯一标签 `octop:<版本>-full-amd64-<时间戳>`，导出 `octop-<版本>-full-amd64-matplotlib.tar`，写入替换好标签、TAR 名称、运行编号的 `install.sh`。完整构建目录包含：

- `commands.json` 和分步骤日志、`source-state.json`、`resources-before.json`、`worktree-protection.json`。
- `metadata.json`、镜像 inspect/ID、归档 manifest、逐层读取校验材料。
- 安装器 Bash 语法与模拟 Docker 用例结果。
- `runtime-verification.json`：独占临时容器中分别验证 `--network none` 与随机回环端口，使用 tmpfs，不挂现有命名卷或宿主数据；结束时仅删除本次创建的容器。
- `build-artifacts/build-context` 等归档输入；最终清单排除 build-artifacts、node_modules 及清单自身，覆盖其余实际交付文件。

运行验证会检查 health、接口契约、外部登录交换流程、前端路由、源码摘要、full 模块导入、锁定依赖、中文 Agg 绘图和 `uv pip check`。这些是**脚本实现的校验项目**，只有本次执行成功且报告完整才能宣称通过；模拟 Docker 用例不是目标机真实安装。

## 5. 最小交付与构建档案分离

### 5.1 最小交付内容

| 平台 | 交给现场的最小内容 |
| --- | --- |
| Windows | `Octop-desktop-windows-amd64-1.0.3b12.exe` 一个文件；ZIP、脚本和报告保留在内部档案，不要求现场另行安装 Python/Node。EXE 摘要在可信交接渠道或档案中核对，不在此写死。 |
| Linux | 镜像 TAR、`install.sh`、`checksums.sha256` 三个文件；**清单只列 TAR 和 install.sh 这两个数据文件**，不列清单自身。三者放在同一目录，或装入传输 ZIP 后先全部解压。 |

**当前打包入口默认生成的是完整构建包，并不自动精简。** 若现场只需最小交付，应先将日志、报告、构建上下文及原始清单完整归档到仓库外 BuildEvidence，再复制必要文件到独立交付目录，针对这两个文件重新生成现场清单；不能简单删报告后沿用原始全文件清单，否则缺文件校验失败。

仅在确认来源可信、完整构建已验收、且已完成材料归档后，由交付负责人在**新的最小 Linux 交付目录**执行下面命令。它会覆盖该目录的现场清单，不应用于掩盖未知的校验失败：

```bash
# 当前示例版本；升级时按本次实际 TAR 文件名替换，保留两个空格的标准摘要格式
sha256sum octop-1.0.3b12-full-amd64-matplotlib.tar install.sh > checksums.sha256
# 逐项严格检查；须两个文件均为 OK 且退出码为 0
sha256sum --check --strict checksums.sha256
```

SHA256 仅证明文件与清单一致，不证明发布者可信；清单与交付包应通过可信渠道交接。

### 5.2 当前机器实例与档案

以下是现有交付实例，不是未来构建自动复用的目标目录：

```text
D:\ReleasePackages\Octop\Windows\20261128-023558-470\
  Octop-desktop-windows-amd64-1.0.3b7.exe
D:\ReleasePackages\Octop\Linux\20261128-015842-004585\
  octop.zip
```

只读 ZIP 目录核对显示 `octop.zip` 内为 TAR、`install.sh` 和 `checksums.sha256` 三项；它是传输封装，不是安装器直接读取的镜像文件。本文未重新解压或重算多 GB TAR 摘要。

内部档案位置示例：

```text
D:\ReleasePackages\Octop\BuildEvidence\Windows\20261128-023558-470\
D:\ReleasePackages\Octop\BuildEvidence\Linux\20261128-015842-004585\
```

该 Linux 实例的 metadata 记录 `build_method=derived-image`，且后续脚本补丁明确记录 `image_rebuilt=false`、`runtime_rerun=false`、`full_build_not_executed=true`。因此**不能把这个派生实例或命令桩检查，描述为当前默认 full 路径已经完成真实全量构建验收**。历史证据对应的 1.0.3b7 源码与脚本快照也不等于此刻 1.0.3b9 工作树，不能代表 1.0.3b9 新构建验收。

BuildEvidence 应保留工具版本、源码快照/差异及摘要、原始命令退出码、测试白名单说明、归档/运行验证报告和最终安装器静态检查。精简搬移后的旧全文件清单可能引用已不在档案中的 EXE/TAR，不能当成档案目录自洽清单直接使用；应保留其原始溯源意义，并另行记录归档与交付的对应关系。归档须限制访问，分享前检查日志、配置与源码快照是否包含凭据。

## 6. Linux 现场离线安装

1. 先准备 Linux amd64 Docker Engine、Bash、sha256sum 和权限；确认数据备份、磁盘空间、8088 端口和防火墙策略。
2. 将交付文件复制到目标目录。如果交付的是 `octop.zip`，先使用现场已有解压工具解压，使 TAR、`install.sh`、`checksums.sha256` 同目录，不要直接对 ZIP 执行 docker load。
3. 在该目录执行严格校验。只有来源可信且所有项目校验成功后才安装。

```bash
# 当前目录为解压后的交付目录
sha256sum --check --strict checksums.sha256
# 以下会导入镜像并创建新容器、新命名卷；请先完成部署变更审批与备份
sudo env PORT=8088 CONTAINER_NAME=octop DATA_VOLUME=octop-data bash install.sh
```

`DATA_VOLUME` 必须全部大写；误写 `DATA_vOLUME` 会被明确拒绝。变量含义：

| 变量 | 实际含义 |
| --- | --- |
| `PORT` | 宿主发布端口，默认 8088，合法范围 1–65535；容器内始终为 8088。 |
| `CONTAINER_NAME` | 新容器名；未指定时含本包运行编号。示例固定为 `octop`，若已存在则拒绝。 |
| `DATA_VOLUME` | **Docker 命名卷名称**；未指定时为带本包运行编号的新卷名。示例为 `octop-data`，若卷已存在则拒绝，不能借此直接接管旧卷。 |

**不支持将 `DATA_VOLUME=/data/octopData` 当作宿主路径。** 当前安装器仅创建命名卷并挂到容器 `/data/.octop`，使用 `HOME=/data`；既不挂到 `/data/octopData`，也没有 bind 参数。如必须将宿主 `/data/octopData` 绑定为数据目录，需要另行审查并调整部署方案/脚本及校验清单；本说明不提供安装器不支持的选项。

安装器的真实执行顺序和限制：

- 检查 Docker、sha256sum、变量格式、Docker Server 的 Linux amd64 平台；已有同名容器或卷时退出，不自动覆盖或删除。
- 要求非空合法清单，逐行验证 64 位十六进制摘要、两个空格、安全且唯一的相对路径，并要求包含本包 TAR 和 `install.sh`；再执行 `sha256sum --check --strict`。完整包清单可以多于两项，但所有被列文件都必须在场且通过。
- 只 `docker load --input` 本地 TAR；检查导入后的本包标签存在、平台正确；启动使用 `--pull=never`，不从镜像仓库拉取。安装器不保证镜像标签绝不被 load 更新，交付采用唯一时间戳标签以降低碰撞风险。
- `docker run` 使用 `--restart unless-stopped`、`--shm-size=1g`、nofile 限额、命名卷，以及 `OCTOP_BIND_HOST=0.0.0.0`、`OCTOP_PORT=8088`。端口冲突由 Docker 报错，不自动换端口，不自动回收失败现场。
- 安装器只报告“已提交容器启动”，**不等待 healthy，也不自动执行登录或业务验收**。异常时不主动删除已创建的容器/卷，需要运维检查后处理。

安装命令返回后，用只读状态和 HTTP 检查确认真正就绪；以下容器名与上面的固定示例一致：

```bash
# healthy 才表示镜像 HEALTHCHECK 已通过；starting 时继续等待并检查日志
sudo docker inspect --format '{{.State.Health.Status}}' octop
sudo docker logs --tail 100 octop
# 目标机如已具备 curl，可检查本机健康接口
curl --fail http://127.0.0.1:8088/api/health
# 首次设置口令含敏感信息，仅由授权运维本地读取，不贴到工单或公开日志
sudo docker exec octop cat /data/.octop/octop-login.txt
```

Dockerfile 健康检查每 30 秒执行，启动宽限期 90 秒、单次超时 10 秒、连续失败阈值 3 次；这不是固定启动完成时长。之后通过 `http://<服务器地址>:8088` 验证首次设置、登录及所需业务功能，不能以 docker run 退出码代替验收。

## 7. Windows 安装、配置与局域网访问

### 7.1 安装与同版本覆盖

1. 核对 EXE 来源和交接摘要，先备份实际用户数据目录。
2. **从系统托盘退出 Octop**，确认相关进程退出；关闭主窗口可能只是保留托盘，不等于退出。
3. 手动运行本次 EXE。NSIS 检查当前安装位置的进程，仍运行就提示退出，不主动 taskkill；安装时刷新安装目录的 `resources/sidecar`。
4. 同版本安装也不需要删除整个 `%USERPROFILE%\.octop`。当前桌面优先使用安装目录的运行时；只有 ZIP 回退路径才涉及 `<OCTOP_HOME>/portable` 的版本判断，同版本且解释器存在可能复用缓存。
5. 启动后检查日志、健康接口和业务。发现旧内容时先确认实际安装位置、数据根和运行时来源，不以删除数据库/工作区作为通用修复方式。

NSIS 配置为不随卸载删除应用数据，但自定义卸载会清理 pyc 缓存；这不是升级/回滚“一定数据无损”的保证，也不替代备份和迁移兼容性验证。

### 7.2 OCTOP_HOME 与监听配置

- Windows 数据根默认 `%USERPROFILE%\.octop`，可通过启动进程继承的非空 `OCTOP_HOME` 改为明确的绝对路径；改变数据根通常表现为另一套独立数据，而不是原数据丢失。
- 桌面监听按字段解析：**启动环境中的 `OCTOP_BIND_HOST` / 合法 `OCTOP_PORT` > `<OCTOP_HOME>/config.json` 的 `bind_host` / `port` > 默认 `127.0.0.1:8088`**。兼容旧 `host` 字段；非法环境端口不会覆盖配置。服务还会加载数据目录的 `env` 文件，应一并核对，避免与启动进程环境或配置冲突。
- 正常固定端口被占用会启动失败，不静默换端口；只有显式零值才请求随机端口。不要因某些旧注释提及随机端口就认为当前默认随机监听。
- 修改环境变量后，必须彻底退出并重启应用，确保从预期环境启动；重新点到仍在运行的单实例窗口不会重读启动配置。

以下是**需合并到现有 JSON 而非覆盖整份文件**的局域网配置字段示例；修改前备份，并确认没有更高优先级环境变量覆盖：

```json
{
  "bind_host": "0.0.0.0",
  "port": 8088
}
```

`0.0.0.0` 是监听所有 IPv4 网卡，不是浏览器访问地址。其它电脑应使用 `http://<该电脑局域网IP>:8088`；桌面自身健康检查仍用回环地址。按需只向受信任网段开放 Windows/Linux 防火墙，Docker 的端口发布也可能暴露所有宿主接口，须结合 Docker 防火墙规则核查。

桌面壳会关闭首次设置口令门禁，开放监听尤其需要谨慎。不要把桌面模式或未完成初始化的服务直接暴露公网。跨主机传输账号、令牌和业务数据应部署受信任 HTTPS（反向代理或正式 TLS 方案），并检查鉴权、CORS、回调地址及网络访问控制；HTTP 局域网访问不等于安全加固已完成。

## 8. charts、中文字体与版本验收

- `pyproject.toml` 的 `charts` extra 声明 `matplotlib>=3.10,<4`，**具体版本取本轮 `uv.lock`**；不要将某次观察到的 matplotlib 版本写成永久固定要求。
- Python 3.12.x 是解释器版本，matplotlib 是独立绘图库版本。portable 的 `VERSION.txt`、实际解释器输出、锁文件及报告分别核对，不能互相替代。
- Windows 隔离构建从本次复制的 uv.lock 读取 matplotlib 版本，检查新 portable 中版本一致，并用微软雅黑绘制中文 Agg PNG；最终 EXE 再核对所嵌 ZIP。
- Docker full 包含 charts 与 Noto CJK 字体；运行验证要求 Python 为 `/app/.venv/bin/python`、依赖与本次锁一致，显式选择 `Agg`、检查中文字符字形，并生成 PNG 签名正确的图表。
- `Agg` 是无头渲染后端，不需要图形桌面或 DISPLAY；但不能解决缺少中文字形。图表乱码/缺字时检查实际运行时字体路径、字形覆盖和 matplotlib 缓存，不要仅检查宿主安装了字体。
- 中文绘图通过只证明相应测试场景，不能推定所有技能、所有字体或现场所有报表均通过。

## 9. 升级、回滚与常见故障

升级前停止写入并完成一致性备份，至少覆盖实际 `OCTOP_HOME` 或 Docker 数据卷、数据库、工作区、配置、secrets、证书及必要的外部数据库/存储；记录产品版本、镜像标签、挂载关系和可恢复步骤。备份含密钥，须加密并控制权限。

Windows 更新前退出托盘并保留旧安装包。Linux 安装器刻意拒绝既有容器和卷，不是原地升级工具；升级必须单独规划新实例、备份恢复/迁移、端口切换和回滚。不要为通过安装检查而直接删除生产容器/卷。新版本数据库迁移可能不向后兼容，回滚应使用匹配旧版本的备份，不应只切旧镜像后复用已迁移数据库。

| 问题 | 排查与处理 |
| --- | --- |
| checksum 缺文件/不匹配 | 先停止安装，检查传输完整性、工作目录和是否精简后误用了完整包清单。只有交付负责人确认可信源并归档完整证据后才能重建最小清单；不以临时改摘要绕过未知失败。 |
| 清单格式被拒绝 | 保留 LF、64 位十六进制摘要、两个空格、唯一安全相对路径，不插入空行/重复项/绝对路径/`../`；TAR 与 install.sh 必须同时列出。 |
| 旧安装器提示镜像 ID 不匹配 | 经典 Docker store 的 image ID 可为 config 摘要，containerd 可返回 manifest/index 摘要，不能跨 store 硬比较。使用审核后的当前安装器：严格文件摘要、导入标签存在、Linux amd64 平台校验。不要随便替换为旧 image-id.txt。 |
| DATA_VOLUME/容器冲突 | 大小写须正确，命名卷不能填宿主目录；同名容器或卷存在时按计划选择新名称，或执行经审批的升级恢复方案。 |
| 端口被占用 | 检查实际占用者，停止冲突服务或明确选择新 PORT/监听配置；Windows 固定端口不自动回退。Docker 失败后可能保留新建对象，先 inspect 再处理。 |
| 中文缺字/字体错误 | Windows 核对 msyh.ttc；Linux full 核对 Noto Sans CJK SC、应用虚拟环境和 Agg 验证报告。派生基础镜像缺字体时需修复构建环境，不让现场联网临时补包冒充完整离线交付。 |
| 容器启动但不健康 | 区分 starting、unhealthy、exited，检查 health、容器日志、磁盘、权限和配置；安装器不等待就绪，历史临时容器验证也不能替代现场检查。 |
| 同版本 Windows 仍像旧包 | 先退出托盘，核对 EXE 安装位置、resources/sidecar、OCTOP_HOME 和日志。仅 ZIP 回退路径有同版本缓存复用，不删除整个 .octop。 |

## 10. 本文核对依据与验证范围

| 事实 | 源码位置 |
| --- | --- |
| 产品版本、Python 下限、charts extra | `pyproject.toml:7`、`:11`、`:59` |
| pnpm 版本与 Windows 命令 | `desktop/src/package.json:9`、`:31` |
| Windows 独占路径、双 Node、图表和最终 EXE 检查 | `desktop/src/scripts/package-windows.ps1:4`、`:64`、`:147`、`:238`、`:284` |
| portable 运行时默认、frozen charts 导出 | `desktop/portable/_common.sh:11`、`:14`；`desktop/portable/package.sh:112` |
| Linux 入口、输出参数、默认/派生路径、完整清单 | `deploy/docker/docker_build.sh:27`；`deploy/docker/package-offline.py:31`、`:68`、`:109`、`:134` |
| 命名卷、严格校验、离线导入与启动提交 | `deploy/docker/install-offline.sh:12`、`:26`、`:35`、`:54`、`:59` |
| Docker full、中文字体与健康检查 | `deploy/docker/Dockerfile:128`、`:171`、`:199` |
| 断网临时容器、图表版本与中文测试 | `deploy/docker/offline-checks/verify-runtime.py:41`；`deploy/docker/offline-checks/verify-in-container.py:83` |
| 归档层校验及跨 store 身份约束 | `deploy/docker/offline-checks/verify-archive.py:39`；`deploy/docker/install-offline.sh:53` |
| Windows 配置优先级、固定端口与运行时选择 | `desktop/src/main/supervisor/process-tree.ts:29`；`desktop/src/main/supervisor/random-port.ts:11`；`desktop/src/main/index.ts:953` |
| 安装器托盘检查与数据目录约定 | `desktop/src/build/installer.nsh:101`、`:183`、`:218`；`desktop/src/main/supervisor/shell-env.ts:10` |

本文仅做静态事实核对与文档检查，没有运行 `make all`（会格式化其它文件）、实际打包命令、Docker 构建/加载/运行、安装器、升级回滚或现场业务验收。历史档案与当前脚本的验证范围必须分别记录；发布前需由构建与运维负责人对所交付的具体文件和目标环境重新确认。
