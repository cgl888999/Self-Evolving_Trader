"""回放服务：把 episodes/*.json 复制进 viz/，生成 index.json，起本地回放服务。

默认端口 8778，不和实战看盘服务（8777）冲突，可以同时开着。
用法：
  python viz/serve.py                 # http://127.0.0.1:8778/replay.html
  python viz/serve.py --port 8790     # 自定义端口
  python viz/serve.py --host 127.0.0.1 --port 8778 --no-sync
"""
from __future__ import annotations

import argparse
import http.server
import json
import os
import shutil
import socketserver
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EP = ROOT / "episodes"
VIZ = ROOT / "viz"
DEFAULT_PORT = 8778      # 8777 留给 web.server（实战看盘）


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def sync() -> list[str]:
    names = []
    for p in sorted(EP.glob("ep_*.json")):
        shutil.copy2(p, VIZ / p.name)
        names.append(p.name)
    (VIZ / "index.json").write_text(json.dumps(names, ensure_ascii=False), encoding="utf-8")
    print(f"同步 {len(names)} 局到 viz/，index.json 已更新")
    return names


class _Handler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")   # 回放页和索引每次刷新都取最新
        super().end_headers()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="回测回放服务（默认 8778，不占用实战的 8777）")
    ap.add_argument("--port", type=int, default=int(os.environ.get("BACKTEST_PORT", DEFAULT_PORT)),
                    help=f"监听端口（默认 {DEFAULT_PORT}）")
    ap.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    ap.add_argument("--no-sync", action="store_true", help="不重新复制 episodes/ 到 viz/")
    args = ap.parse_args(argv)

    if not args.no_sync:
        sync()
    if not (VIZ / "replay.html").exists():
        print(f"[ERROR] 找不到 {VIZ / 'replay.html'}")
        return 1
    os.chdir(VIZ)
    try:
        with _Server((args.host, args.port), _Handler) as httpd:
            print(f"回放服务已起: http://{args.host}:{args.port}/replay.html")
            print(f"（实战服务继续用 8777，互不影响；Ctrl+C 停止）")
            try:
                httpd.serve_forever()
            except KeyboardInterrupt:
                pass
    except OSError as exc:
        print(f"[ERROR] 端口 {args.port} 启动失败：{exc}（换一个 --port 试试）")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
