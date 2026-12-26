# -*- coding: utf-8 -*-
"""收集状态工具 · 统一入口（PyInstaller 打包入口；开发时也可 python app/exe_entry.py）。

用法：
  白银之城收集状态工具.exe                    图形界面（推荐；双击，自动请求管理员权限）
  白银之城收集状态工具.exe --cli [参数]       命令行版自动同步（--online / --local / --no-browser / --port N）
  白银之城收集状态工具.exe --export           仅导出进度文件（不开 Gucia Library 地图）
  白银之城收集状态工具.exe --query <关键词>   查点位（点位ID 或关键词，如 EG1001 / 坊间流言）
  白银之城收集状态工具.exe --deploy-map [目录] 从 GitHub 下载并部署本地地图站点（默认 gucia_map/，并写入设置自动选用）
  白银之城收集状态工具.exe --update-map [目录] 检查本地地图更新，有新版本则自动下载覆盖（默认 gucia_map/）
  白银之城收集状态工具.exe --player-diag [秒] 玩家位置诊断（只读）：找到并采样随角色移动的坐标表，结果写到 cache/player_diag.json
  白银之城收集状态工具.exe --version          版本信息
  白银之城收集状态工具.exe --help             帮助
"""
import ctypes
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import paths as P  # noqa: E402
import version as V  # noqa: E402

USAGE = """%s v%s
最后测试 %s ｜ 适配游戏 %s

用法：
  （无参数）                     打开图形界面（推荐；双击，会自动请求管理员权限）
  --cli [选项]                   命令行版自动同步：只读读取游戏世界 → 导出文件 → 写入 Gucia Library 地图页面
                                 选项：--online（默认）/ --local / --no-browser / --port N
  --export                       仅导出进度文件（不开 Gucia Library 地图；适合只要 exports/ 里的 JSON）
  --query <点位ID或关键词>       查点位（例：--query EG1001、--query 坊间流言）
  --deploy-map [目录]            从 GitHub 下载 Gucia Library 地图站点并部署到本地目录（默认 gucia_map/；并写入设置自动选用）
  --update-map [目录]            检查本地地图是否有新版本；有新版本则下载覆盖（只更新本工具部署的目录，默认 gucia_map/）
  --player-diag [秒]             玩家位置诊断（只读）：定位并采样随角色移动的坐标表，结果写到 cache/player_diag.json
  --version                      显示版本信息
  --help                         显示本帮助

说明：
  · 读取游戏世界数据需要管理员权限；双击 exe 的图形界面会自动请求提权。
  · 导出文件在 exports/ 下按时间命名（最新副本 gucia_progress_latest.json）。
  · 手动导入：打开 Gucia Library 地图（https://gucia-library.pages.dev）→ 设置 → 进度管理 → 导入进度 → 选最新文件。
""" % (V.APP_NAME, V.APP_VERSION, V.RELEASE_DATE, V.GAME_VERSION_FULL)


def _is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _fix_stdio():
    """windowed exe 默认没有控制台（sys.stdout/stderr 为 None）。
    · 若 stdout 被重定向到文件/管道：包装原句柄，输出照常进入重定向目标；
    · 否则附着父控制台（从 cmd 启动），再不行新建一个控制台窗口（命令行模式可见输出）。
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        import msvcrt
        k = ctypes.windll.kernel32
        k.GetStdHandle.restype = ctypes.c_void_p
        k.GetFileType.argtypes = [ctypes.c_void_p]
        k.GetFileType.restype = ctypes.c_uint

        def wrap(handle_id):
            try:
                h = k.GetStdHandle(handle_id)
                if not h or h == ctypes.c_void_p(-1).value:
                    return None
                ft = k.GetFileType(ctypes.c_void_p(h))
                if ft in (1, 2, 3):  # 文件 / 字符设备 / 管道
                    fd = msvcrt.open_osfhandle(int(h), os.O_WRONLY | os.O_TEXT)
                    return open(fd, "w", encoding="utf-8", errors="replace", buffering=1, closefd=True)
            except Exception:
                return None
            return None

        out = None if sys.stdout is not None else wrap(-11)
        err = None if sys.stderr is not None else wrap(-12)
        if out is None or err is None:
            attached = False
            try:
                attached = bool(k.AttachConsole(-1))
            except Exception:
                pass
            if not attached:
                try:
                    k.AllocConsole()
                except Exception:
                    pass
            if out is None:
                try:
                    out = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
                except Exception:
                    out = open(os.devnull, "w")
            if err is None:
                try:
                    err = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
                except Exception:
                    err = open(os.devnull, "w")
        sys.stdout = out
        sys.stderr = err
        if sys.stdin is None:
            try:
                sys.stdin = open("CONIN$", "r", encoding="utf-8", errors="replace")
            except Exception:
                pass
    except Exception:
        pass


def _cleanup_stale_temp():
    """清理此前异常退出残留的 PyInstaller 解包目录（仅限本工具自己的 _MEI*，超过 1 小时且未被占用）。"""
    if getattr(sys, "frozen", False) is False:
        return
    try:
        import glob
        import shutil
        import tempfile
        import time
        cur = os.path.abspath(getattr(sys, "_MEIPASS", "") or "")
        td = tempfile.gettempdir()
        now = time.time()
        for d in glob.glob(os.path.join(td, "_MEI*")):
            try:
                ad = os.path.abspath(d)
                if ad == cur or not os.path.isdir(ad):
                    continue
                if now - os.path.getmtime(ad) < 3600:
                    continue
                if not (os.path.isfile(os.path.join(ad, "app", "app.ico"))
                        and os.path.isfile(os.path.join(ad, "docs", "data.js"))):
                    continue
                # 先改名再删除：仍在运行的实例其解包目录被占用，改名会失败，从而跳过
                tmp = ad + ".old"
                try:
                    os.rename(ad, tmp)
                except OSError:
                    continue
                shutil.rmtree(tmp, ignore_errors=True)
            except Exception:
                pass
        # 清理旧版本替换时留下的临时旧文件（仍在运行时删除会失败，下次启动再试）
        for pat in ("收集状态工具.old*.exe", "*白银之城收集状态工具.exe.old*", "*收集状态导出工具*.old*"):
            for f in glob.glob(os.path.join(P.ROOT, pat)):
                try:
                    if os.path.abspath(f) != os.path.abspath(sys.executable):
                        os.remove(f)
                except Exception:
                    pass
    except Exception:
        pass


_PREWARM = ("http.server", "socketserver", "ssl", "webbrowser", "subprocess", "queue", "runpy",
            "shutil", "numpy", "rediscover", "lua_locate", "quick_export", "state_probe",
            "sync_core", "lookup", "cli", "map_deploy", "map_overlay")


def _prewarm():
    """把运行期可能延迟导入的模块提前加载进内存。

    PyInstaller onefile 的模块在首次 import 时才从 exe 自身的 PYZ 归档解压；若 exe 在运行中被新版本
    替换，之后首次导入的模块会按旧偏移读到新文件而解压失败（zlib.error）。预热后地图窗口、自动同步
    等常用功能不再依赖延迟导入。"""
    for name in _PREWARM:
        try:
            __import__(name)
        except Exception:
            pass


def run_gui():
    _cleanup_stale_temp()
    # 双击 exe：非管理员时自动请求提权（UAC 点「是」后以管理员身份重启；取消则仍可打开普通窗口）
    if getattr(sys, "frozen", False) and not _is_admin() and "--smoke" not in sys.argv:
        try:
            rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, "", P.ROOT, 1)
            if rc > 32:
                return 0
        except Exception:
            pass
    if "--smoke" in sys.argv:
        _fix_stdio()
        _prewarm()
        import gui
        return gui.main()
    # 图形界面：预热（numpy / http.server 等延迟导入）推迟到窗口出现之后在后台线程执行，不占「启动到可见」的关键路径；
    # 自检 / 命令行模式仍在上面同步预热，保持行为不变。
    import gui
    r = gui.main(prewarm=_prewarm)
    return 0 if r is None else int(r)


def main():
    argv = sys.argv[1:]
    if not argv:
        return run_gui()
    cmd = argv[0].lower()
    if cmd in ("--player-track", "player-track"):
        # 悬浮地图玩家追踪子进程：不预热 GUI / 浏览器相关模块，直接运行轻量追踪循环（JSON 行写 stdout）
        _fix_stdio()
        import player_track
        return player_track.cli_main(argv[1:])
    _cleanup_stale_temp()
    _prewarm()
    if cmd in ("-h", "--help", "help", "/?"):
        _fix_stdio()
        print(USAGE)
        return 0
    if cmd in ("-v", "--version", "version"):
        _fix_stdio()
        print("%s v%s" % (V.APP_NAME, V.APP_VERSION))
        print("最后测试 %s ｜ 适配游戏 %s" % (V.RELEASE_DATE, V.GAME_VERSION_FULL))
        print("点位数据：%s（共 %d 个点位，本工具可判定 %d 个）" % (V.MAP_DATA, V.TOTAL_MARKERS, V.COVERED_MARKERS))
        return 0
    if cmd == "--smoke":
        return run_gui()
    _fix_stdio()
    if cmd in ("--query", "--lookup", "query"):
        q = " ".join(argv[1:]).strip()
        if not q:
            print("用法: 白银之城收集状态工具.exe --query <点位ID或关键词>  例如 EG1001 / 坊间流言")
            return 2
        import lookup
        total, res = lookup.search(q, limit=25)
        if not res:
            print("没找到：%s" % q)
            return 0
        if total > 25:
            print("匹配 %d 个点（只列前 25 个，请用更精确的关键词或点位ID）：" % total)
        for r in res:
            print("=" * 60)
            print(lookup.format_result(r))
        return 0
    if cmd in ("--deploy-map", "deploy-map"):
        target = argv[1] if len(argv) > 1 and not argv[1].startswith("--") else os.path.join(P.ROOT, "gucia_map")
        import map_deploy

        def _prog(msg, detail="", frac=None):
            print("%s%s" % (msg, ("：" + detail) if detail else ""), flush=True)

        try:
            res = map_deploy.deploy(target, progress=_prog, log=lambda m: print(m, flush=True))
        except Exception as e:
            print("自动部署失败：%s" % e)
            return 1
        print("部署完成：%s（%d 个文件，%.1f MB）" % (res["target"], res["files"], res["bytes"] / 1048576.0))
        # 同步写入界面设置：下次打开图形界面时自动选用这个目录并切到本地离线
        try:
            import json as _json
            sfile = os.path.join(P.CACHE, "gui_settings.json")
            data = {}
            try:
                with open(sfile, encoding="utf-8") as f:
                    d = _json.load(f)
                if isinstance(d, dict):
                    data = d
            except Exception:
                pass
            data["mode_pref"] = "local"
            data["map_dir"] = res["target"]
            os.makedirs(P.CACHE, exist_ok=True)
            with open(sfile, "w", encoding="utf-8") as f:
                _json.dump(data, f, ensure_ascii=False)
            print("已自动选用该目录并切换为本地离线（已写入设置）")
        except Exception as e:
            print("写入界面设置失败（不影响命令行使用）：%s" % e)
        return 0
    if cmd in ("--update-map", "update-map"):
        target = argv[1] if len(argv) > 1 and not argv[1].startswith("--") else \
            (os.path.join(P.ROOT, "gucia_map") if os.path.isdir(os.path.join(P.ROOT, "gucia_map")) else P.MAP_DIR)
        import map_deploy

        def _prog(msg, detail="", frac=None):
            print("%s%s" % (msg, ("：" + detail) if detail else ""), flush=True)

        try:
            chk = map_deploy.check_update(target)
        except Exception as e:
            print("检查地图更新失败：%s" % e)
            return 1
        st = chk.get("status")
        if st == "missing":
            print("没有本地离线地图（%s 中没有 index.html）；可使用 --deploy-map 部署，或直接使用官方在线地图。" % target)
            return 0
        if st == "error":
            print("检查地图更新失败：%s" % chk.get("error"))
            return 1
        date = (chk.get("remote_date") or "")[:10]
        if st == "latest":
            print("本地地图已是最新%s" % (("（上游提交 %s，%s）" % (str(chk.get("remote_commit") or "")[:10], date)) if chk.get("remote_commit") else ""))
            return 0
        if not chk.get("managed"):
            print("发现上游新版本%s，但 %s 不是本工具自动部署的目录，不会自动覆盖；如需要请用 --deploy-map 重新部署到 gucia_map/。" % (("（%s）" % date) if date else "", target))
            return 2
        print("发现本地地图新版本%s，开始下载更新…" % (("（%s）" % date) if date else ""))
        try:
            res = map_deploy.deploy(target, progress=_prog, log=lambda m: print(m, flush=True), commit=chk.get("remote_commit"))
        except Exception as e:
            print("更新本地地图失败：%s" % e)
            return 1
        print("本地地图已更新到最新版：%s（%d 个文件，%.1f MB）" % (res["target"], res["files"], res["bytes"] / 1048576.0))
        return 0
    if cmd in ("--player-diag", "player-diag"):
        secs = 90.0
        if len(argv) > 1:
            try:
                secs = float(argv[1])
            except Exception:
                secs = 90.0
        import player_diag
        return player_diag.main(secs, notify=bool(getattr(sys, "frozen", False)))
    if cmd in ("--export", "--export-only", "export"):
        if os.name == "nt" and not _is_admin():
            print("读取游戏世界数据需要管理员权限：请右键 白银之城收集状态工具.exe 选择「以管理员身份运行」，或在管理员终端中执行；")
            print("也可以直接双击 exe 使用图形界面（会自动请求提权）。")
            return 1
        sys.argv = ["quick_export.py", "--auto"] + argv[1:]
        import quick_export
        try:
            return quick_export.main()
        except SystemExit as e:
            return int(e.code or 0)
    if cmd in ("--cli", "--sync", "cli"):
        if os.name == "nt" and not _is_admin():
            print("读取游戏世界数据需要管理员权限：请右键 白银之城收集状态工具.exe 选择「以管理员身份运行」，或在管理员终端中执行；")
            print("也可以直接双击 exe 使用图形界面（会自动请求提权）。")
            return 1
        sys.argv = ["cli.py"] + argv[1:]
        import cli
        try:
            return cli.main()
        except SystemExit as e:
            return int(e.code or 0)
    print("未知参数：%s" % argv[0])
    print()
    print(USAGE)
    return 2


if __name__ == "__main__":
    sys.exit(main())
