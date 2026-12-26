#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建发布产物（源码目录用）：运行基础测试 → PyInstaller 打包普通版 exe → dist/ 输出 exe、zip、SHA256SUMS、RELEASE_NOTES。

用法：
  python scripts/build_release.py                 # 测试 + 构建
  python scripts/build_release.py --skip-tests    # 跳过基础测试
  python scripts/build_release.py --skip-compile  # 跳过 compileall

CI 的 Release 工作流与本地发布都使用本脚本，保证产物结构一致。
"""
import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(ROOT, "app")
SPEC_NAME = "白银之城收集状态工具.spec"
EXE_NAME = "白银之城收集状态工具.exe"
ZIP_NAME = "白银之城收集状态工具.zip"
FOLDER_NAME = "白银之城收集状态工具"
DIST_DIR = os.path.join(ROOT, "dist")


def _run(cmd, cwd=ROOT):
    print("> " + " ".join(str(x) for x in cmd), flush=True)
    r = subprocess.run(cmd, cwd=cwd)
    if r.returncode != 0:
        raise SystemExit("命令失败（退出码 %d）：%s" % (r.returncode, " ".join(str(x) for x in cmd)))


def _read_version():
    p = os.path.join(APP_DIR, "version.py")
    s = open(p, encoding="utf-8").read()
    m = re.search(r'APP_VERSION\s*=\s*"([^"]+)"', s)
    if not m:
        raise SystemExit("无法从 app/version.py 读取 APP_VERSION")
    return m.group(1)


def _extract_release_notes(version):
    p = os.path.join(ROOT, "CHANGELOG.md")
    intro_path = os.path.join(ROOT, "docs", "RELEASE_INTRO.md")
    intro = open(intro_path, encoding="utf-8").read().strip() + "\n\n" if os.path.isfile(intro_path) else ""
    if not os.path.isfile(p):
        return intro + "白银之城收集状态工具 v%s\n" % version
    lines = open(p, encoding="utf-8").read().splitlines()
    out = []
    started = False
    for ln in lines:
        if ln.startswith("## v"):
            if started:
                break
            started = True
            out.append(ln)
            continue
        if started:
            out.append(ln)
    text = "\n".join(out).strip()
    return intro + ((text + "\n") if text else ("白银之城收集状态工具 v%s\n" % version))


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def build(skip_tests=False, skip_compile=False):
    version = _read_version()
    print("== 白银之城收集状态工具 v%s 发布构建 ==" % version, flush=True)

    if not skip_compile:
        _run([sys.executable, "-m", "compileall", "-q", "app"])
    if not skip_tests:
        _run([sys.executable, os.path.join("tests", "test_basic.py")])

    try:
        import PyInstaller  # noqa: F401
    except Exception:
        raise SystemExit("缺少 PyInstaller，请先运行：python -m pip install -r requirements-dev.txt")

    spec = os.path.join(APP_DIR, SPEC_NAME)
    if not os.path.isfile(spec):
        raise SystemExit("找不到 %s" % spec)
    _run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", SPEC_NAME], cwd=APP_DIR)

    built = os.path.join(APP_DIR, "dist", EXE_NAME)
    if not os.path.isfile(built):
        raise SystemExit("PyInstaller 打包结束但没有找到：%s" % built)

    if os.path.isdir(DIST_DIR):
        shutil.rmtree(DIST_DIR)
    os.makedirs(DIST_DIR, exist_ok=True)
    exe_path = os.path.join(DIST_DIR, EXE_NAME)
    shutil.copy2(built, exe_path)

    zip_path = os.path.join(DIST_DIR, ZIP_NAME)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        z.write(exe_path, FOLDER_NAME + "/" + EXE_NAME)

    notes_path = os.path.join(DIST_DIR, "RELEASE_NOTES.md")
    with open(notes_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(_extract_release_notes(version))

    sums = []
    for p in (exe_path, zip_path):
        sums.append("%s  %s" % (_sha256(p), os.path.basename(p)))
    sums_path = os.path.join(DIST_DIR, "SHA256SUMS.txt")
    with open(sums_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(sums) + "\n")

    print("\n== 构建完成 ==")
    print("版本：v%s" % version)
    for p in (exe_path, zip_path, sums_path, notes_path):
        extra = "  %d B" % os.path.getsize(p)
        if p != notes_path:
            extra += "  sha256=%s" % _sha256(p)
        print("  %s%s" % (p, extra))
    return {"version": version, "dist": DIST_DIR}


def main(argv=None):
    ap = argparse.ArgumentParser(description="构建白银之城收集状态工具发布产物")
    ap.add_argument("--skip-tests", action="store_true", help="跳过 tests/test_basic.py")
    ap.add_argument("--skip-compile", action="store_true", help="跳过 compileall")
    args = ap.parse_args(argv)
    build(skip_tests=args.skip_tests, skip_compile=args.skip_compile)


if __name__ == "__main__":
    main()
