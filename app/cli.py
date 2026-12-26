# -*- coding: utf-8 -*-
"""白银之城 · 收集状态工具（命令行版，无界面）：
只读读取游戏世界中的收集状态 → 生成 Gucia Library 可导入的进度文件 → 自动写入 Gucia Library 地图页面（https://gucia-library.pages.dev/）。

图形界面请双击 白银之城收集状态工具.exe（推荐，无黑窗）；本文件是命令行前端（exe --cli 或 开发时 python app/cli.py）。

工作方式：
  · 默认使用 Gucia Library 官方在线地图 https://gucia-library.pages.dev/（无需本地部署）
  --local 改用本地离线站点（默认目录 ../gucia_map，需包含 index.html）；
  --port N 指定本地端口（默认 8765）；--no-browser 只后台导出文件不开 Gucia Library 地图窗口。
本地地图目录可在图形界面（白银之城收集状态工具.exe）里自行选择；命令行版使用默认目录。
关闭 Gucia Library 地图窗口即停止（--no-browser 时按 Ctrl+C 停止）。
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import sync_core as SC  # noqa: E402
import version as V  # noqa: E402


def main():
    argv = sys.argv[1:]
    ctrl = SC.Controller(log=print)
    ctrl.auto_scan = True  # 命令行版：持续监控并写入（Ctrl+C 或关闭地图窗口结束）
    no_browser = "--no-browser" in argv
    ctrl.open_browser = not no_browser
    ctrl.exit_on_browser_close = not no_browser
    for i, a in enumerate(argv):
        if a == "--online":
            ctrl.mode_pref = "online"
        elif a == "--local":
            ctrl.mode_pref = "local"
        elif a == "--port" and i + 1 < len(argv):
            ctrl.port = int(argv[i + 1])
    mode = ctrl.resolved_mode()
    has_local = ctrl.has_local()
    if mode == "local" and not has_local:
        print("找不到本地离线站点：%s（需包含 index.html）。" % ctrl.map_dir)
        print("去掉 --local，或直接双击 白银之城收集状态工具.exe 使用图形界面（可自行选择本地地图目录）。")
        return 1
    url = ("http://127.0.0.1:%d/" % ctrl.port) if mode == "local" else SC.ONLINE_URL
    print("=" * 60)
    print(" %s v%s（命令行版）" % (V.APP_NAME, V.APP_VERSION))
    print(" 最后测试 %s ｜ 适配游戏 %s" % (V.RELEASE_DATE, V.GAME_VERSION_FULL))
    print(" Gucia Library 地图：%s  [%s]" % (url, "本地离线站点" if mode == "local" else "官方在线地图"))
    if mode == "online" and has_local:
        print(" 提示：检测到本地离线站点 %s，需要离线时可加 --local 或在图形界面里选「本地离线」。" % ctrl.map_dir)
    print(" 导出文件：exports/ 下按时间命名（最新副本 exports/%s）" % SC.Q.LATEST_NAME)
    print(" 关闭 Gucia Library 地图窗口（或按 Ctrl+C）即停止。" if not no_browser else " 仅后台导出文件（--no-browser）；按 Ctrl+C 停止。")
    print("=" * 60)
    if not ctrl.start():
        return 1
    try:
        while ctrl.is_alive():
            time.sleep(0.4)
    except KeyboardInterrupt:
        pass
    finally:
        ctrl.stop()
    print("[%s] 已停止。" % SC.ts())
    return 0


if __name__ == "__main__":
    sys.exit(main())
