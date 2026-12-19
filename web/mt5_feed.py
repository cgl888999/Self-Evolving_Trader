"""只读 MT5 终端行情；不连接交易接口，不要求币安模式安装 MT5。

终端会话统一由 mt5_trade.terminal() 管理（进程级单会话），这里只保留品种目录缓存；
账户切换时通过 on_account_change 回调清空缓存。
"""
from __future__ import annotations

import re
import threading
import time
import pandas as pd
from sim.config import TF_SECONDS

try:
    from . import mt5_trade as TRADE
except ImportError:  # 兼容把 web 目录直接加进 sys.path 的脚本
    import mt5_trade as TRADE

_terminal_lock = threading.Lock()

PRESETS = ["XAUUSD", "EURUSD", "GBPUSD", "USDJPY", "XAGUSD"]
_TIMEFRAMES = {"1m": "M1", "5m": "M5", "15m": "M15", "30m": "M30",
               "1h": "H1", "2h": "H2", "4h": "H4", "1d": "D1"}
_TF_SEC = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800,
           "1h": 3600, "2h": 7200, "4h": 14400, "1d": 86400}
_MAX_OFFSET = 14 * 3600   # 超过这个范围的"时差"只可能是数据过期，不做平移
_COLUMNS = ["time", "open", "high", "low", "close", "tick_volume"]
_names = ()  # 仅行情线程读取终端；页面轮询使用最近一次成功读取的目录。
_skew = [0.0]  # 服务器时间（当 epoch）- 本机时间，行情线程每轮刷新；服务器时钟对所有品种一致。
_skew_obs = {}  # 品种 -> [(本机时刻, 该品种反推出的时差)]。多路行情各跑各的，不能互相覆盖。
_SKEW_TTL = 120.0           # 只采信最近这段时间的观测：跨夏令时/换账户后能及时跟上
_PRESET_TTL = 30.0          # 品种清单缓存时间：终端目录变动不频繁，别每次都打终端
_preset_cache = {"t": 0.0, "names": ()}


def _clear_names(*_args):
    """账户切换后品种目录会变，清空缓存等下次行情线程重读。"""
    global _names
    _names = ()
    _preset_cache["names"] = ()
    _skew_obs.clear()


TRADE.on_account_change(_clear_names)
_server_offset: int | None = None
_last_tick_times: dict[str, int] = {}


def _update_clock_offset(mt5, symbol: str, forming: dict, tf_sec: int) -> None:
    """根据 MT5 实时 tick 校准经纪商服务器时间与 UTC 的偏移（秒），避免倒计时多出 2~3 小时。"""
    global _server_offset
    get_tick = getattr(mt5, "symbol_info_tick", None)
    if get_tick is None:
        return
    try:
        tick = get_tick(symbol)
    except Exception:
        return
    tick_time = int(getattr(tick, "time", 0) or 0)
    if tick_time <= 0:
        return
    bar_time = int(forming["time"])
    if not (bar_time <= tick_time <= bar_time + tf_sec):
        return
    raw_offset = tick_time - time.time()
    if abs(raw_offset) > 14 * 3600:
        return
    prev = _last_tick_times.get(symbol)
    _last_tick_times[symbol] = tick_time
    if _server_offset is not None and (prev is None or tick_time <= prev):
        return
    # 经纪商服务器时区均为 30 分钟（通常整小时）整数倍，四舍五入可消除短暂 tick 延迟。
    _server_offset = int(round(raw_offset / 1800) * 1800)


def server_now() -> float:
    return time.time() + (_server_offset or 0)

def _candidates(symbol, names):
    if symbol in names:
        return [symbol]
    exact = [name for name in names if name.casefold() == symbol.casefold()]
    if exact:
        return exact
    # 完整代码不可再拼后缀，避免经纪商切换后把已持仓品种映射到另一合约。
    if not re.fullmatch(r'[A-Za-z0-9]+', symbol):
        return []
    suffix = re.compile(re.escape(symbol) + r'(?:[._#-].*|[A-Za-z]+)', re.I | re.ASCII)
    return sorted(name for name in names if suffix.fullmatch(name))


def cached_symbol(symbol):
    matches = _candidates(symbol, _names)
    if len(matches) > 1:
        raise ValueError(f'MT5 品种 {symbol} 有多个匹配，请填写完整名称：' + '、'.join(matches))
    return matches[0] if matches else symbol


def presets():
    """页面用的品种清单：**直接取 MT5 终端的品种目录**。

    常用品种（PRESETS）排在最前面，其余按名字排序跟在后面。
    终端读不到（未安装/未登录）时才退回内置的那几个。
    """
    now = time.time()
    cached = _preset_cache["names"]
    # 缓存里有兜底清单但行情线程已经读到完整目录时，立刻重建，不等 TTL
    stale_fallback = cached and _names and len(cached) <= len(PRESETS) < len(_names)
    if cached and not stale_fallback and now - _preset_cache["t"] < _PRESET_TTL:
        return list(cached)
    names = _names
    if not names:
        # 行情线程还没跑起来（或刚切完账户）：这里主动读一次，失败就用兜底清单
        try:
            with _terminal_lock:
                _resolve(_terminal(), PRESETS[0])
            names = _names
        except Exception:
            names = ()
    if not names:
        # 终端不可用：兜底清单也缓存住，避免每次打开设置页都卡在连接超时上
        _preset_cache.update(t=now, names=tuple(PRESETS))
        return PRESETS.copy()
    ordered, seen = [], set()
    for base in PRESETS:                      # 常用品种优先，且保留终端的完整名称（含后缀）
        for name in _candidates(base, names):
            if name not in seen:
                seen.add(name)
                ordered.append(name)
    ordered.extend(name for name in sorted(names) if name not in seen)
    _preset_cache.update(t=now, names=tuple(ordered))
    return ordered


def _resolve(mt5, symbol):
    global _names
    catalog = mt5.symbols_get()
    if not catalog:
        _names = ()
        if mt5.symbol_info(symbol) is not None:
            return symbol
        raise RuntimeError(f'MT5 无法读取品种列表，请检查终端登录状态：{mt5.last_error()}')
    _names = tuple(dict.fromkeys(item.name for item in catalog))
    name = cached_symbol(symbol)
    if name not in _names:
        raise RuntimeError(f'MT5 找不到品种 {symbol}，请填写经纪商终端中的完整名称（含后缀）')
    return name


def resolve(symbol):
    with _terminal_lock:
        return _resolve(_terminal(), symbol)


def _terminal():
    global _mt5, _names
    if _mt5 is not None:
        info = _mt5.terminal_info()
        if info is not None and info.connected:
            return _mt5
        _mt5.shutdown()
        _mt5 = None
        _names = ()
        _last_tick_times.clear()
        global _server_offset
        _server_offset = None
    try:
        return TRADE.terminal()
    except RuntimeError:
        _names = ()
        raise


def klines(symbol: str, interval: str, limit: int) -> tuple[pd.DataFrame, dict]:
    # 初始化、断线重连及读取共享一个 MT5 终端会话。
    with _terminal_lock:
        return _klines(symbol, interval, limit)


def _server_offset(forming_time, tf_sec):
    """用未收盘 K 线的开线时间反推时差（读不到报价时的兜底）。

    MT5 把服务器时间直接当成 Unix 时间戳返回，本机时钟是另一个时区；
    所以倒计时、以及"这根 K 线还有多久收盘"要用服务器时钟来算。
    (本机时间 - 开线时间) = 这根已走过的时长 - 时差，向下取整到周期即得 -时差。
    只在周期不超过 15 分钟时结果唯一：周期更大时会把时差凑成周期的整数倍。
    """
    offset = -int((time.time() - forming_time) // tf_sec) * tf_sec
    return offset if abs(offset) <= _MAX_OFFSET else 0


def _update_skew(mt5, symbol, rates, interval, now):
    """刷新全局时差。经纪商服务器时钟对所有品种一致，但多路监控会同时读休市品种：
    休市品种的报价/K 线停在收盘时刻，反推出来的时差偏小；正在交易的品种反推出来才是真值。
    所以每个品种各记一份观测，取最近一段时间里最大的那个，休市品种就带不偏时差。
    """
    stamp = 0
    try:
        tick = mt5.symbol_info_tick(symbol)
        stamp = int(getattr(tick, "time", 0) or 0) if tick is not None else 0
    except Exception:
        stamp = 0
    if stamp > 0:
        # 报价时间就是服务器"现在"（略有延迟），四舍五入到整分钟即得券商的整分钟时区偏移
        offset = round((stamp - now) / 60.0) * 60.0
    else:
        tf_sec = _TF_SEC[interval]
        if tf_sec > 900:
            return
        offset = float(_server_offset(int(rates[-1]["time"]), tf_sec))
        if offset == 0:
            return
    if abs(offset) > _MAX_OFFSET:
        return
    for name in list(_skew_obs):
        kept = [(seen, value) for seen, value in _skew_obs[name] if now - seen <= _SKEW_TTL]
        if kept:
            _skew_obs[name] = kept
        else:
            del _skew_obs[name]
    _skew_obs.setdefault(symbol, []).append((now, offset))
    _skew[0] = max(value for obs in _skew_obs.values() for _, value in obs)


def clock_skew() -> float:
    """服务器时间 - 本机时间（秒）。行情线程每轮刷新，其它线程直接读。"""
    return _skew[0]


def _klines(symbol, interval, limit):
    mt5 = _terminal()
    # 实时引擎已在开局时确定完整代码。后续读取失败不可偷偷换合约。
    if not mt5.symbol_select(symbol, True):
        raise RuntimeError(f'MT5 无法选择品种 {symbol}，请确认终端内的完整名称：{mt5.last_error()}')
    timeframe = getattr(mt5, "TIMEFRAME_" + _TIMEFRAMES[interval])
    rates = mt5.copy_rates_from_pos(symbol, timeframe, 0, limit + 1)
    if rates is None or len(rates) < 2:
        raise RuntimeError(f"MT5 暂无足够行情：{symbol} {interval}（{mt5.last_error()}）")
    _update_skew(mt5, symbol, rates, interval, time.time())
    rows = [{"time": int(r["time"]), **{k: float(r[k]) for k in _COLUMNS[1:]}} for r in rates]
    _update_clock_offset(mt5, symbol, rows[-1], TF_SECONDS[interval])
    # MT5 按旧到新返回，位置 0 的最新一根只用于显示，不交给 AI。
    return pd.DataFrame(rows[:-1], columns=_COLUMNS), rows[-1]
