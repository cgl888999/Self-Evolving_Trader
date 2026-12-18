# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包定义：**单文件 exe**。

    python -m PyInstaller packaging/SelfEvolvingTrader.spec --noconfirm

产物：dist/SelfEvolvingTrader.exe（单个文件，可直接拷给别人）
可写数据（设置、账户、经验卡、实盘局）在 exe 同级的 data/ 目录；
如果 exe 放在不可写的位置（如 Program Files），自动退回 %LOCALAPPDATA%\\SelfEvolvingTrader\\data。
"""
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent   # noqa: F821 —— spec 在 packaging/ 下 —— SPECPATH 由 PyInstaller 注入

datas = [
    (str(ROOT / "web" / "static"), "web/static"),
    (str(ROOT / "knowledge" / "seed"), "knowledge/seed"),
    # 经验卡库打包成「出厂卡」：首次启动复制到可写目录，之后由程序自己增删
    (str(ROOT / "knowledge" / "cards"), "knowledge/cards_seed"),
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
    a.binaries,                                  # onefile：依赖和资源都打进这一个 exe
    a.datas,
    [],
    exclude_binaries=False,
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

# onefile 不需要 COLLECT
