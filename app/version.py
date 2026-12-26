# -*- coding: utf-8 -*-
"""版本与适配信息（界面、命令行、文档统一引用这一份，改版本只改这里）。"""
import json
import re

APP_NAME = "白银之城 · 收集状态工具"
APP_NAME_SHORT = "收集状态工具"
APP_NAME_EN = "Silver Palace Collectible State Tool"
AUTHOR = "日向可一"
AFDIAN_URL = "https://ifdian.net/a/hinata114514"   # 作者的爱发电主页（设置页「打赏作者」跳转）

APP_VERSION = "1.0.0"          # 工具版本
RELEASE_DATE = "2026-12-22"    # 本次发布/最后测试日期

# 工具自身更新检查（预留）：发布到 GitHub 后把 UPDATE_REPO 填成 "owner/repo"（读取该仓库 Releases 的 latest），
# 留空 = 关闭检查。只提示、不自动下载/安装：发现新版本时首页显示「工具新版 vX → 前往下载」，点开浏览器到 Releases。
UPDATE_REPO = "AluoStella/silver-palace-collectible-tool"
UPDATE_CHECK_INTERVAL = 12 * 3600   # 每 12 小时最多自动检查一次（结果缓存到 cache/tool_update.json）

# 适配的游戏（实机测试读数来自此版本；游戏更新后表结构/文案变化可能需要重新校准 master_map.json）
GAME_NAME = "白银之城"
GAME_PLATFORM = "TapTap PC 国服"
GAME_VERSION = "1.0.0.36"
GAME_PATCH = "Patch 21"
GAME_VERSION_FULL = "%s（%s，%s）" % (GAME_VERSION, GAME_PATCH, GAME_PLATFORM)
# 最后测试时游戏主程序（SilverPalaceClient-Win64-Shipping.exe）的大小与 PE 固定版本。
# 注意：这是引擎/构建版本（5.4.x），不是游戏 UI 里显示的 1.0.0.36；仅用于「游戏更新感知」——
# 当前主程序与这里不一致、或之后大小/修改时间变化时在日志/界面提醒一次，不改变任何读取逻辑。
GAME_EXE_SIZE = 222284664
GAME_EXE_VERSION = "5.4.1.0"

# Gucia Library 点位数据快照
MAP_DATA = "Gucia Library · data.js 快照（2026-12-19）"


def _compute_counts():
    """点位总数与本工具可判定数：直接按当前 docs/data.js 与 master_map.json 计算，
    上游地图更新后不需要手改这里的数字；读取失败时退回内置默认值。"""
    try:
        import paths as P
        raw = open(P.resource("docs", "data.js"), encoding="utf-8").read()
        m = re.search(r"const markersData = (\[.*?\]);", raw, re.S)
        if not m:
            return 1629, 1218
        pts = json.loads(m.group(1))
        mm = json.load(open(P.resource("master_map.json"), encoding="utf-8"))
        ids = {p.get("id") for p in pts if isinstance(p, dict)}
        return len(pts), sum(1 for k in mm if k in ids)
    except Exception:
        return 1629, 1218


TOTAL_MARKERS, COVERED_MARKERS = _compute_counts()


def version_short():
    """一行简短版本标识（窗口页脚用）。"""
    return "v%s · 最后测试 %s · 适配游戏 %s" % (APP_VERSION, RELEASE_DATE, GAME_VERSION)


def version_lines():
    """设置页「版本信息」卡片用。"""
    return [
        ("工具版本", "v%s（最后测试 %s）" % (APP_VERSION, RELEASE_DATE)),
        ("适配游戏", "%s %s" % (GAME_NAME, GAME_VERSION_FULL)),
        ("点位数据", "%s，共 %d 个点位，本工具可判定 %d 个" % (MAP_DATA, TOTAL_MARKERS, COVERED_MARKERS)),
    ]
