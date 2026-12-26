# 开源发布与持续更新指南

本文档把「从本机源码 → 公开 GitHub 仓库 → 首个 Release → 后续更新」的步骤铺好。带 `<owner>` 的占位符替换为你的 GitHub 用户名或组织名即可。

## 1. 发布前自检

在本仓库根目录（开源源码目录）执行：

```bat
python -m compileall -q app
python tests/test_basic.py
```

确认：

- 没有 `cache/`、`exports/`、`gucia_map/`、`app/build/`、`app/dist/`、`dist/`、`__pycache__/` 被提交（已在 `.gitignore` 忽略）。
- 没有本机路径、用户名、邮箱、账号等隐私内容。
- `app/version.py` 的 `APP_VERSION` / `RELEASE_DATE` 与 `CHANGELOG.md` 顶部版本一致；`GAME_VERSION` / `GAME_PATCH` 与当前适配游戏一致。
- 设计初衷段落（`app/gui.py`、`README.md`、`docs/README.md`、`docs/使用教程.md`、`app/make_tutorial_html.py`）逐字一致；`tests/test_basic.py` 会检查。
- 若要同步发布加密桌面版（个人/私下分发，不进入开源仓库），另行构建和部署；请不要把 `sec_pack/`、加密 payload 或私钥提交到公开仓库。

## 2. 创建 GitHub 仓库

仓库名建议使用 ASCII 短名（页面描述与 README 用中文）：

- 仓库名：`silver-palace-collectible-tool`（或 `silver-palace-tracker`，保持唯一即可）
- 描述（About）：
  `《白银之城》收集状态只读导出与悬浮地图工具（Gucia Library 配套，Windows）`
- 官网（Website，可选）：留空或填 Gucia Library 地址 `https://gucia-library.pages.dev`
- Topics：`silver-palace`、`gucia-library`、`collectibles`、`game-tool`、`windows`、`python`、`tkinter`、`opencv`、`read-only`
- 可见性：Public
- 初始化：**不要**勾选自动生成 README / .gitignore / LICENSE（本目录已有完整文件）

本地初始化并首次提交（提交身份请用你的 GitHub 名称与 noreply 邮箱，避免暴露私人邮箱）。本目录已完成 `git init -b main` 与 `git add .`（尚未提交），只需：

```bat
cd /d 你的仓库目录
git config user.name "日向可一"
git config user.email "你的 GitHub noreply 邮箱"
git status
git commit -m "chore: initial open-source release v1.0.0"
git remote add origin https://github.com/<owner>/silver-palace-collectible-tool.git
git push -u origin main
```

如果从一份未初始化的干净副本开始，先执行 `git init -b main` 与 `git add .` 再继续上面步骤。

> `.gitignore` 会忽略 `*.exe`、`dist/`、`app/build/`、`cache/`、`exports/`、`gucia_map/` 等，仓库只提交源码、文档、测试与工作流；exe 通过 Releases 分发。

## 3. GitHub 仓库设置清单

在仓库 **Settings** 中逐项确认：

### General

- **Default branch**：`main`
- **Social preview**：上传 `docs/images/social_preview.png`（1280×640，本仓库已生成）
- **Features**：
  - Issues：开启（已带 Bug / 功能建议模板）
  - Discussions：可选开启（问答 / 展示），不开启也不影响
  - Wiki：关闭（文档统一在 `docs/`）
  - Projects / Sponsors：按需
- **Pull Requests**：允许合并前需通过 CI；可按需开启 Require approvals
- **Archives**：不要勾选 Include Git LFS objects（未使用 LFS）

### Branches（可选但推荐）

- 保护 `main`：Require a pull request before merging（可仅对协作者生效）、Require status checks（选择 `test` 工作流）、禁止 force push。
- 个人单人维护可先不启用强制 PR，直接观察 CI 即可。

### Actions

- **General → Actions permissions**：Allow all actions and reusable workflows（需要官方 Actions 与 `softprops/action-gh-release`）。
- **Workflow permissions**：Read and write permissions（发布工作流需要创建 Release + 上传资产；仅使用 `GITHUB_TOKEN`，无需额外 Secrets）。
- 工作流：
  - `.github/workflows/ci.yml`：push / PR 时运行 `compileall` 与 `tests/test_basic.py`。
  - `.github/workflows/release.yml`：推送 `v*` 标签（或手动 Run workflow）时在 Windows runner 安装依赖、跑测试、构建 exe / zip / SHA256SUMS，并自动创建 GitHub Release（草稿或正式由标签触发）。不需要手动上传 exe 到仓库。

### Releases / Tags

第一次发布：

```bat
git tag -a v1.0.0 -m "v1.0.0"
git push origin v1.0.0
```

工作流完成后在 **Releases** 页面确认：

- 标题：`v1.0.0`
- 附件：`白银之城收集状态工具.exe`、`白银之城收集状态工具.zip`、`SHA256SUMS.txt`
- Release notes：`docs/RELEASE_INTRO.md` 产品介绍 + `CHANGELOG.md` 顶部版本段（构建脚本生成到 `dist/RELEASE_NOTES.md`）
- 勾选 **Set as the latest release**

### 安全与社区

- **Settings → Security**：启用 Private vulnerability reporting（与 `SECURITY.md` 对应）、Dependabot alerts / security updates（可选）。
- **Insights → Community Standards**：确认 README、LICENSE、CONTRIBUTING、CODE_OF_CONDUCT（可选）、SECURITY、Issue/PR 模板均显示绿色。
- **About** 右侧：确认描述、Topics、License（MIT）显示正确。

### Pages（可选）

- 不需要 GitHub Pages；`docs/使用教程.html` 是可离线打开的单文件教程，也可以后续放到 Pages。

## 4. 启用工具自身更新提示

仓库就绪后，编辑 `app/version.py`：

```python
UPDATE_REPO = "<owner>/silver-palace-collectible-tool"
```

要求：

- 该仓库已公开发布 Release，Release tag 形如 `v1.0.1`（版本号高于 `APP_VERSION` 时首页显示「工具新版 vX → 前往下载」）。
- 仅使用 GitHub 公开 Releases API，不需要 Token；只提示，不自动下载 / 安装（下载页即 Release 页面）。
- 修改后重新构建并发布新 exe；旧版本用户若仍为空白 `UPDATE_REPO` 则不会检查，建议第一次发布就把 `UPDATE_REPO` 填好后再打 tag / 构建（或者发完 v1.0.0 马上补上）。
- 自更新第 2 档（自动下载 → SHA256 校验 → 替换 → 重启回滚）暂未实现，当前保持只提示 + 手动下载，避免安全风险；如需再做，单独设计并评审。

## 5. 后续发布流程

### 地图数据 / 点位更新（Gucia Library 上游变化）

见 `docs/README.md` →「跟进上游地图更新（维护用）」，简述：

```bat
python app/update_tool.py --no-build
:: 按提示核对/填写 app/pending_map.json（loot.unlocked 用于事件解锁型宝箱）
python app/update_tool.py --apply app/pending_map.json
python tests/test_basic.py
python scripts/build_release.py --skip-tests
```

然后：

1. 更新 `CHANGELOG.md` 顶部新版本段（`## vX.Y.Z（YYYY-MM-DD）`），按需用 `app/update_tool.py --bump` 或手改 `app/version.py` 的 `APP_VERSION`。
2. 提交并打 tag：`git add . && git commit -m "release: vX.Y.Z" && git tag -a vX.Y.Z -m "vX.Y.Z" && git push && git push origin vX.Y.Z`。
3. 等待 `release` 工作流完成，确认 Release 资产与 SHA256SUMS。
4. 如修改了 `docs/使用教程.md` / 模板，需运行 `python app/make_tutorial_html.py` 重新生成 `docs/使用教程.html` 并一并提交。

### 游戏版本更新

1. 确认游戏新版本号与主程序指纹（`SilverPalaceClient-Win64-Shipping.exe` 大小 / PE 文件版本）。
2. 只读验证 `WorldCollectObjTable` / `StaticServerItemMap` / `ObserveCollectionData` / `UnlockedTeleportPointList` / 任务表是否变化；必要时更新 `app/master_map.json` 与 `quick_export.py` / `state_probe.py`。
3. 更新 `app/version.py` 的 `GAME_VERSION`、`GAME_PATCH`、`GAME_EXE_SIZE`、`GAME_EXE_VERSION`、`RELEASE_DATE`。
4. 同步 `docs/README.md`、`docs/使用教程.md`、`app/make_tutorial_html.py` 中的版本 / 日期 / 数字，运行 `python app/make_tutorial_html.py`。
5. 按「后续发布流程」提交、打 tag、发布 Release，并在 `CHANGELOG.md` 记录适配的游戏版本。

### 游戏大版本 / 地图模式变化

- 游戏底图更新由 Gucia Library 本地地图自动更新处理；若只是地图底图 / 点位坐标变化，运行时自动跟随，无需重打 exe。
- 若出现新的收集类别或表结构变化：先在 `master_map.json` 与 `quick_export.py` / `state_probe.py` 支持新规则，并在测试中补充语义用例；未知类别不要静默判为已收集。
- 纯视觉定位依赖小地图区域标定（当前 16:10 基准 2240×1400）：游戏 HUD / 小地图布局大改后需重新标定并更新 `docs/README.md` 中的说明。
- 未收录的交互点位（如后续要支持“一万盎司的垃圾箱”等垃圾箱 / 盎司点位、采集物等）先做只读表验证，再决定是否作为本地补充点位层接入；不要把未经核实的状态写进官方 Gucia 进度 JSON。若新增类别改变收录范围，务必同步更新根目录 README、`docs/README.md`、`docs/使用教程.md` 与教程模板中的收录 / 不收录表及 `tests/test_basic.py` 的计数断言。

## 6. 发布检查清单

- [ ] `python tests/test_basic.py` 全部通过
- [ ] `docs/使用教程.html` 已重新生成（如改过教程）
- [ ] `README.md`、`docs/README.md`、`CHANGELOG.md`、`app/version.py` 版本 / 日期一致
- [ ] `UPDATE_REPO` 已填正确的 `<owner>/<repo>`（若启用自更新提示）
- [ ] `.gitignore` 生效：`git status` 无 `cache/`、`exports/`、`gucia_map/`、`dist/`、`*.exe`
- [ ] 没有隐私 / 本机路径 / 账号信息
- [ ] tag 已推送，Release 资产、SHA256SUMS、Release Notes 正常
- [ ] GitHub About 描述 / Topics / License / Social preview 已设置
