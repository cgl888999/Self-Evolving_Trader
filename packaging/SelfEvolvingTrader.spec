# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包定义：onedir（启动快、方便换配置）。

    python -m PyInstaller packaging/SelfEvolvingTrader.spec --noconfirm

产物：dist/SelfEvolvingTrader/SelfEvolvingTrader.exe
可写数据（设置、账户、经验卡、实盘局）在 exe 同级的 data/ 目录。
"""
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent   # noqa: F821 —— spec 在 packaging/ 下 —— SPECPATH 由 PyInstaller 注入

datas = [
    (str(ROOT / "web" / "static"), "web/static"),
    (str(ROOT / "knowledge" / "seed"), "knowledge/seed"),
    (str(ROOT / "viz"), "viz"),
]

hiddenimports = [
    # uvicorn 的协议/生命周期子模块是运行时按字符串挑的，静态分析看不到
    "uvicorn.logging",
    "uvicorn.loops", "uvicorn.loops.auto", "uvicorn.loops.asyncio",
    "uvicorn.protocols", "uvicorn.protocols.http", "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets", "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan", "uvicorn.lifespan.on",
    "websocket", "sse_starlette", "sse_starlette.sse",
    "MetaTrader5",
]

excludes = [
    "tkinter", "matplotlib", "scipy", "IPython", "jupyter", "notebook",
    "pytest", "_pytest", "PyQt5", "PySide2", "PySide6", "twisted",
]

a = Analysis(                                    # noqa: F821
    [str(ROOT / "trader_app.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)
pyz = PYZ(a.pure)                                # noqa: F821

exe = EXE(                                       # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="SelfEvolvingTrader",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,                                # 保留控制台：交易程序要能看到报错
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(                                  # noqa: F821
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="SelfEvolvingTrader",
)
