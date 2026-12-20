"""小周期优先：整点多市场一起收盘时按 5m → 15m → 30m → 1h 排队分析。"""
import threading
import time

from sim import ai_decider as A, config as C


def _make(interval, batch_window=0.0):
    ai = A.AIDecider()
    ai.interval = interval
    ai.batch_window = batch_window
    return ai


def test_interval_priority_orders_small_timeframe_first():
    ps = [A.interval_priority(x) for x in ("5m", "15m", "30m", "1h", "2h", "4h", "1d")]
    assert ps == sorted(ps) and len(set(ps)) == 7
    assert A.interval_priority("5m") < A.interval_priority("15m") < A.interval_priority("1h")
    assert A.interval_priority("2h") == 7200            # 不常见周期也能解析出来
    assert A.interval_priority("") == A.interval_priority("weird") == 10 ** 9


def test_limited_slots_dispatch_small_timeframe_first(monkeypatch):
    """并发上限 1：1h 先来排队，5m 后来，名额空出来时还是 5m 先拿。"""
    monkeypatch.setattr(C, "MAX_CONCURRENT_AI", 1)
    holder = A._Slot(_make("1m"))
    holder.__enter__()
    order = []
    lock = threading.Lock()

    def work(interval):
        with A._Slot(_make(interval)):
            with lock:
                order.append(interval)
            time.sleep(0.05)              # 占着名额一会儿，让后面的必须排队

    threads = []
    try:
        for iv in ("1h", "30m", "15m", "5m"):
            t = threading.Thread(target=work, args=(iv,))
            t.start()
            threads.append(t)
            time.sleep(0.05)
        time.sleep(0.2)
        assert order == []                # 名额被占着，都在排队
        assert A.ai_waiting() == 4
    finally:
        holder.__exit__(None, None, None)
    for t in threads:
        t.join(3)
    assert order == ["5m", "15m", "30m", "1h"]
    assert A.ai_running() == 0 and A.ai_waiting() == 0


def test_batch_window_collects_simultaneous_requests_and_orders_them(monkeypatch):
    """并发不限时也先攒一个很短的窗口：同一时刻收盘的按周期小到大派发。"""
    monkeypatch.setattr(C, "MAX_CONCURRENT_AI", 0)
    order = []
    lock = threading.Lock()

    def work(interval, delay):
        time.sleep(delay)
        with A._Slot(_make(interval, batch_window=0.4)):
            with lock:
                order.append(interval)

    specs = [("1h", 0.0), ("30m", 0.05), ("15m", 0.10), ("5m", 0.15)]
    threads = [threading.Thread(target=work, args=s) for s in specs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(3)
    assert order == ["5m", "15m", "30m", "1h"]


def test_no_batch_window_keeps_immediate_dispatch(monkeypatch):
    """batch_window=0（回测/单测默认）：不额外等待，拿名额即刻完成。"""
    monkeypatch.setattr(C, "MAX_CONCURRENT_AI", 0)
    ai = _make("5m")
    t0 = time.monotonic()
    with A._Slot(ai):
        pass
    assert time.monotonic() - t0 < 0.2


def test_limit_four_pulls_next_from_queue_when_one_finishes(monkeypatch):
    """上限 4：同时最多 4 个在跑；完成 1 个就按周期顺序从队列里取下一个。"""
    monkeypatch.setattr(C, "MAX_CONCURRENT_AI", 4)
    intervals = ["1m", "5m", "15m", "30m", "1h", "4h"]
    gates = {iv: threading.Event() for iv in intervals}
    started = []
    lock = threading.Lock()
    peak = [0]

    def work(iv):
        ai = _make(iv, batch_window=0.3)     # 攒一下，保证 6 个都在队列里再派发
        with A._Slot(ai):
            with lock:
                started.append(iv)
                peak[0] = max(peak[0], A.ai_running())
            gates[iv].wait(3)

    threads = [threading.Thread(target=work, args=(iv,)) for iv in intervals]
    for t in threads:
        t.start()
    deadline = time.time() + 3
    while len(started) < 4 and time.time() < deadline:
        time.sleep(0.02)
    assert set(started) == {"1m", "5m", "15m", "30m"}   # 最小的 4 个先跑
    assert A.ai_running() == 4 and A.ai_waiting() == 2
    time.sleep(0.2)
    assert len(started) == 4                            # 不会多放行第 5 个
    assert peak[0] == 4

    gates["5m"].set()                                   # 完成 1 个 → 立刻取下一个
    deadline = time.time() + 3
    while len(started) < 5 and time.time() < deadline:
        time.sleep(0.02)
    assert started[4] == "1h"                           # 队列里剩下的最小周期
    assert A.ai_running() == 4 and A.ai_waiting() == 1  # 4h 还在等

    for ev in gates.values():
        ev.set()
    for t in threads:
        t.join(3)
    assert started == ["1m", "5m", "15m", "30m", "1h", "4h"]
    assert peak[0] == 4 and len(started) == 6
    assert A.ai_running() == 0 and A.ai_waiting() == 0
