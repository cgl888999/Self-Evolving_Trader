"""实时模拟局的本地检查点。只序列化数据，不保存客户端、回调或凭据。"""
import gzip
import json
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import asdict

import pandas as pd

from sim.engine import Episode, EpisodeState, ExecutionCosts, Order, Position, ZonePlan

_LOG = logging.getLogger(__name__)
_WRITE_LOCK = threading.Lock()   # 同进程内 worker / 交易桥接 / HTTP 线程写检查点必须串行
_REPLACE_ATTEMPTS = 6


FIELDS = ('episode_id', 'done', 'skip_events', 'skip_count', 'skip_left', 'active',
          'i0', 'step', 'rezone_count', 'engaged', 'atr', 'upper_band', 'lower_band', '_bars')
# 增量对话状态一起落盘：重启后能接着上一段上下文，而不是从全新请求开始。
AI_FIELDS = ('around_time', 'last_cycle', 'usage', 'symbol', 'interval',
             '_convo', '_convo_ready', '_convo_system', '_convo_cycle', '_convo_cards',
             '_convo_bars', '_session_rounds', '_last_session_rounds',
             '_last_bar_time', '_last_h1_time', '_session_key',
             '_last_extra', '_last_pivots', '_last_state')


def _replace_or_fallback(tmp, path, raw):
    """把 tmp 原子替换成目标；Windows 上被占用（WinError 5/32）时退避重试。

    常见占用来源：杀软扫描刚写完的文件、另一个线程/进程正打开目标或旧的共用 .tmp。
    重试耗尽后退回直接覆写目标（非原子，但保证存档能落盘），仍失败才抛出原错误。
    """
    delay = 0.02
    last = None
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:
            last = exc
            if attempt + 1 >= _REPLACE_ATTEMPTS:
                break
            time.sleep(delay)
            delay = min(0.3, delay * 2)
    try:
        with path.open('wb') as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        _LOG.warning("检查点原子替换被占用（%s），已改为直接覆写：%s", last, path)
    except OSError:
        raise last


def write(path, data):
    raw = json.dumps(data, ensure_ascii=False, default=lambda x: x.item()).encode('utf-8')
    if path.suffix == '.gz':
        raw = gzip.compress(raw, compresslevel=1)
    # 每次写用独立临时文件名（pid+uuid）：旧实现固定叫 <path>.tmp，多线程并发写时
    # 一边 os.replace 一边另一个线程还开着同一个 tmp，Windows 直接报 WinError 5。
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    with _WRITE_LOCK:
        try:
            with tmp.open('wb') as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            _replace_or_fallback(tmp, path, raw)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass


def snapshot(engine):
    r = engine.runner
    end = engine.queue[0] if engine.queue else len(engine.m15)
    # 只保存已消费的主图，未处理的收盘线重启后从行情源重新取。
    frame = engine.m15.iloc[:end]
    indices = {id(step): n for n, step in enumerate(r.ep.steps)} if r.ep else {}
    return dict(version=1, market=[engine.source, engine.symbol, engine.interval],
                frame=frame.to_dict('list'), cursor=int(frame.time.iloc[-1]),
                order_window=engine._order_window,
                intrabar_fill=getattr(engine, '_intrabar_fill', None),
                last_action=engine._last_action_time,
                ai={k: getattr(engine.ai, k, None) for k in AI_FIELDS},
                runner={k: getattr(r, k) for k in FIELDS}, costs=asdict(r.costs),
                plan=asdict(r.plan), state=asdict(r.state), ep=asdict(r.ep) if r.ep else None,
                reviews=[[offset, indices[id(step)], asdict(before), asdict(after)]
                         for offset, step, before, after in r._reviews])


def _state(d):
    return EpisodeState(Order(**d['pending']) if d['pending'] else None,
                        Position(**d['position']) if d['position'] else None, d['risk'])


def restore(engine, path, fresh):
    with gzip.open(path, 'rt', encoding='utf-8') as f:
        data = json.load(f)
    if data['version'] != 1 or data['market'] != [engine.source, engine.symbol, engine.interval]:
        raise ValueError('存档与当前数据源、品种或周期不匹配，已保留原存档')
    old = pd.DataFrame(data['frame'])
    cursor = data['cursor']
    ident = engine.instance_id
    prefix = 'live_' if ident == 'default' else f'live_{ident}_'
    episode_id = data['runner']['episode_id']
    valid_id = re.fullmatch(prefix + r'\d+', episode_id)
    if ident == 'm1':  # 首次从单市场迁入时可接续未完成的旧局
        valid_id = valid_id or re.fullmatch(r'live_\d+', episode_id)
    if int(old.time.iloc[-1]) != cursor or not valid_id:
        raise ValueError('模拟局存档校验失败')
    if not fresh.time.is_monotonic_increasing or not fresh.time.is_unique:
        raise ValueError('行情时间重复或乱序')
    newer = fresh[fresh.time > cursor]
    if not data['runner']['done']:
        if int(fresh.time.iloc[-1]) < cursor or (cursor not in fresh.time.values and
                int(fresh.time.iloc[0]) != cursor + engine.tf_sec):
            raise ValueError('停机期间的行情未覆盖上次收盘，已保护原局，不能跳过缺失行情')
        if engine.source in ('binance', 'binance_spot') and any(
                int(t) != cursor + i * engine.tf_sec for i, t in enumerate(newer.time, 1)):
            raise ValueError('停机期间币安行情不连续，已保护原局')
    merged = pd.concat([old, newer], ignore_index=True)
    engine._prepare_ai(old, len(old) - 1)
    r = engine.runner
    for k in FIELDS:
        setattr(r, k, data['runner'][k])
    r.state, r.plan = _state(data['state']), ZonePlan(**data['plan'])
    r.costs = ExecutionCosts(**data['costs'])
    r.ep = Episode(**data['ep']) if data['ep'] else None
    if r.ep and r.ep.episode_id != r.episode_id:
        raise ValueError('模拟局编号不一致')
    r._reviews = [(offset, r.ep.steps[n], _state(before), _state(after))
                  for offset, n, before, after in data['reviews']]
    for k in AI_FIELDS:
        # 老存档只有 around_time/last_cycle/usage，其余字段保留 AIDecider 的默认值，
        # 下一根会自动走完整上下文。
        if k not in data['ai']:
            continue
        if k == 'usage':
            # 老 usage 没有 cache_hit/cache_miss，直接替换会让下一次累计 KeyError。
            usage = {"prompt": 0, "completion": 0, "calls": 0, "cache_hit": 0, "cache_miss": 0}
            usage.update(data['ai'].get('usage') or {})
            engine.ai.usage = usage
        else:
            setattr(engine.ai, k, data['ai'][k])
    # 直接复用存档里的卡片块，重启后第一根不用重新选卡，也不会因为行情快照不同
    # 把卡片前缀换掉导致缓存 miss。
    if data['ai'].get('_convo_cards'):
        engine.ai._cards_text = data['ai']['_convo_cards']
        engine.ai._cards_cycle = data['ai'].get('_convo_cycle')
        engine.ai._cards_age = 0
    if not getattr(engine.ai, '_session_key', None) and engine.ai._last_bar_time:
        from sim import config as _C
        engine.ai._session_key = _C.session_key(engine.ai._last_bar_time, engine.ai.symbol, engine.interval)
    if r.ep:
        engine.ai.last_trace = next((s['extra']['trace'] for s in reversed(r.ep.steps)
                                     if (s.get('extra') or {}).get('trace')), None)
    engine._order_window, engine._last_action_time = data['order_window'], data['last_action']
    engine._intrabar_fill = data.get('intrabar_fill')
    engine.queue.clear()
    engine.queue.extend(range(len(old), len(merged)))
    engine._offline_end = len(merged) - 1
    return merged
