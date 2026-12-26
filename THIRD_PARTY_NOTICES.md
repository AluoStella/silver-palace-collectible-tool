# 第三方声明与许可说明

本项目原创代码与文档采用 [MIT License](LICENSE)。以下第三方内容、数据与素材保留各自原有许可，MIT License 不替代它们。

## 1. Gucia Library 点位数据

| 内容 | 位置 | 来源与许可 |
| --- | --- | --- |
| 点位数据快照（`data.js`）与编号 / 导入格式 | `docs/data.js` | [Gucia Library](https://github.com/Mercynuonuo/gucia-library-map)（作者：五号，GitHub [@Mercynuonuo](https://github.com/Mercynuonuo/gucia-library-map)），木兰宽松许可证第 1 版（MulanPSL-1.0），原文见 [docs/licenses/MulanPSL-1.0.txt](docs/licenses/MulanPSL-1.0.txt) |
| 点位编号与坐标对照、审计明细 | `docs/audit_details.json` | 由本项目整理；其中引用的点位编号与坐标归属 Gucia Library |

本工具不是 Gucia Library 官方项目，与 Gucia Library 无隶属或背书关系。在线地图与本地地图站点由 Gucia Library 提供，本工具不会修改站点文件；`gucia_map/` 由工具在用户本机按需从上游官方仓库下载，不随本仓库分发。

## 2. 游戏名称、截图与游戏内素材

- 《白银之城》游戏名称、游戏内文本、地图底图、角色 / 物品图像及实机截图，其著作权等权利归游戏开发商及其他原权利人所有。
- `docs/images/` 中的截图仅用于说明本工具的功能与使用方式，**不属于 MIT License 授权范围**；请勿将其作为独立素材用于商业用途或二次分发。
- 本工具不包含任何游戏本体资源、地图站点文件或游戏数据文件；仅读取用户本机游戏进程中的状态。

## 3. 运行时依赖（官方二进制包内包含）

官方发布的单文件 exe 通过 PyInstaller 打包，内含以下第三方组件的二进制或运行时文件；它们分别遵循各自许可：

| 组件 | 用途 | 许可 |
| --- | --- | --- |
| Python 3.12 | 运行时 | PSF License |
| Tcl / Tk | 图形界面 | BSD 风格许可 |
| NumPy | 数值计算、内存筛选 | BSD-3-Clause |
| OpenCV（opencv-python） | 纯视觉定位（SIFT、模板匹配、箭头识别） | Apache License 2.0 |
| PyInstaller | 打包 bootloader | GPLv2（含允许分发打包程序的 bootloader exception） |
| zlib / libpng / libjpeg / libtiff / libwebp 等 OpenCV 依赖库 | 图像处理 | 各自开源许可（见 OpenCV 与 opencv-python 发行说明） |

各组件完整许可文本请以对应项目的官方仓库 / 发行包为准。从源码运行或自行打包时，上述依赖不会随本仓库分发，需按 `requirements.txt` / `requirements-dev.txt` 自行安装。

## 4. 开发工具（不随发布包分发）

- PyInstaller、pytest 等开发 / 构建工具仅用于开发与 CI，遵循各自许可。
- GitHub Actions 工作流中使用的第三方 Action（如 `actions/checkout`、`actions/setup-python`、`softprops/action-gh-release`）遵循其各自仓库的许可。

## 5. 声明

若你是相关权利人或发现本仓库内容侵犯了你的权益，请通过仓库 Issue 联系作者，我们会及时核实并处理。
