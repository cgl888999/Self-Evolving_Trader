"""桌面启动入口。

开发时：`python trader_app.py`
打包后：`SelfEvolvingTrader.exe`（见 packaging/build.bat）

两种方式跑的是同一个 FastAPI 应用；区别只是可写数据放在哪：
打包后放 exe 同级的 `data/`，不会去写只读的安装目录。
"""
from __future__ import annotations

import os
import shutil
import sys
import threading
import webbrowser
from pathlib import Path


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):          # PyInstaller 打包后
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


BASE = _base_dir()


def _pick_data_dir(base: Path) -> Path:
    """可写数据目录：优先 exe 同级的 data/；放只读目录（如 Program Files）时退回用户目录。"""
    target = base / "data"
    try:
        target.mkdir(parents=True, exist_ok=True)
        probe = target / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return target
    except OSError:
        fallback = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "SelfEvolvingTrader" / "data"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


DATA = _pick_data_dir(BASE)
os.environ.setdefault("CGL_DATA_DIR", str(DATA))

# 运行期要写的目录先建好，免得第一次保存设置时报错
for _sub in ("web", "knowledge", "knowledge/cards", "knowledge/cards_live", "episodes_live"):
    (DATA / _sub).mkdir(parents=True, exist_ok=True)


def _seed_cards() -> int:
    """把打包进 exe 的出厂经验卡铺到可写数据目录。

    只在目标目录还没有卡时执行：用户实盘攒出来的卡不会被覆盖。
    """
    src = Path(getattr(sys, "_MEIPASS", "")) / "knowledge" / "cards_seed"
    if not src.is_dir():
        return 0                      # 非打包运行：仓库里本来就有卡
    dst = DATA / "knowledge" / "cards"
    if list(dst.glob("*.jsonl")):
        return 0
    copied = 0
    for item in src.rglob("*"):
        target = dst / item.relative_to(src)
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            copied += 1
    return copied


_seeded = _seed_cards()
if _seeded:
    print(f"已铺开出厂经验卡：{_seeded} 个文件 → {DATA / 'knowledge' / 'cards'}")

from web.server import app  # noqa: E402 —— 必须在 DATA_DIR 设好之后再导入

HOST = "127.0.0.1"
PORT = int(os.environ.get("CGL_PORT", "8777"))


def _port_busy(port: int) -> bool:
    import socket
    with socket.socket() as sock:
        sock.settimeout(0.3)
        return sock.connect_ex((HOST, port)) == 0


def main() -> None:
    if _port_busy(PORT):
        print(f"端口 {PORT} 已经被占用：多半是已经有一个本程序在跑。")
        print("同一个 MT5 账户不要同时跑两个实例，否则两边会各下一套单。")
        print("确实要并存，请用环境变量 CGL_PORT 指定另一个端口，并且只让其中一个开实盘下单。")
        sys.exit(1)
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
