# 贡献指南

感谢你愿意改进「白银之城 · 收集状态工具」。提交 Issue 或 PR 前，请先阅读以下约定。

## 基本原则

- **只读**：工具只允许通过 `OpenProcess(VM_READ|QUERY)` + `ReadProcessMemory` 读取游戏状态；角色位置默认使用纯视觉截图定位。禁止注入代码、改写游戏内存 / 文件、模拟键鼠操作游戏。
- **不碰反作弊**：不添加、不讨论、不接受任何绕过、修改、干扰或规避反作弊（含 ACE）的实现；也不做伪装或反检测。
- **不修改 Gucia Library 站点文件**：所有页面增强通过运行时注入实现；本地站点由工具从上游官方仓库下载原版。
- **保持名称与署名**：产品名称为「白银之城收集状态工具」，作者「日向可一」；不要改回旧名称。
- **保留设计初衷段落**：`app/gui.py` 的新手引导、`README.md`、`docs/README.md`、`docs/使用教程.md`、`app/make_tutorial_html.py` 中的设计初衷段落需保持一致（逐字不改）。
- **不要提交隐私 / 个人路径 / 敏感信息**：PR 与 Issue 中不要包含账号、密码、本机用户名或真实的本机用户目录路径；日志请先脱敏。

## 开发环境

- Windows 10 / 11，Python 3.12（需带 tkinter）
- 安装依赖：

```bat
python -m pip install -r requirements-dev.txt
```

- 源码运行：

```bat
python app/gui.py
python app/exe_entry.py --version
```

## 测试

提交 PR 前至少运行：

```bat
python -m compileall -q app
python tests/test_basic.py
```

- `tests/test_basic.py` 覆盖点位规则计数、`loot.unlocked` 判定语义、隐私扫描与设计初衷一致性，可在无游戏环境下运行。
- 涉及界面 / 悬浮地图的完整回归测试需要真实 Edge/Chrome 与本地 Gucia 站点，请在自己的环境中自行验证，并在 PR 中说明结果。

## 构建

```bat
python scripts/build_release.py
```

脚本会运行基础测试、用 PyInstaller 打包普通版单文件 exe，并在 `dist/` 输出：

- `白银之城收集状态工具.exe`
- `白银之城收集状态工具.zip`（内含同名文件夹）
- `SHA256SUMS.txt`
- `RELEASE_NOTES.md`（`docs/RELEASE_INTRO.md` + `CHANGELOG.md` 顶部版本段）

不希望重新运行测试时可加 `--skip-tests`。

## 数据更新（Gucia Library 上游变动）

详见 [docs/README.md](docs/README.md) 的「跟进上游地图更新（维护用）」。常用流程：

1. `python app/update_tool.py --no-build`：拉取上游 `data.js`，剔除失效点位，生成 `docs/update_report.md` 与 `app/pending_map.json`。
2. 核对新增点位并填写 `loot` / `task` / `observe` / `pin` 规则（`loot.unlocked` 用于事件解锁型奖励宝箱）。
3. `python app/update_tool.py --apply app/pending_map.json`：合并规则并同步文档数字。
4. 运行 `python tests/test_basic.py`，确认全部通过后再发布。

## 游戏版本更新

- 游戏更新后，先用只读方式验证 `WorldCollectObjTable`、`StaticServerItemMap`、`ObserveCollectionData` 等表结构与判定规则。
- 更新 `app/version.py` 的 `GAME_VERSION`、`GAME_PATCH`、`GAME_EXE_SIZE`、`GAME_EXE_VERSION`、`RELEASE_DATE`。
- 同步更新 `docs/README.md`、`docs/使用教程.md` 与教程模板，重新生成 `docs/使用教程.html`。
- 完整发布检查清单见 [docs/PUBLISHING.md](docs/PUBLISHING.md)。

## Pull Request 检查清单

- [ ] 改动保持只读，不修改游戏 / Gucia 站点文件，不涉及反作弊
- [ ] `python -m compileall -q app` 与 `python tests/test_basic.py` 通过
- [ ] 新 / 改界面文案与行为一致；相关文档已同步
- [ ] 未包含本机路径、用户名、账号、密钥等敏感信息
- [ ] 如修改了 `app/master_map.json` 或数据，已在 PR 描述中说明依据

## 提交信息与 PR 描述

- 提交信息简洁说明「改了什么、为什么」。
- PR 描述请包含：变更摘要、验证方式、是否影响已有用户数据 / 导出格式。
