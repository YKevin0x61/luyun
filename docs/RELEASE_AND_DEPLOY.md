# 发行规范与部署流程

本文是店内部署与发版的**操作规范**（对齐 [ADR 0175](./adr/0175-local-release-bundle-import.md)、`GLOSSARY.md`「部署与更新」）。
ADR 0011（GitHub Release 作为唯一更新源）已被 **ADR 0175** 的本地导入路径**取代**；0.10.0 保留 GitHub 通道仅作一次性桥接，0.10.1 移除。ADR 0010（git checkout + 分拆前端 tar）更早已退役，勿再按旧契约操作。
组件级细节（反代、备份 timer 等）见 [`deploy/README.md`](../deploy/README.md)；发行包附件契约见 [`release-asset-layout.md`](./release-asset-layout.md)。

---

## 1. 总原则


| 原则 | 说明 |
| --- | --- |
| 交付物是**本地构建的发行包** | 发版机 `scripts/build_release.sh` 产出 `release/<version>/`；运行实例**不跟随** branch tip |
| 店内交付物是 **发行包 (Release Bundle)** | 单一归档：应用树 + 预构建 Admin/KDS + 版本清单 + 校验材料；装机与升级同款 |
| 前端**只在发版机构建** | 店内机器**不装 Node**、不跑 `npm` / `uni` / `build_kds.sh` |
| 已装身份以 **版本清单** 为准 | 不以部署目录 git tag / 单独 `APP_VERSION` 作为「已装发行版」权威 |
| 日常升级走管理后台 | `/settings`（系统配置页）→「系统更新」→ 上传本机发行包 → 应用更新；真正干活的是旁路 **更新作业**（systemd oneshot 或 Docker 后台进程） |
| 单机单实例单 worker | 禁止多 uvicorn worker、禁止多机共用同一份 `data/`；Docker 可以是进程外壳，**不是**以镜像 pull 为交付真相 |
| 数据与代码分离 | 切换应用树时保留 `data/`（库、POS 凭据等）；更新前强制备份 |


### 角色与名词

（与 `GLOSSARY.md` 词汇一致）


| 名词 | 谁做 | 含义 |
| --- | --- | --- |
| **发行版 (Release)** | 开发者本地构建 | `config.APP_VERSION` + 本地 git tag + **发行包**；不推远端 |
| **发行包 (Release Bundle)** | 随版本构建 | `release/<version>/luyun-release-bundle-<version>.tar.gz`（+ `SHA256SUMS`） |
| **本机发行包库 (Local Release Store)** | 管理员上传后 | `<部署目录>/data/release_bundles/`；每版含包、校验、导入审计 |
| **版本清单 (Release Manifest)** | 装入部署目录 | 本机已装发行版身份；版本检测以此为准 |
| **运行实例 (Runtime Instance)** | 店内那台机 | 正在跑的单机部署；仅通过更新环境自检才可应用更新 |
| **版本检测 (Version Check)** | 管理员在后台看 | 本机版本清单 vs 本机包库已导入版本 + **更新环境自检**，不改代码 |
| **更新环境自检 (Update Preflight)** | 随版本检测 | 读取本地包/校验/切换/重启条件的红绿灯；本地路径不要求 GitHub 凭据 |
| **应用更新 (Apply Update)** | 管理员在后台点 | 选定本机包库里的版本并发起更新（回滚=再装更旧已导入版本） |
| **更新作业 (Update Job)** | oneshot / Docker 旁路 | 备份 → 读本机包并硬校验 → 旁路解压原子切换 → 条件 pip → 重启 |
| **引导安装 (Bootstrap Install)** | 装机时跑脚本 | 新机器用同款发行包装到「应用进程可启动」（公开仓匿名下载，无 Deploy Key / clone / 强制 PAT） |


---

## 2. 发行规范（开发者）



### 2.1 版本号规则

1. **发版对齐版本**：`config.py` 里的 `APP_VERSION`（裸 semver，如 `0.10.0`）。
2. **Git tag**：建议 `v` + 同号，如 `v0.10.0`。构建脚本去掉一层前导 `v`/`V` 后与 `APP_VERSION` 比对，**必须一致**。tag 只在本地，不 push。
3. **本机已装发行版**：以部署目录中的 **版本清单**（`RELEASE_MANIFEST.json`）为准；与本机包库里该版本声明不一致时，版本检测按异常/非精确状态呈现——**不要**把 git tag 当作已装权威。
4. **只导入正式版本**：预发布版本不进 `release/<version>/` 的正式目录；`<version>` 必须是 `major.minor.patch`。
5. **一次导入 = 一次可回滚点**：回滚 = 对更旧的已导入版本再做一次 Apply Update。数据库迁移不可逆，降级前必须确认。



### 2.2 发版前检查清单

- [ ] 功能在开发机验证通过；相关测试已跑
- [ ] `config.py` 的 `APP_VERSION` 已改成即将发布的版本
- [ ] 工作区干净（无未提交改动）；需要进 Release 的改动已**本地提交**（构建按 `git archive HEAD` 打包，没提交的代码不会进包）
- [ ] 若本次改了 `db_core/schema.py` 的表结构或索引定义：已新增 `migrations/pg/000N_*.sql`
      （**只做加成性变更**：加列带默认值 / 加索引 / 建新表），并且**已提交**。
      发行包按 `git archive HEAD` 打包，没提交的迁移脚本不会进包，PG 门店的面板就看不到它
      （那时面板会显示「本发行包内没有增量迁移脚本」，详见 `migrations/pg/README.md`）
- [ ] 发版机已装 Node/npm（Admin）、以及 KDS 构建所需工具（见 `scripts/build_kds.sh`）
- [ ] 0.10.0 最后一次在线发布才需要 `gh auth status`；纯本地构建不需要 gh / GitHub token



### 2.3 发布步骤

在**干净**仓库根目录：

```bash
# 1) 确认版本已写入 config.py，例如 APP_VERSION = "0.10.1"
# 2) 本地提交（不要 push）
git add -A
git commit -m "feat: ..."

# 3) 本地构建：Admin + KDS → 发行包 + SHA256SUMS + build-info.json
./scripts/build_release.sh

# 4) 产物
ls -lh release/0.10.1/
# release/0.10.1/luyun-release-bundle-0.10.1.tar.gz
# release/0.10.1/SHA256SUMS
```

脚本会：

1. 拒绝 dirty worktree、拒绝 `APP_VERSION` 与 tag 不对齐
2. `admin-web`: `npm ci && npm run build`
3. `./scripts/build_kds.sh`
4. 校验 Admin/KDS 均产出 PWA Service Worker、manifest 与图标
5. `git archive HEAD` 取应用树，覆盖预构建 Admin/KDS，写 `RELEASE_MANIFEST.json`
6. 打出版本化发行包、`SHA256SUMS`、`build-info.json`
7. 不 push、不打 tag、不调用 `gh`

需要打本地 tag 时自行执行（这是可选的「可回滚点」标记，不影响包内容）：

```bash
git tag -a v0.10.1 -m "Release v0.10.1"
```

**0.10.0 的一次性例外：** 把线上实例从旧版本升到 0.10.0 仍走 GitHub 旧通道。那一次用 `scripts/publish_release.sh v0.10.0`（会构建、打 tag、push、`gh release create`）；脚本复用同一套构建库，产物仍在 `release/0.10.0/`。本次完成后不再使用该脚本。

### 2.4 发行包附件契约（必须满足）

详见 [`release-asset-layout.md`](./release-asset-layout.md)。本地导入摘要：


| 文件 | 角色 |
| --- | --- |
| `release/<version>/luyun-release-bundle-<version>.tar.gz` | **发行包**：应用树 + 预构建 Admin/KDS + `RELEASE_MANIFEST.json`；网页导入选它 |
| `release/<version>/SHA256SUMS` | 发行包硬校验 sidecar（必须与包同目录上传；校验失败不得进入可用列表） |
| `release/<version>/build-info.json` | 本机构建记录；不用上传 |
| `install.sh` / `github/` | 仅 0.10.0 最后一次 GitHub 桥接使用；0.10.1 移除 |


- 归档是**目录内容**的 tar.gz（不是外包一层同名文件夹）。  
- 解压后至少存在：`RELEASE_MANIFEST.json`、`admin-web/dist/index.html`、`public/kds/index.html`、`public/kds/assets/`、`requirements.txt`。  
- 新发行包还会包含 Admin/KDS 各自的 `sw.js`、manifest 与 PWA 图标；发版脚本要求它们存在。更新器仍接受不含 PWA 的旧发行包，以保留回滚能力。
- 缺发行包或校验材料时，导入 / Update Job **必须失败**，不得半截装 UI。
- 运行实例**禁止**用「在店内重新 build」代替导入发行包。
- **已退役**：分拆的 `admin-web-dist.tar.gz` / `kds-dist.tar.gz` + git checkout **不再是**店内装机/升级路径（ADR 0010；ADR 0011 的 GitHub 通道现也已被 ADR 0175 取代）。



### 2.5 禁止事项（发版）

- 不把未构建、未校验的 branch tip 当店内可升级目标
- 不把 `admin-web/dist`、`public/kds` 当日常提交进 git 的交付方式（交付走发行包）  
- 不在店内机器上为日常升级执行 `npm run build` / `build_kds.sh`  
- 不把 `GITHUB_RELEASES_TOKEN`（0.10.0 桥接期）、`deploy/env.production`、`data/credentials.enc`、旧 Deploy Key 私钥提交进仓库；本地包库在 `data/` 下，天然不进 Git



### 2.6 发版后通知店内

告知管理员：新版本（如 `0.10.1`）已在发版机构建 → 把 `release/0.10.1/` 下的**版本化包 + SHA256SUMS** 交给管理员 → 登录后台 → `/settings` →「系统更新」→「本机发行包（离线导入）」上传 → 应用更新。

### 2.7 断开 Git 远端（只在线上 0.10.0 确认健康后做）

0.10.0 是最后一次从 GitHub 发布的桥接版本。**先**让线上实例通过旧通道更到
`v0.10.0`，并在「系统更新」页确认版本号、作业 `succeeded`、`/api/healthz` 正常；
**再**在发版机执行下面的命令。顺序不能反：远端删早了，0.10.0 就推不上去。

```bash
# 1) 检查：当前有哪些远端、哪些分支还跟踪 origin
git remote -v
git for-each-ref --format='%(refname:short) %(upstream:short)' refs/heads \
  | awk '$2 ~ /^origin\// {print $1}'

# 2) 先取消所有本地分支对 origin 的 upstream（main / feat/hygiene 等）
git for-each-ref --format='%(refname:short) %(upstream:short)' refs/heads \
  | awk '$2 ~ /^origin\// {print $1}' \
  | while IFS= read -r branch; do git branch --unset-upstream "$branch"; done

# 3) 删除远端配置（只删本地仓库里的 remote；不会删除 GitHub 上的仓库）
git remote remove origin

# 4) 验收：应输出空；git push 应报 "No configured push destination"
git remote -v
git config --get-regexp '^remote\.' || true
git push
```

结果：`git remote -v` 无输出，`git push` 没有可推送的目标；本地 commit、分支、tag
与历史全部保留。**不要**为了「删干净」执行 `git tag -d`、`git branch -D` 或改写历史。
若以后误加了远端，重复第 2、3 步即可，不需要重建仓库。

---



## 3. 店内凭据（一次性准备）

本地构建 + Admin 导入**不需要任何 GitHub 凭据**，也不需要店内 `.git` / Deploy Key。

只有 0.10.0 的一次性在线桥接（以及尚未改造的全新机器 Bootstrap）仍需要访问 GitHub Releases；0.10.1 起日常升级不再访问 GitHub。


| 项 | 用途 | 落盘位置 |
| --- | --- | --- |
| 本机包库目录 | 保存已导入发行包；默认 `<部署目录>/data/release_bundles/` | `RELEASE_LOCAL_STORE_DIR`（可选） |
| **可选**只读 PAT | 仅 0.10.0 桥接期/全新机器 Bootstrap 访问 GitHub；API 限流时提高额度 | `GITHUB_RELEASES_TOKEN`（env）或 `/settings` →「系统更新」→「GitHub 连接」（`data/github_release.enc`） |


本地导入路径不需要 PAT；0.10.0 桥接期若需要 Token，权限收窄到本仓库 Contents/Metadata 只读即可；在管理后台更换后**无需重启**。
示例字段说明见 `deploy/env.production.example`。

若机器上仍留有旧的 `secrets/github_deploy_key` / `GIT_SSH_COMMAND` / PAT，0.10.1 之后可手工清理；本地导入与 Update Job 不依赖它们。

---



## 4. 新机器部署流程（Bootstrap）



### 4.1 目标与边界

**机器前置**（两个外部服务都是**必需**组件，Bootstrap 会做前置检查）：
PostgreSQL（ADR 0089，唯一数据后端）与 **Redis**（ADR 0090，realtime nudge 的跨进程广播）。
本机没有 Redis 时，`scripts/bootstrap_install.sh` 会直接拒绝继续并给出安装命令
（`apt-get install -y redis-server` / `dnf install -y redis`），或在 env 文件里先写好
`REDIS_URL` 指向现成实例；装完还要在 `deploy/env.production` 里配 `REDIS_URL`——
**没配这一项应用启动即失败**。细节见 [`deploy/README.md`](../deploy/README.md) 10.1.1。

**做到**：从选定正式 Release 下载并硬校验**同款发行包**、解压到部署目录、venv + Playwright、版本清单就位、`luyun` + `luyun-update` 单元已 enable（脚本默认不替你 start 主服务，以结束时打印为准）。

> 这一段描述的是 **0.10.0 及以前的 GitHub Bootstrap**。全新机器的离线安装（从本机 U 盘/目录导入）尚未实现，本版只要求已有实例通过 Admin 导入升级；详见 ADR 0175 的「后果」。

**不做**：装 PostgreSQL / Redis 本身（Ubuntu 走 `deploy/enable_postgres.sh` 或 §10.3 手工步骤）、反代 / TLS / 域名、POS 凭据填写、日常冷备 timer 启用、装 Node、Deploy Key、git clone。

### 4.2 一键安装（推荐：`curl | bash`）

公开仓直接下 `install.sh` / 发行包即可，**无需 PAT**。  
**默认安装最新正式 Release**（GitHub `releases/latest`，不含 prerelease）。命令：

```bash
curl -fsSL \
  -L https://github.com/YKevin0x61/luyun/releases/latest/download/install.sh \
  | sudo bash
```

可选：`LUYUN_DEPLOY_DIR`（默认 `/opt/luyun`）；`LUYUN_TAG=vX.Y.Z` 可改为定点版本（或把 URL 里的 `latest` 换成具体 tag）。  
若设置了 `GITHUB_RELEASES_TOKEN`，请用 `sudo -E bash` 把环境变量传给 root。

想再短：写进 `~/.bashrc` 后执行 `luyun-install`（默认最新）或 `luyun-install v0.1.1`：

```bash
luyun-install() {
  local ver="${1:-latest}"
  local path="latest/download"
  [[ "$ver" == "latest" ]] || path="${ver}/download"
  curl -fsSL \
    -L "https://github.com/YKevin0x61/luyun/releases/${path}/install.sh" \
    | sudo bash
}
```

### 4.3 本地已有脚本时

已拿到仓库脚本时可直接：

```bash
./scripts/bootstrap_install.sh \
  --repo YKevin0x61/luyun \
  --tag v0.1.0 \
  --deploy-dir /opt/luyun
```

非 root 时脚本会打印需 `sudo` 安装 systemd 单元的步骤。  
`--deploy-key-file` / `--git-url` 等旧选项已废弃并会直接报错。



### 4.4 引导安装完成后的人工清单

按脚本结束提示逐项做：

1. **编辑** `/opt/luyun/deploy/env.production`
  - 填齐 `LUYUN_CRED_KEY` 等（可用 Fernet 生成，见 env 示例注释）  
  - `GITHUB_RELEASES_TOKEN` 公开仓可留空；`GITHUB_REPO` 一般与代码默认一致  
  - `chmod 600 deploy/env.production`
2. **反代 + TLS**：Caddy（首选）或 Nginx，见 `deploy/README.md` §3；把 `/api`、`/ws` 转到 `127.0.0.1:8000`，Admin 静态指向 `admin-web/dist`。
3. **启动主服务**：
  ```bash
   sudo systemctl start luyun.service
   systemctl status luyun
   curl -s http://127.0.0.1:8000/api/healthz
  ```
4. **首次初始化**：浏览器打开 `/login` 建管理员账号（**初始化只在这里**）；登录后到系统配置页 `/settings` 填 POS 凭据；同一页「系统更新」可做版本检测 / 更新环境自检。
5. **（建议）** 启用每日冷备 timer：`deploy/README.md` 备份章节。



### 4.5 部署验收

- [ ] `systemctl is-active luyun` 为 active  
- [ ] `curl -s http://127.0.0.1:8000/api/system/health` 正常  
- [ ] 经域名可打开管理后台并登录  
- [ ] `/settings`「系统更新」能打开「本机发行包」面板；全新机器仍走 0.10.0 的 GitHub Bootstrap，离线安装留待后续设计
- [ ] KDS `/kds` 可打开  
- [ ] POS 凭据配置后采集循环无鉴权错误（按营业时段）  

---



## 5. 日常升级流程（运行实例）



### 5.1 标准路径（唯一推荐）

```text
发版机：本地提交 → scripts/build_release.sh（产出 release/<version>/ 版本化包 + SHA256SUMS）
        ↓
人工把两个文件交给管理员 → /settings →「系统更新」→「本机发行包（离线导入）」
        ↓
上传 → 服务端硬校验（SHA256 / manifest / 包根 / PWA / 路径安全）
        ↓
版本表出现该版本；管理员点「应用更新」
        ↓
更新环境自检（红绿灯：重启能力、磁盘、进行中作业、脏树等；本地包不要求 GitHub 凭据）
        ↓
仅通过更新环境自检的运行实例可应用更新；自检不通过则隐藏/禁用应用更新（脏树仅可在明确确认丢弃本地改动后继续）
        ↓
确认版本 / commit / SHA256 / 大小 / 当前版本，输入目标版本号
        ↓
若营业高峰：警告，需勾选覆盖后继续
        ↓
Apply Update（Web 只写意图；systemd：`systemctl start --no-block luyun-update`；Docker：后台跑 `scripts/run_update_job.py`）
        ↓
Update Job：备份（来由「更新作业前」）→ 从本机包库读取/硬校验发行包 → 旁路解压并原子切换 → 条件 pip → 应用待执行迁移（ADR 0096）→ 重启（systemd：`luyun`；Docker：`docker.sock` 重启容器）
        ↓
作业进入「已切换、重启中」（`restarting`），**不直接落成功**
        ↓
页面轮询 data/update_job.json；管理后台按就绪口径完成**健康确认**（`succeeded` / `succeeded_but_unhealthy`）
        ↓
（例外才需要）「系统更新」→「数据库迁移」→「应用待执行迁移」
（schema 只在 `migrations/pg/000N` 里改，启动期不改结构）
```

主服务会短暂中断；WebSocket / 采集会随进程重启恢复。宜避开极端高峰；急事可覆盖警告。

**「更新成功」是两个事实**（ADR 0082）：作业只负责「已切换发行包并发出重启」；
重启后的健康确认由管理后台完成——数据库已连接、迁移已完成、关键表可读，且
当前进程的启动标识晚于本次重启请求。两者都满足才落 `succeeded`；宽限期内未就绪
则落 `succeeded_but_unhealthy`（页面显示「已切换到新版本，但服务未恢复健康」，
保留回退点与日志，提供查看日志 / 重新检测 / 回到上一版本三条出路）。健康确认
失败不会自动重试，也不会自动回滚。

**数据库 schema 变更（升级里自动的一步，ADR 0096）**：应用按设计**不在启动期改结构**
（结构变更要可追溯，见 `db_core/connection.py::_connect_postgres` 的说明），DDL 只在
`migrations/pg/000N_*.sql` 里，所以更新作业在 `installing`（已切到新树）之后、
`restarting` 之前有一个 `applying_migrations` 阶段：迁移 SQL 随发行包下发，
「先迁移再更新」在物理上不成立，而迁移在重启前做完就不存在「新代码跑旧结构」的窗口。

- 有等待应用的脚本：一次更新即完成，重启后的健康确认直接通过（就绪口径里的
  「迁移已完成」= 待应用条数为 0）。
- 没有待应用的脚本：该阶段跳过，作业照常重启。
- 迁移失败：作业失败并按既有机制回滚代码树（`restore_previous_tree`），原因写在
  `data/update_job.log` 与作业 `error` 里。加成性迁移（加列 / 加索引 / 建表）允许
  部分应用，重跑幂等——代码回滚不带回滚已应用的 DDL。

手工「数据库迁移」入口保留作**兜底**（`/api/db-migrations`）。有一处需要它：作业进程跑的
是**当前已装版本**的代码，所以「升级到第一个带 `applying_migrations` 的发行包」那一次仍由
旧作业执行（它还不知道这个阶段），待应用迁移要手工点一下——趁页面还在 `restarting` 的健康
确认宽限期（180 秒）内点完，仍会落 `succeeded`；错过宽限期会落 `succeeded_but_unhealthy`
（页面保留日志与回退点，补应用迁移即可用）。此后每次升级都由作业在重启前自动应用。
回退到不含迁移入口的旧发行包时，该阶段跳过并把这件事写进作业日志。

版本检测会把待应用条数直接显示在版本状态卡上（状态灯转黄），应用记录写在库里的
`schema_migrations`，随时能看出当前到哪一版。该阶段用**新树自己的**解释器与代码执行
（作业进程跑的是旧树代码），细节见 `migrations/pg/README.md`。

**Docker / 1Panel（进程外壳）：** 用 `deploy/docker-compose.yml` / `./scripts/docker_up.sh`。  
必须绑定挂载**直播应用目录的父目录**（默认 `deploy/runtime` → `/srv/luyun`，直播树 `/srv/luyun/app`），并挂载 `/var/run/docker.sock`；设置 `LUYUN_DEPLOY_MODE=docker`、`LUYUN_DOCKER_CONTAINER=<容器名>`（与 `container_name` 一致）。详见 `deploy/README.md` §1.1。**不要求**挂载 `.git`；交付仍是发行包，不是 `docker pull` 镜像。

### 5.2 更新环境自检（Update Preflight）

版本检测会给出能否应用更新的只读结论（红/绿灯），例如：

- 本机发行包库可读、目标版本目录完整、`SHA256SUMS` 与包匹配（本地应用**不要求** GitHub 凭据/网络）
- 具备重启能力（systemd 路径，或 Docker 模式下的 socket + 容器名）  
- 无进行中的更新作业  
- 部署树默认须干净；脏树默认红灯，仅管理员明确确认丢弃本地改动后方可 Apply  
- 业务库（PostgreSQL）可访问；**Redis 已配置**——`REDIS_URL` 没配是**硬门禁**（推上去的
  新代码起不来，见 ADR 0090），配了但此刻探测不通只红灯提示、不拦（应用会退避重连）

未通过更新环境自检的机器（典型：开发机 checkout）上，界面隐藏或禁用应用更新。

### 5.3 Update Job 阶段

阶段名对 Admin 轮询稳定（ADR 0011）：


| 阶段 | 含义 |
| --- | --- |
| `queued` | 已记录意图，oneshot / Docker 旁路作业待跑或刚启动 |
| `backing_up` | **强制备份**；失败则**不**改动线上应用树 |
| `fetching_bundle` | 本地来源：从本机包库取 `luyun-release-bundle-<version>.tar.gz` + `SHA256SUMS` 并硬校验（0.10.0 旧通道才是下载） |
| `installing` | 旁路解压、保留上一版目录后原子切换；不覆盖店内 `data/` / 凭据 |
| `syncing_deps` | 仅当版本清单 `requirements_fingerprint` 变化时 pip；否则跳过 |
| `applying_migrations` | 用**新树自己的**入口应用待执行迁移（`scripts/apply_db_migrations.py`，ADR 0096）；没有待应用项时跳过，失败则作业失败并回滚代码树 |
| `restarting` | systemd：`systemctl restart luyun`；Docker：Engine API restart 容器。语义是「已切换发行包、正在重启，等待健康确认」 |
| `succeeded` / `succeeded_but_unhealthy` / `failed` | 终态。`succeeded` = 切换 + 重启后健康确认通过；`succeeded_but_unhealthy` = 已切换但服务未恢复健康（保留回退点与日志）；失败且已离开旧树时切回上一版目录并尽量拉起主服务，`error` 含日志指针 |


并发：已有进行中的作业时，新的 Apply 会被拒绝。  
终止：Admin「终止更新」→ `POST /api/release-update/job/cancel`（写取消标志并 stop oneshot/pid；协作取消在已切树后会回滚；若进程已僵死则强制标 `failed`）。  
进度：`GET /api/release-update/job` 附带 `log_tail`（含 pip 实时输出），每次轮询都会顺带完成一次健康确认。  
手动重检：`POST /api/release-update/job/health-check`。  
更新历史：`GET /api/release-update/history`，逐条记录目标版本、更新前版本、结果（成功 / 失败 / 取消 / 已切换但未健康）、是否回滚、耗时与日志位置，落在业务库之外的旁路 JSON `data/update_history.json`（默认保留 30 条）；上一次失败会在更新环境自检里作为提示出现，只展示不阻塞。  
排障：`data/update_job.json`、`data/update_job.log`、`data/update_history.json`；systemd 另看 `journalctl -u luyun-update`。

### 5.4 回滚


| 类型 | 做法 |
| --- | --- |
| **版本回滚** | 「系统更新」对本机包库里更旧的已导入版本再 Apply Update 一次（重新使用该版发行包）。作业未健康时页面直接提供「回到上一版本」入口，只是预填 `previous_ref`，仍走同一套预检与应用更新流程。数据库迁移不可逆：降级前必须确认没有依赖新 schema 的数据 |
| **数据回滚** | 「备份中心 → 恢复」选一个本机回滚快照或导出备份（覆盖导入会先自动建一份来由「回滚前」/「覆盖导入前」的前置快照）；手工路径是把归档内的 `app.pgdump` 走 `pg_restore`、凭据文件覆盖回 `data/`（见 `deploy/backup.sh` 与 `deploy/README.md` §10.4）。没有「把后端改回 sqlite」这种回滚 |
| **服务起不来时的回滚** | 页面打不开就没有「回到上一版本」可点：先按 §5.7 把主服务救起来（`reset-failed` + 判因），确实要退回旧版本再按 §5.7 在 SSH 上换回 `<deploy>.prev` |




### 5.5 旧版 git 店面的迁移（无长期双轨）

若运行实例仍是 ADR 0010 时代的 **git checkout + 分拆前端资产** 布局：

- **下一次成功的 Apply Update**（新发行包作业）会写入 **版本清单**，此后版本检测以清单为已装权威。  
- **没有**长期「git Apply 与发行包 Apply 双轨并存」；迁移切口就是这一次成功的应用更新。  
- 迁移后不再需要 Deploy Key / 店内 `.git` 参与升级；Docker 进程外壳仍需要 socket + 容器名以便重启。

### 5.6 禁止的「升级」方式

- SSH 上生产机 `git pull` 主分支后当升级  
- 在生产机 `npm ci && npm run build` / `build_kds.sh`  
- 手工改生产机代码、不构建不导入，却指望后台 Version Check 识别为新版本
- 指望以 `docker pull` 镜像作为本产品的标准升级路径  

应急 SSH 仅用于 Admin 不可用时的排障；恢复后仍应回到发行包 +「系统更新」。

### 5.7 更新后服务起不来（故障处理）

现象：Apply Update 之后 `/settings` 整页打不开、`curl 127.0.0.1:8000/api/healthz` 无响应，
`systemctl status luyun` 显示 `failed`。作业状态可能一直停在 `restarting`——健康确认由
页面轮询 `/api/release-update/job` 时顺带完成，主服务没起来就没人做这一步；上一版应用树
仍在 `<deploy>.prev`（`<deploy>` 就是部署根目录，Docker 形态是 `deploy/runtime/app`）。

最典型的病根是**新版本起不来**：门店没配 `REDIS_URL` 时 `main._require_startup_config()`
会在 lifespan 直接抛错（ADR 0090 的硬前置），`Restart=always` + `RestartSec=5` 每 5 秒重试，
`StartLimitIntervalSec=60` + `StartLimitBurst=5` 用尽后 unit 进 `failed`（`start-limit-hit`）。
**此后 `systemctl start` / `restart` 都会被拒绝**，必须先清掉失败计数：

```bash
sudo systemctl reset-failed luyun.service
sudo systemctl start luyun.service      # 只有 reset-failed 之后才会被接受
```

顺序建议——先判因，再决定要不要回退版本：

1. **看原因**：`journalctl -u luyun -n 100 --no-pager`；作业侧看
   `cat <deploy>/data/update_job.json`、`journalctl -u luyun-update -n 100 --no-pager`、
   `<deploy>/data/update_job.log`。
2. **环境/配置类**（缺 `REDIS_URL`、`POSTGRES_DSN` 写错、Redis 没起、`deploy/env.production`
   被改坏）：**先修配置，不要回退版本**——回退只是把同一个坑推到下一次更新。改完执行上面两条
   命令；服务起来后回 `/settings` →「系统更新」，「更新成功」的第二半（健康确认）会自己走完，
   状态从 `restarting` 收敛到 `succeeded`。
3. **发行包/代码类**（日志是 import 错误、新版本自身缺依赖等）：回退版本。页面能打开就点页面上的
   「回到上一版本」（§5.4）；页面打不开就按下面换回旧树。
4. **换回旧树后页面会再报一次「已切换但未健康」**：健康确认比对的是本次更新的 `target_tag`
   （在 `<deploy>/data/update_job.json` 里），而实际跑的是旧版本，属预期，不是新故障；更新历史
   里这一条也会记为 `succeeded_but_unhealthy`。

**在 SSH 上换回 `<deploy>.prev`**（仅当页面打不开、且 `<deploy>.prev` 还在时用）：

```bash
DEPLOY=/opt/luyun                  # 实际部署目录；Docker 形态是 deploy/runtime/app
ls -d "$DEPLOY.prev"               # 不在了就只能等 Admin 起来后走「回到上一版本」
sudo systemctl stop luyun
sudo mv "$DEPLOY" "$DEPLOY.broken" # .broken 若已存在，先自行改名/清理
sudo mv "$DEPLOY.prev" "$DEPLOY"
# 店内状态与运行环境不在 .prev 里（作业激活新树时已删掉），必须从破损树搬回来：
#   data（凭据/采集状态/作业状态）、.venv（unit 的 ExecStart 指向它）、secrets、
#   .env、deploy/env.production
for p in data .venv venv secrets .env deploy/env.production; do
  [ -e "$DEPLOY.broken/$p" ] && sudo mv -T "$DEPLOY.broken/$p" "$DEPLOY/$p"
done
sudo systemctl reset-failed luyun.service
sudo systemctl start luyun.service
```

这套顺序与作业自身的回滚一致（`ReleaseBundleInstallAdapter.restore_previous_tree()`：
先 `_carry_preserved` 搬上面那几项、再两次 `rename`）。**漏搬 `data/` 会丢凭据与采集状态，
漏搬 `.venv` 则 unit 的 `ExecStart` 指不到解释器。** 破损树留在 `<deploy>.broken` 里供事后取证，
确认无碍后自行删除；下一次 Apply Update 会重新产生 `<deploy>.prev`。

**Docker 形态没有 systemd 单元**（也就没有 `reset-failed` 这一步）：失败重启由 Docker
restart policy 决定，排查用
`docker compose -f deploy/docker-compose.yml --env-file deploy/.env.docker logs -f`，
改好 `deploy/runtime/app/deploy/env.production` 后 `./scripts/docker_up.sh`。要换树，
上面的搬移命令同样适用（把 `$DEPLOY` 换成 `deploy/runtime/app`），只是先 `docker compose … stop`
停容器、再动树，且整段没有 `systemctl` 步骤。

> 「更新后起不来」不会自动回滚（ADR 0082 的双事实口径）：作业只切发行包并请求重启，
> 健康确认与回退都由人决定。带时限的自动回滚是未采纳的后续选项，别指望它。

---



## 6. 端到端对照表


| 场景 | 入口 | 产出 |
| --- | --- | --- |
| 发新版本 | 发版机 `scripts/build_release.sh` | `release/<version>/`：版本化发行包 + `SHA256SUMS` + `build-info.json` |
| 上传版本 | `/settings` →「系统更新」→「本机发行包（离线导入）」 | 包进入本机包库，出现在版本表；不立即安装 |
| 新机器（0.10.0 桥接） | `curl …/install.sh \| sudo -E bash` + 人工反代/env/POS | 可启动的运行实例（版本清单已落盘）；离线安装待后续设计 |
| 店内升级/软件回滚 | `/settings` →「系统更新」→ 选择已导入版本 → 应用 | Update Job 切到目标发行版；重启后由管理后台完成健康确认 |
| 看进度/失败 | 同页轮询；或 `data/update_job.*` / `journalctl -u luyun-update` | 阶段与错误信息；最近若干次结果见「更新历史」 |
| 数据回滚 | `/settings` →「备份中心」→ 恢复 | 先建前置快照，再按内容类别恢复 |
| 日常数据冷备 | `deploy/backup.sh` 或 backup timer | `backups/<timestamp>/luyun_cold_backup.tar` + `backups/cold_backup_status.json` |

> 备份点保留份数在「备份中心 → 保留与清理」配置：本机回滚快照默认 5（上限 20）、
> 导出备份的本机副本默认 5（上限 20）、冷备默认 14（上限 90）。本机回滚快照与冷备
> 不能同时设为 1；更新作业前的本机回滚快照与最近一份永不自动清理；保存前会先展示
> 「将删除哪些备份点」的预览，预览与实际删除一致。


---



## 7. 相关文件索引


| 路径 | 用途 |
| --- | --- |
| `docs/adr/0175-local-release-bundle-import.md` | **现行**架构决策（本地构建 + Admin 导入） |
| `docs/adr/0011-release-bundle-update.md` | 已被 0175 取代：GitHub 唯一来源；保留为发行包内核的历史契约 |
| `docs/adr/0010-github-release-update-job.md` | 已取代：旧 git + 分拆前端资产决策（仅历史） |
| `docs/release-asset-layout.md` | 本地发行包布局、导入校验与旧通道对照契约 |
| `deploy/README.md` | 反代、备份、手工对照、约束 |
| `deploy/env.production.example` | 生产环境变量模板（含本机包库配置；GitHub 凭据仅桥接期） |
| `deploy/luyun.service` / `luyun-update.service` | 主服务 / 更新作业 |
| `scripts/build_release.sh` | **本地构建**（发行包 + 校验 + build-info；不 push/tag/gh） |
| `scripts/release_build_lib.sh` | 本地构建与 0.10.0 桥接共用的构建/打包逻辑 |
| `scripts/publish_release.sh` | 仅 0.10.0 最后一次 GitHub 发布；之后退役 |
| `scripts/curl_install.sh` / Release `install.sh` | `curl\|bash` 一键入口 |
| `scripts/bootstrap_install.sh` | 引导安装本体 |
| `scripts/run_update_job.py` | Update Job 执行体 |
| `api/release_update.py` / `services/release_update/` | 版本检测 · 更新环境自检 · 应用更新 · 作业状态 |


---



## 8. 快速命令备忘

```bash
# —— 开发机发版 ——
git add -A && git commit -m "feat: ..."
./scripts/build_release.sh
ls -lh release/0.10.1/
git tag -a v0.10.1 -m "Release v0.10.1"   # 可选，仅本地

# —— 0.10.0 最后一次在线桥接（仅一次）——
./scripts/publish_release.sh --dry-run v0.10.0
./scripts/publish_release.sh v0.10.0

# —— 新机器（一键，默认最新正式版；公开仓无需 PAT）——
curl -fsSL \
  -L https://github.com/YKevin0x61/luyun/releases/latest/download/install.sh \
  | sudo bash
sudo systemctl start luyun

# —— 新机器（Docker 进程外壳）——
cp deploy/.env.docker.example deploy/.env.docker
./scripts/docker_up.sh

# —— 店内升级 ——
# 浏览器: https://<域名>/settings → 系统更新 → 本机发行包（离线导入）
#   上传 release/<version>/luyun-release-bundle-<version>.tar.gz + SHA256SUMS

# —— 排障 ——
journalctl -u luyun -n 100 --no-pager
journalctl -u luyun-update -n 100 --no-pager
cat /opt/luyun/data/update_job.json
# 更新后起不来：重置失败计数是 start/restart 生效的前提（见 §5.7）
sudo systemctl reset-failed luyun.service
sudo systemctl start luyun.service
# Docker:
# docker compose -f deploy/docker-compose.yml --env-file deploy/.env.docker logs -f
```
