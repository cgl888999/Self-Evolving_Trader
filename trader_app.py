"""桌面启动入口。

开发时：`python trader_app.py`
打包后：`SelfEvolvingTrader.exe`（见 packaging/build.bat）

两种方式跑的是同一个 FastAPI 应用；区别只是可写数据放在哪：
打包后放 exe 同级的 `data/`，不会去写只读的安装目录。
"""
from __future__ import annotations

import os
import sys
import threading
import webbrowser
from pathlib import Path


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):          # PyInstaller 打包后
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


BASE = _base_dir()
DATA = BASE / "data"
os.environ.setdefault("CGL_DATA_DIR", str(DATA))

# 运行期要写的目录先建好，免得第一次保存设置时报错
for _sub in ("web", "knowledge", "knowledge/cards", "knowledge/cards_live", "episodes_live"):
    (DATA / _sub).mkdir(parents=True, exist_ok=True)

from web.server import app  # noqa: E402 —— 必须在 DATA_DIR 设好之后再导入

HOST = "127.0.0.1"
PORT = int(os.environ.get("CGL_PORT", "8777"))


def main() -> None:
    url = f"http://{HOST}:{PORT}/"
    if os.environ.get("CGL_OPEN_BROWSER", "1") != "0":
        threading.Timer(2.0, lambda: webbrowser.open(url)).start()
    print(f"Self-Evolving Trader 已启动：{url}")
    print(f"数据目录：{DATA}")
    print("按 Ctrl+C 停止。")
    import uvicorn
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
