# 发行包布局与导入契约

本文件是**本机构建 → Admin 网页导入**的发行包契约（ADR 0175）。店内运行实例不构建 Admin SPA / KDS，只导入发版机产出的包。

> **历史说明。** ADR 0011 的 GitHub Release 资产布局（`luyun-release-bundle.tar.gz` + `SHA256SUMS` + `install.sh`）只剩 0.10.0 的一次性在线桥接用途；0.10.1 起移除 GitHub 更新通道。全新机器的离线安装不在本契约范围内。

## 1. 本地产物布局

发版机在**干净工作区**执行 `scripts/build_release.sh`，输出：

```text
release/<version>/
├── luyun-release-bundle-<version>.tar.gz   # 网页导入选这个
├── SHA256SUMS                              # 与包同目录，网页导入选这个
├── build-info.json                         # 本机构建记录，不用上传
└── github/                                 # 仅 0.10.0 最后一次 GitHub 发布用
    ├── luyun-release-bundle.tar.gz         # 旧通道只认无版本资产名
    └── SHA256SUMS
```

- `<version>` 是裸 semver（如 `0.10.0`），必须与 `config.py` 的 `APP_VERSION` 一致。
- 本地 git tag 建议 `v<version>`；构建不要求 tag 已存在，但 `RELEASE_MANIFEST.json` 的 `commit` 必须等于当前 `HEAD`。
- `release/` 已被 `.gitignore` 忽略，发行包不进 Git 历史。

## 2. 归档格式

`luyun-release-bundle-<version>.tar.gz` 是 **tar.gz of directory contents**，不是再套一层同名目录。

导入器解压后要求包根目录至少存在：

| 路径 | 用途 |
| --- | --- |
| `RELEASE_MANIFEST.json` | 已装身份与版本校验 |
| `admin-web/dist/index.html` | 预构建 Admin SPA |
| `admin-web/dist/sw.js` + `admin-web/dist/pwa/manifests/*.webmanifest` | Admin PWA |
| `public/kds/index.html` | 预构建 KDS |
| `public/kds/assets/` | KDS 构建资产（目录内至少一个文件） |
| `public/kds/sw.js` + `public/kds/manifest.webmanifest` | KDS PWA |
| `requirements.txt` | 条件 pip 的 fingerprint 来源 |

- 拒绝符号链接、硬链接、字符/块设备、FIFO 等特殊成员。
- 拒绝 `../`、绝对路径、驱动器前缀等逃逸路径。
- 拒绝外包一层顶层目录（必需文件不在包根即失败）。
- 默认上传上限 512 MiB、解压后上限 2 GiB、文件数上限 50000，均可由 `RELEASE_LOCAL_*` 配置调整。

## 3. 文件命名

| 文件 | 强制命名 |
| --- | --- |
| 发行包 | `luyun-release-bundle-<major>.<minor>.<patch>.tar.gz` |
| 校验文件 | `SHA256SUMS`（不能改名） |

浏览器上传时只保留 basename；文件名不符合上表直接 415，不进入校验阶段。

## 4. `RELEASE_MANIFEST.json`

内嵌在包根，导入器按以下字段硬校验：

| 字段 | 要求 |
| --- | --- |
| `schema_version` | 整数，当前必须为 `1` |
| `tag` | 必须等于 `v<version>`（version 取自文件名） |
| `app_version` | 必须等于文件名里的 `<version>` |
| `commit` | 40 位十六进制 commit SHA |
| `requirements_fingerprint` | `sha256:<64 位十六进制>`，由 `requirements.txt` 计算 |
| `artifacts.bundle` | 固定 `luyun-release-bundle.tar.gz` |
| `artifacts.checksums` | 固定 `SHA256SUMS` |

构建脚本生成的示例：

```json
{
  "schema_version": 1,
  "tag": "v0.10.0",
  "app_version": "0.10.0",
  "commit": "<40-hex>",
  "requirements_fingerprint": "sha256:<64-hex>",
  "artifacts": {
    "bundle": "luyun-release-bundle.tar.gz",
    "checksums": "SHA256SUMS"
  }
}
```

`artifacts.bundle` 保持无版本名是**有意的**：manifest 是「已装身份」，不是本机文件名；本机包名由 `luyun-release-bundle-<version>.tar.gz` 表达。

## 5. `SHA256SUMS`

必须包含**版本化包名**的 SHA-256，采用 `sha256sum` 两空格格式：

```text
<64-hex>  luyun-release-bundle-<version>.tar.gz
```

导入器只查这一条。缺条目、格式错误或 digest 不匹配都拒绝，不进入「可用版本」列表。

## 6. 导入后的本机布局

默认根目录 `<部署目录>/data/release_bundles/`，可用 `RELEASE_LOCAL_STORE_DIR` 覆盖（相对路径按部署目录解析）：

```text
data/release_bundles/
├── .import-<随机>/                 # 上传暂存，成功或失败后清理
└── <version>/
    ├── luyun-release-bundle-<version>.tar.gz
    ├── SHA256SUMS
    └── import-meta.json            # 上传审计：上传人、时间、原文件名、sha256、size
```

- 上传成功只代表「已登记」，不会自动切换代码。
- 重复版本默认 409；要重新导入同一个版本，先删除旧目录（当前版本与作业目标不可删）。
- 保留策略默认最近 5 个有效版本；当前运行版本和进行中作业目标受保护。损坏目录以 `valid=false` 展示，不会自动删。

## 7. 生产与消费

### 生产者

```bash
# 1) 改 config.py 的 APP_VERSION，本地提交
# 2) 干净工作区下构建
./scripts/build_release.sh

# 强制重建同版本目录（会先替换 release/<version>/）
./scripts/build_release.sh --force
```

`build_release.sh` 没有 dry-run：它先做工作区/版本对齐检查，不通过就直接退出，通过才构建。`publish_release.sh --dry-run` 只保留给 0.10.0 的最后一次在线发布。

### 消费者（Admin 导入 + Update Job）

1. 登录管理端 → `/settings` →「系统更新」→「本机发行包（离线导入）」。
2. 选择 `release/<version>/luyun-release-bundle-<version>.tar.gz` 与同目录 `SHA256SUMS`。
3. 上传后由服务端做第 2–5 节的全部校验，通过才出现在版本表。
4. 管理员点「应用更新」，确认版本/commit/SHA256/大小/当前版本，输入目标版本号。
5. Update Job 从本机包库读取并再次校验，强制备份后旁路解压、原子切换、条件 pip、应用迁移、重启。
6. 重启后由管理后台完成健康确认；失败按更新前备份与 `.prev` 目录处置。

**禁止**在运行实例上执行 `npm` / `uni` / `build_kds.sh` 来代替导入；运行实例不需要 Node。

## 8. 包内绝不含

- 店内可写数据（`data/`）
- 凭据 / 密钥（`secrets/`、`.env`、`deploy/env.production`、`credentials.enc`、`.cred_key`）
- Playwright 浏览器二进制（`ms-playwright/` 等）
- 前端 `node_modules/`、`unpackage/`、`.venv/` 等构建缓存

更新作业切换应用树时会保留 live 树的 `data/`、`.venv/`、`secrets/` 与 env，不拿包内内容覆盖。

## 9. 数据库迁移随包走

包由 `git archive HEAD` 生成，所以 `migrations/pg/*.sql` **只有已提交**才会进包。新增/修改表结构时必须在同一版本提交 `000N_*.sql`（只做加成性变更）；`0001` 带 `luyun:bootstrap-only` 标记，永远不进待应用清单。详见 `migrations/pg/README.md`。

## 10. 与旧 GitHub 资产的关系

0.10.0 仍会在 `release/<version>/github/` 生成旧通道需要的无版本名副本，并通过 `scripts/publish_release.sh` 发布一次。这是**过渡桥接**，不是新的发版路径；0.10.1 删除 GitHub adapter 后，本节与 `github/` 目录一起移除。
