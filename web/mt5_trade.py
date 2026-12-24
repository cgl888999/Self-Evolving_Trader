"""MT5 实盘执行层 + 多账户管理。

- 进程级单会话：MetaTrader5 Python 包同一时间只能连一个终端，所有连接/切换/下单都走同一把锁。
- 真实 `import MetaTrader5` 只在运行时发生；测试通过 `set_module_for_tests(fake)` 注入假模块，
  不会碰真实终端，也不会发真实订单。
- 所有写操作失败只返回 ok=False 并记 `last_errors()`，绝不把异常抛给调用方。
- 账户注册表 `web/.mt5_accounts.json` 只存终端路径，不存账号密码（已 gitignore）。
"""
from __future__ import annotations

import collections
import datetime as _dt
import inspect
import json
import logging
import math
import os
import threading
import time
import zlib
from pathlib import Path

_LOG = logging.getLogger(__name__)

_WEB_DIR = Path(__file__).resolve().parent
try:                                  # 可写数据目录：打包后由启动器指到 exe 同级的 data/
    from sim.config import DATA_DIR as _DATA_DIR
except Exception:                     # noqa: BLE001 —— 极端情况下退回代码目录
    _DATA_DIR = _WEB_DIR.parent
ACCOUNTS_FILE = _DATA_DIR / "web" / ".mt5_accounts.json"   # 账户注册表（只存路径，已 gitignore）
TRADE_CFG_FILE = _DATA_DIR / "web" / ".trade_cfg.json"     # 实盘开关与风险配置（已 gitignore）

DEFAULT_ACCOUNT_KEY = "kvb"
DEFAULT_TERMINALS = (
    r"E:\kvb\terminal64.exe",
    r"E:\kvb2\terminal64.exe",
)

_DEFAULT_TRADE_CFG = {"enabled": True, "risk_pct": 1.0, "comment_prefix": "SET"}
_COMMENT_LIMIT = 31          # MT5 comment 字段上限
_DEVIATION = 20              # 市价单允许滑点（点）
_MAX_ERRORS = 50             # last_errors 环形缓冲长度

_lock = threading.RLock()    # 会话、账户、下单共用（可重入）
_mt5 = None                  # 当前已 initialize 的模块（真实或测试注入）
_test_module = None          # 测试注入的假模块；None 表示走真实 MetaTrader5
_session_path = None         # 当前会话对应的终端路径
_account_cache = {}          # key -> 最近一次探测到的账户信息（只在内存，不落盘）
_callbacks = []              # 账户切换完成回调（锁外触发）
_before_callbacks = []       # 账户切换前回调（旧会话仍有效、持锁触发，用于撤单/平仓）
_errors = collections.deque(maxlen=_MAX_ERRORS)

# MT5 常量兜底值（假模块没提供常量时使用，数值与官方一致）
_CONST_DEFAULTS = {
    "ORDER_TYPE_BUY": 0, "ORDER_TYPE_SELL": 1,
    "ORDER_TYPE_BUY_LIMIT": 2, "ORDER_TYPE_SELL_LIMIT": 3,
    "ORDER_TYPE_BUY_STOP": 4, "ORDER_TYPE_SELL_STOP": 5,
    "ORDER_TYPE_BUY_STOP_LIMIT": 6, "ORDER_TYPE_SELL_STOP_LIMIT": 7,
    "ORDER_FILLING_FOK": 0, "ORDER_FILLING_IOC": 1, "ORDER_FILLING_RETURN": 2,
    "ORDER_TIME_GTC": 0,
    "TRADE_ACTION_DEAL": 1, "TRADE_ACTION_PENDING": 5,
    "TRADE_ACTION_SLTP": 6, "TRADE_ACTION_MODIFY": 7, "TRADE_ACTION_REMOVE": 8,
    "POSITION_TYPE_BUY": 0, "POSITION_TYPE_SELL": 1,
    "TRADE_RETCODE_DONE": 10009, "TRADE_RETCODE_DONE_PARTIAL": 10010,
    "TRADE_RETCODE_PLACED": 10008, "TRADE_RETCODE_INVALID_FILL": 10030,
}


# ---------------------------------------------------------------- 基础工具

def _const(mt5, name, default=None):
    """取 MT5 常量；假模块未定义时用官方兜底值。"""
    if default is None:
        default = _CONST_DEFAULTS.get(name, 0)
    return getattr(mt5, name, default)


def _field(obj, name, default=None):
    """兼容 namedtuple / SimpleNamespace / dict 的结果读取。"""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _int_field(obj, name, default=0):
    value = _field(obj, name, default)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float_field(obj, name, default=0.0):
    value = _field(obj, name, default)
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _opt_int(value):
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _opt_float(value):
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _last_error(mt5):
    try:
        return mt5.last_error()
    except Exception:
        return ""


def _shutdown_quiet(mt5):
    if mt5 is None:
        return
    try:
        mt5.shutdown()
    except Exception:
        pass


def _read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except Exception as exc:
        _LOG.warning("读取 %s 失败：%s", path, exc)
        return default


def _write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _record_error(op, error, *, retcode=None, request=None, symbol=None, ticket=None):
    item = {
        "time": time.time(),
        "op": op,
        "error": str(error),
        "retcode": retcode,
        "symbol": symbol,
        "ticket": ticket,
    }
    if request is not None:
        item["request"] = request
    _errors.append(item)
    text = str(error)
    if retcode is not None and f"retcode={retcode}" not in text:
        text = f"{text}（retcode={retcode}）"
    _LOG.warning("MT5 %s 失败：%s", op, text)


def _fail(op, error, *, retcode=None, request=None, comment="", ticket=None, symbol=None):
    _record_error(op, error, retcode=retcode, request=request, symbol=symbol, ticket=ticket)
    return {
        "ok": False,
        "ticket": ticket,
        "retcode": retcode,
        "comment": comment or str(error),
        "request": request,
        "error": str(error),
    }


def _clip(text, limit=_COMMENT_LIMIT):
    s = " ".join(str(text or "").split())
    return s[:limit].rstrip()


# ---------------------------------------------------------------- 模块注入 / 会话

def set_module_for_tests(fake):
    """测试注入假 MetaTrader5 模块；传 None 恢复真实模块（仍只在运行时 import）。"""
    global _test_module, _mt5, _session_path
    with _lock:
        if _mt5 is not None and _mt5 is not fake:
            _shutdown_quiet(_mt5)
        _test_module = fake
        _mt5 = None
        _session_path = None
        if fake is None:
            _account_cache.clear()


def _load_mt5():
    """取当前使用的 MT5 模块：测试注入优先，否则运行时才 import 真实包。"""
    if _test_module is not None:
        return _test_module
    try:
        import MetaTrader5 as mt5
    except ImportError as exc:
        raise RuntimeError("无法加载 MetaTrader5 Python 包，请使用启动脚本安装与当前 Python 匹配的版本") from exc
    return mt5


def _initialize(mt5, path=None):
    if path:
        return mt5.initialize(str(path), timeout=3000)
    return mt5.initialize(timeout=3000)


def _connect(path=None):
    """新建会话：initialize 指定终端并确认已连接，失败抛 RuntimeError。"""
    mt5 = _load_mt5()
    if path and _test_module is None and not Path(path).exists():
        raise RuntimeError(f"MT5 终端路径不存在：{path}")
    try:
        ok = _initialize(mt5, path)
    except Exception as exc:
        _shutdown_quiet(mt5)
        raise RuntimeError(f"MT5 终端初始化异常：{exc}") from exc
    if not ok:
        err = _last_error(mt5)
        _shutdown_quiet(mt5)
        raise RuntimeError(f"MT5 终端连接失败，请打开终端并登录：{err}")
    try:
        info = mt5.terminal_info()
    except Exception:
        info = None
    if info is None or not getattr(info, "connected", False):
        _shutdown_quiet(mt5)
        raise RuntimeError("MT5 终端未连接经纪商，请检查登录和网络")
    return mt5


def _drop_session():
    global _mt5, _session_path
    if _mt5 is not None:
        _shutdown_quiet(_mt5)
    _mt5 = None
    _session_path = None


def terminal():
    """返回已 initialize 且 connected 的 MT5 模块（进程级单会话，加锁）。"""
    global _mt5, _session_path
    with _lock:
        if _mt5 is not None:
            try:
                info = _mt5.terminal_info()
            except Exception:
                info = None
            if info is not None and getattr(info, "connected", False):
                return _mt5
            _shutdown_quiet(_mt5)
            _mt5 = None
            _session_path = None
        path = _active_path()
        mt5 = _connect(path)
        _mt5 = mt5
        _session_path = path
        return mt5


# ---------------------------------------------------------------- 账户注册表

def _discover_accounts():
    """扫描默认终端路径，存在才算。"""
    entries = []
    for raw in DEFAULT_TERMINALS:
        try:
            path = Path(raw)
            if not path.exists():
                continue
            name = path.parent.name or path.stem
            key = name.lower()
            used = {e["key"] for e in entries}
            base, idx = key, 2
            while key in used:
                key = f"{base}_{idx}"
                idx += 1
            entries.append({"key": key, "path": str(path), "label": name})
        except OSError:
            continue
    return entries


def _load_registry():
    """读取账户注册表；文件不存在或损坏时按默认终端发现结果初始化（不落盘，改时再存）。"""
    data = _read_json(ACCOUNTS_FILE, None)
    if isinstance(data, dict) and isinstance(data.get("accounts"), list):
        entries = []
        seen_keys = set()
        seen_paths = set()
        for item in data["accounts"]:
            if not isinstance(item, dict):
                continue
            path = str(item.get("path") or "").strip()
            if not path:
                continue
            norm = os.path.normcase(os.path.abspath(path))
            if norm in seen_paths:
                continue
            key = str(item.get("key") or "").strip() or (Path(path).parent.name.lower() or "account")
            base, idx = key, 2
            while key in seen_keys:
                key = f"{base}_{idx}"
                idx += 1
            seen_keys.add(key)
            seen_paths.add(norm)
            entries.append({
                "key": key,
                "path": path,
                "label": str(item.get("label") or key),
            })
        active = str(data.get("active") or "").strip()
        keys = {e["key"] for e in entries}
        if active not in keys:
            active = entries[0]["key"] if entries else DEFAULT_ACCOUNT_KEY
        return {"active": active, "accounts": entries}
    entries = _discover_accounts()
    keys = {e["key"] for e in entries}
    active = DEFAULT_ACCOUNT_KEY if DEFAULT_ACCOUNT_KEY in keys else (entries[0]["key"] if entries else DEFAULT_ACCOUNT_KEY)
    return {"active": active, "accounts": entries}


def _save_registry(reg):
    _write_json(ACCOUNTS_FILE, {
        "active": reg.get("active") or DEFAULT_ACCOUNT_KEY,
        "accounts": [
            {"key": e["key"], "path": e["path"], "label": e.get("label") or e["key"]}
            for e in reg.get("accounts", [])
        ],
    })


def _active_path():
    reg = _load_registry()
    key = reg["active"]
    for entry in reg["accounts"]:
        if entry["key"] == key:
            return entry["path"]
    return None


def _empty_account(entry):
    return {
        "key": entry.get("key"),
        "path": entry.get("path"),
        "label": entry.get("label") or entry.get("key"),
        "login": None,
        "server": None,
        "currency": None,
        "balance": None,
        "equity": None,
        "margin_free": None,
        "leverage": None,
        "company": None,
        "connected": False,
        "trade_mode": None,
        "error": None,
    }


def _probe_account(mt5, entry):
    """从当前会话读取账户与终端信息，失败不抛异常，写进 error 字段。"""
    item = _empty_account(entry)
    try:
        tinfo = mt5.terminal_info()
        item["connected"] = bool(tinfo is not None and getattr(tinfo, "connected", False))
        acct = mt5.account_info()
        if acct is None:
            item["error"] = f"无法读取账户信息：{_last_error(mt5)}"
            return item
        item.update({
            "login": _opt_int(_field(acct, "login")),
            "server": _field(acct, "server"),
            "currency": _field(acct, "currency"),
            "balance": _opt_float(_field(acct, "balance")),
            "equity": _opt_float(_field(acct, "equity")),
            "margin_free": _opt_float(_field(acct, "margin_free")),
            "leverage": _opt_int(_field(acct, "leverage")),
            "company": _field(acct, "company"),
            "trade_mode": _opt_int(_field(acct, "trade_mode")),
        })
    except Exception as exc:
        item["error"] = str(exc)
    return item


def accounts(refresh=False):
    """列出注册账户。当前账户实时探测，其余账户用最近一次缓存（未连接）。"""
    with _lock:
        reg = _load_registry()
        active = reg["active"]
        result = []
        for entry in reg["accounts"]:
            if entry["key"] == active:
                if refresh:
                    _drop_session()
                try:
                    mt5 = terminal()
                    info = _probe_account(mt5, entry)
                    _account_cache[entry["key"]] = dict(info)
                except Exception as exc:
                    info = _empty_account(entry)
                    info["error"] = str(exc)
                result.append(info)
            else:
                cached = _account_cache.get(entry["key"])
                if cached:
                    info = dict(cached)
                    info["connected"] = False
                else:
                    info = _empty_account(entry)
                result.append(info)
        return result


def active_account():
    """当前激活账户的完整信息（结构同 accounts() 的单项）。"""
    with _lock:
        reg = _load_registry()
        key = reg["active"]
        for item in accounts():
            if item["key"] == key:
                return item
        return _empty_account({"key": key, "path": None, "label": key})


def add_account(path, label=None):
    """注册一个终端路径（可传目录或 terminal64.exe）。只存路径不存密码。"""
    try:
        with _lock:
            raw = str(path or "").strip().strip('"')
            if not raw:
                return {"ok": False, "account": None, "error": "终端路径不能为空"}
            p = Path(raw)
            if p.is_dir():
                p = p / "terminal64.exe"
            if not p.exists():
                return {"ok": False, "account": None, "error": f"终端不存在：{p}"}
            resolved = str(p.resolve())
            reg = _load_registry()
            norm = os.path.normcase(os.path.abspath(resolved))
            for entry in reg["accounts"]:
                if os.path.normcase(os.path.abspath(entry["path"])) == norm:
                    return {"ok": True, "account": dict(entry), "error": None}
            name = p.parent.name or p.stem
            base_key = (name or "account").lower()
            used = {e["key"] for e in reg["accounts"]}
            key, idx = base_key, 2
            while key in used:
                key = f"{base_key}_{idx}"
                idx += 1
            entry = {
                "key": key,
                "path": resolved,
                "label": str(label).strip() if label else name,
            }
            reg["accounts"].append(entry)
            _save_registry(reg)
            return {"ok": True, "account": dict(entry), "error": None}
    except Exception as exc:
        _record_error("add_account", str(exc))
        return {"ok": False, "account": None, "error": str(exc)}


def _invoke_callback(cb, key):
    """回调兼容无参与单参两种写法。"""
    try:
        sig = inspect.signature(cb)
        accepts_arg = any(
            p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                       inspect.Parameter.POSITIONAL_OR_KEYWORD,
                       inspect.Parameter.VAR_POSITIONAL)
            for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_arg = False
    if accepts_arg:
        cb(key)
    else:
        cb()


def _fire_account_change(key):
    for cb in list(_callbacks):
        try:
            _invoke_callback(cb, key)
        except Exception as exc:
            _LOG.warning("MT5 账户切换回调失败：%s", exc)


def on_account_change(cb):
    """注册账户切换完成回调（mt5_feed 用它清品种缓存）；在锁外触发，可安全调其它模块。"""
    if cb is not None and cb not in _callbacks:
        _callbacks.append(cb)
    return cb


def _fire_before_account_change(key):
    for cb in list(_before_callbacks):
        try:
            _invoke_callback(cb, key)
        except Exception as exc:
            _LOG.warning("MT5 账户切换前回调失败：%s", exc)


def on_before_account_change(cb):
    """注册账户切换前回调：旧会话仍有效、持锁触发，用于撤单/平仓（live.flush_all_trades）。"""
    if cb is not None and cb not in _before_callbacks:
        _before_callbacks.append(cb)
    return cb


def switch_account(key):
    """切换终端账户：切换前回调（撤单/平仓）→ shutdown 旧会话 → initialize 新路径 → 锁外触发回调。

    连接失败会先回退到原账户再返回 ok=False；切换完成回调在释放 _lock 之后才触发，
    避免与 /api/state 线程的引擎锁形成 ABBA 死锁。
    """
    global _mt5, _session_path
    key = str(key or "").strip()
    result = None
    with _lock:
        reg = _load_registry()
        target = next((e for e in reg["accounts"] if e["key"] == key), None)
        if target is None:
            msg = f"未知账户：{key}"
            _record_error("switch_account", msg)
            result = {"ok": False, "account": active_account(), "error": msg}
        else:
            prev_key = reg["active"]
            prev_entry = next((e for e in reg["accounts"] if e["key"] == prev_key), None)
            # 旧会话还有效时先让各引擎撤掉挂单、平掉持仓，避免旧账户留单
            _fire_before_account_change(key)
            _drop_session()
            try:
                mt5 = _connect(target["path"])
                _mt5 = mt5
                _session_path = target["path"]
                reg["active"] = key
                _save_registry(reg)
                info = _probe_account(mt5, target)
                _account_cache[key] = dict(info)
                result = {"ok": True, "account": info, "error": None}
            except Exception as exc:
                msg = str(exc)
                _record_error("switch_account", msg)
                rollback_ok = False
                if prev_entry is not None:
                    try:
                        mt5 = _connect(prev_entry["path"])
                        _mt5 = mt5
                        _session_path = prev_entry["path"]
                        rollback_ok = True
                    except Exception as exc2:
                        _record_error("switch_account", f"回退账户 {prev_key} 失败：{exc2}")
                if rollback_ok:
                    info = _probe_account(_mt5, prev_entry)
                    _account_cache[prev_key] = dict(info)
                else:
                    info = _empty_account(prev_entry or target)
                    info["error"] = msg
                result = {"ok": False, "account": info, "error": msg}
    if result.get("ok"):
        _fire_account_change(key)
    return result


# ---------------------------------------------------------------- 交易配置

def _load_trade_cfg():
    cfg = dict(_DEFAULT_TRADE_CFG)
    data = _read_json(TRADE_CFG_FILE, None)
    if isinstance(data, dict):
        if "enabled" in data:
            cfg["enabled"] = bool(data["enabled"])
        if "risk_pct" in data:
            try:
                value = float(data["risk_pct"])
                if value > 0:
                    cfg["risk_pct"] = value
            except (TypeError, ValueError):
                pass
        if "comment_prefix" in data and str(data["comment_prefix"]).strip():
            cfg["comment_prefix"] = str(data["comment_prefix"]).strip()
    return cfg


def _save_trade_cfg(cfg):
    _write_json(TRADE_CFG_FILE, {
        "enabled": bool(cfg.get("enabled", True)),
        "risk_pct": float(cfg.get("risk_pct", 1.0)),
        "comment_prefix": str(cfg.get("comment_prefix") or "SET"),
    })


def trade_config():
    with _lock:
        return _load_trade_cfg()


def set_trade_config(**kw):
    with _lock:
        cfg = _load_trade_cfg()
        if "enabled" in kw:
            cfg["enabled"] = bool(kw["enabled"])
        if "risk_pct" in kw:
            try:
                value = float(kw["risk_pct"])
                if value > 0:
                    cfg["risk_pct"] = value
            except (TypeError, ValueError):
                pass
        if "comment_prefix" in kw:
            prefix = str(kw["comment_prefix"] or "").strip()
            if prefix:
                cfg["comment_prefix"] = prefix[:_COMMENT_LIMIT]
        _save_trade_cfg(cfg)
        return dict(cfg)


def trading_enabled():
    return bool(trade_config().get("enabled", True))


def set_trading(enabled):
    return set_trade_config(enabled=bool(enabled))


def _ensure_trading_allowed(op):
    if not trading_enabled():
        raise RuntimeError(f"实盘下单开关已关闭，拒绝执行 {op}")


# ---------------------------------------------------------------- 品种 / 手数 / 注释 / magic

def _require_symbol(mt5, symbol):
    symbol = str(symbol or "").strip()
    if not symbol:
        raise RuntimeError("品种不能为空")
    try:
        selected = mt5.symbol_select(symbol, True)
    except Exception as exc:
        raise RuntimeError(f"MT5 无法选择品种 {symbol}：{exc}") from exc
    if not selected:
        raise RuntimeError(f"MT5 无法选择品种 {symbol}，请确认终端内的完整名称：{_last_error(mt5)}")
    info = mt5.symbol_info(symbol)
    if info is None:
        raise RuntimeError(f"MT5 找不到品种 {symbol}：{_last_error(mt5)}")
    return info


def _tick(mt5, symbol):
    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        raise RuntimeError(f"MT5 无法获取 {symbol} 报价：{_last_error(mt5)}")
    bid = _float_field(tick, "bid")
    ask = _float_field(tick, "ask")
    if bid <= 0 or ask <= 0:
        raise RuntimeError(f"MT5 报价无效：{symbol} bid={bid} ask={ask}")
    return bid, ask


def symbol_spec(symbol):
    """品种规格：digits/point/vol_min/vol_step/stops_level/contract_size。

    终端找不到品种或未连接时返回空 dict（调用方按 falsy 处理），不抛异常。
    """
    try:
        with _lock:
            mt5 = terminal()
            info = _require_symbol(mt5, symbol)
            return {
                "digits": _int_field(info, "digits"),
                "point": _float_field(info, "point"),
                "vol_min": _float_field(info, "volume_min"),
                "vol_step": _float_field(info, "volume_step"),
                "stops_level": _int_field(info, "trade_stops_level"),
                "contract_size": _float_field(info, "trade_contract_size"),
            }
    except Exception as exc:
        _record_error("symbol_spec", str(exc), symbol=str(symbol or ""))
        return {}


def _step_digits(step):
    if step <= 0:
        return 2
    return max(0, min(8, int(round(-math.log10(step)))))


def _floor_to_step(value, step):
    if step <= 0:
        return round(float(value), 8)
    steps = math.floor(float(value) / step + 1e-9)
    return round(steps * step, _step_digits(step))


def _norm_volume(info, volume):
    """手数按 vol_step 向下取整，再夹在 [vol_min, vol_max]。"""
    step = _float_field(info, "volume_step") or 0.01
    vmin = _float_field(info, "volume_min") or step
    vmax = _float_field(info, "volume_max")
    vol = float(volume)
    if not math.isfinite(vol) or vol <= 0:
        raise ValueError(f"手数必须大于 0：{volume}")
    vol = _floor_to_step(vol, step)
    if vol < vmin:
        vol = round(vmin, 8)
    if vmax > 0 and vol > vmax:
        vol = round(vmax, 8)
    if vol <= 0:
        raise ValueError(f"手数无效：{volume}")
    return round(vol, 8)


def calc_volume(symbol, sl_distance, risk_money):
    """按风险金额算手数：risk_money / (sl_distance * contract_size)，向下取整到 vol_step。"""
    result = {
        "volume": 0.0,
        "risk_money": _opt_float(risk_money) or 0.0,
        "actual_risk": 0.0,
        "capped": False,
        "reason": "",
    }
    try:
        sl_distance = float(sl_distance)
        risk_money = float(risk_money)
        if not math.isfinite(sl_distance) or sl_distance <= 0:
            result["reason"] = "止损距离必须大于 0"
            return result
        if not math.isfinite(risk_money) or risk_money <= 0:
            result["reason"] = "风险金额必须大于 0"
            return result
        with _lock:
            mt5 = terminal()
            info = _require_symbol(mt5, symbol)
            contract = _float_field(info, "trade_contract_size")
            if contract <= 0:
                raise RuntimeError(f"品种 {symbol} 合约规模无效：{contract}")
            vmin = _float_field(info, "volume_min") or _float_field(info, "volume_step") or 0.01
            vstep = _float_field(info, "volume_step") or 0.01
            vmax = _float_field(info, "volume_max")
            raw = risk_money / (sl_distance * contract)
            vol = _floor_to_step(raw, vstep)
            capped = False
            reason = ""
            if vol < vmin:
                vol = round(vmin, 8)
                capped = True
                reason = f"按风险计算 {raw:.6g} 手低于最小手数 {vmin:g}，按最小手数下单"
            elif vmax > 0 and vol > vmax:
                vol = round(vmax, 8)
                capped = True
                reason = f"按风险计算 {raw:.6g} 手超过最大手数 {vmax:g}，按最大手数下单"
            else:
                reason = f"风险 {risk_money:g} / (止损距离 {sl_distance:g} × 合约 {contract:g}) = {raw:.4g} 手，向下取整为 {vol:g} 手"
            actual = vol * sl_distance * contract
            result.update({
                "volume": round(vol, 8),
                "risk_money": risk_money,
                "actual_risk": round(actual, 6),
                "capped": capped,
                "reason": reason,
            })
    except Exception as exc:
        result["reason"] = str(exc)
        _record_error("calc_volume", str(exc), symbol=symbol)
    return result


def comment_for(interval, symbol, tag=""):
    """生成 <=31 字符且必含周期的注释；超长时先截断品种名，不丢周期。"""
    iv = str(interval or "").strip()
    sym = str(symbol or "").strip()
    prefix = str(tag or "").strip()
    if not prefix:
        try:
            prefix = str(trade_config().get("comment_prefix") or "").strip()
        except Exception:
            prefix = ""
    prefix = " ".join(prefix.split())
    sym = " ".join(sym.split())
    if not iv and not sym:
        return _clip(prefix or "SET")
    if iv:
        head = f"{prefix} {iv}".strip() if prefix else iv
        if len(head) > _COMMENT_LIMIT:
            # 前缀太长就丢掉前缀，周期本身优先保留
            head = iv
        if len(head) > _COMMENT_LIMIT:
            return head[:_COMMENT_LIMIT].rstrip()
        if not sym:
            return head.rstrip()
        room = _COMMENT_LIMIT - len(head) - 1
        if room <= 0:
            return head.rstrip()
        return (head + " " + sym[:room]).rstrip()
    base = f"{prefix} {sym}".strip()
    return base[:_COMMENT_LIMIT].rstrip() or "SET"


def magic_for(symbol, interval):
    """稳定 magic：crc32(f"{symbol}|{interval}") % 100000 + 770100，跨进程一致。"""
    raw = f"{symbol}|{interval}".encode("utf-8")
    return int(zlib.crc32(raw) % 100000 + 770100)


# ---------------------------------------------------------------- 校验规则

def _price_text(value, digits):
    """按品种 digits 显示价格（报错/提示文字用）；非法 digits 回退 2 位。"""
    try:
        d = max(0, min(8, int(digits)))
    except (TypeError, ValueError):
        d = 2
    try:
        return f"{float(value):.{d}f}"
    except (TypeError, ValueError):
        return str(value)


def _check_entry(kind, side, entry, bid, ask, min_dist, digits=2):
    """挂单入场价相对现价的方向与最小距离（stops_level）。"""
    eps = 1e-9
    e_txt, bid_txt, ask_txt = _price_text(entry, digits), _price_text(bid, digits), _price_text(ask, digits)
    if kind == "stop":
        if side == "buy" and entry < ask + min_dist - eps:
            raise RuntimeError(
                f"买入突破单入场价 {e_txt} 需高于现价卖价 {ask_txt} 至少 {min_dist:g}（stops_level）")
        if side == "sell" and entry > bid - min_dist + eps:
            raise RuntimeError(
                f"卖出突破单入场价 {e_txt} 需低于现价买价 {bid_txt} 至少 {min_dist:g}（stops_level）")
    else:
        if side == "buy" and entry > ask - min_dist + eps:
            raise RuntimeError(
                f"买入限价单入场价 {e_txt} 需低于现价卖价 {ask_txt} 至少 {min_dist:g}（stops_level）")
        if side == "sell" and entry < bid + min_dist - eps:
            raise RuntimeError(
                f"卖出限价单入场价 {e_txt} 需高于现价买价 {bid_txt} 至少 {min_dist:g}（stops_level）")


def _check_stops(side, ref_price, sl, tp, min_dist, context, digits=2, *, check_sl=True, check_tp=True):
    """止损/止盈方向与距参考价的最小距离（stops_level * point）。"""
    eps = 1e-9
    ref_txt = _price_text(ref_price, digits)
    if check_sl and sl:
        sl_txt = _price_text(sl, digits)
        if side == "buy" and sl >= ref_price:
            raise RuntimeError(f"{context}买入单止损 {sl_txt} 必须低于参考价 {ref_txt}")
        if side == "sell" and sl <= ref_price:
            raise RuntimeError(f"{context}卖出单止损 {sl_txt} 必须高于参考价 {ref_txt}")
        if min_dist > 0 and abs(ref_price - sl) < min_dist - eps:
            raise RuntimeError(
                f"{context}止损 {sl_txt} 距参考价 {ref_txt} 仅 {abs(ref_price - sl):g}，"
                f"小于 stops_level 要求的 {min_dist:g}")
    if check_tp and tp:
        tp_txt = _price_text(tp, digits)
        if side == "buy" and tp <= ref_price:
            raise RuntimeError(f"{context}买入单止盈 {tp_txt} 必须高于参考价 {ref_txt}")
        if side == "sell" and tp >= ref_price:
            raise RuntimeError(f"{context}卖出单止盈 {tp_txt} 必须低于参考价 {ref_txt}")
        if min_dist > 0 and abs(tp - ref_price) < min_dist - eps:
            raise RuntimeError(
                f"{context}止盈 {tp_txt} 距参考价 {ref_txt} 仅 {abs(tp - ref_price):g}，"
                f"小于 stops_level 要求的 {min_dist:g}")


def _min_stop_distance(info):
    point = _float_field(info, "point")
    stops_level = _int_field(info, "trade_stops_level")
    if point <= 0 or stops_level <= 0:
        return 0.0
    return stops_level * point


def _fit_stop_price(price, ref, below, min_dist, digits):
    """把单个价位推到距 ref 至少 min_dist 的合法一侧；本来就合法就原样返回。

    below=True 表示该价位应在 ref 下方（买单止损 / 卖单止盈）。
    价位在 ref 错误的一侧时原样返回（那是数据有问题，交给校验直接拒单，不能悄悄改成合法）。
    需要调整时向外多让一个最小价格步长，避免浮点误差刚好卡在 stops_level 边界上被券商拒。
    """
    if not price or min_dist <= 0 or ref <= 0:
        return price
    eps = 1e-9
    step = 10 ** (-int(digits)) if digits and int(digits) > 0 else 0.0
    if below:
        if price >= ref - eps or price <= ref - min_dist + eps:
            return price
        target = ref - min_dist - step
        val = round(math.floor(target / step + 1e-9) * step, int(digits)) if step > 0 else target
        while step > 0 and ref - val < min_dist - eps:
            val = round(val - step, int(digits))
        return val
    if price <= ref + eps or price >= ref + min_dist - eps:
        return price
    target = ref + min_dist + step
    val = round(math.ceil(target / step - 1e-9) * step, int(digits)) if step > 0 else target
    while step > 0 and val - ref < min_dist - eps:
        val = round(val + step, int(digits))
    return val


def fit_stops(side, ref_price, sl, tp, min_dist, digits):
    """按券商 stops_level 把止损/止盈推到最小合法距离（只向外放宽，不收窄风险）。

    side: buy/sell；ref_price: 挂单传入场价，市价单传成交参考价（买单 ask / 卖单 bid）。
    返回 (sl, tp, notes)：notes 是调整说明，未调整时为空列表。
    """
    side = str(side or "").strip().lower()
    if side not in ("buy", "sell"):
        return sl, tp, []
    sl = float(sl or 0)
    tp = float(tp or 0)
    ref = float(ref_price or 0)
    buy = side == "buy"
    new_sl = _fit_stop_price(sl, ref, buy, min_dist, digits)
    new_tp = _fit_stop_price(tp, ref, not buy, min_dist, digits)
    notes = []
    if new_sl != sl:
        notes.append(f"止损 {_price_text(sl, digits)}→{_price_text(new_sl, digits)}")
    if new_tp != tp:
        notes.append(f"止盈 {_price_text(tp, digits)}→{_price_text(new_tp, digits)}")
    if notes and min_dist > 0:
        notes.append(f"按券商 stops_level 最小距离 {min_dist:g}")
    return new_sl, new_tp, notes


def fit_pending_stops(symbol, side, entry, sl, tp):
    """挂单：按 stops_level 把止损/止盈推到相对入场价的合法距离。读不到规格时原样返回。"""
    try:
        with _lock:
            mt5 = terminal()
            info = _require_symbol(mt5, symbol)
            return fit_stops(side, entry, sl, tp, _min_stop_distance(info),
                             _int_field(info, "digits"))
    except Exception:
        return sl, tp, []


def fit_market_stops(symbol, side, sl, tp):
    """市价单开仓：开买单参考卖价(ask)、开卖单参考买价(bid)，按 stops_level 推出合法距离。"""
    try:
        with _lock:
            mt5 = terminal()
            info = _require_symbol(mt5, symbol)
            bid, ask = _tick(mt5, symbol)
            ref = ask if str(side or "").strip().lower() == "buy" else bid
            return fit_stops(side, ref, sl, tp, _min_stop_distance(info),
                             _int_field(info, "digits"))
    except Exception:
        return sl, tp, []


def _snap_stop_to_legal(price, ref, below, min_dist, digits):
    """把单个止损/止盈价推到相对 ref 至少 min_dist 的合法一侧。

    和 _fit_stop_price 的区别：价位已经越过 ref（在错误一侧）时也向合法边界外推，
    保证持仓改单不会因为“价格刚越过止损”或买卖价差而发出无效价位。
    """
    if not price or min_dist <= 0 or ref <= 0:
        return price
    eps = 1e-9
    step = 10 ** (-int(digits)) if digits and int(digits) > 0 else 0.0
    if below:
        if price < ref - eps and ref - price >= min_dist - eps:
            return price
        target = ref - min_dist - step
        val = round(math.floor(target / step + 1e-9) * step, int(digits)) if step > 0 else target
        while step > 0 and ref - val < min_dist - eps:
            val = round(val - step, int(digits))
        return val
    if price > ref + eps and price - ref >= min_dist - eps:
        return price
    target = ref + min_dist + step
    val = round(math.ceil(target / step - 1e-9) * step, int(digits)) if step > 0 else target
    while step > 0 and val - ref < min_dist - eps:
        val = round(val + step, int(digits))
    return val


def fit_position_stops(symbol, side, sl, tp):
    """持仓修改止损/止盈：券商对**持仓**买单按现价买价(bid)、卖单按卖价(ask) 校验 stops_level。

    和 modify_order 里持仓分支的参考价保持一致，不能再拿开仓的 ask/bid 反着算：
    买卖价差 > 一个最小步长时，用开仓参考价推出来的止损改单时仍会因距离不足被拒。
    """
    try:
        with _lock:
            mt5 = terminal()
            info = _require_symbol(mt5, symbol)
            bid, ask = _tick(mt5, symbol)
            side_l = str(side or "").strip().lower()
            if side_l not in ("buy", "sell"):
                return sl, tp, []
            ref = bid if side_l == "buy" else ask
            min_dist = _min_stop_distance(info)
            digits = _int_field(info, "digits")
            buy = side_l == "buy"
            new_sl = _snap_stop_to_legal(float(sl or 0), ref, buy, min_dist, digits)
            new_tp = _snap_stop_to_legal(float(tp or 0), ref, not buy, min_dist, digits)
            notes = []
            if new_sl != sl:
                notes.append(f"止损 {_price_text(sl, digits)}→{_price_text(new_sl, digits)}")
            if new_tp != tp:
                notes.append(f"止盈 {_price_text(tp, digits)}→{_price_text(new_tp, digits)}")
            if notes and min_dist > 0:
                notes.append(f"按券商 stops_level 最小距离 {min_dist:g}")
            return new_sl, new_tp, notes
    except Exception:
        return sl, tp, []


def _filling_candidates(mt5, info):
    """按 symbol_info.filling_mode 位标志选填充方式：IOC(2) 优先，其次 FOK(1)，兜底 RETURN。

    常见值 3 = FOK|IOC（KVB），主选 IOC；若服务器报 INVALID_FILL 会依次回退。
    """
    mode = _int_field(info, "filling_mode")
    fok = _const(mt5, "ORDER_FILLING_FOK", 0)
    ioc = _const(mt5, "ORDER_FILLING_IOC", 1)
    ret = _const(mt5, "ORDER_FILLING_RETURN", 2)
    out = []
    if mode & 2:
        out.append(ioc)
    if mode & 1:
        out.append(fok)
    out.append(ret)
    return list(dict.fromkeys(out))


def _primary_filling(mt5, info):
    return _filling_candidates(mt5, info)[0]


def _request_comment(comment, default=None):
    text = _clip(comment)
    if text:
        return text
    prefix = default or _clip(trade_config().get("comment_prefix") or "") or "SET"
    return _clip(prefix)


def _pending_type(mt5, kind, side):
    if kind == "stop":
        name = "ORDER_TYPE_BUY_STOP" if side == "buy" else "ORDER_TYPE_SELL_STOP"
    else:
        name = "ORDER_TYPE_BUY_LIMIT" if side == "buy" else "ORDER_TYPE_SELL_LIMIT"
    return _const(mt5, name)


def _side_of_order_type(mt5, typ):
    buy_types = {
        _const(mt5, "ORDER_TYPE_BUY"),
        _const(mt5, "ORDER_TYPE_BUY_LIMIT"),
        _const(mt5, "ORDER_TYPE_BUY_STOP"),
        _const(mt5, "ORDER_TYPE_BUY_STOP_LIMIT"),
    }
    return "buy" if int(typ) in buy_types else "sell"


def _kind_of_order_type(mt5, typ):
    typ = int(typ)
    if typ in (_const(mt5, "ORDER_TYPE_BUY_LIMIT"), _const(mt5, "ORDER_TYPE_SELL_LIMIT")):
        return "limit"
    if typ in (_const(mt5, "ORDER_TYPE_BUY_STOP"), _const(mt5, "ORDER_TYPE_SELL_STOP")):
        return "stop"
    return "market"


# ---------------------------------------------------------------- 订单 / 持仓读取

def _orders_all(mt5):
    items = mt5.orders_get()
    if items is None:
        raise RuntimeError(f"MT5 读取挂单失败：{_last_error(mt5)}")
    return list(items)


def _positions_all(mt5):
    items = mt5.positions_get()
    if items is None:
        raise RuntimeError(f"MT5 读取持仓失败：{_last_error(mt5)}")
    return list(items)


def _find_order(mt5, ticket):
    items = mt5.orders_get(ticket=int(ticket))
    if items is None:
        raise RuntimeError(f"MT5 读取挂单失败：{_last_error(mt5)}")
    for item in items:
        if _int_field(item, "ticket", -1) == int(ticket):
            return item
    return None


def _find_position(mt5, ticket):
    items = mt5.positions_get(ticket=int(ticket))
    if items is None:
        raise RuntimeError(f"MT5 读取持仓失败：{_last_error(mt5)}")
    for item in items:
        if _int_field(item, "ticket", -1) == int(ticket):
            return item
    return None


def _ensure_no_duplicate(mt5, magic, symbol):
    """幂等保护：同一 magic 已有挂单或持仓时拒绝再下单。"""
    magic = int(magic)
    for item in _orders_all(mt5):
        if _int_field(item, "magic", -1) == magic:
            raise RuntimeError(
                f"幂等保护：magic {magic} 已有挂单 #{_int_field(item, 'ticket', 0)}，拒绝重复下单")
    for item in _positions_all(mt5):
        if _int_field(item, "magic", -1) == magic:
            raise RuntimeError(
                f"幂等保护：magic {magic} 已有持仓 #{_int_field(item, 'ticket', 0)}，拒绝重复下单")


def _order_to_dict(mt5, order):
    typ = _int_field(order, "type", -1)
    volume = _float_field(order, "volume_current")
    if volume <= 0:
        volume = _float_field(order, "volume_initial")
    return {
        "ticket": _int_field(order, "ticket", 0),
        "symbol": _field(order, "symbol", ""),
        "type": typ,
        "kind": _kind_of_order_type(mt5, typ),
        "side": _side_of_order_type(mt5, typ),
        "volume": volume,
        "price": _float_field(order, "price_open"),
        "price_open": _float_field(order, "price_open"),
        "price_current": _float_field(order, "price_current"),
        "sl": _float_field(order, "sl"),
        "tp": _float_field(order, "tp"),
        "magic": _int_field(order, "magic", 0),
        "comment": str(_field(order, "comment", "") or ""),
        "time": _int_field(order, "time_setup", 0),
        "state": _field(order, "state"),
    }


def _position_to_dict(mt5, position):
    typ = _int_field(position, "type", -1)
    side = "buy" if typ == _const(mt5, "POSITION_TYPE_BUY", 0) else "sell"
    return {
        "ticket": _int_field(position, "ticket", 0),
        "symbol": _field(position, "symbol", ""),
        "type": typ,
        "side": side,
        "volume": _float_field(position, "volume"),
        "price": _float_field(position, "price_open"),
        "price_open": _float_field(position, "price_open"),
        "price_current": _float_field(position, "price_current"),
        "sl": _float_field(position, "sl"),
        "tp": _float_field(position, "tp"),
        "magic": _int_field(position, "magic", 0),
        "comment": str(_field(position, "comment", "") or ""),
        "time": _int_field(position, "time", 0),
        "profit": _float_field(position, "profit"),
        "swap": _float_field(position, "swap"),
    }


def pending_orders(magic=None):
    with _lock:
        mt5 = terminal()
        out = [_order_to_dict(mt5, o) for o in _orders_all(mt5)]
    if magic is not None:
        target = int(magic)
        out = [o for o in out if o["magic"] == target]
    return out


def open_positions(magic=None):
    with _lock:
        mt5 = terminal()
        out = [_position_to_dict(mt5, p) for p in _positions_all(mt5)]
    if magic is not None:
        target = int(magic)
        out = [p for p in out if p["magic"] == target]
    return out


def position_close_deal(ticket, days=3):
    """查某笔持仓在券商侧**最后一次平仓成交**的真实价格（按 position_id 归并）。

    券商侧止盈/止损把仓位打掉后，桥接回灌模拟局要用真实成交价记账，不能拿当前
    K 线收盘价凑合（差几个点，R 就不准了）。同一仓位可能先平过半仓（TP1）最后再
    平剩余，这里只取时间最新的一组平仓成交，多条同秒成交按手数加权。
    返回 {'price','time','volume','profit','reason','ticket'}；查不到或接口不可用
    返回 None（调用方回退原逻辑），不抛异常。
    """
    ticket = _opt_int(ticket)
    if not ticket or ticket <= 0:
        return None
    try:
        with _lock:
            mt5 = terminal()
            hist = getattr(mt5, "history_deals_get", None)
            if hist is None:
                return None
            # history_deals_get 按券商服务器时间解释入参，两头各放宽 14h 覆盖时区差
            now = _dt.datetime.now()
            pad = _dt.timedelta(hours=14)
            start = now - _dt.timedelta(days=max(1, int(days or 3))) - pad
            end = now + pad
            deals = hist(start, end) or []
    except Exception:
        return None
    closers = []
    for deal in deals:
        pid = _int_field(deal, "position_id", 0) or 0
        if not pid:
            pid = _int_field(deal, "order", 0) or 0
        if pid != ticket:
            continue
        if _int_field(deal, "entry", -1) == 0:      # DEAL_ENTRY_IN：开仓成交
            continue
        price = _float_field(deal, "price", 0.0)
        if not math.isfinite(price) or price <= 0:
            continue
        closers.append(deal)
    if not closers:
        return None
    last_t = max(_int_field(d, "time", 0) for d in closers)
    last = [d for d in closers if _int_field(d, "time", 0) == last_t]
    vol = sum(max(0.0, _float_field(d, "volume", 0.0)) for d in last)
    if vol > 0:
        price = sum(_float_field(d, "price", 0.0) * max(0.0, _float_field(d, "volume", 0.0))
                    for d in last) / vol
    else:
        price = _float_field(last[-1], "price", 0.0)
    return {
        "price": float(price),
        "time": int(last_t),
        "volume": round(float(vol), 8),
        "profit": round(sum(_float_field(d, "profit", 0.0) for d in last), 2),
        "reason": _int_field(last[-1], "reason", 0) or 0,
        "ticket": ticket,
    }


# ---------------------------------------------------------------- 发送与结果

def _retcode_text(rc):
    texts = {
        10004: "requote 重新报价", 10006: "request rejected 请求被拒绝",
        10008: "placed 已挂单", 10009: "done 成功", 10010: "done partial 部分成交",
        10012: "timeout 超时", 10013: "invalid request 无效请求",
        10014: "invalid volume 无效手数", 10015: "invalid price 无效价格",
        10016: "invalid stops 止损止盈无效", 10017: "trade disabled 交易被禁用",
        10018: "market closed 市场关闭", 10019: "no money 资金不足",
        10020: "price changed 价格变化", 10021: "price off 报价无效",
        10024: "too many requests 请求过多", 10025: "no changes 无变化",
        10026: "server disables at 服务器禁止自动交易", 10027: "client disables at 客户端禁止自动交易",
        10028: "locked 请求被锁定", 10029: "frozen 订单冻结",
        10030: "invalid fill 填充方式无效", 10031: "connection 无连接",
        10033: "limit orders 挂单数超限", 10034: "limit volume 成交量超限",
        10038: "invalid close volume 平仓量无效", 10039: "close order exist 已有平仓单",
        10040: "limit positions 持仓数超限", 10044: "close only 只允许平仓",
        10045: "fifo close FIFO 规则限制",
    }
    return texts.get(int(rc), f"retcode {rc}") if rc is not None else "无返回码"


def _send_with_filling(mt5, base_request, info):
    """按 filling_mode 依次尝试填充方式；仅 INVALID_FILL 时换下一种。"""
    candidates = _filling_candidates(mt5, info)
    invalid_fill = _const(mt5, "TRADE_RETCODE_INVALID_FILL", 10030)
    res = None
    sent = dict(base_request)
    for idx, fill in enumerate(candidates):
        sent = dict(base_request)
        sent["type_filling"] = fill
        res = mt5.order_send(sent)
        if res is None:
            return res, sent
        if _int_field(res, "retcode", -1) == invalid_fill and idx < len(candidates) - 1:
            _LOG.warning("MT5 填充方式 %s 被拒绝，改用 %s 重试", fill, candidates[idx + 1])
            continue
        return res, sent
    return res, sent


def _finish(op, res, request, success_codes, *, fallback_ticket=None, symbol=None):
    if res is None:
        return _fail(op, f"MT5 {op} 未返回结果", request=request, ticket=fallback_ticket, symbol=symbol)
    rc = _int_field(res, "retcode", -1)
    comment = str(_field(res, "comment", "") or "")
    ticket = _opt_int(_field(res, "order"))
    if not ticket:
        ticket = _opt_int(_field(res, "deal"))
    if not ticket:
        ticket = _opt_int(_field(res, "position"))
    if not ticket:
        ticket = fallback_ticket
    if rc in success_codes:
        return {
            "ok": True,
            "ticket": ticket,
            "retcode": rc,
            "comment": comment or str((request or {}).get("comment", "")),
            "request": request,
            "error": None,
        }
    text = comment or _retcode_text(rc)
    error = f"{text}（retcode={rc}）"
    return _fail(op, error, retcode=rc, request=request, comment=comment, ticket=ticket, symbol=symbol)


def _send_simple(mt5, request):
    return mt5.order_send(request)


# ---------------------------------------------------------------- 写操作

def pending_entry_ready(symbol, kind, side, entry):
    """只读校验：此刻挂单入场价能否被券商接受（方向 + stops_level），不发单、不记错误。

    返回 (ok, 原因)。价格已经越过挂单触发价时返回 False：买入突破单不能挂在现价下方
    （卖出突破单不能挂在现价上方，限价单反之）。这种单要么等价格回到有效区间再挂，
    要么等模拟局按触发价成交后由桥接按市价补单。
    """
    kind = str(kind or "").strip().lower()
    side = str(side or "").strip().lower()
    if kind not in ("stop", "limit"):
        return False, f"挂单类型只能是 stop 或 limit：{kind}"
    if side not in ("buy", "sell"):
        return False, f"方向只能是 buy 或 sell：{side}"
    try:
        entry = float(entry)
        if not math.isfinite(entry) or entry <= 0:
            return False, f"挂单价格必须大于 0：{entry}"
        with _lock:
            mt5 = terminal()
            info = _require_symbol(mt5, symbol)
            bid, ask = _tick(mt5, symbol)
            _check_entry(kind, side, entry, bid, ask, _min_stop_distance(info),
                         _int_field(info, "digits"))
        return True, ""
    except Exception as exc:
        return False, str(exc)


def place_pending(symbol, kind, side, entry, sl, tp, volume, comment, magic):
    """挂突破单/限价单；所有校验失败返回 ok=False，不抛异常。"""
    request = None
    symbol = str(symbol or "").strip()
    try:
        with _lock:
            _ensure_trading_allowed("place_pending")
            kind = str(kind or "").strip().lower()
            side = str(side or "").strip().lower()
            if kind not in ("stop", "limit"):
                raise ValueError(f"挂单类型只能是 stop 或 limit：{kind}")
            if side not in ("buy", "sell"):
                raise ValueError(f"方向只能是 buy 或 sell：{side}")
            mt5 = terminal()
            info = _require_symbol(mt5, symbol)
            bid, ask = _tick(mt5, symbol)
            entry = float(entry)
            if not math.isfinite(entry) or entry <= 0:
                raise ValueError(f"挂单价格必须大于 0：{entry}")
            sl = float(sl or 0)
            tp = float(tp or 0)
            vol = _norm_volume(info, volume)
            min_dist = _min_stop_distance(info)
            digits = _int_field(info, "digits")
            _check_entry(kind, side, entry, bid, ask, min_dist, digits)
            _check_stops(side, entry, sl, tp, min_dist, "挂单", digits)
            _ensure_no_duplicate(mt5, magic, symbol)
            request = {
                "action": _const(mt5, "TRADE_ACTION_PENDING", 5),
                "symbol": symbol,
                "volume": float(vol),
                "type": int(_pending_type(mt5, kind, side)),
                "price": float(entry),
                "sl": float(sl),
                "tp": float(tp),
                "deviation": _DEVIATION,
                "magic": int(magic),
                "comment": _request_comment(comment),
                "type_time": _const(mt5, "ORDER_TIME_GTC", 0),
                "type_filling": _primary_filling(mt5, info),
            }
            res, sent = _send_with_filling(mt5, request, info)
            return _finish("place_pending", res, sent, {10008, 10009, 10010}, symbol=symbol)
    except Exception as exc:
        return _fail("place_pending", str(exc), request=request, symbol=symbol)


def open_market(symbol, side, volume, sl, tp, comment, magic):
    """市价开仓；校验与幂等保护同挂单。"""
    request = None
    symbol = str(symbol or "").strip()
    try:
        with _lock:
            _ensure_trading_allowed("open_market")
            side = str(side or "").strip().lower()
            if side not in ("buy", "sell"):
                raise ValueError(f"方向只能是 buy 或 sell：{side}")
            mt5 = terminal()
            info = _require_symbol(mt5, symbol)
            bid, ask = _tick(mt5, symbol)
            vol = _norm_volume(info, volume)
            sl = float(sl or 0)
            tp = float(tp or 0)
            ref = ask if side == "buy" else bid
            min_dist = _min_stop_distance(info)
            _check_stops(side, ref, sl, tp, min_dist, "市价单", _int_field(info, "digits"))
            _ensure_no_duplicate(mt5, magic, symbol)
            order_type = _const(mt5, "ORDER_TYPE_BUY", 0) if side == "buy" else _const(mt5, "ORDER_TYPE_SELL", 1)
            request = {
                "action": _const(mt5, "TRADE_ACTION_DEAL", 1),
                "symbol": symbol,
                "volume": float(vol),
                "type": int(order_type),
                "price": float(ref),
                "sl": float(sl),
                "tp": float(tp),
                "deviation": _DEVIATION,
                "magic": int(magic),
                "comment": _request_comment(comment),
                "type_time": _const(mt5, "ORDER_TIME_GTC", 0),
                "type_filling": _primary_filling(mt5, info),
            }
            res, sent = _send_with_filling(mt5, request, info)
            return _finish("open_market", res, sent, {10009, 10010}, symbol=symbol)
    except Exception as exc:
        return _fail("open_market", str(exc), request=request, symbol=symbol)


def modify_order(ticket, entry=None, sl=None, tp=None):
    """修改挂单价格/止损止盈，或修改持仓止损止盈（自动识别挂单与持仓）。"""
    request = None
    try:
        with _lock:
            mt5 = terminal()
            ticket = int(ticket)
            order = _find_order(mt5, ticket)
            position = None
            if order is None:
                position = _find_position(mt5, ticket)
            if order is None and position is None:
                raise RuntimeError(f"找不到挂单或持仓 #{ticket}")
            if order is not None:
                symbol = str(_field(order, "symbol", "") or "")
                info = _require_symbol(mt5, symbol)
                typ = _int_field(order, "type", -1)
                side = _side_of_order_type(mt5, typ)
                kind = _kind_of_order_type(mt5, typ)
                old_price = _float_field(order, "price_open")
                new_price = old_price if entry is None else float(entry)
                if not math.isfinite(new_price) or new_price <= 0:
                    raise ValueError(f"挂单价格必须大于 0：{new_price}")
                new_sl = _float_field(order, "sl") if sl is None else float(sl or 0)
                new_tp = _float_field(order, "tp") if tp is None else float(tp or 0)
                bid, ask = _tick(mt5, symbol)
                min_dist = _min_stop_distance(info)
                digits = _int_field(info, "digits")
                # 只有入场价真的变了才按现价校验入场价；只改止损/止盈时传上来的入场价
                # 没变，现价贴近触发价（不足 stops_level）不应把纯止损/止盈修改也拒掉。
                entry_changed = entry is not None and abs(new_price - old_price) > 1e-9
                if entry_changed:
                    _check_entry(kind, side, new_price, bid, ask, min_dist, digits)
                # 入场价变了，原有止损止盈也要按新入场价重新校验
                _check_stops(side, new_price, new_sl, new_tp, min_dist, "挂单", digits,
                             check_sl=sl is not None or entry_changed,
                             check_tp=tp is not None or entry_changed)
                magic = _int_field(order, "magic", 0)
                request = {
                    "action": _const(mt5, "TRADE_ACTION_MODIFY", 7),
                    "order": ticket,
                    "symbol": symbol,
                    "price": float(new_price),
                    "sl": float(new_sl),
                    "tp": float(new_tp),
                    "magic": magic,
                    "comment": _clip(_field(order, "comment", "") or "MOD"),
                    "type_time": _const(mt5, "ORDER_TIME_GTC", 0),
                }
                res = _send_simple(mt5, request)
                # 10025 = 无变化：券商侧已经就是这些价位，等价于改单成功（幂等）
                return _finish("modify_order", res, request, {10008, 10009, 10025},
                               fallback_ticket=ticket, symbol=symbol)
            # 持仓：只能改 SL/TP（TRADE_ACTION_SLTP）
            symbol = str(_field(position, "symbol", "") or "")
            info = _require_symbol(mt5, symbol)
            ptype = _int_field(position, "type", -1)
            side = "buy" if ptype == _const(mt5, "POSITION_TYPE_BUY", 0) else "sell"
            if entry is not None:
                old_open = _float_field(position, "price_open")
                if abs(float(entry) - old_open) > 1e-9:
                    raise ValueError("持仓不支持修改开仓价，请把 entry 留空")
            new_sl = _float_field(position, "sl") if sl is None else float(sl or 0)
            new_tp = _float_field(position, "tp") if tp is None else float(tp or 0)
            bid, ask = _tick(mt5, symbol)
            ref = bid if side == "buy" else ask
            min_dist = _min_stop_distance(info)
            _check_stops(side, ref, new_sl, new_tp, min_dist, "持仓", _int_field(info, "digits"),
                         check_sl=sl is not None, check_tp=tp is not None)
            magic = _int_field(position, "magic", 0)
            request = {
                "action": _const(mt5, "TRADE_ACTION_SLTP", 6),
                "symbol": symbol,
                "position": ticket,
                "sl": float(new_sl),
                "tp": float(new_tp),
                "magic": magic,
                "comment": _clip(_field(position, "comment", "") or "MOD"),
            }
            res = _send_simple(mt5, request)
            # 10025 = 无变化：券商侧已经就是这些止损/止盈，等价于改单成功（幂等）
            return _finish("modify_order", res, request, {10009, 10025},
                           fallback_ticket=ticket, symbol=symbol)
    except Exception as exc:
        return _fail("modify_order", str(exc), request=request, ticket=_opt_int(ticket))


def cancel_order(ticket):
    """撤销挂单；挂单已不存在时按幂等成功返回。"""
    request = None
    try:
        with _lock:
            mt5 = terminal()
            ticket = int(ticket)
            order = _find_order(mt5, ticket)
            if order is None:
                return {
                    "ok": True,
                    "ticket": ticket,
                    "retcode": None,
                    "comment": "order already absent",
                    "request": None,
                    "error": None,
                }
            symbol = str(_field(order, "symbol", "") or "")
            magic = _int_field(order, "magic", 0)
            request = {
                "action": _const(mt5, "TRADE_ACTION_REMOVE", 8),
                "order": ticket,
                "symbol": symbol,
                "magic": magic,
                "comment": _clip(_field(order, "comment", "") or "CXL"),
            }
            res = _send_simple(mt5, request)
            rc = _int_field(res, "retcode", -1)
            if rc not in (10008, 10009) and _find_order(mt5, ticket) is None:
                # 并发 race：发撤单前这笔挂单刚好成交 / 被券商撤掉 / 过期，order_send 会回
                # 10013 Invalid request。挂单确实已经不在了就按幂等成功收尾，不记错误日志。
                return {
                    "ok": True,
                    "ticket": ticket,
                    "retcode": rc,
                    "comment": "order already absent",
                    "request": request,
                    "error": None,
                }
            return _finish("cancel_order", res, request, {10008, 10009},
                           fallback_ticket=ticket, symbol=symbol)
    except Exception as exc:
        return _fail("cancel_order", str(exc), request=request, ticket=_opt_int(ticket))


def _norm_close_volume(info, volume, pos_volume):
    step = _float_field(info, "volume_step") or 0.01
    vmin = _float_field(info, "volume_min") or step
    vol = _floor_to_step(float(volume), step)
    pos_vol = round(float(pos_volume), 8)
    if vol <= 0:
        raise ValueError(f"平仓手数无效：{volume}")
    if vol >= pos_vol:
        return pos_vol
    if vol < vmin:
        vol = vmin if pos_vol >= vmin else pos_vol
    return round(min(vol, pos_vol), 8)


def close_position(ticket, volume=None, comment=""):
    """平仓（volume=None 全平；给 volume 则部分平仓）。持仓已不存在时幂等返回 ok=True。"""
    request = None
    try:
        with _lock:
            mt5 = terminal()
            ticket = int(ticket)
            position = _find_position(mt5, ticket)
            if position is None:
                return {
                    "ok": True,
                    "ticket": ticket,
                    "retcode": None,
                    "comment": "position already closed",
                    "request": None,
                    "error": None,
                }
            symbol = str(_field(position, "symbol", "") or "")
            info = _require_symbol(mt5, symbol)
            bid, ask = _tick(mt5, symbol)
            ptype = _int_field(position, "type", -1)
            side = "buy" if ptype == _const(mt5, "POSITION_TYPE_BUY", 0) else "sell"
            pos_vol = _float_field(position, "volume")
            if pos_vol <= 0:
                raise RuntimeError(f"持仓 #{ticket} 手数无效：{pos_vol}")
            vol = pos_vol if volume is None else _norm_close_volume(info, volume, pos_vol)
            close_type = (_const(mt5, "ORDER_TYPE_SELL", 1) if side == "buy"
                          else _const(mt5, "ORDER_TYPE_BUY", 0))
            price = bid if side == "buy" else ask
            magic = _int_field(position, "magic", 0)
            request = {
                "action": _const(mt5, "TRADE_ACTION_DEAL", 1),
                "symbol": symbol,
                "volume": float(vol),
                "type": int(close_type),
                "position": ticket,
                "price": float(price),
                "deviation": _DEVIATION,
                "magic": magic,
                "comment": _request_comment(comment, default="CLOSE"),
                "type_time": _const(mt5, "ORDER_TIME_GTC", 0),
                "type_filling": _primary_filling(mt5, info),
            }
            res, sent = _send_with_filling(mt5, request, info)
            return _finish("close_position", res, sent, {10009, 10010},
                           fallback_ticket=ticket, symbol=symbol)
    except Exception as exc:
        return _fail("close_position", str(exc), request=request, ticket=_opt_int(ticket))


def order_check(request):
    """只校验不发送：返回 retcode/margin 等。"""
    req = dict(request or {})
    try:
        with _lock:
            mt5 = terminal()
            res = mt5.order_check(req)
            if res is None:
                msg = f"MT5 校验失败：{_last_error(mt5)}"
                _record_error("order_check", msg, request=req)
                return {
                    "ok": False, "retcode": None, "margin": None, "margin_free": None,
                    "balance": None, "equity": None, "profit": None, "comment": "",
                    "request": req, "error": msg,
                }
            rc = _int_field(res, "retcode", -1)
            comment = str(_field(res, "comment", "") or "")
            out = {
                "ok": rc == 0,
                "retcode": rc,
                "margin": _opt_float(_field(res, "margin")),
                "margin_free": _opt_float(_field(res, "margin_free")),
                "balance": _opt_float(_field(res, "balance")),
                "equity": _opt_float(_field(res, "equity")),
                "profit": _opt_float(_field(res, "profit")),
                "comment": comment,
                "request": req,
                "error": None if rc == 0 else (comment or f"order_check 返回 {rc}"),
            }
            if not out["ok"]:
                _record_error("order_check", out["error"], retcode=rc, request=req)
            return out
    except Exception as exc:
        _record_error("order_check", str(exc), request=req)
        return {
            "ok": False, "retcode": None, "margin": None, "margin_free": None,
            "balance": None, "equity": None, "profit": None, "comment": "",
            "request": req, "error": str(exc),
        }


def last_errors():
    """最近的下单/校验错误（环形缓冲，最多 50 条，旧到新）。"""
    with _lock:
        return [dict(item) for item in _errors]
