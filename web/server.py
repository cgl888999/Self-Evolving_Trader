"""实战看盘服务。启动：python -m web.server  然后打开 http://127.0.0.1:8777/

只绑定 127.0.0.1。/replay/ 下是原来的回放器（viz 目录）。
"""
from __future__ import annotations
import math
import sys
import threading
import time
from contextlib import asynccontextmanager
from uuid import uuid4
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from sim import config as C
from sim.config import CYCLES
from web.card_browser import browse_cards
from web import live as live_mod
from web import trade_stats
from web.live import LiveEngine, flush_all_trades, saved_market

try:                      # 交易模块由另一路并行开发，未就绪时不能让整个服务起不来
    from web import mt5_trade
except Exception:         # noqa: BLE001 —— 导入期的任何异常都只降级为「模块未就绪」
    mt5_trade = None

TRADE_UNAVAILABLE = "交易模块未就绪"
ACCOUNT_TTL = 1.0         # 和 /api/state 的 1 秒轮询对齐；再长会和 MT5 终端显示对不上

STATIC = Path(__file__).resolve().parent / "static"
BINANCE_GUIDE = STATIC / "binance-guide"
CLOUD_GUIDE = STATIC / "cloud-guide"
VIZ = ROOT / "viz"
PORT = 8777
RUN_ID = uuid4().hex

manager = None
engine = None


@asynccontextmanager
async def _lifespan(_app):
    threading.Thread(target=(manager or engine).start, daemon=True).start()
    try:
        yield
    finally:
        (manager or engine).stop()


app = FastAPI(title="Self-Evolving Trader Live", lifespan=_lifespan)


@app.middleware("http")
async def _static_cache_headers(request: Request, call_next):
    """静态资源每次都回源校验：改了 app.js/style.css 后页面刷新就生效，不吃旧缓存。"""
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response
if C.MULTI_MARKET_ENABLED:
    from web.markets import MarketManager
    manager = MarketManager()
else:
    symbol, interval, source = saved_market()
    engine = LiveEngine(symbol, interval, source=source)


# ---------------- 交易账户 / 下单开关 ----------------
_account_lock = threading.Lock()
_account_cache = {"ts": 0.0, "data": None, "busy": False}


def _account_fallback(error: str = TRADE_UNAVAILABLE) -> dict:
    return {"key": None, "path": "", "label": "", "login": None, "server": "",
            "currency": "", "balance": None, "equity": None, "margin_free": None,
            "leverage": None, "company": "", "connected": False, "trade_mode": None,
            "error": error}


def _safe_account(account: dict) -> dict:
    """账户信息直接进 JSON：把非有限浮点和未知类型挡掉，别让 NaN 把 /api/state 打挂。"""
    out = {}
    for key, value in account.items():
        if isinstance(value, float):
            out[str(key)] = value if math.isfinite(value) else None
        elif value is None or isinstance(value, (str, int, bool)):
            out[str(key)] = value
        else:
            out[str(key)] = str(value)
    return out


def _account_snapshot() -> dict:
    """当前账户快照。账户是全局的，多市场共用一份缓存，3 秒内只查一次终端。"""
    if mt5_trade is None:
        return _account_fallback()
    now = time.monotonic()
    with _account_lock:
        cached = _account_cache["data"]
        if cached is not None and now - _account_cache["ts"] < ACCOUNT_TTL:
            return cached
        if _account_cache["busy"]:
            # 别的线程正在查终端：先给上一份，别把每秒一次的 state 轮询堵住
            return cached or _account_fallback("正在读取交易账户…")
        _account_cache["busy"] = True
    data, error = None, ""
    try:
        data = mt5_trade.active_account()
    except Exception as exc:            # noqa: BLE001 —— 终端异常不能让页面挂掉
        error = f"读取交易账户失败：{exc}"
    finally:
        with _account_lock:
            _account_cache["busy"] = False
    data = _account_fallback(error or "账户信息不可用") if not isinstance(data, dict) else _safe_account(data)
    with _account_lock:
        _account_cache["ts"], _account_cache["data"] = time.monotonic(), data
    return data


def _cache_account(account):
    if isinstance(account, dict):
        with _account_lock:
            _account_cache["ts"], _account_cache["data"] = time.monotonic(), _safe_account(account)


def _invalidate_account():
    with _account_lock:
        _account_cache["ts"], _account_cache["data"] = 0.0, None


def _market_target(market_id: str | None = None):
    """取某个市场对应的 LiveEngine；「该市场是否下单」是每路自己的属性。"""
    if manager is not None:
        with manager.lock:
            if market_id and market_id in manager.engines:
                return manager.engines[market_id]
            return manager.engines.get(manager.active)
    return engine


def _trade_snapshot(market_id: str | None = None) -> dict:
    """/api/state 的 trading 字段：全局开关 + 风险百分比 + 当前市场是否下单。"""
    enabled, risk_pct, error = False, 1.0, ""
    if mt5_trade is None:
        error = TRADE_UNAVAILABLE
    else:
        try:
            cfg = mt5_trade.trade_config() or {}
            enabled = bool(cfg.get("enabled"))
            value = float(cfg.get("risk_pct", 1.0))
            if math.isfinite(value):
                risk_pct = max(0.1, min(10.0, value))
        except Exception as exc:        # noqa: BLE001
            error = f"读取下单设置失败：{exc}"
    # 逐市场开关由 LiveEngine 持有（trade_market_on），默认打开
    market_on = bool(getattr(_market_target(market_id), "trade_market_on", True))
    data = {"enabled": enabled, "risk_pct": risk_pct, "market_on": market_on}
    # 当前品种的最小手/步长：直接读 MT5 的合约规格，读不到就不给（页面显示"—"）
    target = _market_target(market_id)
    if mt5_trade is not None and getattr(target, "source", "") == "mt5":
        try:
            spec = mt5_trade.symbol_spec(getattr(target, "symbol", "")) or {}
            if spec.get("vol_min"):
                data["min_lot"] = float(spec["vol_min"])
            if spec.get("vol_step"):
                data["lot_step"] = float(spec["vol_step"])
        except Exception:               # noqa: BLE001 —— 规格读不到不影响开关本身
            pass
    if error:
        data["error"] = error
    return data


def _set_market_switch(market_id: str | None, on: bool):
    """逐市场开关走各引擎的 set_config，才能一起写进多路/单路设置档。"""
    if manager is not None:
        return manager.set_config({"trade_market": on}, market_id)
    return engine.set_config({"trade_market": on})


if manager is not None:
    @app.get('/api/markets')
    def api_markets():
        return manager.list_markets()

    @app.post('/api/markets')
    async def api_add_markets(req: Request):
        return await run_in_threadpool(manager.add, await req.json())

    @app.post('/api/markets/{market_id}/select')
    def api_select_market(market_id: str):
        return manager.select(market_id)

    @app.delete('/api/markets/{market_id}')
    def api_remove_market(market_id: str):
        return manager.remove(market_id)


def _read(method, *args):
    if manager is not None:
        data = manager.read(method, *args)
    else:
        data = getattr(engine, method)(*args)
        if method in ('state', 'get_config'):
            data = dict(data, multi_market=False)
    if method == 'state':
        data['run_id'] = RUN_ID
        # 账户和下单开关是全局的，每个市场都挂一份，页面切市场不用再单独拉
        data['account'] = _account_snapshot()
        data['trading'] = _trade_snapshot(data.get('market_id'))
    return JSONResponse(data)


def _asset_version() -> str:
    """前端资源版本号：取 app.js/style.css 的修改时间，改完不用手动改 ?v=。"""
    latest = 0
    for name in ("app.js", "style.css"):
        try:
            latest = max(latest, int((STATIC / name).stat().st_mtime))
        except OSError:
            pass
    return str(latest or 0)


@app.get("/")
def index():
    try:
        html = (STATIC / "index.html").read_text(encoding="utf-8")
    except OSError:
        return JSONResponse({"error": "index.html 缺失"}, status_code=500)
    return HTMLResponse(html.replace("__ASSET_V__", _asset_version()),
                        headers={"Cache-Control": "no-store"})


@app.get("/api/state")
def api_state():
    return _read('state')


@app.get("/api/bars")
def api_bars():
    return _read('bars')


@app.get("/api/heat")
def api_heat(since: int = 0):
    return _read('heat_payload', since)


@app.get("/api/trace")
def api_trace():
    return _read('trace')


@app.post("/api/toggle")
def api_toggle(req: Request):
    if manager is not None:
        return JSONResponse(manager.toggle(req.headers.get('x-market-id')))
    return JSONResponse({"paused": engine.toggle_pause()})


@app.post("/api/switch")
async def api_switch(req: Request):
    body = await req.json()
    if manager is not None:
        return await run_in_threadpool(manager.set_config, body, req.headers.get('x-market-id'), switch_only=True)
    return JSONResponse(engine.request_switch(body.get("symbol"), body.get("interval"), body.get("source")))


@app.post("/api/analyze")
async def api_analyze(req: Request):
    """立即分析一次；body.full=true 时清空上下文后按全量数据重新分析。"""
    target = _market_target(req.headers.get('x-market-id'))
    try:
        body = await req.json()
    except Exception:                            # 老前端不带 body，按普通立即分析处理
        body = {}
    full = isinstance(body, dict) and body.get("full") is True
    try:
        result = await run_in_threadpool(target.request_analysis, full)
    except Exception as exc:                     # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"触发分析失败：{exc}"})
    return JSONResponse(result)


@app.get("/api/trade-stats")
def api_trade_stats(days: int = 90):
    """本程序开的单的战绩统计（按 magic 区间识别，不含手工单和其它 EA）。"""
    return JSONResponse(trade_stats.summary(days))


@app.get("/api/symbols")
def api_symbols(source: str = "mt5"):
    """某个数据源可用的品种清单。MT5 直接读终端目录，供「批量添加市场」勾选。"""
    if source not in live_mod._FEEDS:
        return JSONResponse({"ok": False, "error": "不支持的数据源", "source": source, "symbols": []})
    try:
        symbols = live_mod._presets(source)
    except Exception as exc:                     # 终端没连上时别 500，让页面走手填兜底
        return JSONResponse({"ok": False, "error": str(exc), "source": source, "symbols": []})
    return JSONResponse({"ok": True, "source": source, "symbols": list(symbols)})


@app.get("/api/config")
def api_config():
    return _read('get_config')


@app.post("/api/config")
async def api_set_config(req: Request):
    body = await req.json()
    if manager is not None:
        return await run_in_threadpool(manager.set_config, body, req.headers.get('x-market-id'))
    result = engine.set_config(body)
    if result.get('config') is not None:
        result['config']['multi_market'] = False
    return JSONResponse(result)


@app.get('/api/accounts')
def api_accounts(refresh: int = 0):
    """交易账户列表、当前连接账户和下单开关。"""
    trading = _trade_snapshot()
    if mt5_trade is None:
        return JSONResponse({"ok": False, "error": TRADE_UNAVAILABLE,
                             "active": _account_fallback(), "accounts": [], "trading": trading})
    try:
        rows = mt5_trade.accounts(refresh=bool(refresh))
        active = mt5_trade.active_account()
    except Exception as exc:            # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"读取交易账户失败：{exc}",
                             "active": _account_fallback(str(exc)), "accounts": [], "trading": trading})
    rows = [_safe_account(row) if isinstance(row, dict) else {"key": str(row), "connected": False}
            for row in (rows if isinstance(rows, list) else [])]
    if isinstance(active, dict):
        active = _safe_account(active)
        _cache_account(active)
    else:
        active = _account_fallback("账户信息不可用")
    return JSONResponse({"ok": True, "active": active, "accounts": rows, "trading": trading},
                        headers={"Cache-Control": "no-store"})


@app.post('/api/accounts/select')
async def api_select_account(req: Request):
    if mt5_trade is None:
        return JSONResponse({"ok": False, "error": TRADE_UNAVAILABLE})
    try:
        body = await req.json()
    except Exception:                   # noqa: BLE001
        body = None
    key = body.get('key') if isinstance(body, dict) else None
    if not isinstance(key, str) or not key.strip():
        return JSONResponse({"ok": False, "error": "请选择交易账户"})
    # MT5 是进程级单会话：切走之后旧账户上的挂单/持仓就再也管不到了，
    # 所以必须先把所有市场的真实单据收掉，收尾失败就不切。
    try:
        flushed = await run_in_threadpool(flush_all_trades, "切换账户")
    except Exception as exc:            # noqa: BLE001
        return JSONResponse({"ok": False, "flushed": 0,
                             "error": f"切换前收尾真实仓位失败，已取消切换：{exc}"})
    try:
        result = await run_in_threadpool(mt5_trade.switch_account, key.strip())
    except Exception as exc:            # noqa: BLE001
        return JSONResponse({"ok": False, "flushed": flushed,
                             "error": f"切换交易账户失败：{exc}"})
    _invalidate_account()
    if not isinstance(result, dict):
        result = {"ok": True, "account": result}
    if result.get("ok"):
        _cache_account(result.get("account"))
    result.setdefault("flushed", flushed)
    return JSONResponse(result)


@app.get('/api/trade')
def api_trade(req: Request):
    return JSONResponse(_trade_snapshot(req.headers.get('x-market-id')))


@app.post('/api/trade')
async def api_set_trade(req: Request):
    try:
        body = await req.json()
    except Exception:                   # noqa: BLE001
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "请求格式错误"})
    market_id = req.headers.get('x-market-id') or 'default'
    updates, changed = {}, []
    if 'enabled' in body:
        if not isinstance(body['enabled'], bool):
            return JSONResponse({"ok": False, "error": "参数错误：enabled 必须是 true 或 false"})
        updates['enabled'] = body['enabled']
        changed.append('实盘下单')
    if 'risk_pct' in body:
        try:
            value = float(body['risk_pct'])
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "参数错误：risk_pct 必须是数字"})
        if not math.isfinite(value):
            return JSONResponse({"ok": False, "error": "参数错误：risk_pct 必须是有限数字"})
        updates['risk_pct'] = max(0.1, min(10.0, value))
        changed.append('风险百分比')
    market_on = body.get('market_on')
    if market_on is not None and not isinstance(market_on, bool):
        return JSONResponse({"ok": False, "error": "参数错误：market_on 必须是 true 或 false"})
    if updates:
        if mt5_trade is None:
            return JSONResponse({"ok": False, "error": TRADE_UNAVAILABLE})
        try:
            await run_in_threadpool(lambda: mt5_trade.set_trade_config(**updates))
        except Exception as exc:        # noqa: BLE001
            return JSONResponse({"ok": False, "error": f"保存下单设置失败：{exc}"})
    if market_on is not None:
        try:
            result = await run_in_threadpool(_set_market_switch, market_id, market_on)
        except Exception as exc:        # noqa: BLE001
            return JSONResponse({"ok": False, "error": f"保存市场下单开关失败：{exc}"})
        if not isinstance(result, dict) or not result.get("ok"):
            message = result.get("error") if isinstance(result, dict) else ""
            return JSONResponse({"ok": False, "error": message or "市场下单开关未能保存"})
        changed.append('本市场下单')
    data = _trade_snapshot(market_id)
    data.update(ok=True, changed=changed)
    return JSONResponse(data)


@app.get("/api/experience-cards")
def api_experience_cards(source: str = "backtest", cycle: str = CYCLES[0], page: int = Query(1, ge=1)):
    if source not in ("backtest", "live") or cycle not in CYCLES:
        return JSONResponse({"error": "无效的经验卡来源或市场周期"}, status_code=400)
    return JSONResponse(browse_cards(source, cycle, page), headers={"Cache-Control": "no-store"})


@app.get("/api/card-feedback")
def api_card_feedback(limit: int = Query(30, ge=0, le=200)):
    """经验卡使用反馈：汇总 + 最近被使用过的卡的正/负贡献明细（只读）。"""
    try:
        from sim import card_feedback
        data = card_feedback.details(limit=limit)
    except Exception as exc:            # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"读取经验卡反馈失败：{exc}"},
                            status_code=500)
    data["ok"] = True
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@app.post("/api/feishu/test")
def api_feishu_test(req: Request):
    if req.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return JSONResponse({"ok": False, "error": "请从飞书通知设置中发起测试"}, status_code=415)
    target = manager.selected()[1] if manager is not None else engine
    return JSONResponse(target.test_feishu())


@app.get("/api/stream")
def api_stream():
    """AI 实时分析：SSE 流式推送（思考 + 正文增量）。"""
    return StreamingResponse((manager or engine).stream_events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")
if BINANCE_GUIDE.exists():
    app.mount("/binance-guide", StaticFiles(directory=BINANCE_GUIDE, html=True), name="binance-guide")
if CLOUD_GUIDE.exists():
    app.mount("/cloud-guide", StaticFiles(directory=CLOUD_GUIDE, html=True), name="cloud-guide")
if VIZ.exists():
    app.mount("/replay", StaticFiles(directory=VIZ, html=True), name="replay")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
