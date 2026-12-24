"""把模拟局的下单意图镜像成 MT5 真实订单 / 挂单 / 平仓。

设计原则：
- **幂等**：sync() 可以任意重复调用，每次都拿"模拟状态"和"券商实际单据"比，
  只补差量，不会重复下单。所有状态以本类记住的 ticket 为准。
- **券商是成交的事实来源**：挂单在券商侧成交、被止损止盈打掉，都要回灌给模拟局，
  否则模拟局会一直以为自己还持仓。
- **宁可不下单，不可下错单**：开关没开、品种不对、缺手数、券商拒单，全部记说明后跳过。
- **开关只拦"新开仓"**：已经存在的真实持仓，无论开关是否打开都必须继续被管理，
  否则关掉开关就等于把仓位丢在券商那里没人管。
"""
from __future__ import annotations

import logging
import math
import re
import threading
import time

from . import mt5_trade

log = logging.getLogger(__name__)

RECONCILE_SEC = 2.0      # 与券商对账的最小间隔
_MODIFY_RETRY_SEC = 10.0  # 挂单改价被 stops_level 挡住后，隔多久再试
_NOTE_KEEP = 60.0
_FLUSH_TIMEOUT = 8.0     # 收尾时等待上一次 sync 结束的时间
_MAX_OPEN_FAIL = 3       # 市价补单连续失败多少次后放弃本局
_MAX_MISSING = 3         # 连续几次确认"券商侧没有这笔持仓"后才判定为幽灵仓
# 这些返回码重试也不会有不同结果：撤掉模拟挂单，避免它按旧价"成交"出幽灵仓
_FATAL_RETCODES = {10013, 10014, 10015, 10016, 10017, 10018, 10019, 10027, 10030}
# 本地校验失败（没发到券商）时的关键词：同样是确定性失败。
# 注意不含"入场价"：入场价不满足 stops_level 多半是现价刚越过触发价，属于暂时状态，
# 等价格回来就能挂，或等模拟成交后按市价补单（见 _place 的 pending_entry_ready 预检）。
_FATAL_HINTS = ("止损", "手数", "无效", "必须", "品种", "invalid")


def _passive(engine) -> bool:
    """是否正在补抓历史 K 线。

    不能只看 `_passive_now`：worker 是逐根处理的，两根之间那一小段标志是 False，
    行情线程正好在空档里 sync 就会按"历史中间态"发真实订单。
    因此只要补抓队列还没走完 `_offline_end`，整段都算被动。
    """
    if getattr(engine, "_passive_now", False):
        return True
    queue = getattr(engine, "queue", None)
    offline_end = getattr(engine, "_offline_end", -1)
    try:
        return bool(queue) and offline_end >= 0 and queue[0] <= offline_end
    except (TypeError, IndexError):
        return False


class TradingBridge:
    def __init__(self, engine):
        self.engine = engine
        self._lock = threading.RLock()
        self._sync_lock = threading.Lock()   # 行情线程和决策线程都会调 sync，必须互斥
        self._order = None   # {'ticket','kind','side','entry','sl','tp','volume','sig'}
        self._pos = None     # {'ticket','volume','half_done','sl','tp','sim','hold'}
        self._note = ""
        self._note_t = 0.0
        self._next_reconcile = 0.0
        self._next_orphan = 0.0       # 接管遗留持仓用独立节流，别和对账互相挤掉
        self._skip_open = None    # 已因"重启后券商无持仓"跳过补单的局号
        self._dropped = None      # 被券商丢弃的挂单签名：同一意图不再重挂
        self._open_fail = 0       # 市价补单连续失败次数
        self._missing_pos = 0     # 连续几次"模拟有仓但券商没有"
        self._place_fail = 0      # 同一笔挂单连续被拒次数
        self._place_sig = None
        self._modify_block_until = 0.0   # 挂单改价被 stops_level 挡住后的退避截止时刻
        self._modify_block_sig = None    # 退避对应的目标价位（目标变了就立刻重试）
        self._pos_block_until = 0.0      # 持仓改止损/止盈被挡住后的退避截止时刻
        self._pos_block_sig = None
        self._said_key = ""              # _say_once 判重用的归一化文本（忽略价格数字变化）
        self._said_at = 0.0

    # ---------------- 对外 ----------------
    def enabled(self) -> bool:
        """是否可以**新开风险**。已存在的持仓/挂单不受此开关限制。"""
        e = self.engine
        if e.source != "mt5":
            return False
        if not getattr(e, "trade_market_on", True):
            return False
        if _passive(e):
            return False
        return mt5_trade.trading_enabled()

    def state_note(self) -> dict:
        with self._lock:
            if not self._note or time.time() - self._note_t > _NOTE_KEEP:
                return {}
            return {"text": self._note, "t": int(self._note_t)}

    def snapshot(self) -> dict:
        # enabled() 会碰 mt5_trade 的锁，不能在持有 self._lock 时调用（会和账户切换互锁）
        enabled = self.enabled()
        with self._lock:
            return {"order": dict(self._order) if self._order else None,
                    "position": dict(self._pos) if self._pos else None,
                    "enabled": enabled,
                    "orphan": bool(self._pos and self._pos.get("orphan"))}

    def reset(self, *, cancel: bool = False):
        """换市场/换账户：先尽力收尾，收不掉就保留记录等下次处理，绝不无声丢弃。"""
        self.flush("切换市场")
        with self._lock:
            if cancel and self._order is not None:
                mt5_trade.cancel_order(self._order["ticket"])
                self._order = None
            if self._pos is not None:
                self._close(self._pos, "切换市场")
            self._dropped = None
            self._skip_open = None
            self._open_fail = 0

    # ---------------- 收尾 ----------------
    def flush(self, why: str = "本局结束") -> None:
        """局结束 / 切换时的收尾：撤挂单、平持仓。

        不受 enabled() 门控——开关关掉后留下的仓位同样要收掉。
        只有券商确认成功才清记账，失败的留着让下一轮 sync 继续重试。
        """
        if self.engine.source != "mt5":
            return
        if not self._sync_lock.acquire(timeout=_FLUSH_TIMEOUT):
            self._say(f"{why}收尾被占用，稍后重试")
            return
        try:
            with self._lock:
                order = dict(self._order) if self._order else None
                pos = dict(self._pos) if self._pos else None
            if order is not None:
                self._withdraw(order, why)
            if pos is not None:
                self._close(pos, why)
        finally:
            self._sync_lock.release()

    # ---------------- 主流程 ----------------
    def sync(self, state=None) -> None:
        """把当前模拟状态镜像到券商。state 为 None 时读 engine.runner.state。"""
        e = self.engine
        if e.source != "mt5":
            return
        runner = e.runner
        if not self._sync_lock.acquire(blocking=False):
            return                          # 另一次同步正在进行，跳过本轮
        try:
            if runner is None:
                # 还没有模拟局（比如没填模型 Key、或刚开局失败），但券商侧可能还挂着
                # 重启前开的单：照样要认领，否则这笔仓位就彻底没人管了。
                if self._pos is None:
                    self._maybe_adopt_orphan()
                else:
                    self._maybe_reconcile()
                return
            st = state if state is not None else runner.state
            done = bool(getattr(runner, "done", False))
            # 补抓历史 K 线期间：只做收尾，不发新单
            allow_open = self.enabled() and not done
            self._sync_order(st, allow_open)
            self._sync_position(st, allow_open)
            self._maybe_reconcile()
            # 模拟局和桥接都不认识、但券商侧还挂着的是「重启前遗留的仓位」，
            # 必须认领过来，否则它只能靠券商自带的止损止盈，本程序再也不管它了。
            if st.position is None and self._pos is None:
                self._maybe_adopt_orphan()
        except Exception as exc:            # 交易链路异常不能拖垮行情/决策线程
            log.exception("交易桥接失败")
            self._say(f"下单链路异常：{exc}")
        finally:
            self._sync_lock.release()

    # ---------------- 挂单 ----------------
    def _sync_order(self, st, allow_open):
        want = st.pending
        with self._lock:
            cur = dict(self._order) if self._order else None
            if want is None:
                self._dropped = None
        if want is None:
            if cur is not None:
                self._withdraw(cur, "模拟已撤挂单")
            return
        with self._lock:
            tracking_pos = self._pos is not None
        if tracking_pos:
            # 已经认领了一笔持仓（模拟账号还没跟上成交），此时模拟局可能仍显示挂单。
            # 这时既不能重挂也不能撤单，交给 _sync_position 把成交灌回去。
            return
        if float(want.sl or 0) <= 0 or float(want.tp2 or 0) <= 0:
            # 反向平仓触发单（sl=tp=0）：券商侧已经有同 magic 持仓，不镜像成挂单。
            # 触发后模拟局平仓，桥接按市价平掉真实持仓即可。
            if cur is not None:
                self._withdraw(cur, "改为反向平仓单")
            return
        sig = self._signature(want)
        with self._lock:
            if self._dropped is not None and self._dropped != sig:
                self._dropped = None
            dropped = self._dropped == sig
        if dropped:
            return                          # 券商已丢弃这个意图，不自动重挂
        if cur is None:
            if not allow_open:
                return
            with self._lock:
                tracking = self._pos is not None
            # 停机期间挂单可能已经成交成持仓：先接管，别再挂一张。
            # 但已经认领了持仓（比如持仓期间的反向平仓触发单）时不能走这条路。
            live = [] if tracking else self._live_positions()
            if live:
                self._adopt_broker_fill(live[0], order=None)
                return
            cur = self._adopt_existing_order(want)
            if cur is None:
                self._place(want)
                return
        want_entry = self._px(want.entry)
        want_sl, want_tp, _ = self._fit_pending(want, want_entry)
        if self._order_differs(cur, want, want_sl, want_tp):
            if self._kind_differs(cur, want):
                self._withdraw(cur, "挂单方向/类型变了")
                if allow_open:
                    self._place(want)
                return
            entry_changed = self._float_diff(cur.get("entry"), want_entry)
            target = (cur["ticket"], want_entry, want_sl, want_tp)
            with self._lock:
                blocked = (time.time() < self._modify_block_until
                           and self._modify_block_sig == target)
            if blocked:
                # 刚因 stops_level 被挡住且目标没变：先等一会儿再改，别每个轮询都去打券商刷错误
                return
            if entry_changed:
                # 改价前先看现价还允不允许挂在这个位置，免得券商每轮都拒、日志刷屏
                ready, why = mt5_trade.pending_entry_ready(self.engine.symbol, want.kind,
                                                           want.side, want_entry)
                if not ready:
                    self._say_once(f"挂单暂不能改价（{why}），等价格回到有效区间")
                    return
            # 只有入场价真的变了才传 entry：只改止损/止盈时传 None，
            # 否则现价贴近触发价（不足 stops_level）时纯止损/止盈修改也会被拒。
            r = mt5_trade.modify_order(cur["ticket"],
                                       entry=want_entry if entry_changed else None,
                                       sl=want_sl, tp=want_tp)
            if r.get("ok"):
                with self._lock:
                    self._modify_block_until, self._modify_block_sig = 0.0, None
                    self._order.update(entry=want_entry if entry_changed else cur.get("entry"),
                                       sl=want_sl, tp=want_tp, sig=sig)
                return
            if "stops_level" in str(r.get("error") or ""):
                # 改价被 stops_level 挡住只是暂时状态，保留券商原有挂单，等价格合适再改；
                # 记下目标价位做退避，避免价格在触发价附近徘徊时每轮都重试刷日志。
                with self._lock:
                    self._modify_block_until = time.time() + _MODIFY_RETRY_SEC
                    self._modify_block_sig = target
                self._say_once(f"挂单暂不能改价（{r.get('error')}），等价格回到有效区间")
                return
            self._say(f"改单失败，撤单重挂：{r.get('error') or r.get('retcode')}")
            if not allow_open:
                return
            self._withdraw(cur, "改单失败重挂")
            self._place(want)

    def _adopt_existing_order(self, want):
        """券商侧已有同 magic 挂单（重启残留）：按券商真实值接管，随后由 diff 纠正。"""
        e = self.engine
        for o in mt5_trade.pending_orders(mt5_trade.magic_for(e.symbol, e.interval)):
            if o.get("symbol") != e.symbol:
                continue
            side = str(o.get("side") or "").lower()
            kind = str(o.get("kind") or "").lower()
            if side not in ("buy", "sell") or kind not in ("stop", "limit"):
                continue        # 拿不到方向/类型就不接管，交给券商拒单兜底
            with self._lock:
                self._order = {"ticket": o["ticket"], "kind": kind, "side": side,
                               # pending_orders() 的字段名是 price/price_open，没有 entry
                               "entry": float(o.get("entry") or o.get("price")
                                              or o.get("price_open") or 0.0),
                               "sl": float(o.get("sl") or 0.0),
                               "tp": float(o.get("tp") or 0.0),
                               "volume": float(o.get("volume") or 0.0),
                               "sig": self._signature(want)}
            return dict(self._order)
        return None

    def _place(self, order):
        e = self.engine
        # 价格尺度体检：挂单价离现价离谱（>25%）说明 AI 算错了数量级，
        # 直接不下，并撤掉模拟挂单，避免它按错价"成交"。
        price = float(getattr(e, "price", 0) or 0)
        entry = float(order.entry or 0)
        if price > 0 and entry > 0 and abs(entry - price) / price > 0.25:
            digits = (mt5_trade.symbol_spec(getattr(e, "symbol", "")) or {}).get("digits", 2)
            self._say(f"挂单价 {mt5_trade._price_text(entry, digits)} 与现价 "
                      f"{mt5_trade._price_text(price, digits)} 相差过大，判定为异常，已跳过并撤销该挂单")
            self._drop_sim_pending({"retcode": 10015, "error": "价格偏离现价过大"})
            return
        if order.side != ("buy" if float(order.sl) < float(order.entry) else "sell"):
            # 引擎的死规则：买单 sl<entry、卖单 sl>entry。对不上说明数据有问题，宁可不发。
            self._say("止损方向与订单方向不一致，拒绝下单")
            return
        if float(order.sl or 0) <= 0 or float(order.tp2 or 0) <= 0:
            # 反向平仓触发单（sl=tp=0）：不镜像成券商挂单，等模拟平仓时直接市价平。
            # 券商侧同 magic 已经有持仓，再挂一张同向单会被幂等校验拒掉并每轮刷错误。
            self._say("反向平仓单不下券商，等触发时直接平仓")
            return
        spec = mt5_trade.symbol_spec(e.symbol)
        if not spec:
            self._say(f"{e.symbol} 不是该账户的可交易品种，跳过下单")
            return
        entry, sl, tp = self._px(order.entry), self._px(order.sl), self._px(order.tp2)
        # AI 给的止损/止盈常常比券商 stops_level 要求的距离略近一点（例如 0.47 vs 0.5），
        # 直接发会被拒并且把模拟挂单撤掉。这里只把止损/止盈向外推到合法距离，
        # 然后再按调整后的止损计算手数，风险金额和设定值保持一致。
        sl, tp, fitted = self._fit_pending(order, entry, sl, tp)
        if fitted:
            self._say("挂单" + "，".join(fitted) + "（否则会被券商拒单）")
        volume, capped = self._volume(entry, sl)
        if volume is None:
            return
        # 发单前最后一刻再预检一次入场价（手数计算期间价格可能又动了）：
        # 现价已经越过挂单触发价（或暂时读不到报价）时券商此刻不会收这张单。
        # 不能当成"券商拒单"撤掉模拟挂单——价格回到有效区间还能挂；若模拟先触发成交，
        # _sync_position 会按市价补单，模拟和实盘仍然一致。
        ready, why = mt5_trade.pending_entry_ready(e.symbol, order.kind, order.side, entry)
        if not ready:
            self._say_once(f"挂单暂不能下（{why}），等价格回到有效区间或模拟成交后补单")
            return
        magic = mt5_trade.magic_for(e.symbol, e.interval)
        r = mt5_trade.place_pending(
            e.symbol, order.kind, order.side, entry, sl, tp,
            volume, mt5_trade.comment_for(e.interval, e.symbol, "SET"), magic,
        )
        if not r.get("ok"):
            if "stops_level" in str(r.get("error") or ""):
                # 预检之后价格又越过了触发价：同样按暂时不能下处理，不计数、不撤模拟挂单
                self._say_once(f"挂单暂不能下（{r.get('error')}），等价格回到有效区间或模拟成交后补单")
                return
            self._say(f"挂单被拒：{r.get('error') or r.get('retcode')}")
            sig = self._signature(order)
            self._place_fail = self._place_fail + 1 if sig == self._place_sig else 1
            self._place_sig = sig
            # 确定性拒单立刻撤；其它原因（requote/超时/断线）重试 3 次仍不行也撤，
            # 否则模拟局会一直按这笔"券商没有的挂单"撮合。
            if self._is_fatal_reject(r) or self._place_fail >= _MAX_OPEN_FAIL:
                self._drop_sim_pending(r)
            return
        self._place_fail, self._place_sig = 0, None
        with self._lock:
            self._order = {"ticket": r["ticket"], "kind": order.kind, "side": order.side,
                           "entry": entry, "sl": sl, "tp": tp,
                           "volume": volume, "sig": self._signature(order)}
        if capped:
            self._say("手数按最小手下单，实际风险高于设定值")

    # ---------------- 持仓 ----------------
    def _sync_position(self, st, allow_open):
        want = st.position
        with self._lock:
            cur = dict(self._pos) if self._pos else None
        if want is None:
            if cur is None:
                return
            if cur.get("orphan"):
                # 遗留持仓：模拟局暂时还没接管它，但**绝不能因为"模拟局没仓"就平掉**。
                # 它带着券商侧的止损止盈在跑，等模拟局开局后接管，或由自己止盈止损离场。
                return
            if cur.get("hold"):
                # 券商成交了、模拟还没跟上：继续尝试把成交灌回模拟局，别急着平
                self._adopt_broker_fill(_LivePos(cur), order=None, retry=True)
                return
            self._close(cur, "模拟已平仓")
            return
        if cur is None:
            if not allow_open:
                return
            self._adopt_or_open(want)
            return
        with self._lock:
            self._pos.update(sim=True, hold=False)
        self._missing_pos = 0
        want_sl, want_tp = self._px(want.sl), self._px(want.tp2)
        cur_sl, cur_tp = cur.get("sl"), cur.get("tp")
        if self._float_diff(cur_sl, want_sl) or self._float_diff(cur_tp, want_tp):
            # 持仓的止损/止盈是相对**当前价**校验 stops_level 的：靠得太近时向外推到合法距离，
            # 免得每轮改单都被拒（券商侧和模拟侧的止损差一点点，比完全挂不上单好得多）。
            # 注意持仓改单的参考价：买单用 bid、卖单用 ask（和 modify_order 一致）。
            fit_sl, fit_tp, _ = mt5_trade.fit_position_stops(self.engine.symbol, want.side,
                                                             want_sl, want_tp)
            # 但止损只能收紧（往盈利方向移，比如 TP1 后移到入场价保本），
            # 绝不能因为 stops_level 把券商的止损往外推——那等于偷偷放大真实风险。
            if cur_sl is not None:
                if want.side == "buy" and fit_sl < float(cur_sl):
                    fit_sl = float(cur_sl)
                elif want.side == "sell" and fit_sl > float(cur_sl):
                    fit_sl = float(cur_sl)
            if self._float_diff(cur_sl, fit_sl) or self._float_diff(cur_tp, fit_tp):
                target = (cur["ticket"], fit_sl, fit_tp)
                with self._lock:
                    blocked = (time.time() < self._pos_block_until
                               and self._pos_block_sig == target)
                if not blocked:
                    r = mt5_trade.modify_order(cur["ticket"], sl=fit_sl, tp=fit_tp)
                    if r.get("ok"):
                        with self._lock:
                            self._pos_block_until, self._pos_block_sig = 0.0, None
                            self._pos.update(sl=fit_sl, tp=fit_tp)
                    else:
                        err = str(r.get("error") or "")
                        if "stops_level" in err or "参考价" in err:
                            # 新止损离现价太近/被现价越过（价格刚动过）：退避一会儿再同步，别每轮打券商
                            with self._lock:
                                self._pos_block_until = time.time() + _MODIFY_RETRY_SEC
                                self._pos_block_sig = target
                        self._say_once(f"持仓改单失败：{r.get('error') or r.get('retcode')}")
        if want.half_closed and not cur["half_done"]:
            self._close_half(cur)

    def _adopt_or_open(self, pos):
        """模拟已成交：先找券商侧是否已有持仓，没有就市价补一手。"""
        e = self.engine
        runner = e.runner
        if getattr(runner, "done", False):
            return
        live = self._live_positions()
        if live:
            with self._lock:
                self._order = None          # 挂单已转成持仓，别再撤它
                self._pos = {"ticket": live[0]["ticket"], "volume": float(live[0].get("volume") or 0.0),
                             "half_done": bool(getattr(pos, "half_closed", False)),
                             "sl": self._px(pos.sl), "tp": self._px(pos.tp2),
                             "sim": True, "hold": False}
            return
        # 重启后恢复的局：券商那边根本没有这笔持仓（多半是停机期间被平/被撤）。
        # 这时绝不能按当前价补一手把仓位"追"回来，那等于用几个小时后的价格重新入场。
        ep = getattr(runner, "ep", None)
        if ep is not None and getattr(e, "_restored_id", None) == ep.episode_id:
            self._missing_pos += 1
            if self._missing_pos >= _MAX_MISSING:
                self._void_sim_position("券商侧不存在该持仓（重启后核对）")
                return
            if self._skip_open != ep.episode_id:      # 说明只写一次，但每轮都不能补单
                self._skip_open = ep.episode_id
                self._say("重启后券商侧没有这笔持仓，已跳过补单（再确认两次后会作废该模拟仓）")
            return
        # 挂单还在券商侧排着队：等它自己成交，绝不能另开市价单，否则会双倍仓位
        with self._lock:
            order = dict(self._order) if self._order else None
        if order is not None and any(o["ticket"] == order["ticket"]
                                     for o in mt5_trade.pending_orders(
                                         mt5_trade.magic_for(e.symbol, e.interval))):
            return
        if self._open_fail >= _MAX_OPEN_FAIL:
            return                          # 连续被拒多次，本局放弃补单
        volume, capped = self._volume(pos.entry, pos.sl)
        if volume is None:
            return
        # 止损/止盈相对当前价太近会被券商拒（连续被拒还会把这一局作废），先向外推到合法距离
        sl, tp, fitted = mt5_trade.fit_market_stops(e.symbol, pos.side,
                                                    self._px(pos.sl), self._px(pos.tp2))
        if fitted:
            self._say("市价单" + "，".join(fitted) + "（否则会被券商拒单）")
        magic = mt5_trade.magic_for(e.symbol, e.interval)
        r = mt5_trade.open_market(
            e.symbol, pos.side, volume, sl, tp,
            mt5_trade.comment_for(e.interval, e.symbol, "OPEN"), magic)
        if not r.get("ok"):
            self._open_fail += 1
            self._say(f"市价补单被拒（第 {self._open_fail} 次）：{r.get('error') or r.get('retcode')}")
            if self._open_fail >= _MAX_OPEN_FAIL:
                self._void_sim_position("券商侧未能建立该持仓（市价补单连续被拒）")
            return
        self._open_fail = 0
        with self._lock:
            self._pos = {"ticket": r["ticket"], "volume": volume,
                         "half_done": bool(getattr(pos, "half_closed", False)),
                         "sl": sl, "tp": tp,
                         "sim": True, "hold": False}
        if capped:
            self._say("市价单按最小手成交，实际风险高于设定值")

    def _close_half(self, cur):
        spec = mt5_trade.symbol_spec(self.engine.symbol) or {}
        # 最小手和步长都取券商的；取不到才退回 0.01
        step = float(spec.get("vol_step") or 0.01)
        min_lot = float(spec.get("vol_min") or step or 0.01)
        # 先用券商真实手数校准：上一次部分平仓可能超时但其实已经成交了
        live = [p for p in self._live_positions() if p["ticket"] == cur["ticket"]]
        if not live:
            with self._lock:
                self._pos = None
            return
        volume = float(live[0].get("volume") or cur["volume"])
        if volume < float(cur["volume"]) - 1e-9:
            with self._lock:
                self._pos.update(volume=volume, half_done=True)
            return
        half = math.floor((volume / 2.0) / step + 1e-9) * step
        half = round(half, 8)
        if half < min_lot - 1e-9:
            self._say(f"半仓 {half:g} 手低于券商最小手 {min_lot:g}，无法执行 TP1 半仓，"
                      f"剩余仓位继续持有到 TP2")
            with self._lock:
                self._pos["half_done"] = True     # 记成已处理，避免每轮重试
            return
        r = mt5_trade.close_position(cur["ticket"], half,
                                     mt5_trade.comment_for(self.engine.interval,
                                                           self.engine.symbol, "TP1"))
        if r.get("ok"):
            with self._lock:
                self._pos.update(volume=round(volume - half, 8), half_done=True)
        else:
            self._say(f"TP1 半仓平仓失败：{r.get('error') or r.get('retcode')}")

    def _close(self, cur, why):
        if not self._owns(cur["ticket"], "position"):
            # 票据不在本策略的 magic 名下：多半是切换账户后旧 ticket 撞上了别人的仓位。
            # 这种情况下宁可不平，也绝不能动别人的单。
            with self._lock:
                self._pos = None
            self._say(f"{why}：券商侧已无本策略的这笔持仓，跳过平仓")
            return
        r = mt5_trade.close_position(cur["ticket"], None,
                                     mt5_trade.comment_for(self.engine.interval,
                                                           self.engine.symbol, "CLOSE"))
        if r.get("ok"):
            with self._lock:
                self._pos = None
            return
        # 平不掉但券商侧已经没有这个仓位（比如刚被止损打掉）也算收尾成功
        if not any(p["ticket"] == cur["ticket"] for p in self._live_positions()):
            with self._lock:
                self._pos = None
            return
        self._say(f"{why}平仓失败：{r.get('error') or r.get('retcode')}")

    def _withdraw(self, cur, why):
        if not self._owns(cur["ticket"], "order") and not self._owns(cur["ticket"], "position"):
            with self._lock:
                self._order = None
            self._say(f"{why}：券商侧已无本策略的这笔挂单，跳过撤单")
            return
        r = mt5_trade.cancel_order(cur["ticket"])
        magic = mt5_trade.magic_for(self.engine.symbol, self.engine.interval)
        still_there = any(o["ticket"] == cur["ticket"] for o in mt5_trade.pending_orders(magic))
        if still_there:
            self._say(f"{why}撤单失败：{r.get('error') or r.get('retcode')}")
            return
        with self._lock:
            self._order = None
        # 撤单接口对已经不存在的单同样返回成功，所以不能只看返回值：
        # 挂单消失要么是被拒/被撤，要么是**已经成交**。后者必须把真实持仓接管过来，
        # 否则这笔仓位从此没人管（不改止损、不会平）。
        live = self._live_positions()
        with self._lock:
            adopt = bool(live) and self._pos is None
            if adopt:
                self._pos = {"ticket": live[0]["ticket"],
                             "volume": float(live[0].get("volume") or 0.0),
                             "half_done": False, "sl": cur.get("sl"), "tp": cur.get("tp"),
                             "sim": False, "hold": False}
        if adopt:
            self._say("挂单其实已成交，已接管该持仓")

    # ---------------- 重启接管 ----------------
    def _maybe_adopt_orphan(self):
        now = time.time()
        with self._lock:
            if now < self._next_orphan:
                return
            self._next_orphan = now + RECONCILE_SEC
        live = self._live_positions()
        if not live:
            return
        position = live[0]
        adopted = self._adopt_into_sim(position)
        with self._lock:
            if self._pos is None:
                self._pos = {"ticket": position["ticket"],
                             "volume": float(position.get("volume") or 0.0),
                             "half_done": False,
                             "sl": float(position.get("sl") or 0.0) or None,
                             "tp": float(position.get("tp") or 0.0) or None,
                             "sim": adopted, "hold": False, "orphan": not adopted}
        if adopted:
            self._say("已接管重启前的持仓，继续按本策略管理（止损/止盈/半仓）")
        else:
            self._say("发现重启前的遗留持仓，已在监控；模拟局尚未接管（开盘后会按新局决策）")

    def _adopt_into_sim(self, position) -> bool:
        """把券商持仓还原成模拟局的持仓，让它重新参与策略管理。

        只有止损止盈齐全时才还原：缺一个就没法算风险，硬塞进去会让 R 值失真。
        """
        e = self.engine
        runner = e.runner
        if runner is None or getattr(runner, "ep", None) is None:
            return False
        # 只在该局"还在等价格进区间"且没有挂单时接管：这时候塞进持仓不会打乱撮合
        if getattr(runner, "phase", "") != "waiting" or runner.state.pending is not None:
            return False
        entry = float(position.get("price_open") or 0.0)
        sl = float(position.get("sl") or 0.0)
        tp = float(position.get("tp") or 0.0)
        side = str(position.get("side") or "")
        if entry <= 0 or sl <= 0 or tp <= 0 or side not in ("buy", "sell"):
            return False
        sign = 1 if side == "buy" else -1
        if (side == "buy" and not sl < entry < tp) or (side == "sell" and not tp < entry < sl):
            return False
        from sim.engine import Position
        risk = abs(entry - sl)
        pos = Position(side, entry, sl, entry + sign * risk * 1.2, tp,
                       half_closed=False, initial_risk=risk)
        with e.lock:
            if runner.state.position is not None:
                return False
            runner.state.risk = risk
            runner.state.position = pos
            e._save_active()
        with self._lock:
            if self._pos is not None:
                self._pos.update(orphan=False, sim=True)
        return True

    @staticmethod
    def _is_fatal_reject(result) -> bool:
        retcode = result.get("retcode")
        try:
            if retcode is not None and int(retcode) in _FATAL_RETCODES:
                return True
        except (TypeError, ValueError):
            pass
        if retcode is None:
            text = str(result.get("error") or "")
            return any(hint in text for hint in _FATAL_HINTS)
        return False

    def _drop_sim_pending(self, result):
        """券商明确拒单时，把模拟局这笔挂单也撤掉。

        不撤的话，模拟局下一根看到价格穿过触发价就会判成交，开出一笔券商根本没有的仓位。
        """
        runner = self.engine.runner
        drop = getattr(runner, "drop_pending", None)
        if drop is None:
            return
        try:
            if drop(f"券商拒单（{result.get('error') or retcode}），已撤销该挂单"):
                self._say("券商拒单：已同步撤销模拟挂单，避免出现券商没有的假仓位")
                self.engine._save_active()
        except Exception:
            log.exception("撤销模拟挂单失败")

    def _void_sim_position(self, reason):
        """模拟有仓、券商确实没有：判定为幽灵仓，作废这一局。"""
        e = self.engine
        runner = e.runner
        if runner is None or getattr(runner.state, "position", None) is None:
            return
        with e.lock:
            runner.state.position = None
            runner.state.pending = None
            if getattr(runner, "ep", None) is not None:
                runner.ep.outcome = reason
                runner.ep.result_R = runner.ep.net_R = None
            runner.done = True
            e._save_active()
        self._missing_pos = 0
        self._say(f"券商侧确认没有这笔持仓，模拟仓已作废：{reason}")

    # ---------------- 对账 ----------------
    def _maybe_reconcile(self):
        now = time.time()
        with self._lock:
            if now < self._next_reconcile:
                return
            self._next_reconcile = now + RECONCILE_SEC
            order = dict(self._order) if self._order else None
            pos = dict(self._pos) if self._pos else None
        if order is None and pos is None:
            return
        magic = mt5_trade.magic_for(self.engine.symbol, self.engine.interval)
        live_orders = {o["ticket"] for o in mt5_trade.pending_orders(magic)}
        live_positions = {p["ticket"]: p for p in self._live_positions()}
        if order is not None and order["ticket"] not in live_orders:
            if live_positions:
                self._adopt_broker_fill(next(iter(live_positions.values())), order=order)
            else:
                with self._lock:
                    self._order = None
                    self._dropped = order.get("sig")
                self._say("券商侧挂单已消失（成交后被平/被拒/被撤），本局不再重挂这个价位")
        if pos is not None and pos["ticket"] not in live_positions:
            self._adopt_broker_close(pos)

    def _adopt_broker_fill(self, position, order=None, retry=False):
        """挂单在券商侧成交，模拟局还没跟上：补一次成交。"""
        e = self.engine
        runner = e.runner
        with e.lock:
            df, fm = e.m15, dict(e.forming) if e.forming else None
        if runner is None or df is None or fm is None:
            return
        with self._lock:
            self._order = None
            self._pos = {"ticket": position["ticket"],
                         "volume": float(position.get("volume") or 0.0),
                         "half_done": False,
                         "sl": (order or {}).get("sl"), "tp": (order or {}).get("tp"),
                         "sim": False, "hold": True}
        ok = False
        try:
            ok = bool(runner.fill_live_pending(len(df) - 1, fm))
        except Exception:
            log.exception("同步券商成交失败")
        if ok:
            with e.lock:
                e._save_active()
            with self._lock:
                if self._pos is not None:
                    self._pos.update(sim=True, hold=False)
            self._say("券商侧已成交，模拟局已同步")
        elif not retry:
            self._say("券商侧已成交但模拟局还没确认，稍后重试（持仓暂时不会被平掉）")

    def _broker_close_price(self, pos):
        """券商侧最后一笔平仓成交价；取不到/接口不可用返回 0（调用方回退到当前K线收盘价）。"""
        ticket = (pos or {}).get("ticket")
        if not ticket:
            return 0.0
        fn = getattr(mt5_trade, "position_close_deal", None)
        if not callable(fn):
            return 0.0
        try:
            info = fn(ticket) or {}
            px = float(info.get("price") or 0.0)
            return px if math.isfinite(px) and px > 0 else 0.0
        except Exception:
            log.exception("读取券商平仓成交价失败：ticket=%s", ticket)
            return 0.0

    def _adopt_broker_close(self, pos):
        """持仓在券商侧被止损/止盈打掉，模拟局还没跟上：收尾。

        关键：**模拟持仓必须被清掉**。否则下一轮 sync 看到"模拟有仓、券商没仓"，
        就会按当前价再补一手 —— 等于被止损后立刻反手重开。
        记账优先用券商侧最后一次平仓成交的真实价格（position_close_deal），
        只有查不到时才退回当前 K 线收盘价——实测两者能差 0.7~2 点，R 会记偏。
        """
        e = self.engine
        runner = e.runner
        if runner is None:
            with self._lock:
                self._pos = None
            return
        broker_px = self._broker_close_price(pos)
        exit_px = 0.0
        with e.lock:
            st = runner.state
            df, fm = e.m15, dict(e.forming) if e.forming else None
            if st.position is None:      # 模拟局已经自己收尾了
                with self._lock:
                    self._pos = None
                return
            fallback_px = float((fm or {}).get("close") or 0.0)
            exit_px = broker_px if broker_px > 0 else fallback_px
            finish = getattr(runner, "_finish_auto_exit", None)
            if df is not None and exit_px > 0 and finish is not None:
                bar = fm
                if bar is None and len(df):
                    last = df.iloc[-1]
                    bar = {"time": int(last["time"]), "open": float(last["open"]),
                           "high": float(last["high"]), "low": float(last["low"]),
                           "close": float(last["close"])}
                finish(len(df) - 1, bar, exit_px, "券商平仓", intrabar=True)
            elif exit_px > 0:
                # 没有当前K线也能按券商成交价结算，别把真实盈亏丢了
                runner._finish("券商平仓", exit_px=exit_px)
            else:
                # 行情和成交价都拿不到：仍以券商为准清仓，只记一条说明，不留幽灵持仓
                runner._finish("券商平仓")
            st.position = None
            st.pending = None
            e._save_active()
        with self._lock:
            self._pos = None
        if broker_px > 0:
            self._say(f"券商侧已平仓，模拟局按券商成交价 {broker_px:g} 收尾")
        else:
            self._say("券商侧已平仓（未取到券商成交价，按当前 K 线收盘价收尾）")

    # ---------------- 小工具 ----------------
    def _owns(self, ticket, kind: str = "position") -> bool:
        """这个 ticket 是不是本策略（同 magic）的单据。

        切换账户/换市场后旧 ticket 在新会话里可能撞上别人的单号，
        平仓/撤单前必须先确认归属，否则会平掉用户自己的仓位。
        """
        magic = mt5_trade.magic_for(self.engine.symbol, self.engine.interval)
        try:
            items = (mt5_trade.open_positions(magic) if kind == "position"
                     else mt5_trade.pending_orders(magic))
        except Exception:
            return False
        return any(int(item.get("ticket") or 0) == int(ticket) for item in items)

    def _px(self, value) -> float:
        """价格按品种 digits 归一化。

        引擎算出来的价位（AI 给的、ATR 加减出来的）常常带一长串小数，
        直接丢给 MT5 有概率被判 10015 invalid price，各券商的宽容度还不一样。
        """
        spec = mt5_trade.symbol_spec(self.engine.symbol) or {}
        digits = spec.get("digits")
        if value is None or not digits:
            return float(value or 0.0)
        return round(float(value), int(digits))

    def _fit_pending(self, order, entry, sl=None, tp=None):
        """挂单目标价位：按券商 stops_level 把止损/止盈推到相对入场价的合法距离。"""
        if sl is None:
            sl = self._px(order.sl)
        if tp is None:
            tp = self._px(order.tp2)
        return mt5_trade.fit_pending_stops(self.engine.symbol, order.side, entry, sl, tp)

    def _live_positions(self):
        e = self.engine
        magic = mt5_trade.magic_for(e.symbol, e.interval)
        return [p for p in mt5_trade.open_positions(magic) if p.get("symbol") == e.symbol]

    def _volume(self, entry, sl):
        e = self.engine
        risk_pct = float(mt5_trade.trade_config().get("risk_pct") or 1.0)
        distance = abs(float(entry) - float(sl))
        if distance <= 0:
            self._say("止损距离为 0，拒绝下单")
            return None, False
        account = mt5_trade.active_account() or {}
        risk_money = float(account.get("balance") or 0.0) * risk_pct / 100.0
        r = mt5_trade.calc_volume(e.symbol, distance, risk_money)
        if not r.get("volume"):
            self._say(f"手数计算失败：{r.get('reason') or '未知'}")
            return None, False
        return float(r["volume"]), bool(r.get("capped"))

    def _signature(self, order) -> tuple:
        return (str(order.kind), str(order.side), self._px(order.entry))

    def _order_differs(self, cur, want, sl=None, tp=None) -> bool:
        # 必须和历史记录里的**已归一化**价位比较，否则模拟局的原始小数会让每轮都判"变了"，
        # 变成每 1.5 秒改一次单。sl/tp 传去掉 stops_level 调整后的目标值，避免每轮重复改单。
        if sl is None:
            sl = self._px(want.sl)
        if tp is None:
            tp = self._px(want.tp2)
        return (self._float_diff(cur.get("entry"), self._px(want.entry))
                or self._float_diff(cur.get("sl"), sl)
                or self._float_diff(cur.get("tp"), tp))

    @staticmethod
    def _kind_differs(cur, want) -> bool:
        return (str(cur.get("kind")) != str(want.kind)) or (str(cur.get("side")) != str(want.side))

    @staticmethod
    def _float_diff(a, b) -> bool:
        if a is None or b is None:
            return a is not b
        return abs(float(a) - float(b)) > 1e-9

    def _say(self, text: str) -> None:
        with self._lock:
            self._note, self._note_t = text, time.time()
        log.info("交易桥接：%s", text)

    def _say_once(self, text: str) -> None:
        """同一类提示在有效期内只记一次日志（价格数字变化不算新提示），避免每轮同步都刷屏。"""
        key = re.sub(r"\d+(?:\.\d+)?", "#", text)
        with self._lock:
            now = time.time()
            same = self._said_key == key and now - self._said_at <= _NOTE_KEEP
            if not same:
                self._said_key, self._said_at = key, now
        if not same:
            self._say(text)


class _LivePos(dict):
    """把桥接记住的持仓包成 dict 形状，复用 _adopt_broker_fill 的接口。"""

    def __init__(self, cur):
        super().__init__({k: cur.get(k) for k in ("ticket", "volume")})
