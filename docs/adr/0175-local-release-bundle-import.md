# 发行包改由本地构建并从 Admin 导入

2026-12-13。ADR 0011 把 **GitHub Release** 定为唯一的店内安装/升级来源：发版机 push tag、`gh release create`，店内机器从 GitHub 下载发行包。这个模型要求每次升级都能访问 GitHub、要维护远端仓库与 Release 凭据，也把「发一个内部版本」绑到了公共托管平台上。

本决策把**发行包的生产与交付**搬回本机：开发者用同一个仓库本地构建 `release/<version>/`，管理员在「系统设置 → 系统更新 → 本机发行包」上传该包，校验通过后列入本机可用版本，再手动应用。Git 仓库只保留本地历史，不配置任何远端；构建脚本不 push、不 tag、不调用 `gh`。

## 决策

1. **本地构建是正式路径。** `scripts/build_release.sh` 只做构建与打包，输出到仓库根 `release/<version>/`：
   - `luyun-release-bundle-<version>.tar.gz`：网页导入选的发行包；
   - `SHA256SUMS`：与包同目录的硬校验 sidecar；
   - `build-info.json`：本机构建记录（commit、大小、sha256、构建时间）。
   
   包内仍是**目录内容**的 tar.gz，不是再套一层目录；`RELEASE_MANIFEST.json` 的 `tag` / `app_version` / `commit` 契约保持不变。

2. **构建逻辑只有一套。** `scripts/release_build_lib.sh` 承载 Admin/KDS 构建、`git archive HEAD` 取树、覆盖构建产物、写 manifest、生成 checksums。`scripts/build_release.sh` 与过渡期的 `scripts/publish_release.sh` 都调用它，避免本地包与 GitHub 资产漂移。`publish_release.sh` 只在 0.10.0 的最后一次在线发布中使用，之后退役。

3. **网页导入是「上传 + 校验 + 登记」，不是「上传即安装」。** 新端点：
   - `GET /api/release-update/local/releases`：列出本机版本、当前版本、保留策略；
   - `POST /api/release-update/local/releases/import`：multipart 上传包 + `SHA256SUMS`；
   - `POST /api/release-update/local/releases/apply`：记录更新意图并拉起既有 Update Job；
   - `DELETE /api/release-update/local/releases/{version}`：删除非当前、非作业目标版本。
   
   管理员必须再点一次「应用更新」并输入目标版本号才真正切换代码。

4. **本机包库是文件系统，不新增数据库表。** 默认 `<部署目录>/data/release_bundles/`，可用 `RELEASE_LOCAL_STORE_DIR` 覆盖。每个版本目录含包、`SHA256SUMS`、`import-meta.json`（上传人、时间、原文件名、sha256、大小）。版本列表靠扫描目录；损坏目录以 `valid=false` 展示，不参与保留计数，也不自动删除。

5. **硬校验失败即拒绝，不降级。** 只接受文件名 `luyun-release-bundle-<major>.<minor>.<patch>.tar.gz` 与 `SHA256SUMS`；必须通过 SHA-256、manifest 的 tag/app_version/commit/fingerprint、包根必需文件、PWA 文件的检查。拒绝符号链接/硬链接/特殊文件、路径逃逸、外包一层顶层目录、超出上传/解压大小或文件数上限的包。

6. **保留策略。** 默认保留最近 5 个成功导入版本（`RELEASE_LOCAL_KEEP_VERSIONS`）；当前运行版本与进行中作业的目标永不自动删除。旧版本包可重新应用，作为软件回滚路径；数据库迁移仍不可逆，降级时页面必须警告。

7. **权限。** 本系统只有一个管理员账号（`admin_user` id=1），所以沿用 `require_session`：必须登录管理端会话或超管 App access。员工身份与 KDS token 不能导入/应用/删除发行包。

8. **过渡安排。** 0.10.0 同时保留 GitHub 更新通道，用于把线上实例从旧版本升到 0.10.0——这是最后一次在线发布。0.10.1 删除 GitHub API/adapter/PAT UI 与相关配置，只保留本机导入。删除远端 Git 仓库配置与删除 GitHub 更新代码是两个独立动作：前者在线上确认 0.10.0 健康后执行，后者随 0.10.1 发布执行。

## 没有采用的方案

- **只写操作手册，不改代码**：现有更新页只认 GitHub Releases，Update Job 只从 GitHub 下载，无法完成「网页导入」验收。
- **上传即安装**：上传只是把包放进本机库；立即切换会让一次误传直接改生产代码，且没有「先校验、再选择何时应用」的窗口。
- **把包塞进数据库**：发行包是几十 MB 的二进制，放进 PostgreSQL 会增加备份体积与恢复时间，且与「备份只含业务数据」的边界冲突。
- **继续要求远端 Git**：与「仓库只做本地管理、`git push` 无目标」直接冲突。
- **在店内机器重新构建**：店内不装 Node，且构建产物必须与发版机一致；重新构建会引入不可复现的差异。

## 后果

- 发版机不再需要 `gh` / GitHub token 才能发一个内部版本；本地提交后直接构建即可。
- 管理员多一步「上传 + 应用」，换来不依赖外网、可按版本保留与回滚的本机包库。
- 构建脚本仍要求**干净工作区**：包来自 `git archive HEAD`，未提交的代码不会进包。改完必须先本地提交，再构建。
- 新机器 Bootstrap 仍暂时从 GitHub Release 取包；本决策不包含全新机器的离线安装，后续另行设计（例如把发行包与安装脚本一起拷入 U 盘/内网文件服务器）。
- ADR 0011 的「GitHub Release 是唯一来源」被本决策取代；其「单一发行包 + manifest + checksums + 旁路 Update Job」的交付内核继续有效。
