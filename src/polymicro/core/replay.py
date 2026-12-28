"""Columnar single-round orderbook replayer and single-source-of-truth ForensicsEngine.

All comparisons run in integer receipt nanoseconds.
"""

from __future__ import annotations

from array import array
from bisect import bisect_left, bisect_right
from dataclasses import asdict
from decimal import Decimal
from itertools import groupby, pairwise
from math import isclose, log, sqrt
from typing import Any

from .engine import (
    OrderAttemptInput,
    OrderMicrostructureVerdict,
    TradeMatcher,
    canonicalize_to_up_ladder,
    compute_dynamic_fee_per_share,
    compute_execution_friction,
    compute_settlement_window,
    detect_cex_impulses_before,
    estimate_fifo_queue_bounds,
)
from .models import CanonicalRoundTape, RoundMeta, number, require, tick_units

MS = 1_000_000
MAX_PRE_SEND_LOOKBACK_NS = 1_000 * MS
OFFSETS = (-2, -1, 0, 1, 2)


def ns(value: float | int) -> int:
    return int(Decimal(str(value)) * MS)


def level(token: str, side: str, price: float) -> int:
    require(token in ("UP", "DOWN") and side in ("BUY", "SELL", "BID", "ASK"), "book side")
    side = {"BID": "BUY", "ASK": "SELL"}.get(side, side)
    tick_units(price)
    ladder, px = canonicalize_to_up_ladder(token, side, price)
    return round(px * 10000) * (1 if ladder == "ASK" else -1)


def at(series: list[tuple[int, Any]], t: int, default: Any = None) -> Any:
    idx = bisect_right(series, t, key=lambda x: x[0]) - 1
    return series[idx][1] if idx >= 0 else default


def size(x: Any) -> float:
    require(number(x, "depth") >= 0, "depth")
    return float(x)


def snapshot(row: dict[str, Any]) -> dict[int, float]:
    levels: dict[int, float] = {}
    for side in ("bid", "ask"):
        prices, sizes = row.get(side + "_prices"), row.get(side + "_sizes")
        require(prices is not None and sizes is not None and len(prices) == len(sizes), "snapshot")
        for p, v in zip(prices, sizes, strict=True):  # type: ignore[arg-type]
            levels[level(row["token_side"], side.upper(), p)] = size(v)
    return levels


class UnifiedBookReplayer:
    def __init__(self, meta: RoundMeta, rows: Any, matcher: TradeMatcher) -> None:
        self.meta = meta
        self.times = array("q")
        self.keys = array("h")
        self.old = array("d")
        self.new = array("d")
        self.traded = array("d")
        self.history: dict[int, array[int]] = {}
        self.quote_times = array("q")
        self.bids = array("H")
        self.asks = array("H")
        self.bid_sizes = array("d")
        self.ask_sizes = array("d")
        self.ticks = [(0, tick_units(meta.initial_tick_size))]
        self.segments = [(0, (0, False))]
        self.gaps = 0
        self.conflicts = 0
        self.mirrors = 0
        self.events = 0
        self._build(rows, matcher)

    def _change(self, t: int, k: int, prev: float, new: float, matched: float) -> None:
        if prev == new and k in self.history:
            return
        self.history.setdefault(k, array("I")).append(len(self.times))
        self.times.append(t)
        self.keys.append(k)
        self.old.append(prev)
        self.new.append(new)
        self.traded.append(matched)

    def _quote(self, t: int, bid: int = 0, ask: int = 0, bid_size: float = 0.0, ask_size: float = 0.0) -> None:
        if self.quote_times and self.quote_times[-1] == t:
            self.bids[-1], self.asks[-1] = bid, ask
            self.bid_sizes[-1], self.ask_sizes[-1] = bid_size, ask_size
            return
        if (
            self.quote_times
            and self.bids[-1] == bid
            and self.asks[-1] == ask
            and self.bid_sizes[-1] == bid_size
            and self.ask_sizes[-1] == ask_size
        ):
            return
        self.quote_times.append(t)
        self.bids.append(bid)
        self.asks.append(ask)
        self.bid_sizes.append(bid_size)
        self.ask_sizes.append(ask_size)

    def _record_l1(self, t: int, row: dict[str, Any], book: dict[int, float], complete: bool) -> None:
        bid, ask = row.get("best_bid"), row.get("best_ask")
        bsz, asz = row.get("bid_sz_1"), row.get("ask_sz_1")
        if bid is None and ask is None and complete and row["event_type"] != "BBO":
            b = max((-k for k, v in book.items() if k < 0 and v), default=0)
            a = min((k for k, v in book.items() if k > 0 and v), default=0)
        else:
            b = round(bid * 10000) if bid is not None and 0 < number(bid, "best_bid") < 1 else 0
            a = round(ask * 10000) if ask is not None and 0 < number(ask, "best_ask") < 1 else 0
            if row["token_side"] == "DOWN":
                b, a = (10000 - a if a else 0), (10000 - b if b else 0)
        if row["token_side"] == "DOWN":
            bsz, asz = asz, bsz
        self._quote(
            t,
            b,
            a,
            book.get(-b, 0.0) if bsz is None else size(bsz),
            book.get(a, 0.0) if asz is None else size(asz),
        )

    def _build(self, rows: Any, matcher: TradeMatcher) -> None:
        book: dict[int, float] = {}
        seq = epoch = last_delta = None
        watermark = 0
        complete = broken = False
        for r in rows:
            typ = r["event_type"]
            require(typ in ("SNAPSHOT", "DELTA", "BBO", "TICK_CHANGE"), "event_type")
            recv = int(number(r["recv_ts_ns"], "book receipt", integer=True))
            exchange = int(number(r["exchange_ts_ms"], "book exchange time", integer=True))
            require(recv > 0 and exchange > 0, "book clock")
            if exchange >= self.meta.close_ts_ms:
                continue
            t = watermark = max(watermark, recv)
            if t >= self.meta.close_ts_ms * MS:
                continue
            token = r["token_side"]
            require(token in ("UP", "DOWN"), "token_side")
            if r.get("tick_size") is not None:
                units = tick_units(r["tick_size"])
                if self.ticks[-1][1] != units:
                    self.ticks.append((t, units))

            gap = bool(r.get("gap_reset"))
            k = 0
            new = 0.0
            prev = None
            if typ in ("SNAPSHOT", "DELTA"):
                cur = r.get("seq")
                ep = r.get("epoch")
                require(isinstance(ep, str) and ep and number(cur, "seq", integer=True) >= 0, "sequence")
                cur_int = int(cur)
                if typ == "DELTA":
                    k = level(token, r["side"], r["price"])
                    new = size(r["new_size"])
                    prev = r.get("prev_size")
                    if prev is not None:
                        prev = size(prev)
                    signature = (ep, cur_int, k, prev, new)
                    if last_delta == signature and not gap:
                        self.mirrors += 1
                        continue
                    last_delta = signature
                if epoch is not None:
                    gap |= ep != epoch or cur_int != seq + (typ == "DELTA")  # type: ignore[operator]
                epoch, seq = ep, cur_int
            if gap:
                self.gaps += 1
                broken = True
                complete = False
                book.clear()
                self.segments.append((t, (len(self.times), False)))
                self._quote(t)
            if typ == "TICK_CHANGE":
                require(r.get("tick_size") is not None, "tick change")
                continue
            if broken and typ != "SNAPSHOT":
                continue
            if typ == "SNAPSHOT":
                fresh = snapshot(r)
                if not complete or any(
                    not isclose(book.get(lk, 0.0), fresh.get(lk, 0.0), abs_tol=1e-8)
                    for lk in book.keys() | fresh.keys()
                ):
                    self.segments.append((t, (len(self.times), True)))
                    for lk, v in fresh.items():
                        self._change(t, lk, -1.0, v, -1.0)
                    book = fresh
                broken = False
                complete = True
            elif typ == "DELTA":
                old_val = book.get(k, 0.0 if complete else None)
                if old_val is not None and prev is not None and not isclose(old_val, prev, abs_tol=1e-8):
                    self.conflicts += 1
                    prev = None
                matched = 0.0
                if prev is not None and new < prev:
                    key = ("ASK" if k > 0 else "BID", abs(k) / 10000)
                    matched = matcher.allocate(recv, key, prev - new)
                self._change(t, k, prev if prev is not None else -1.0, new, matched)
                book[k] = new
            self._record_l1(t, r, book, complete)
            self.events += 1
        require(self.events and (self.times or any(self.bids) or any(self.asks)), "empty book")

    def _quote_index(self, t: int) -> int:
        if not self.meta.open_ts_ms * MS <= t < self.meta.close_ts_ms * MS:
            return -1
        i = bisect_right(self.quote_times, t) - 1
        return i if i >= 0 and 0 < self.bids[i] < self.asks[i] < 10000 else -1

    def l1_snapshot(self, t: int) -> tuple[float, float, float | None, float | None] | None:
        i = self._quote_index(t)
        if i < 0:
            return None
        bsz = self.bid_sizes[i] if self.bid_sizes[i] > 0 else None
        asz = self.ask_sizes[i] if self.ask_sizes[i] > 0 else None
        return (
            round(self.bids[i] / 100.0, 2),
            round(self.asks[i] / 100.0, 2),
            round(bsz, 2) if bsz is not None else None,
            round(asz, 2) if asz is not None else None,
        )

    def mid(self, t: int) -> float | None:
        i = self._quote_index(t)
        return (self.bids[i] + self.asks[i]) / 20000 if i >= 0 else None

    def friction(self, t: int, order: OrderAttemptInput, direction: int, up_price: float) -> Any:
        i = self._quote_index(t)
        if i < 0 or not self.bid_sizes[i] or not self.ask_sizes[i]:
            return None
        return compute_execution_friction(
            up_dir=direction,
            up_exec_price=up_price,
            up_best_bid=self.bids[i] / 10000,
            up_bid_sz=self.bid_sizes[i],
            up_best_ask=self.asks[i] / 10000,
            up_ask_sz=self.ask_sizes[i],
            role=order.role,
            entry_token_price=order.limit_price,
            fee_rate_bps=self.meta.fee_rate_bps,
            fee_exponent=self.meta.fee_exponent,
        )

    def depth(self, t: int, target: int, maker: bool = False) -> float | None:
        start, complete = at(self.segments, t)
        end = bisect_right(self.times, t)
        total = Decimal(0)
        known = False
        for k, indices in self.history.items():
            if target != k and (maker or k * target < 0 or k > target):
                continue
            j = bisect_left(indices, end) - 1
            if j >= 0 and indices[j] >= start:
                total += Decimal(str(self.new[indices[j]]))
                known = True
        total_f = float(total)
        if complete:
            return total_f
        if maker:
            return total_f if known else None
        i = bisect_right(self.quote_times, t) - 1
        if i >= 0:
            touch = self.asks[i] if target > 0 else -self.bids[i]
            if touch:
                if target < touch:
                    return 0.0
                if target == touch and known:
                    return total_f
        return None

    def vanish(self, send: int, ack: int | None, key: int, required: float, depth: float | None) -> tuple[int, float, float] | None:
        if depth is None:
            return None
        depth_d, req_d = Decimal(str(depth)), Decimal(str(required))
        back = depth_d < req_d
        if not back and ack is None:
            return None
        pos = bisect_right(self.times, send)
        if back:
            lower = at(self.segments, send)[0]
            indices = range(pos - 1, lower - 1, -1)
        else:
            assert ack is not None
            stop = bisect_right(self.segments, send, key=lambda item: item[0])
            end = bisect_right(self.times, ack)
            if stop < len(self.segments):
                end = min(end, self.segments[stop][1][0])
            indices = range(pos, end)
        relevant = (i for i in indices if self.keys[i] * key > 0 and self.keys[i] <= key)
        for stamp, frame in groupby(relevant, key=self.times.__getitem__):
            if back and stamp < send - MAX_PRE_SEND_LOOKBACK_NS:
                return None
            change = Decimal(0)
            removed = matched = 0.0
            for i in frame:
                if self.traded[i] < 0:
                    continue
                if self.old[i] < 0:
                    return None
                delta = Decimal(str(self.new[i])) - Decimal(str(self.old[i]))
                change += delta
                removed += max(0.0, -float(delta))
                matched += self.traded[i]
            depth_d += -change if back else change
            if (depth_d >= req_d) == back:
                if not removed or stamp < self.meta.open_ts_ms * MS:
                    return None
                return stamp, round(max(0.0, removed - matched), 6), round(matched, 6)
        return None

    def queue(self, send: int, ack: int | None, key: int, depth: float | None) -> tuple[tuple[float, float, float] | None, float | None]:
        if (
            depth is None
            or ack is None
            or ack >= self.meta.close_ts_ms * MS
            or at(self.segments, send) != at(self.segments, ack)
        ):
            return None, None
        events: list[tuple[str, float]] = []
        traded = 0.0
        indices = self.history.get(key, ())
        begin = bisect_right(indices, send, key=self.times.__getitem__)
        for j in range(begin, len(indices)):
            i = indices[j]
            if self.times[i] > ack:
                break
            if self.old[i] < 0:
                return None, None
            change = self.new[i] - self.old[i]
            if change > 0:
                events.append(("ADD", change))
            else:
                traded += self.traded[i]
                events.extend((("TRADE", self.traded[i]), ("CANCEL", -change - self.traded[i])))
        return estimate_fifo_queue_bounds(depth, events), round(traded, 6)

    def volatility(self, send: int) -> float | None:
        points = [self.mid(send - i * 1000 * MS) for i in range(61)]
        if None in points:
            return None
        return sqrt(sum(log(a / b) ** 2 for a, b in pairwise(points))) * 10000  # type: ignore[operator,arg-type]

    def round_summary(self) -> dict[str, Any]:
        """Compute round-level top-of-book cancel ratio and mean spread from the replayed book."""
        cancel_ev = 0
        trade_ev = 0
        for i in range(len(self.times)):
            if self.old[i] < 0 or self.traded[i] < 0:
                continue
            rem = self.old[i] - self.new[i]
            if rem <= 1e-6:
                continue
            qi = self._quote_index(self.times[i] - 1)
            if qi < 0:
                continue
            k = self.keys[i]
            if (k > 0 and k <= self.asks[qi] + 100) or (k < 0 and -k >= self.bids[qi] - 100):
                if self.traded[i] <= 1e-4:
                    cancel_ev += 1
                else:
                    trade_ev += 1
        tot_ev = cancel_ev + trade_ev
        l1_cancel_pct = round(100.0 * cancel_ev / tot_ev, 1) if tot_ev else None

        spreads = [
            (self.asks[i] - self.bids[i]) / 100.0
            for i in range(len(self.quote_times))
            if 0 < self.bids[i] < self.asks[i] < 10000
        ]
        mean_spread_c = round(sum(spreads) / len(spreads), 2) if spreads else None
        return {
            "l1_cancel_pct": l1_cancel_pct,
            "mean_spread_c": mean_spread_c,
            "sequence_resets": self.gaps,
            "prev_size_conflicts": self.conflicts,
            "mirrors_deduplicated": self.mirrors,
        }


def cex_series(rows: Any, meta: RoundMeta) -> dict[str, tuple[array[int], array[float], array[int]]]:
    series: dict[str, tuple[array[int], array[float], array[int]]] = {}
    if rows is None:
        return series
    for r in rows:
        venue = r["venue"]
        require(venue in ("BN_PERP", "BN_SPOT", "CB_SPOT", "OKX_SWAP"), "venue")
        require(r["kind"] in ("BBO", "TRADE", "BBO_TRADE"), "kind")
        t = int(number(r["recv_ts_ns"], "cex receipt", integer=True))
        if not meta.open_ts_ms * MS <= t < meta.close_ts_ms * MS or r["kind"] == "TRADE":
            continue
        bid, ask = r["bid_px"], r["ask_px"]
        if bid is None or ask is None or not 0 < number(bid, "bid") <= number(ask, "ask"):
            continue
        ts, mid, ex = series.setdefault(venue, (array("q"), array("d"), array("q")))
        require(not ts or ts[-1] <= t, "CEX receipt order")
        value = (float(bid) + float(ask)) / 2.0
        if not mid or mid[-1] != value:
            if r.get("exchange_ts_ms") is not None:
                number(r["exchange_ts_ms"], "CEX exchange time", integer=True)
            ts.append(t)
            mid.append(value)
            ex.append(int(r.get("exchange_ts_ms") or 0))
    return series


def settlement_series(rows: Any, meta: RoundMeta) -> dict[int, tuple[int, float | None, float | None]]:
    out: dict[int, tuple[int, float | None, float | None]] = {}
    if rows is None:
        return out
    for r in rows:
        if r.get("is_carried_forward"):
            continue
        sec = int(number(r["ts_s"], "settlement second", integer=True))
        if not meta.open_ts_ms <= sec * 1000 < meta.close_ts_ms:
            continue
        recv = int(number(r["recv_ts_ns"], "settlement receipt", integer=True))
        require(recv > 0 and sec not in out, "settlement clock")
        ref_px = r.get("reference_price")
        avg_px = r.get("window_avg_price")
        if ref_px is not None:
            require(number(ref_px, "reference_price") > 0, "reference_price")
            ref_px = float(ref_px)
        if avg_px is not None:
            require(number(avg_px, "window_avg_price") > 0, "window_avg_price")
            avg_px = float(avg_px)
        out[sec] = (recv, ref_px, avg_px)
    return out


class ForensicsEngine:
    """Read-only after preparation. Single source of truth for both CLI and Web."""

    def __init__(self, tape: CanonicalRoundTape) -> None:
        self.meta = m = tape.meta
        self.cex = cex_series(tape.cex_ticks_ms, m)
        self.settlement = settlement_series(tape.settlement_ticks_1s, m)

        def prints() -> Any:
            for tr in tape.poly_trades:
                if m.open_ts_ms <= number(tr["exchange_ts_ms"], "trade time", integer=True) < m.close_ts_ms:
                    require(
                        tr["token_side"] in ("UP", "DOWN") and tr["taker_side"] in ("BUY", "SELL"),
                        "trade side",
                    )
                    require(
                        number(tr["recv_ts_ns"], "trade receipt", integer=True) > 0
                        and size(tr["size"]) > 0,
                        "trade",
                    )
                    tick_units(tr["price"])
                    yield tr

        matcher = TradeMatcher(prints())
        self.floor = self._first_print_floor(matcher) if self.cex else None
        self.book = UnifiedBookReplayer(m, tape.poly_deltas, matcher)

    def _first_print_floor(self, matcher: TradeMatcher) -> float | None:
        m = self.meta
        print_times = sorted(
            {
                t
                for group in matcher.prints.values()
                for t, _ in group
                if m.open_ts_ms * MS <= t < m.close_ts_ms * MS
            }
        )
        minimum = None
        for t in print_times:
            for impulse in self.impulses(t):
                received = impulse.london_recv_ns
                assert received is not None
                first = bisect_right(print_times, received)
                if first < len(print_times):
                    gap = print_times[first] - received
                    if minimum is None or gap < minimum:
                        minimum = gap
        return minimum / MS if minimum is not None else None

    def impulses(self, t: int) -> list[Any]:
        return detect_cex_impulses_before(self.cex, t, clock_scale=MS)

    def evaluate(self, o: OrderAttemptInput) -> OrderMicrostructureVerdict:
        m = self.meta
        b = self.book
        send = ns(o.send_ts_ms)
        require(m.open_ts_ms * MS <= send < m.close_ts_ms * MS, "order outside round")
        ack = ns(o.ack_ts_ms) if o.ack_ts_ms is not None else None
        maker = o.role == "MAKER"
        key = level(o.token_side, o.side, o.limit_price)
        if not maker:
            key = -key
        direction = 1 if (o.token_side == "UP") == (o.side == "BUY") else -1
        tick = at(b.ticks, send)
        depth = b.depth(send, key, maker) if key % tick == 0 else None
        code = o.status
        grade: str | None = "DETERMINISTIC"
        bounds = traded = vanish = cancel = matched = None
        event = send
        basis = "SEND"

        if o.status == "FILLED" and ack is not None:
            event = ack
            basis = "ACK"
        if maker and o.status != "REJECTED":
            bounds, traded = b.queue(send, ack, key, depth)
            grade = "QUEUE_INTERVAL" if bounds else None
            if o.status != "FILLED":
                code = "QUEUE_NOT_REACHED" if bounds else "UNKNOWN"
        elif o.status in ("KILLED", "UNFILLED"):
            loss = b.vanish(send, ack, key, o.size, depth)
            if loss:
                vanish, cancel, matched = loss
                event = vanish
                basis = "DEPLETION"
                is_cancel = (cancel or 0.0) >= (matched or 0.0)
                if vanish <= send:
                    code = "CANCELED_BEFORE_SEND" if is_cancel else "TAKEN_BEFORE_SEND"
                else:
                    code = "CANCELED_IN_FLIGHT" if is_cancel else "TAKEN_IN_FLIGHT"
            elif depth == 0.0:
                code = "NOT_MARKETABLE"
            else:
                code = "UNKNOWN"
                grade = None

        # Anchor L1 snapshot AND ExecutionFrictionMetrics to the exact same reference timestamp:
        # - Filled orders: at ACK (execution quote)
        # - Unfilled orders: at SEND (arrival quote)
        quote_ref_ns = ack if (o.status == "FILLED" and ack is not None) else send
        impulses = [asdict(i) for i in self.impulses(event)]
        l1 = b.l1_snapshot(quote_ref_ns)
        delta_ms = round((vanish - send) / MS, 3) if vanish is not None else None

        # Build exact chronological timeline directly from nanosecond engine
        timeline: list[dict[str, Any]] = []
        if impulses:
            top_imp = impulses[0]
            imp_ns = top_imp.get("london_recv_ns")
            imp_dt = round((imp_ns - send) / MS, 2) if imp_ns is not None else round(top_imp["london_recv_ms"] - o.send_ts_ms, 2)
            timeline.append(
                {
                    "offset_ms": imp_dt,
                    "kind": "CEX_IMPULSE",
                    "venue": top_imp["venue"],
                    "jump_bps": top_imp["jump_bps"],
                    "confidence": top_imp["confidence"],
                }
            )
        if vanish is not None and delta_ms is not None:
            timeline.append(
                {
                    "offset_ms": round(delta_ms, 2),
                    "kind": "BOOK_DEPLETION",
                    "canceled_shares": round(cancel or 0.0, 2),
                    "traded_shares": round(matched or 0.0, 2),
                }
            )
        elif maker and bounds is not None and ack is not None:
            timeline.append(
                {
                    "offset_ms": round((ack - send) / (2 * MS), 1),
                    "kind": "MAKER_RESTING",
                    "traded_shares": round(traded or 0.0, 2),
                    "est_ahead": bounds[1],
                }
            )
        timeline.append(
            {
                "offset_ms": 0.0,
                "kind": "ORDER_SEND",
                "role": o.role,
                "side": o.side,
                "token_side": o.token_side,
                "limit_price_c": round(o.limit_price * 100.0, 2),
                "size": o.size,
            }
        )
        if ack is not None:
            timeline.append(
                {
                    "offset_ms": round((ack - send) / MS, 2),
                    "kind": "ORDER_ACK",
                    "status": o.status,
                }
            )
        timeline.sort(key=lambda item: item["offset_ms"])

        facts: dict[str, Any] = dict(
            outcome_code=code,
            certainty_grade=grade,
            book_depth_at_send=round(depth, 4) if depth is not None else None,
            depletion_ts_ms=vanish / MS if vanish is not None else None,
            delta_vs_send_ms=delta_ms,
            vanished_cancel_shares=cancel,
            vanished_trade_shares=matched,
            cancel_share_pct=round(100.0 * cancel / (cancel + matched), 2) if (vanish is not None and (cancel + matched) > 0) else None,
            queue_ahead_bounds=bounds,
            volume_traded_at_price_while_resting=traded,
            primary_cex_impulse=impulses[0] if impulses else None,
            all_cex_impulses=impulses,
            tick_size=tick / 10000,
            event_ts_ms=round(event / MS, 4),
            event_basis=basis,
            volatility_bps=b.volatility(send),
            l1_bid_c=l1[0] if l1 else None,
            l1_ask_c=l1[1] if l1 else None,
            l1_bid_shares=l1[2] if l1 else None,
            l1_ask_shares=l1[3] if l1 else None,
            timeline=timeline,
        )

        offsets: dict[int, float | None] = {}
        if not maker and o.status != "REJECTED":
            for offset in OFFSETS:
                limit = key + offset * tick
                offsets[offset] = (
                    b.depth(send, limit)
                    if 0 < limit * key and abs(limit) < 10000 and limit % tick == 0
                    else None
                )
        mid = b.mid(event)
        if mid is not None:
            facts["mid_at_event_c"] = round(100 * (mid if o.token_side == "UP" else 1 - mid), 4)
            for dt, name in [(100, "100ms"), (500, "500ms"), (1000, "1s"), (5000, "5s"), (30000, "30s")]:
                future = b.mid(event + dt * MS)
                if future is not None:
                    facts["markout_" + name + "_c"] = round(direction * (future - mid) * 100, 6)

        fee = 100 * compute_dynamic_fee_per_share(o.limit_price, o.role, m.fee_rate_bps, m.fee_exponent)
        if m.settlement_outcome is not None:
            won = (direction == 1) == bool(m.settlement_outcome)
            facts["directional_win"] = won
            if o.status == "FILLED":
                cost = o.limit_price if o.side == "BUY" else 1 - o.limit_price
                gross = 100 * (int(won) - cost)
                facts.update(
                    settlement_pnl_per_share_gross_c=round(gross, 6),
                    settlement_pnl_per_share_net_c=round(gross - fee, 6),
                )

        # Strictly optional settlement window plugin: evaluated ONLY if settlement stream provided AND inside final window
        settlement_win = None
        if self.settlement:
            sec = event // (1000 * MS)
            close_s = m.close_ts_ms // 1000
            visible = {
                s: rec[1:]
                for s in range(max(m.open_ts_ms // 1000, close_s - m.settlement_window_s), min(sec, close_s) + 1)
                if (rec := self.settlement.get(s)) and rec[0] <= event
            }
            settlement_win = compute_settlement_window(
                visible,
                close_s,
                m.settlement_window_s,
                m.settlement_anchor_price,
                event / MS,
            )

        return OrderMicrostructureVerdict(
            **asdict(o),
            **facts,
            friction=b.friction(quote_ref_ns, o, direction, abs(key) / 10000),
            fee_rate_bps=m.fee_rate_bps,
            fee_exponent=m.fee_exponent,
            dynamic_fee_per_share_c=round(fee, 8),
            offset_depth_shares=offsets,
            settlement_window=settlement_win,
        )
