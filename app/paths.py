# -*- coding: utf-8 -*-
"""路径约定（源码运行与 exe 打包后统一）。

目录结构（exe 根目录）：
    白银之城收集状态工具/
      ├── 白银之城收集状态工具.exe   ← 唯一入口（单文件，自带界面/引导图/规则表/点位数据）
      ├── app/                   源码、规则表 master_map.json、构建脚本（开源/开发用）
      ├── docs/                  教程、README、截图、点位快照、审计明细
      ├── exports/               导出产物（按时间命名）
      └── cache/                 运行缓存/日志/独立浏览器配置

· 源码运行（python app/gui.py）：CODE=app/，ROOT=项目根（app 上一级）
· 打包运行（白银之城收集状态工具.exe）：ROOT=exe 所在目录；RES=PyInstaller 解包临时目录（只读资源在 RES）
"""
import json
import os
import sys

FROZEN = bool(getattr(sys, "frozen", False))

if FROZEN:
    ROOT = os.path.dirname(os.path.abspath(sys.executable))
    RES = getattr(sys, "_MEIPASS", ROOT)
    CODE = RES
else:
    CODE = os.path.dirname(os.path.abspath(__file__))
    ROOT = os.path.dirname(CODE)
    RES = ROOT

CACHE = os.path.join(ROOT, "cache")
DOCS = os.path.join(ROOT, "docs")


def is_map_site(d):
    """目录是否是 Gucia Library 本地地图站点（index.html + data.js 或 assets/，避免把普通网页目录当成地图）。"""
    try:
        if not d or not os.path.isdir(d):
            return False
        return (os.path.isfile(os.path.join(d, "index.html"))
                and (os.path.isfile(os.path.join(d, "data.js")) or os.path.isdir(os.path.join(d, "assets"))))
    except Exception:
        return False


def _has_deploy_meta(d):
    try:
        return os.path.isfile(os.path.join(d, ".gucia_deploy.json"))
    except Exception:
        return False


def discover_local_maps(root=None):
    """按优先级找出磁盘上已有的本地地图站点目录，用于自动识别「原先本地部署过」的地图
    （工具文件夹搬家 / 换盘 / 只拷走 gucia_map / 旧版工具目录并列在同盘时也能认出来）。
    候选顺序：
      1) <工具目录>/gucia_map
      2) <工具目录上级>/gucia_map（旧版布局：地图与工具目录并列，如 E:\\gucia_map）
      3) 同级目录里的旧工具目录：<同级>/gucia_map、<同级>/cache/gui_settings.json 记录的 map_dir
      4) 同级目录本身若是地图站点（目录名含 gucia/白银/silver 或带 .gucia_deploy.json）
    返回有效站点目录列表（去重；带 .gucia_deploy.json 的排前面——那是本工具部署过的）。"""
    out = []
    seen = set()

    def add(d):
        try:
            if not d:
                return
            d = os.path.abspath(os.path.normpath(str(d)))
            k = os.path.normcase(d)
            if k in seen:
                return
            seen.add(k)
            if is_map_site(d):
                out.append(d)
        except Exception:
            pass

    try:
        root = os.path.abspath(root or ROOT)
    except Exception:
        return out
    add(os.path.join(root, "gucia_map"))
    parent = os.path.dirname(root)
    if parent and os.path.normcase(parent) != os.path.normcase(root):
        add(os.path.join(parent, "gucia_map"))
        try:
            names = sorted(os.listdir(parent))[:80]
        except Exception:
            names = []
        root_key = os.path.normcase(root)
        for n in names:
            sib = os.path.join(parent, n)
            try:
                if not os.path.isdir(sib) or os.path.normcase(os.path.abspath(sib)) == root_key:
                    continue
            except Exception:
                continue
            add(os.path.join(sib, "gucia_map"))
            low = n.lower()
            if _has_deploy_meta(sib) or "gucia" in low or "白银" in n or "silver" in low:
                add(sib)
            try:
                cfg = os.path.join(sib, "cache", "gui_settings.json")
                if os.path.isfile(cfg):
                    with open(cfg, encoding="utf-8") as f:
                        md = (json.load(f) or {}).get("map_dir")
                    if isinstance(md, str) and md.strip():
                        add(md)
            except Exception:
                pass
    out.sort(key=lambda d: (0 if _has_deploy_meta(d) else 1))
    return out


_map_in_root = os.path.join(ROOT, "gucia_map")
_map_legacy = os.path.abspath(os.path.join(ROOT, "..", "gucia_map"))


def _has_index(d):
    try:
        return os.path.isfile(os.path.join(d, "index.html"))
    except Exception:
        return False


if _has_index(_map_in_root):
    MAP_DIR = _map_in_root
else:
    # 默认位置不是有效站点（不存在 / 空目录 / 不完整）时，自动识别磁盘上已有的本地站点（旧版/搬家前的部署）
    try:
        _found_maps = discover_local_maps(ROOT)
    except Exception:
        _found_maps = []
    if _found_maps:
        MAP_DIR = _found_maps[0]
    elif os.path.isdir(_map_in_root):
        MAP_DIR = _map_in_root
    else:
        MAP_DIR = _map_legacy


# 导出文件放在工具目录下的 exports/ 文件夹（可用环境变量 GUCIA_EXPORTS_DIR 覆盖）
EXPORTS = os.environ.get("GUCIA_EXPORTS_DIR") or os.path.join(ROOT, "exports")
LEGACY_EXPORTS = os.path.join(ROOT, "exports")


def migrate_legacy_exports():
    """旧版兼容：把旧 exports/ 里的进度文件复制到当前导出目录（目标已存在时不覆盖；新旧目录相同时直接返回）。"""
    try:
        if os.path.abspath(LEGACY_EXPORTS) == os.path.abspath(EXPORTS) or not os.path.isdir(LEGACY_EXPORTS):
            return 0
        os.makedirs(EXPORTS, exist_ok=True)
        import shutil
        n = 0
        for fn in os.listdir(LEGACY_EXPORTS):
            if fn.startswith("gucia_progress_") and fn.endswith(".json"):
                src = os.path.join(LEGACY_EXPORTS, fn)
                dst = os.path.join(EXPORTS, fn)
                if not os.path.exists(dst):
                    try:
                        shutil.copy2(src, dst)
                        n += 1
                    except Exception:
                        pass
        return n
    except Exception:
        return 0


def resource(*parts):
    """只读资源（master_map.json、docs/data.js、docs/audit_details.json、docs/images/*）。

    打包后优先用 exe 内嵌资源（_MEIPASS），其次 exe 旁的外部文件；
    源码运行时优先项目根目录（docs/...），再回源码目录（app/...）。
    """
    rel = os.path.join(*parts)
    if FROZEN:
        cands = [os.path.join(RES, rel), os.path.join(ROOT, rel)]
    else:
        cands = [os.path.join(ROOT, rel), os.path.join(CODE, rel)]
    for c in cands:
        if os.path.exists(c):
            return c
    return cands[0]


def code_file(name):
    """需要在运行期用 runpy 执行的源码脚本（如 rescan_state.py）。
    加密测试版（secure_entry.py）会把源码放在加密包内，通过 sys._gucia_materialize 按需释放到临时目录。"""
    prov = getattr(sys, "_gucia_materialize", None)
    if prov is not None:
        try:
            p = prov(name)
            if p and os.path.exists(p):
                return p
        except Exception:
            pass
    if FROZEN:
        cands = [os.path.join(RES, "app", name), os.path.join(ROOT, "app", name)]
        for c in cands:
            if os.path.exists(c):
                return c
    return os.path.join(CODE, name)
