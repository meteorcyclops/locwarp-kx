# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for LocWarp backend (Python 3.13).
# Build: py -3.13 -m PyInstaller backend/locwarp-backend.spec --noconfirm

import sys

from PyInstaller.utils.hooks import collect_all, collect_submodules, copy_metadata

# pymobiledevice3 has a LOT of dynamic imports — collect everything
pmd_datas, pmd_binaries, pmd_hiddenimports = collect_all('pymobiledevice3')

# pytun_pmd3 ships wintun.dll as a data file that ctypes loads at runtime
pytun_datas, pytun_binaries, pytun_hidden = collect_all('pytun_pmd3')

# pymobiledevice3 11.2.x's root-free RemotePairing path uses pmd-pytcp for
# the userspace TCP/IP stack. Its protocol handlers and native helpers are
# resolved dynamically, so collect the complete package for the frozen WiFi
# worker. This is required even though the source checkout imports cleanly.
pytcp_datas, pytcp_binaries, pytcp_hidden = collect_all('pmd_pytcp')

# developer_disk_image is an indirect dependency of pymobiledevice3 (imported
# at the top of services/mobile_image_mounter.py). PyInstaller doesn't pick
# it up via collect_all('pymobiledevice3'), so previously the bundled exe
# would fail to import mobile_image_mounter and silently skip DDI mount.
# That broke iOS <17 users (e.g. iPhone 8 Plus / iOS 16.7) — DtSimulateLocation
# accepts the call but iOS rejects it without DDI.
ddi_datas, ddi_binaries, ddi_hidden = collect_all('developer_disk_image')

# pyimg4 is an indirect dep of mobile_image_mounter's Personalized DDI path.
# pymobiledevice3 calls importlib.metadata.distribution('pyimg4') at import
# time. collect_all('pymobiledevice3') pulls pyimg4's .py files in as
# transitive imports, but NOT its .dist-info metadata directory, so the
# metadata lookup raises PackageNotFoundError and the whole
# mobile_image_mounter import fails. That cascades into "No such service:
# com.apple.instruments.dtservicehub" on iOS 17+ devices whose DDI was never
# pre-mounted by another tool. copy_metadata pulls the dist-info dir into
# the bundle so importlib.metadata finds it. Also collect_all for the
# python files and any companion binaries.
pyimg4_datas, pyimg4_binaries, pyimg4_hidden = collect_all('pyimg4')
pyimg4_meta = copy_metadata('pyimg4')

# pyimg4 imports apple_compress and checks its distribution metadata at
# runtime. Without the dist-info directory the frozen backend skips the DDI
# status check even though the extension itself is present.  pyimg4 requires
# apple-compress only on macOS (sys_platform == 'darwin') and uses lzfse
# everywhere else.
if sys.platform == 'darwin':
    apple_compress_datas, apple_compress_binaries, apple_compress_hidden = collect_all('apple_compress')
    apple_compress_meta = copy_metadata('apple-compress')
else:
    # Elsewhere pyimg4 imports the lzfse extension instead.
    apple_compress_datas, apple_compress_binaries, apple_compress_hidden = collect_all('lzfse')
    apple_compress_meta = copy_metadata('lzfse')

# Windows petal OCR runs Windows.Media.Ocr through pywinrt's namespace
# packages and their compiled extension modules.
if sys.platform == 'win32':
    winrt_datas, winrt_binaries, winrt_hidden = collect_all('winrt')
else:
    winrt_datas, winrt_binaries, winrt_hidden = [], [], []

# uvicorn/fastapi also need their sub-modules collected
uvicorn_hidden = collect_submodules('uvicorn')
fastapi_hidden = collect_submodules('fastapi')
websockets_hidden = collect_submodules('websockets')

# psutil has a Windows-specific extension module that must be bundled
# for NIC enumeration to work in the frozen exe.
ps_datas, ps_binaries, ps_hidden = collect_all('psutil')

hidden = [
    *pmd_hiddenimports,
    *pytun_hidden,
    *pytcp_hidden,
    *ddi_hidden,
    *pyimg4_hidden,
    *apple_compress_hidden,
    *winrt_hidden,
    *uvicorn_hidden,
    *fastapi_hidden,
    *websockets_hidden,
    *ps_hidden,
    'uvicorn.logging',
    'uvicorn.loops',
    'uvicorn.loops.auto',
    'uvicorn.protocols',
    'uvicorn.protocols.http',
    'uvicorn.protocols.http.auto',
    'uvicorn.protocols.websockets',
    'uvicorn.protocols.websockets.auto',
    'uvicorn.lifespan',
    'uvicorn.lifespan.on',
    'websockets',
    'websockets.legacy',
    'websockets.legacy.client',
    'websockets.legacy.server',
    'gpxpy',
    'httpx',
    'multipart',
    # The frozen backend is also relaunched as ``--wifi-worker`` for each
    # macOS WiFi device.  Keep the worker entrypoint explicit because the
    # branch in main.py is normally excluded from the regular server path by
    # PyInstaller's static import walk.
    'core.wifi_worker',
    'core.wda_tcp_dialer',
    'petal_watch_worker',
    'petal_ocr_windows',
    'core.loopback_relay',
    'core.platform_support',
    'petal_device_control',
    'petal_controller_transport',
    'petal_targets',
    'petal_probe',
    'petal_catalog_probe',
    'core.petal_catalog',
    'core.petal_catalog_runtime',
    'petal_zero',
    'petal_select_smoke',
    'petal_wda_runner',
    'PIL.Image',
    'PIL.PngImagePlugin',
    'PIL.ImageChops',
    'PIL.ImageStat',
    'core.mushroom_controller',
    'core.mushroom_callout',
    'core.mushroom_calibration_store',
    'core.mushroom_live',
    'core.mushroom_store',
]

a = Analysis(
    ['main.py'],
    pathex=['.', '../scripts'],
    binaries=[*pmd_binaries, *pytun_binaries, *pytcp_binaries, *ddi_binaries, *pyimg4_binaries,
              *apple_compress_binaries, *ps_binaries, *winrt_binaries],
    datas=[*pmd_datas, *pytun_datas, *pytcp_datas, *ddi_datas, *pyimg4_datas, *pyimg4_meta,
           *apple_compress_datas, *apple_compress_meta, *ps_datas, *winrt_datas,
           ('static/phone.html', 'static'),
           ('data/mushroom_icons/profiles.json', 'data/mushroom_icons'),
           ('data/mushroom_icons/marker_prototypes.json', 'data/mushroom_icons')],
    hiddenimports=hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'matplotlib', 'numpy', 'scipy', 'pandas'],
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='locwarp-backend',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,   # keep console for logs; change to False for prod if desired
    disable_windowed_traceback=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='locwarp-backend',
)
