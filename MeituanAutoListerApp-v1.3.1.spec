# -*- mode: python ; coding: utf-8 -*-
# PyInstaller onefile 打包：GUI 主程序（多账号管理 + 批量控制台 + 定时任务 v1.3.0）。
# 构建：python -m PyInstaller --noconfirm --clean MeituanAutoListerApp-v1.3.1.spec
from PyInstaller.utils.hooks import collect_all

datas = []
binaries = []
hiddenimports = []
tmp_ret = collect_all('playwright')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
# croniter 在 schedule.py 内以函数内 import 使用，显式声明避免漏收。
hiddenimports += ['croniter', 'win32crypt', 'pywintypes']


a = Analysis(
    ['app.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="MeituanAutoListerApp-v1.3.1",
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
)