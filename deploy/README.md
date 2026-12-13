# 单机部署指南

> **发版与部署操作规范（推荐先读）**：[`docs/RELEASE_AND_DEPLOY.md`](../docs/RELEASE_AND_DEPLOY.md)  
> 本文侧重组件安装细节（反代、备份 timer、手工对照）；升级心智与发版清单以那份为准。

本系统已定为**单机、单实例、单 uvicorn worker**部署：没有以容器镜像 pull 为
真相的编排（Docker 只作进程外壳）。数据后端**只有 PostgreSQL**（ADR 0089）：
业务表、`sop_*`、`hygiene_*` 与日志表 `logs` 同在**一个库**里，`DATABASE_BACKEND`
默认 `postgres`，值不是 `postgres` 时应用启动即失败并打印迁移指引。结构由
`migrations/pg/*.sql` 建立，新装与从遗留 SQLite 迁移见第 10 节。
`main:app` 这一个 FastAPI 进程同时提供：

- REST API（`/api/*`）
- WebSocket 实时推送（`/ws/realtime`）
- 管理后台 SPA（`admin-web/dist`，由反代或 FastAPI 托管）
- KDS 看板构建产物（`public/kds/`，挂载在 `/kds`）

生产交付与升级遵循 **ADR 0175**（详见 `docs/adr/0175-local-release-bundle-import.md`、
`GLOSSARY.md`「部署与更新」；ADR 0011 的 GitHub 通道仅 0.10.0 一次性桥接，
`docs/adr/0010-github-release-update-job.md` 更早已取代）：

> **ADR 引用只给路径、不给链接**：`docs/adr/` 里随发行包发布的只有 0011 / 0012 / 0013 / 0082 / 0175
> （规则见 `.gitignore` 的 `docs/*` 段），0010 / 0084 / 0089 / 0090 等其余 ADR **只在本机仓库**——
> 写成 markdown 链接，在发行包里就是死链。

| 概念 | 含义 |
|---|---|
| **发行版 (Release)** | 发版机本地构建的版本（`release/<version>/`），不再以 GitHub Release 为权威 |
| **发行包 (Release Bundle)** | `luyun-release-bundle-<version>.tar.gz`（+ `SHA256SUMS`）：应用树 + 预构建 Admin/KDS + 版本清单 |
| **版本清单 (Release Manifest)** | 本机已装发行版身份；版本检测以此为准（不是 git tag） |
| **本机发行包库 (Local Release Store)** | `<部署目录>/data/release_bundles/`：网页上传并校验通过的版本；保留最近 5 个 |
| **运行实例 (Runtime Instance)** | 店内这台正在跑的单机部署 |
| **版本检测 (Version Check)** | 对比本机版本清单与本机包库，并给出**更新环境自检** |
| **更新环境自检 (Update Preflight)** | 本机包可读/校验/切换/重启条件的红绿灯；不满足则禁止应用更新；本地包不要求 GitHub 凭据 |
| **应用更新 (Apply Update)** | 管理后台选定已导入版本后发起更新（回滚=应用更旧的已导入版本） |
| **更新作业 (Update Job)** | systemd oneshot 或 Docker 旁路进程：备份 → 读取并校验本机包 → 原子切换 → 条件 pip → 重启 |
| **引导安装 (Bootstrap Install)** | 新机器用同款发行包装到「应用进程可启动」；当前仍从 GitHub 取 0.10.0，离线装机待后续 |

运行实例**不跟随 branch tip**，也**不在生产机上跑** `npm` / `uni` /
`scripts/build_kds.sh`。前端产物只在发版机构建，由管理员把**发行包**上传到
Admin，再由 Update Job 从本机包库安装（布局契约：`docs/release-asset-layout.md`）。旧的分拆
`admin-web-dist.tar.gz` / `kds-dist.tar.gz` + git checkout **已退役**。

生产环境用 Caddy（首选）或 Nginx 做反向代理 + TLS 终结，把 `/api/*`、
`/ws/*` 转发给后端进程，把管理后台 SPA（`admin-web/dist`）交给反代层直接
托管。**为什么必须单 worker**：实时推送 hub（`services/realtime/hub.py`）、
内存日志缓冲区、爬虫失败计数等状态都保存在单个 Python 进程内存里，多
worker/多进程会导致状态分裂、WebSocket 订阅收不到推送、甚至重复采集订单。

本目录（`deploy/`）内容：

| 文件 | 用途 |
|---|---|
| `luyun.service` | systemd 单元，常驻运行 `uvicorn main:app`（单 worker） |
| `luyun-update.service` | systemd oneshot，Admin「系统更新」里 Apply Update 触发的 Update Job |
| `Dockerfile` / `docker-compose.yml` / `docker-entrypoint.sh` | Docker / 1Panel 进程外壳（绑定挂载发行包树；升级仍走发行包） |
| `.env.docker.example` | Compose 宿主机变量模板（复制为 `.env.docker`） |
| `Caddyfile` | Caddy 反向代理配置（首选，自动 HTTPS） |
| `nginx.conf` | Nginx 反向代理配置示例（与 Caddyfile 等价） |
| `env.production.example` | 生产环境变量示例（含本机包库配置；GitHub 凭据仅桥接期） |
| `enable_postgres.sh` | 一键切到 PostgreSQL 后端（装库 → 建库建用户 → 应用 schema → 迁移数据 → 写 env → 重启 → 冒烟；幂等，`--dry-run` 可预览） |
| `backup.sh` | 冷备脚本（`pg_dump` → `app.pgdump` 整库快照），含凭据文件/密钥 + 保留策略 |
| `luyun-backup.service` / `luyun-backup.timer` | systemd timer，每日调用 `backup.sh` |
| `README.md` | 本文档 |

相关脚本（仓库 `scripts/`，不在本目录）：

| 脚本 | 用途 |
|---|---|
| `scripts/bootstrap_install.sh` | 新机器 Bootstrap Install（下载/校验发行包） |
| `scripts/docker_up.sh` | Docker Compose 一键拉起（进程外壳） |
| `scripts/run_update_job.py` | Update Job 执行体（由 `luyun-update.service` 或 Docker 旁路调用） |
| `scripts/build_release.sh` | **正式发版**：本地构建 `release/<version>/`（不 push/tag/gh） |
| `scripts/publish_release.sh` | 仅 0.10.0 最后一次 GitHub 发布；之后退役 |

Admin 与 KDS 构建产物包含各自的 Service Worker 和 Web App Manifest。反代需要
让 `/sw.js`、`/pwa/*`、**`/workbench/sw.js`** 与 `/kds/sw.js`、`/kds/manifest.webmanifest`
到达 FastAPI；FastAPI 会为 Service Worker/manifest/HTML 设置 `no-cache`，并为
哈希静态资源设置 immutable 缓存。Service Worker 不会缓存 `/api/*`、`/ws/*`、
上传下载或卫生图片。

**`/workbench/sw.js` 必须由 FastAPI 发，不能被反代的 SPA 静态块直接吐出去**：它要带
`Service-Worker-Allowed: /workbench`，少这个头浏览器会以 SecurityError 拒掉
`scope: '/workbench'` 的注册（`main.py` 的 `/workbench/sw.js` 路由负责发这个头；
`deploy/nginx.conf` 用 `location = /workbench/sw.js`、`deploy/Caddyfile` 用
`handle @workbench_sw` 把它单独交给后端，别并进 `/workbench*` 那条静态白名单）。

---

## 1. 新机器：Bootstrap Install（推荐入口）

> 本节是 **0.10.0 及以前**的在线引导安装。全新机器的离线安装（从 U 盘/目录
> 导入本机包库）不在本轮范围，见 ADR 0175「后果」。已有实例的日常升级见第 2 节。

新机器用 Bootstrap 装到「应用进程可启动」，**不要求安装 Node**，**不需要
Deploy Key / git clone / Releases PAT**（仓库已公开）。  
**一键命令（推荐）**见 [`docs/RELEASE_AND_DEPLOY.md`](../docs/RELEASE_AND_DEPLOY.md) §4.2：

```bash
curl -fsSL \
  -L https://github.com/YKevin0x61/luyun/releases/latest/download/install.sh \
  | sudo bash
```

默认装**最新正式 Release**。详情见 `docs/RELEASE_AND_DEPLOY.md` §4.2。

脚本会完成：

1. 匿名下载并硬校验 `luyun-release-bundle.tar.gz` + `SHA256SUMS`
2. 解压发行包到 `<deploy-dir>`（含预构建 Admin/KDS 与 `RELEASE_MANIFEST.json`）
3. 写入 `<deploy-dir>/deploy/env.production`（含 `GITHUB_REPO`；
   `GITHUB_RELEASES_TOKEN` 可为空，mode 600；供 Version Check / Update Job 复用）
4. 创建 `.venv`，`pip install -r requirements.txt`
5. 安装 Playwright Chromium（生产 Linux 带 `--with-deps`）
6. 安装并 **enable**（不 start）`luyun.service` + `luyun-update.service`
   （非 root 时打印需 sudo 的单元安装步骤）

### Bootstrap 明确不做（人工后续）

脚本结束会打印剩余步骤；这些**不在** Bootstrap 范围内：

- 编辑 `deploy/env.production` 填齐 `LUYUN_CRED_KEY` 等非 GitHub 项
- 配置反向代理 + TLS（见第 3 节 Caddy/Nginx）
- 启动主服务后，在 Admin `/settings` 填写 POS 凭据
- 视频转码需要的 ffmpeg（菜品教学 / 培训实操）：`sudo apt-get install -y ffmpeg`。
  Docker 镜像已自带；裸机缺它不影响应用启动，只影响视频上传与转码
- DNS / 域名申请

> 日常冷备 timer（`luyun-backup.timer`）也不由 Bootstrap 自动启用；需要时按
> 第 4 节单独安装。

装完后建议：

```bash
# Bootstrap 只 enable 单元；确认 env 后由人工 start 主服务
sudo systemctl start luyun.service
systemctl status luyun
curl -s http://127.0.0.1:8000/api/healthz | head
```

### 1.1 Docker / Compose（进程外壳）

适合 1Panel / Compose：容器只提供 Python + Playwright 运行时；应用树仍来自
**发行包**（首次可由入口脚本自动下载，日常升级走 Admin「系统更新」）。

```bash
# 仓库根目录
cp deploy/.env.docker.example deploy/.env.docker   # 按需改端口/目录
./scripts/docker_up.sh
# 等价：
# docker compose -f deploy/docker-compose.yml --env-file deploy/.env.docker up -d --build
```

**必须挂载父目录，不要挂直播应用目录本身。** Update Job 会在同卷上
`rename app ↔ app.prev / app.next`；若把 `runtime/app` 直接当成 volume，原子切换会失败。

| 宿主机（默认） | 容器 |
|---|---|
| `deploy/runtime/`（父目录） | `/srv/luyun` |
| `deploy/runtime/app/`（直播树） | `/srv/luyun/app` |
| `/var/run/docker.sock` | `/var/run/docker.sock` |

环境要点：`LUYUN_DEPLOY_MODE=docker`、`LUYUN_DOCKER_CONTAINER` 与
`container_name` 一致、`RELEASE_UPDATE_REPO_DIR=/srv/luyun/app`。  
首次 `runtime/app` 为空时，入口默认拉取最新正式发行包（`LUYUN_DOCKER_AUTO_BOOTSTRAP=1`）。  
之后编辑 `runtime/app/deploy/env.production`（`LUYUN_CRED_KEY` 等），反代可指到
`127.0.0.1:${LUYUN_HOST_PORT}`。

---

## 2. 升级：Version Check → Update Preflight → Apply Update → Update Job（含应用数据库迁移）

店内日常升级**不要** SSH 上去 `git checkout` 再 `npm run build`。正确路径：

1. **发版**（开发者）：本地提交后用 `scripts/build_release.sh` 构建
   `release/<version>/`（见第 7 节）；把版本化包与 `SHA256SUMS` 交给管理员。
2. **版本检测**（店员/管理员）：登录管理后台 → `/settings` →「系统更新」。
   先在本机发行包面板上传两个文件；服务端校验通过后只**登记**，不立即安装。
   页面展示本机已装发行版（**版本清单**）、本机包库版本表、是否有更新，
   以及**更新环境自检**红绿灯。
3. **应用更新**：仅通过更新环境自检的运行实例可点；选定本机包库里的版本（**含更旧版本，即回滚**），
   确认版本/commit/SHA256/大小并输入目标版本号；若落在营业高峰会提示，需显式覆盖后才能继续。Web 进程只写入作业意图并
   拉起旁路作业（systemd：`systemctl start luyun-update.service`；Docker：后台
   `scripts/run_update_job.py`），不在 uvicorn 进程内改代码。
4. **更新作业**阶段（进度见 `data/update_job.json`，日志
   `data/update_job.log` / `journalctl -u luyun-update`）：

| 阶段 | 含义 |
|---|---|
| `queued` | 已记录意图，oneshot / Docker 旁路作业待跑/刚启动 |
| `backing_up` | **强制备份**（失败则不改动线上应用树） |
| `fetching_bundle` | 从本机包库读取 `luyun-release-bundle-<version>.tar.gz` + `SHA256SUMS` 并硬校验（0.10.0 旧通道才从 GitHub 下载，才有 `download` 进度字段） |
| `installing` | 旁路解压后原子切换（保留上一版目录；不覆盖 `data/` / 凭据） |
| `syncing_deps` | 仅当 `requirements_fingerprint` 变化时 pip；随后幂等同步 Playwright 浏览器（失败只告警，不阻断更新） |
| `applying_migrations` | 用**新树自己的**入口（`scripts/apply_db_migrations.py`）应用待执行迁移（ADR 0096）；没有待应用项时跳过，失败则作业失败并回滚代码树 |
| `restarting` | 重启主服务（systemd 或 Docker socket）；重启后由管理后台轮询完成**健康确认**，不直接算成功 |
| `succeeded` | 终态之一：已切换 + 重启后健康确认通过 |
| `succeeded_but_unhealthy` | 终态之一：已切换但服务未恢复健康（保留回退点与日志；**不自动重试、不自动回滚**，处置见下方「更新后起不来」） |
| `failed` | 终态之一；失败且已离开旧树时切回上一版并尽量拉起主服务 |

并发：已有进行中的 Update Job 时，新的 Apply Update 会被拒绝。
`data/` 业务库与凭据在代码更新过程中保留；备份另见第 4 节。

5. **数据库迁移**：更新作业已在 `restarting` 之前自动应用（`applying_migrations` 阶段）。
   「系统更新」→「数据库迁移」→「应用待执行迁移」保留作兜底——作业进程跑的是当前已装版本的
   代码，升级到第一个带该阶段的发行包时那一次仍要手工应用。

   应用按设计**不在启动期改结构**（`_connect_postgres` 明确不这么做，结构变更要可追溯），
   DDL 只在 `migrations/pg/000N_*.sql` 里、随发行包下发，所以只能切到新树之后应用。
   版本检测已把待应用条数显示在版本状态卡上，不用靠记性；应用记录写在 `schema_migrations`
   表，能看出当前到哪一版。详见 `migrations/pg/README.md`。

> **数据库是 PostgreSQL**：上面 `backing_up` 阶段的强制备份走 `pg_dump` 产出
> `app.pgdump`（不再有 `app.db`）。首次部署、从遗留 SQLite 迁移、恢复与回滚见
> [第 10 节](#10-postgresql唯一后端)。

### 依赖与浏览器的版本一致性

Playwright 的 Python 包与浏览器 build 一一对应，但**具体 build 号别手抄**：它随 lib 版本变，
唯一事实来源是 lib 自带的 `playwright/driver/package/browsers.json`（装机后可用下面的守卫命令
自查）。两者分开升级就会出现
`BrowserType.launch: Executable doesn't exist at /ms-playwright/chromium_headless_shell-<build>/...`。
因此：

- `requirements.txt` 钉死 `playwright==1.63.0`；升级该版本时必须同步浏览器（该文件里
  playwright 那条注释写着同一个事实来源）；
- 升级后自查本机缓存里是否真有当前 lib 期望的 build（离线、只读；缺任何 build 时**退出码非 0**，
  加 `--json` 输出结构化结果）：

  ```bash
  .venv/bin/python -m services.playwright_env --check
  ```
- 更新作业在 `syncing_deps` 阶段用部署 venv 的解释器执行
  `.venv/bin/python -m playwright install chromium`（幂等，目标 build 已存在则秒退）；
  同步后仍缺 build 时会往 `data/update_job.log` 写一行 `[update][DEGRADED]` 结构化告警
  （管理后台「系统更新」面板可见；`LUYUN_PLAYWRIGHT_STRICT_BROWSERS=1` 时「补装自称成功却仍
  缺 build」直接判作业失败）；
- Docker 入口在启动 uvicorn 前用 `.venv` 的 playwright 真跑一次 `chromium.launch()`，
  失败则补装（只比对 `executable_path` 不够：headless 启动走的是 `chromium_headless_shell`）；
- 爬虫自身在 launch 报「Executable doesn't exist」时也会自动补装并重试一次，可用
  `SCRAPER_BROWSER_AUTO_INSTALL=0` 关闭；
- 开发机上手动升级 playwright 时同理：自己跑一次 `playwright install chromium`（更新作业与
  Docker entrypoint 已内置这一步，手动改 `.venv` 不会有人替你补），再用上面的 `--check` 确认补齐。

### 别用一次性脚本碰生产库

`tests/conftest.py` 只保护 `pytest` 那条路径：它把 DSN 钉死到专用测试库
`luyun_test`。**任何绕过 `pytest` 的代码都不会被保护**——`python -c`、REPL、临时
验证脚本、没写隔离的 `scripts/` 运维脚本，都会按 `.env` 里的 `POSTGRES_DSN`
**直接连上生产库**，写进去的行没人会注意到。

要在本机做验证（环境变量必须**早于** `from config import settings`——pydantic-settings
的优先级是 env > `.env`；库不存在就先跑一次 `pytest`，conftest 会建）：

```bash
POSTGRES_DSN=postgresql://localhost:5432/luyun_test .venv/bin/python -c "..."
```

确实需要连生产库时只读、只 `SELECT`，并先打印 `settings.POSTGRES_DSN` 确认。

### 磁盘水位

- 「更新环境自检」包含磁盘余量：可用空间低于 `UPDATE_MIN_FREE_MB`（默认 2048MB）
  时禁止应用更新——满盘跑 pip sync 会把 `.venv` 写坏；
- 进程内磁盘守护每 `DISK_GUARD_INTERVAL_SECONDS`（默认 300s）检查一次，达到
  `DISK_WARN_PCT` / `DISK_CRITICAL_PCT`（默认 85% / 92%）时写日志并通过 realtime
  `admin` nudge 提示管理端；`DISK_GUARD_ENABLED=0` 可关闭；
- `GET /api/healthz`（免鉴权、只读，返回 DB 状态与聚合磁盘水位）可供 Docker
  `HEALTHCHECK` 或反向代理探针使用。磁盘水位高**不**改状态码：重启容器腾不出空间，
  只会变成重启循环。

**Docker / 1Panel：** 见下方「Docker 部署」；交付仍是发行包，不是镜像 pull。

### 旧版 git 店面迁移

仍在用 git checkout + 分拆前端 tar 的店面：**下一次成功的 Apply Update**
会切到版本清单身份，无长期双轨。详见 `docs/RELEASE_AND_DEPLOY.md` §5.5。

### 上传或校验失败怎么办（本机导入）

网页导入不访问 GitHub，失败都发生在本机，按错误码处理：

- `415 invalid_filename`：包必须叫 `luyun-release-bundle-<major>.<minor>.<patch>.tar.gz`，
  校验文件必须叫 `SHA256SUMS`；不是 `.tar.gz` 或名字带 `v` 前缀都会被拒。
- `400 checksum_mismatch`：`SHA256SUMS` 与所选包不匹配。重新从同一构建目录成对取文件，
  不要手工改包名或重新压缩（重压后 digest 必变，需重新生成 `SHA256SUMS`）。
- `400 invalid_bundle_tree` / `invalid_manifest`：包根缺 `RELEASE_MANIFEST.json`、
  `admin-web/dist/index.html`、`public/kds/index.html`、`requirements.txt` 或 KDS assets；
  或 manifest 的 tag/app_version 与文件名版本不一致。回到发版机用
  `scripts/build_release.sh` 重构建，别手工拼包。
- `400 path_escape` / `symlink` / `special_file`：包含绝对路径、`../`、符号链接/硬链接
  或设备文件。正常构建产物不会出现，出现即视为不可信，重新构建。
- `413 too_large` / `too_many_files`：超过 `RELEASE_LOCAL_MAX_UPLOAD_MB`（默认 512）、
  `RELEASE_LOCAL_MAX_EXTRACT_MB`（默认 2048）或 `RELEASE_LOCAL_MAX_FILES`（默认 50000）。
  确认包没有误带 `node_modules` / `.venv` / Playwright 浏览器后再调高上限。
- `409 version_exists`：同版本已导入。要替换先删除该版本（不能删当前运行版本或作业目标），
  或提升 `APP_VERSION` 重新构建。
- 作业侧 `fetching_bundle` 报校验失败：先看 `data/update_job.log`，再确认本机包库中该版本的
  包与 `SHA256SUMS` 未被手工改动；必要时删除该版本后重新上传。

> 0.10.0 一次性桥接仍可能遇到旧的 GitHub 下载中断（`Remote end closed connection`、
> `Connection timed out`）。那只影响这一次在线升级；本地导入没有这条网络链路。

### 回滚

- **软件回滚（首选）**：在「系统更新」里对**更旧的已导入版本**再执行一次
  Apply Update（复用本机包库里的该版发行包）。作业未健康（`succeeded_but_unhealthy`）时
  页面上有现成的「回到上一版本」入口，走的是同一套预检 + Apply 流程。
- **数据回滚**：库数据用备份里的整库快照（`app.pgdump`）走 `pg_restore` 覆盖回
  PostgreSQL（见 §10.4；没有可覆盖回 `data/` 的 `.db` 文件了）；凭据文件
  `credentials.enc` / `.cred_key` 仍是从归档覆盖回 `data/`——先
  `sudo systemctl stop luyun`，再覆盖，避免与运行中进程写冲突。

### 更新后起不来（服务打不开）

更新之后 `/settings` 整页打不开、`curl 127.0.0.1:8000/api/healthz` 无响应、
`systemctl status luyun` 是 `failed`：主服务没起来，页面上的「回到上一版本」也就点不到，
只能上宿主机。`deploy/luyun.service` 的 `Restart=always` + `RestartSec=5` 会在 60 秒内
重试 5 次（`StartLimitIntervalSec=60` / `StartLimitBurst=5`），用尽后 unit 进
`failed`（`start-limit-hit`）——**这之后 `systemctl start` / `restart` 都会被拒绝，
必须先清失败计数**：

```bash
sudo systemctl reset-failed luyun.service
sudo systemctl start luyun.service      # 只有 reset-failed 之后才会被接受
```

先判因再决定要不要回退版本（顺序、判据与换树命令见
[`docs/RELEASE_AND_DEPLOY.md` §5.7](../docs/RELEASE_AND_DEPLOY.md)）：

- **环境类**（典型：没配 `REDIS_URL`，`main._require_startup_config()` 在 lifespan 直接抛错；
  或 `POSTGRES_DSN` 写错、Redis 没起）：改好 `deploy/env.production` 再用上面两条命令起身，
  **不要**回退版本；服务起来后回「系统更新」，健康确认会自己走完（`restarting` → `succeeded`）。
- **新版本自身起不来**（日志是 import/依赖错误）：回退版本。此时作业状态可能停在
  `restarting`（健康确认要靠页面轮询），上一版应用树仍在部署根目录的 `.prev` 兄弟目录
  （如 `/opt/luyun.prev`；Docker 形态 `deploy/runtime/app.prev`）；页面起不来就在
  SSH 上换回旧树——务必连 `data/`、`.venv`、`secrets/`、`.env`、`deploy/env.production`
  一起搬（`.prev` 里没有它们），漏搬会丢凭据或让 unit 的 `ExecStart` 指不到解释器。
- **Docker 形态**没有 systemd 单元，也就没有 `reset-failed`：看
  `docker compose -f deploy/docker-compose.yml --env-file deploy/.env.docker logs -f`，
  改好 `deploy/runtime/app/deploy/env.production` 后 `./scripts/docker_up.sh`。

### SSH 应急（非日常）

仅在 Admin 不可用等应急场景下，可对照 Update Job 逻辑手动排查（上面「更新后起不来」是
最常见的一种）；**仍不要**在生产机跑 Admin/KDS 构建。日常升级以「系统更新」为准。

---

## 3. 反向代理配置

Bootstrap **不**配置反代；装完后按需执行。

### 3.1 Caddy（首选，自动申请/续期 Let's Encrypt 证书）

```bash
# 安装 Caddy（各发行版方式不同，参考 Caddy 官方文档）
sudo cp /opt/luyun/deploy/Caddyfile /etc/caddy/Caddyfile
# 编辑域名与 admin-web/dist 的绝对路径占位
sudo vim /etc/caddy/Caddyfile
sudo systemctl reload caddy
```

### 3.2 Nginx（等价方案，见 `deploy/nginx.conf`）

```bash
sudo cp /opt/luyun/deploy/nginx.conf /etc/nginx/sites-available/luyun.conf
sudo ln -s /etc/nginx/sites-available/luyun.conf /etc/nginx/sites-enabled/luyun.conf
# 编辑域名、admin-web/dist 路径、TLS 证书路径占位
sudo vim /etc/nginx/sites-available/luyun.conf
sudo nginx -t && sudo systemctl reload nginx
# 建议用 certbot 自动签发/续期证书：sudo certbot --nginx -d your-domain.example.com
```

两份配置的路由逻辑一致（详细注释见各自文件头部）：

- `/api/*`、`/ws/*` → 反代到 `127.0.0.1:8000`（WebSocket 升级：Caddy 自动
  处理；Nginx 需要显式 `proxy_set_header Upgrade/Connection`，配置里已带）。
- 管理后台各页面分两类落地（完整清单以 `main.py` 的 `SPA_PAGE_ROUTES` 为准，
  它是页面清单 `admin-web/src/router/pageRoutes.json` 的镜像，两个方向都不许有差
  —— 只差 `tests/test_spa_page_routes.py` 里那两条显式例外：`/index.html` 是外壳
  文件名、`/admin/` 是 `/admin` 的尾斜杠变体）：
  - **反代白名单前缀**（`admin|sales-report|logs|wecom-push|workbench`）→
    由 `admin-web/dist` 直接提供，history 模式路由用 `try_files` 回退到
    `index.html`，交给 vue-router 接管。工作台（`/workbench*`，
    含 `/workbench/hr/*`、`/workbench/floor/*`、`/workbench/kitchen/*`、
    `/workbench/me/*` 与 `/workbench/forbidden`）必须在这份名单里：它每一页都是
    可以硬导航直达的地址，而 `main.py` 没有 catch-all。
  - **其余页面路由**（`/`、`/login`、`/register`、`/settings`）→ 落到兜底
    `reverse_proxy 127.0.0.1:8000`，由 `main.py` 的同一条 `spa_page` 路由返回
    `admin-web/dist/index.html`。`main.py` 没有 catch-all：这里少登记一条，直连
    uvicorn 或经反代硬导航就是 404（旧的 `/hygiene-data` 就这么漏过），新增页面必须
    同时补进 `SPA_PAGE_ROUTES`。
  - **旧地址一律作废**：`/staff/*`、`/recipe*`、`/hygiene/*`、`/hygiene-*`、
    `/scheduling*`、`/today`、`/setup`、`/prep-plan`，以及工作台早期那批平铺地址
    （`/workbench/roster`、`/workbench/daily` …）在路由、后端页面清单、两张豁免表、
    登录回跳白名单与这份反代白名单里都不留 —— 按已定口径**自然 404，不做提示页、
    不做重定向**（ADR 0092）。反代白名单里留着它们只会让旧地址拿到一个 200 空壳。
- `/kds/*`、Swagger `/docs`、以及仍由后端 `StaticFiles` / `FileResponse`
  提供的路径 → 按各自配置转发或直出（见 Caddyfile / nginx.conf 注释）。
- **视频上传不受普通 API 的 64MiB 上限约束。** 教学视频库（`/api/teaching/admin/videos/upload`、
  `.../videos/batch`、`.../videos/{id}/versions`）与培训实操视频
  （`/api/training/chapters/{id}/practical`）在 `deploy/Caddyfile` 走
  `@video_upload`（不声明 `request_body`，流式无上限），在 `deploy/nginx.conf`
  走独立的正则 `location`（`client_max_body_size 0`，`proxy_request_buffering off`）。
  业务侧没有视频体积上限，只做磁盘预检；**如果你自己改过反代，务必保留这两条
  专用通道**，否则大视频会 413。若站点前面还有 Cloudflare 等 CDN，还需在 CDN
  侧放开单请求上限（Cloudflare 免费/Pro 约 100MB），这一层应用无法绕过。

**员工入口是 `/login`**（登录面板的员工栏；登录后落到 `/workbench/me/today`）。
旧书签 `/staff/today` 已随这次改造作废 —— 给员工重发一次 `/login` 即可；花名册页上
那张员工入口码指向的也是工作台里的员工首页，未登录的人会被带到 `/login`、登录后
自动回到原页。

---

## 4. 备份配置

备份在管理后台 `/settings` → 「备份中心」统一呈现为一份**备份点**列表：本机回滚
快照、导出备份与宿主机冷备三种介质。页面备份与冷备走同一套创建逻辑
（`services/backup_service.py`），两条路径不会给出互相矛盾的结论。

Update Job 在切换应用树前会**强制**创建一份来由为「更新作业前」的本机回滚
快照（该快照与最近一份备份点永不自动清理）；日常仍建议装 timer 做定期冷备。

```bash
# 手动跑一次试试
cd /opt/luyun
./deploy/backup.sh
# 产出 backups/<timestamp>/luyun_cold_backup.tar 与 backups/cold_backup_status.json

# 用 systemd timer 每日自动跑（推荐）：
sudo cp deploy/luyun-backup.service /etc/systemd/system/luyun-backup.service
sudo cp deploy/luyun-backup.timer   /etc/systemd/system/luyun-backup.timer
# 编辑两个文件里的 /opt/luyun 占位路径
sudo systemctl daemon-reload
sudo systemctl enable --now luyun-backup.timer

# 查看下次触发时间 / 上次运行结果
systemctl list-timers luyun-backup.timer
journalctl -u luyun-backup
```

不用 systemd timer 的话，`deploy/backup.sh` 内也附了等价的 crontab 示例
（文件末尾注释）。脚本只是调度入口，应用侧逻辑在 `scripts/cold_backup.py`。

冷备产物是**一份可校验的单一归档**：库快照 + `credentials.enc` +
`.cred_key` + 两类卫生照片（标准图含全部历史版本、其它照片）+ `manifest.json`
清单 + `SHA256SUMS` 校验和。库快照由 `pg_dump --format=custom` 产出整库快照（成员
`app.pgdump`）——`data/app.db` 不再是冷备的前置条件，也不再有任何 SQLite 分支
（ADR 0089）。冷备**不需要停服务**，保留份数从 PostgreSQL 的 `app_settings` 读取
（`services/backup_retention.load_from_pg_sync`）。
每次运行还会在固定位置写一份 `backups/cold_backup_status.json`（时间、结果、
归档名、体积、校验结论、错误信息），备份中心据此显示最近一次冷备结论；状态文件
缺失时（旧部署）退回扫描 `backups/*/` 目录兜底。

归档内含 `.cred_key`（凭据加密密钥），请确保 `backups/` 权限受控。保留份数由
运行配置决定（管理后台「备份中心 → 保留与清理」可改：本机回滚快照默认 5、上限 20；
导出备份本机副本默认 5、上限 20；冷备默认 14、上限 90），也可用
`./deploy/backup.sh --retention 30` 临时覆盖冷备份数；最近一份冷备永不自动删。
任一步失败时退出码非零、状态文件记录失败原因，且不留下会被误认为有效备份的
半成品。恢复时优先用管理后台 `/settings` →「备份中心」→ 恢复；手工还原把归档内的
`app.pgdump` 走 `pg_restore`、凭据文件放回 `data/`，见 §10.4。

> 建议再把 `backups/` 目录定期同步到异地存储（对象存储、另一台机器等），
> 单机备份只能防误删/误改，防不了硬盘/整机故障。这部分本项目暂未提供
> 现成脚本，需要按你实际使用的存储服务自行补充（比如在 `backup.sh` 跑完后
> 加一行 `rsync`/`rclone` 命令）。

> 冷备依赖 `pg_dump`（`postgresql-client`，版本需 ≥ 服务端）。`PYTHON_BIN` 可覆盖
> 执行用的解释器。

> **备份范围**：整库 `app.pgdump`（全部业务表，含卫生 / 排班 / 考勤 / 损耗 / 企微订阅）、
> POS 凭据 `credentials.enc`、更新凭据 `github_release.enc`、运行配置、三类照片
> （标准图 / 其它照片 / 损耗照片，两个照片目录），以及采集状态文件
> `table_state.json` / `delivery_bills.json`（跟库一起回滚，否则恢复后会漏采当天订单）。
>
> **不在备份范围内**（页面会明确列出，清单见 `services/backup_points.NOT_BACKED_UP`）：
> 日志（`logs` 表；与业务表同库，不再有独立的 `logs.db` 文件）、更新作业状态与更新历史、
> `data/settled_raw` 等原始单据存档。

---

## 5. 首次初始化（`/login`）与系统配置页（`/settings`）

Bootstrap **不**填写 POS 凭据；反代就绪后：

1. 初始化管理员账号：首次访问 `GET /login`（经反代域名，或直连
   `http://127.0.0.1:8000/login` 排查），在管理员栏调用 `POST /api/auth/init` 完成
   初始化（`api/auth.py`）——**首次初始化在 `/login`，不在系统配置页**。初始化前，
   写接口是否对本机开放取决于
   `ALLOW_UNAUTH_SETUP_FROM_LOCALHOST`——**生产环境必须是 `false`**（已在
   `env.production.example` 里默认给出并解释原因）。
2. POS 系统登录凭据（账号/密码/门店 ID）：登录后访问系统配置页 `/settings` 的
   「POS 凭据」填写，加密保存在 `data/credentials.enc`（加密密钥见
   `LUYUN_CRED_KEY`，说明见 `env.production.example`）。
3. 之后同一页「系统更新」可用于版本检测 / 更新环境自检 / 应用更新（公开仓
   无需 PAT；Token 仅在 API 限流时可选）。

两者都建议在部署机器上通过 SSH 隧道或临时开放安全组，只对你自己的 IP
可访问的情况下完成，避免初始化窗口暴露在公网。

---

## 6. 日志查看

- 应用进程日志（含 uvicorn 访问日志、爬虫日志等）：
  ```bash
  journalctl -u luyun -f          # 实时跟踪
  journalctl -u luyun --since "1 hour ago"
  ```
- Update Job：`journalctl -u luyun-update`，以及 `data/update_job.log` /
  `data/update_job.json`
- 备份任务日志：`journalctl -u luyun-backup`
- 应用内近期日志（`logs` 表，与业务表同库；带级别/logger 过滤）：管理后台
  「实时日志」页面（`/logs`，需要登录），或 `GET /api/logs/*` 系列接口。
  - 写入走 `queue.Queue` 批量落库（`services/log_storage.py`，纯 PG 实现）；
    启动与运行期每 `LOG_MAINTENANCE_INTERVAL_SECONDS`（默认 6h）按
    `LOG_RETENTION_DAYS` 清理过期日志（空间回收交给 PG autovacuum）；
  - SQLite 时代的 WAL / `synchronous=NORMAL` / 启动 `quick_check` / 损坏隔离
    `logs.db.corrupt.<时间戳>` / `.forensics.txt` 已随 SQLite 一起退役（ADR 0089），
    `data/logs.db` 不再创建；
  - **磁盘满不会被当成损坏**：那类写入失败只丢弃当批日志并计入 `queue_dropped`
    （`GET /api/logs/stats`），不会清空历史。
- Caddy/Nginx 访问日志：各自默认日志位置（`/var/log/caddy/`、
  `/var/log/nginx/`），或按需在 Caddyfile/nginx.conf 里加 `log` 配置。

---

## 7. 开发者：本地构建发行包（生产机无 Node）

店内升级使用本机构建的发行包。开发者在干净工作区、且 `config.py` 的
`APP_VERSION` 与 tag（去掉可选前导 `v`）对齐后：

```bash
# 本地提交（构建按 git archive HEAD 打包，未提交改动不会进包）
git add -A && git commit -m "feat: ..."

# 构建 Admin + KDS、打发行包、写 SHA256SUMS 与 build-info.json
# 不 push、不打 tag、不访问 GitHub
./scripts/build_release.sh

ls -lh release/0.10.1/
```

产物布局（网页导入契约）见 `docs/release-asset-layout.md`：

| 文件 | 角色 |
|---|---|
| `luyun-release-bundle-<version>.tar.gz` | 发行包（应用树 + Admin/KDS + 版本清单）；上传选它 |
| `SHA256SUMS` | 硬校验 sidecar；与包一起上传 |
| `build-info.json` | 本机构建记录；不用上传 |
| `install.sh` / `github/` | 仅 0.10.0 最后一次 GitHub 桥接 |

**只有发版机需要 Node**；Runtime Instance 只接收并安装上述发行包。
分拆的 `admin-web-dist.tar.gz` / `kds-dist.tar.gz` 已不再是店内契约。

0.10.0 是唯一例外：把线上实例从旧版本升到 0.10.0 仍走一次 GitHub 旧通道，
用 `./scripts/publish_release.sh v0.10.0`；它复用同一套构建库，之后退役。

---

## 8. 手工对照（非 Bootstrap 路径）

一般新机器请用第 1 节。若你已用别的方式拿到应用树、需要对照组件，可参考：

```bash
cd /opt/luyun
# 优先：用发行包 + SHA256SUMS 校验后解压（见 release-asset-layout.md）
# 不要在生产机 npm/uni 构建；不要依赖 git clone 作为交付

python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m playwright install --with-deps chromium

cp deploy/env.production.example deploy/env.production
# 填 LUYUN_CRED_KEY 等；GITHUB_RELEASES_TOKEN 仅 0.10.0 桥接期需要，可留空；chmod 600
# 确认 RELEASE_MANIFEST.json 已在部署根目录

sudo cp deploy/luyun.service /etc/systemd/system/luyun.service
sudo cp deploy/luyun-update.service /etc/systemd/system/luyun-update.service
# 两文件内 /opt/luyun 占位换成实际路径
sudo systemctl daemon-reload
sudo systemctl enable --now luyun.service
sudo systemctl enable luyun-update.service   # oneshot，按需 start
```

`luyun.service` 的 `ExecStart` 指定 `--host 127.0.0.1 --port 8000 --workers 1`，
只监听本机回环；对外访问全部经由反向代理。

---

## 9. 关键约束回顾

- **单实例、单 worker**：不要给 `uvicorn`/`gunicorn` 配置多进程。库在 PostgreSQL
  服务端，多机可连——SQLite 文件锁那条约束随 SQLite 退场（ADR 0089）——但
  **单 worker 仍然成立**：realtime nudge 已经能跨进程广播（`REDIS_URL`，见 10.1.1），
  可日志缓冲、爬虫计数器与 lifespan 里的 9 个业务常驻 task（8 个循环 + 1 个一次性更新健康确认，外加 5 个辅助 task）还没有
  分布式选主，多开 worker 仍会重复采集 / 重复推送。
- **两个外部服务都是必需的**：PostgreSQL（ADR 0089）与 Redis（ADR 0090，nudge 跨进程
  广播）。Redis 没配 `REDIS_URL` 时应用**启动即失败**；但 Redis 只是暂时连不上不拦
  启动，订阅任务在后台重连。见 10.1.1。
- **Docker 仅可作进程外壳**：见「Docker 部署」；**不要**把 `docker pull`
  镜像当作本产品的店内交付真相。
  裸机/VM 上用 systemd + venv 仍是默认路径。
- **生产机无 Node / 无运行时前端构建**：日常升级走发行包 + Update Job；
  发版用 `scripts/build_release.sh`（见第 7 节与 ADR 0175）。
- **`WorkingDirectory` 必须是应用根目录**：`data/`、`backups/` 与各状态文件都按
  进程 cwd 解析相对路径。配方表 `sop_*` 与业务表同库（不再有独立的
  `data/recipes.db`），`RecipeStore` 的连接由 `main.py` 注入，已不自建 SQLite 文件。
- CORS（`main.py` 硬编码 `allow_origins=["*"]`）和爬虫营业时间
  （`scraper/pos_session.py` 硬编码 07:30–21:30）目前都不支持环境变量覆盖，
  属于代码常量，改动需要改代码而不是这份部署配置。
- **门店设备时区须为 `Asia/Shanghai`**：KDS 的"今天订单"窗口与 `isToday`
  已按东八区固定偏移计算（`kds/utils/businessDay.js`），不读设备时区；但屏幕上的
  时刻显示仍按设备本地时钟格式化，设备时区设错会让厨房看到的时刻整体平移。
  装机时把系统时区与 NTP 一起配好，作为时区口径的纵深防御。

---

## 10. PostgreSQL（唯一后端）

PostgreSQL 是唯一后端（ADR 0089）：`DATABASE_BACKEND` 默认 `postgres`，值不是
`postgres` 时应用启动即失败并打印迁移指引，结构只能在 `migrations/pg/*.sql` 里改。
新机器先有一个可连的 PostgreSQL 并应用 `0001_initial_schema.sql`；从遗留 SQLite
门店迁移见 10.2 / 10.3。决策背景见
`docs/adr/0084-multi-store-reintroduce-postgres-redis.md`（引入 PG，仅本机）与
`docs/adr/0089-retire-sqlite-postgres-only.md`（SQLite 退场，仅本机）。

### 10.1 能力现状

| 能力 | 现状 |
|---|---|
| 读写 / KDS / admin 表格编辑 | ✓ |
| 更新前强制备份（`backing_up`） | ✓ `pg_dump` → `app.pgdump` |
| 定时冷备（`deploy/backup.sh`） | ✓ 同一条 `pg_dump` 路径 |
| Admin「备份导出 / 导入」 | 业务数据是 `app.pgdump` 整库快照；导入走 `pg_restore`，**只能整库覆盖**（无合并） |
| Redis（nudge 跨进程广播） | **必需**（ADR 0090，见 10.1.1）：没配 `REDIS_URL` 启动即失败；只是暂时连不上会退避重连、不拦启动 |
| 必须单 worker | **是**——realtime hub 的订阅状态 / 日志缓冲 / 爬虫计数器还在进程内，lifespan 那 14 个常驻 task（9 个业务常驻 task（8 个循环 + 1 个一次性健康确认）+ 5 个辅助 task）也没有分布式选主 |

> **冷备没有前置条件**：`scripts/cold_backup.py` 不再要求 `data/app.db` 存在，保留
> 份数也从 PostgreSQL 的 `app_settings` 读取，纯 PG 新装机器可直接跑
> `deploy/backup.sh`。
>
> Admin 侧的遗留路径已经收口：`/api/admin/export/db` 现在打的也是整库
> `pg_dump`（文件名 `luyun-export-*.pgdump`），`.db` 逐表导出 /
> `PgConnection.backup` 已随 SQLite 退场；`/api/admin/import/{preview,execute}`
> 固定返回 400 + 指引（改用「备份中心 → 导入备份」的 `.luyunbak`）。
> 仍保留的是表结构管理（`POST`/`DELETE /api/admin/tables/{table}/columns`），
> 走 `information_schema` + PG `ALTER TABLE`，与 SQLite 无关。

### 10.1.1 Redis（必需组件）：nudge 跨进程广播

**Redis 是部署必需组件**（决策见 `docs/adr/0090-redis-nudge-bus.md`）。它是 realtime
nudge 跨进程广播的通道：`broadcast_nudge()` 在本地派发之后，把
`{type, topic, scope, origin}` 发到频道 `luyun:nudge`（`origin` 是发送方实例 id），
别的进程订阅到后**只做本地派发、不再转发**（否则同一条消息会在实例间来回弹）。消息里
没有任何业务数据，客户端收到 nudge 照旧回 HTTP 拉取。

**硬切点只有一处：没配 `REDIS_URL`。** 那种情况应用启动即失败并打印安装指引，
与 `DATABASE_BACKEND` 不是 `postgres` 时同款——配置问题重试没有意义，不做静默降级。
**Redis 暂时连不上不拦启动**：订阅任务在后台退避重连（1s 起、翻倍、封顶 30s），
本地派发不经过总线，门店照常营业。这条区分是刻意的：Redis 抖动不该让采集与企微推送
停摆，那比"nudge 暂时到不了别的进程"严重得多。

> 换个角度说清楚它现在的定位：nudge 能跨进程 ≠ 可以开多 worker。lifespan 里的
> 9 个业务常驻 task（8 个循环 + 1 个一次性更新健康确认）+ 5 个辅助 task 还没有分布式选主，`--workers > 1` 仍会重复采集 /
> 重复推送（见 §9 与 10.1）。

**怎么起**

- 裸机（systemd + venv，默认路径）：`sudo apt-get install -y redis-server`
  （RHEL/Fedora 是 `sudo dnf install -y redis`），然后
  `sudo systemctl enable --now redis-server`。默认只监听 `127.0.0.1:6379`，应用与
  Redis 同机够用——**不要把 6379 暴露到公网**。
- Docker compose：`redis` 服务已经在 `docker compose up` 的默认集合里（不再是
  profile 选装），并且 `luyun` 通过 `depends_on: condition: service_healthy`
  等它健康后再起。卷路径由 `scripts/docker_up.sh` 绝对化，手工 compose 要自己给
  `LUYUN_REDIS_DATA` 绝对路径（与 `LUYUN_PG_DATA` 同理）：

  ```bash
  docker compose -f deploy/docker-compose.yml --env-file deploy/.env.docker up -d --build
  ```

  **注意这个服务没有发布端口**：只有同一个 compose 网络里的容器连得上它，容器里的
  地址就是服务名 `redis://redis:6379/0`（`docker-entrypoint.sh` 会自动把空的
  `REDIS_URL` 补成这个值）。宿主机上跑的 uvicorn **连不到**它——要么给 `redis`
  服务加一行 `ports: ["127.0.0.1:6379:6379"]`，要么用宿主机的 Redis（上一条）。

**怎么配**（写进 `deploy/env.production`，模板见 `deploy/env.production.example`）：

```bash
REDIS_URL=redis://127.0.0.1:6379/0          # 裸机 / 宿主机 Redis
# REDIS_URL=redis://redis:6379/0            # 应用在 compose 网络里（entrypoint 自动补）
# REDIS_URL=redis://:PASSWORD@host:6379/0   # 带密码
```

环境变量 `LUYUN_REDIS_URL` 优先于这一项。装机器时这三条链路会各自写好它：
`scripts/bootstrap_install.sh`（裸机 Bootstrap，缺 Redis 直接拒绝继续）、
`deploy/enable_postgres.sh`（遗留 SQLite 迁移，顺手装 Redis）、
`deploy/docker-entrypoint.sh`（容器，补服务名）。

**怎么确认生效**（看应用日志）：

| 日志 | 含义 |
|---|---|
| `✅ realtime nudge 总线已连接：redis://…（频道 luyun:nudge）` | 已连上并订阅（正常） |
| `⚠️ Redis nudge 总线不可用（…），Ns 后重连` | 连不上或掉线，正在退避重连 |
| `REDIS_URL 未配置：Redis 是部署必需组件…` + 启动失败 | 配置缺失，照提示装/配后重启 |

也可以从 Redis 侧反查订阅有没有挂上：`redis-cli PUBSUB CHANNELS 'luyun:*'` 应列出
`luyun:nudge`（每个已连上的应用进程算一个订阅者）；应用退出后这个频道会自己消失。

**更新预检**（Admin「系统更新」）也看这一项：`REDIS_URL` **没配**判红并**阻止应用更新**
（推上去的新代码起不来）；配了但此刻连不上只判红提示、不阻止——应用会重连，一次抖动
不该挡住更新。

**其余失败语义**：请求路径不受影响（`publish()` 带 2s 操作超时并吞掉异常——超时用
`asyncio.wait_for` 兜，**不用** redis-py 的 `socket_timeout`：后者在 5.0.x 上会让空闲的
订阅读每 2 秒被判超时，订阅循环跟着重连、重连窗口内的 nudge 直接丢），
本进程的 nudge 不会丢（本地派发在 publish 之前完成且不经过总线），日志里的 URL 会
脱敏 userinfo、密码不落盘。

### 10.1.2 连接级语句 / 锁超时（`statement_timeout` / `lock_timeout`）

**背景**：全进程只有一条 `PgConnection`，写事务（`ensure_transaction()`）在事务全程
持着全局串行锁，所有 API 请求与后台循环都要先拿这把锁。连接级超时是这条链路上唯一
能打断「挂起」的机制——等 `asyncio.Lock` 本身是等不到超时的。没有它，一条挂起的写
事务（长事务、被锁的 DDL、半死连接）会把 API、`/api/healthz` 与全部后台循环一起排住，
单 worker 架构下没有水平规避手段。

**默认值即安全默认**（不配也生效，配了可覆盖，单位毫秒）：

| env 变量 | 对应 `config.py` 字段 | 默认 | 含义 |
|---|---|---|---|
| `LUYUN_PG_STATEMENT_TIMEOUT_MS` | `PG_STATEMENT_TIMEOUT_MS` | `30000`（30s） | 单条语句的最长执行时间 |
| `LUYUN_PG_LOCK_TIMEOUT_MS` | `PG_LOCK_TIMEOUT_MS` | `5000`（5s） | 单条语句等锁的最长时间 |

`0` = 关闭该项、回到 PostgreSQL 的无限等待（只在这两项确实误杀合法查询时才用）。
值必须是毫秒整数：写成 `30s` 这类会**连接失败并在启动时报错**，刻意不静默降级
——静默关掉超时正好回到本票要消掉的那个形态。两项都是**会话级** GUC，在
`db_core/backend/pg.py::connect()` 建连接时通过 asyncpg 的 `server_settings` 下发，
并且会跟着重连一起带上（`ensure_loop()` 复用同一份 `connect_kwargs`，换事件循环重连
后超时不会丢）。

**30s 够不够**：够。测试库造到生产量级（21 万行 `orders`，生产 204,297 行）实测最重
的合法查询约 **0.6s**（180 天区间报表
`db_core/reports.py::aggregate_table_operations`，`EXPLAIN (ANALYZE, BUFFERS)`
590ms，主要成本是一次 10MB 的外部归并排序）；同量级下 `aggregate_sales_trend` 约
0.25s、`get_station_stats` 约 0.13s、`compute_sales_report` 约 0.07s，管理端表浏览的
全表 `COUNT(*)` 约 20ms（应用侧计时 7ms，票面生产参考值 4.3ms）。30s 留了约 50 倍
余量，正常的 30s 超时只会打到真正挂起的语句。

**怎么配**：

```bash
# deploy/env.production（模板 deploy/env.production.example 里就是这两个默认值）
LUYUN_PG_STATEMENT_TIMEOUT_MS=30000
LUYUN_PG_LOCK_TIMEOUT_MS=5000
```

裸机走 `deploy/luyun.service` 的 `EnvironmentFile=`；Docker 走挂载树里
`<LUYUN_HOST_PARENT>/app/deploy/env.production`（由 entrypoint `source` 进应用进程）。
**注意 `deploy/.env.docker` 不参与**：那是 compose 的变量插值文件，不会被注入容器的
应用进程。

**怎么确认生效**：看启动日志

```
🐘 已连接 PostgreSQL: 127.0.0.1:5432/luyun（statement_timeout=30000, lock_timeout=5000）
```

或在应用连接上（`db_core.backend.pg.connect()` 拿到的连接）查：

```sql
SHOW statement_timeout;  -- 期望 30s
SHOW lock_timeout;       -- 期望 5s
```

**踩到超时的表现**：语句被 PG 取消，报 `QueryCanceledError`（statement_timeout）或
`LockNotAvailableError`（lock_timeout）。两者都会让当前事务进入 aborted 并由
`PgCursor.execute()` 的 `asyncpg.PostgresError` 分支立刻回滚、释放串行锁——这正是把
「全站排队」换成「一条语句失败」的地方。此时看 PG 侧：

```sql
SELECT pid, state, wait_event_type, wait_event, now() - query_start AS runtime, query
FROM pg_stat_activity WHERE datname = current_database() ORDER BY runtime DESC;
```

### 10.2 从遗留 SQLite 迁移（推荐）

> **0.5.19 → 0.6.0 的完整升级方案**（含 Docker 形态、切 PG 前置、回滚、排查表）
> 见 [UPGRADE_TO_0_6_0.md](../docs/UPGRADE_TO_0_6_0.md)。该文是历史方案：0.6.x
> 之后 SQLite 已退场，文中的「继续用 SQLite」场景不再适用，只保留迁移路径供参考。

```bash
sudo bash deploy/enable_postgres.sh --dry-run   # 先预览它要做什么
sudo bash deploy/enable_postgres.sh             # 实际执行
```

这一条命令会自动完成：装 PostgreSQL（apt/dnf/yum 自动识别）→ 建库建用户（密码
自动生成）→ 应用 `0001` bootstrap schema → 停应用 → 备份 SQLite → 迁移数据 →
重置序列 → 写 `env.production` → 启动 → 冒烟检查（healthz + orders 行数比对）。
`0002` 起的增量脚本不在这一步应用——切完之后在后台 `/settings` →「系统更新」→
「数据库迁移」里应用。

脚本**幂等**，可重复执行；已完成的步骤会跳过。任何一步失败即中止，且
`data/app.db` 全程只读，所以失败后直接重跑；已切库之后的数据回滚见 10.4 / 10.5。

> 为什么要单独一条 `sudo` 命令，而不是在管理后台点一下？因为装系统包、以
> postgres 身份建库、改 systemd 服务都需要 root，而更新作业
> （`luyun-update.service`）刻意以 `luyun` 用户运行——那是安全设计，不应该为了
> 方便把 root 权限交给 Web 触发的作业。所以切换做成一次显式提权。

### 10.3 手工步骤（脚本不适用时）

脚本覆盖不到的场景（离线环境、已有的外部数据库、非 systemd 部署）按下面手工走。

```bash
# 1) 装 PostgreSQL 16 + client（pg_dump/pg_isready 是备份与预检依赖）
sudo apt-get install -y postgresql-16 postgresql-client-16

# 1b) 装 Redis（必需组件：应用没配 REDIS_URL 起不来，见 10.1.1）
sudo apt-get install -y redis-server        # RHEL/Fedora: sudo dnf install -y redis
sudo systemctl enable --now redis-server    # unit 名也可能是 redis
redis-cli ping                              # 期望 PONG

# 1c) 装 ffmpeg（菜品教学 / 培训实操视频的转码与取时长；缺它上传接口返回 503）
sudo apt-get install -y ffmpeg
ffmpeg -version | head -1

# 2) 建库建用户
sudo -u postgres psql -c "CREATE USER luyun WITH PASSWORD '<强密码>';"
sudo -u postgres psql -c "CREATE DATABASE luyun OWNER luyun;"

# 3) 应用 schema（这一步建表；应用本身不会建表）
psql "postgresql://luyun:<强密码>@127.0.0.1:5432/luyun" \
     -v ON_ERROR_STOP=1 -f migrations/pg/0001_initial_schema.sql

# 4) 停机窗口内搬数据（脚本对源库只读，回滚无损）
sudo systemctl stop luyun
sqlite3 data/app.db ".backup 'backups/pre-pg-migration.db'"
.venv/bin/python scripts/archive/migrate_sqlite_to_postgres.py --dry-run
.venv/bin/python scripts/archive/migrate_sqlite_to_postgres.py --dsn "postgresql://luyun:<强密码>@127.0.0.1:5432/luyun" --apply

# 5) 配置环境变量（deploy/env.production）
#    DATABASE_BACKEND=postgres
#    POSTGRES_DSN=postgresql://luyun:<强密码>@127.0.0.1:5432/luyun
#    REDIS_URL=redis://127.0.0.1:6379/0      # 缺这一项应用启动即失败

# 6) 启动并冒烟：/api/healthz → 后台订单列表 → KDS → admin 表格编辑 → 原密码登录
sudo systemctl start luyun
curl -s localhost:8000/api/healthz
```

`deploy/luyun.service` 已声明 `After=postgresql.service` + `Wants=postgresql.service`
（弱依赖而非 `Requires`：写成强依赖会让没有这个 unit 的机器直接起不来；库在本机
自建还是外部实例都可以）。Redis 同理，单元里补了
`After=redis-server.service redis.service` + `Wants=...`（两个 unit 名都写上，
发行版不同；机器上没有的那个只让 systemd 打一行 warning）。

Docker 形态下 `postgres` 与 `redis` 都随 `docker compose up` 一起起（都不再是
profile 选装），应用容器等两者的 healthcheck 都过了才启动：

```bash
export LUYUN_REDIS_DATA=/opt/luyun/deploy/runtime/redisdata   # 必须绝对路径
docker compose -f deploy/docker-compose.yml --env-file deploy/.env.docker up -d --build
```

容器里的 `REDIS_URL` 由 `deploy/docker-entrypoint.sh` 自动补成服务名
`redis://redis:6379/0`（env.production 里那一项为空时）。裸机 uvicorn 连不到这个
容器（**它没有发布端口**）：要么在宿主机上装 Redis，要么自己给 `redis` 服务加
`ports: ["127.0.0.1:6379:6379"]`。详见 10.1.1。

完整前置条件、冒烟清单与排错见
[`migrations/pg/README.md`](../migrations/pg/README.md)。

### 10.3.1 已有门店的升级

**仍跑在遗留 SQLite 上**：更新预检对非 `postgres` 后端判红（ADR 0089），所以先按
10.2 或 10.3 把数据迁到 PostgreSQL，再走管理后台「系统更新」。迁移脚本对源库只读，
`data/app.db` 原样保留；0.5.19 → 0.6.0 的历史方案见
[UPGRADE_TO_0_6_0.md](../docs/UPGRADE_TO_0_6_0.md)。

**已经跑在 PostgreSQL 上**：先确认 **Redis 已装并在 `deploy/env.production` 里配了
`REDIS_URL`**（10.1.1）——更新预检会把「没配」判红并阻止应用更新，因为推上去的新代码
起不来；Redis 只是此刻连不上则只提示、不阻止。视频功能还要确认门店装了 **ffmpeg**
（10.3 的 1c）：更新作业的 `syncing_deps` 只同步 `requirements.txt` 里的 Python 包，
不会安装系统二进制；缺 ffmpeg 时升级仍会成功，但视频上传返回 503。其余零额外步骤——管理后台 →
「系统更新」→ 上传本机发行包 → 应用更新。升级作业会自动 `pg_dump` 备份、原子切换代码、
保留 `data/`；`syncing_deps` 阶段会装上新声明的依赖。
如果门店机器上还没有 Redis，先按 10.1.1 装好（`deploy/enable_postgres.sh` 的
systemd 形态也会顺手装），再点更新。

### 10.4 备份与恢复

**页面内恢复（推荐，本机回滚快照）**：管理后台 `/settings` →「备份中心」→「备份点 →
本机回滚快照」，点「恢复整库数据」。这条路径会：

1. 先自动生成一份前置快照（同样的 `app.pgdump`，恢复失败可回退）；
2. 断开应用自己的数据库连接，再跑 `pg_restore --clean --if-exists --no-owner --no-acl`；
3. 重建连接并重置所有 identity 序列（避免恢复后新写入撞主键）；
4. 让当前后台会话失效——`auth` 表被一起替换，需要重新登录。

恢复期间服务短暂无法写库（采集会中断一轮），**不要在营业高峰做**。

**手工冷备（`pg_dump`）**：管理后台的「导出备份」（`.luyunbak`）会把业务数据打包成
整库快照（`app.pgdump`），恢复时按成员名走 `pg_restore --clean` 整库覆盖。
同样的命令也可以手工跑（与更新作业的 `backing_up` 阶段、`deploy/backup.sh` 是同一条）：

```bash
mkdir -p backups/manual
pg_dump --format=custom --no-owner --no-acl \
  -f "backups/manual/app-$(date +%Y%m%d_%H%M%S).pgdump" \
  "postgresql://luyun:<密码>@127.0.0.1:5432/luyun"
```

> `.luyunbak` 里同时带着凭据、运行配置、配方数据与两类卫生照片；业务数据
> 是整库快照，所以「业务数据」这一项的恢复粒度是**整库覆盖**，不是逐表合并——
> 导入面板会据此只提供「覆盖恢复」。

**手工恢复（冷备归档、或页面不可用时）**：

```bash
# 快照位置：data/restore_snapshots/<ts>/app.pgdump（本机回滚快照）
#           backups/<ts>/luyun_cold_backup.tar 内的 app.pgdump（冷备）
sudo systemctl stop luyun
pg_restore --clean --if-exists --no-owner --no-acl \
  -d "postgresql://luyun:<密码>@127.0.0.1:5432/luyun" data/restore_snapshots/<ts>/app.pgdump
sudo systemctl start luyun
```

手工路径恢复后如遇主键冲突，说明序列没跟上——按
[`migrations/pg/README.md`](../migrations/pg/README.md) 的 setval 段落重置
（页面内恢复会自动做这一步）。

### 10.5 回滚

- **软件回滚**：在「系统更新」里对更旧的已导入版本再执行一次 Apply Update，
  照旧装回更旧发行包。
- **数据回滚**：只有 PG 快照一条路——本机回滚快照 / `.luyunbak` / 冷备归档里的
  `app.pgdump` 走 `pg_restore`（见 10.4）。**没有「把 `DATABASE_BACKEND` 改回
  `sqlite`」这一招**：SQLite 已退场（ADR 0089），那样改只会让应用启动直接失败。
  `data/app.db` / `data/logs.db` 是历史遗留文件：`app.db` 只剩迁移脚本
  （`scripts/archive/migrate_sqlite_to_postgres.py`）与待退役的备份/导出路径会读。

### 10.6 后台重置数据库密码

后台 `/settings` →「数据库凭据」可以查看当前连接信息并一键重置 PostgreSQL 业务角色的
密码，不需要登录服务器。

它依次做四件事：`ALTER USER`（用当前 DSN，只改自己这个角色）→ 用新密码另建连接
验证 → 把新 DSN 原子写回 `deploy/env.production` → 重启应用让新 DSN 生效。
**任何一步失败都会把密码改回原值**，不会留下「文件写了但库没改」这种下次重启就
连不上库的状态。

| 场景 | 行为 |
| --- | --- |
| 后端不是 `postgres`（代码里仍有这个分支，实际到不了：应用启动就会失败） | 面板只读展示，重置被拒：「当前后端不是 PostgreSQL，无法重置数据库密码」 |
| 连接串里没有密码（本机 trust 认证） | 拒绝重置（无法回滚），面板给出说明 |
| 设了 `LUYUN_POSTGRES_DSN` 环境变量 | 拒绝并提示：它优先于 `deploy/env.production`，写文件不生效 |
| 当前密码短于 16 位 | 面板警示，建议重置为 32 位随机密码 |

**安全约定**：与其它管理接口同一鉴权；重置需**二次输入后台管理员密码**；新密码由
服务端用 `secrets` 生成 32 位 DSN 安全字符（`A–Z a–z 0–9`），**响应里不回显**，
只落 `deploy/env.production`；审计日志只记「谁改了哪个角色」，不记密码。

> 密码在 `deploy/env.production` 里是明文（文件权限 600）。这个文件属于「更新时
> 保留」清单，升级不会覆盖它；Docker 形态下 entrypoint 启动时会 source 它并覆盖
> compose 注入的同名变量，所以改它就等于改了下一次启动用的 DSN。
>
> 前提：镜像里的 `pg_dump` 客户端版本必须 ≥ 服务端（否则更新前备份会失败），见
> `deploy/Dockerfile` 的注释与 `tests/test_docker_compose_contract.py` 的契约测试。
