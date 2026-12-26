# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['exe_entry.py'],
    pathex=[],
    binaries=[],
    datas=[('master_map.json', '.'), ('app.ico', 'app'), ('toggle', 'app/toggle'), ('rescan_state.py', 'app'), ('../docs/data.js', 'docs'), ('../docs/audit_details.json', 'docs'), ('../docs/images/guide_home.png', 'docs/images'), ('../docs/images/guide_settings.png', 'docs/images'), ('../docs/images/guide_exports.png', 'docs/images'), ('../docs/images/guide_overlay.png', 'docs/images')],
    hiddenimports=['lua_locate', 'rediscover', 'queue', 'state_probe', 'numpy', 'map_deploy', 'map_overlay', 'player_track', 'map_patch', 'player_diag', 'vision_track', 'cv2'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
# 视觉定位只用 OpenCV 的图像处理/匹配，不需要视频解码：去掉 ffmpeg DLL 可减小约 13MB
a.binaries = [b for b in a.binaries if 'opencv_videoio_ffmpeg' not in b[0].lower()]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='白银之城收集状态工具',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['app.ico'],
)
