"""Columnar single-round orderbook replayer and single-source-of-truth ForensicsEngine.

All comparisons run in integer receipt nanoseconds.
"""

from __future__ import annotations

from array import array
from bisect import bisect_left, bisect_right
from dataclasses import asdict
from decimal import Decimal
from itertools import groupby, pairwise
import json
from math import isclose, log, sqrt
import struct
import sys
from typing import Any
import zlib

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
_MAX_I64 = 1 << 63
_CACHE_MAGIC = b"PMENG02\x00"
_ARRAY_SIZES_OK = (
    sys.byteorder == "little"
    and array("q").itemsize == 8
    and array("I").itemsize == 4
    and array("H").itemsize == 2
    and array("h").itemsize == 2
    and array("d").itemsize == 8
)
_SIDE_MAP: dict[tuple[str, str], int] = {
    ("UP", "SELL"): 1,
    ("UP", "ASK"): 1,
    ("UP", "BUY"): -1,
    ("UP", "BID"): -1,
    ("DOWN", "BUY"): 2,
    ("DOWN", "BID"): 2,
    ("DOWN", "SELL"): -2,
    ("DOWN", "ASK"): -2,
}
_BOOK_COLS = (
    "event_type",
    "exchange_ts_ms",
    "recv_ts_ns",
    "epoch",
    "seq",
    "token_side",
    "side",
    "price",
    "prev_size",
    "new_size",
    "best_bid",
    "best_ask",
    "bid_sz_1",
    "ask_sz_1",
    "tick_size",
    "gap_reset",
    "bid_prices",
    "bid_sizes",
    "ask_prices",
    "ask_sizes",
)


def ns(value: float | int) -> int:
    return int(Decimal(str(value)) * MS)


def level(token: str, side: str, price: float) -> int:
    mode = _SIDE_MAP.get((token, side))
    if mode is None:
        require(False, "book side")
        return 0
    tp = type(price)
    if (tp is float or tp is int) and 0.0 < price < 1.0:
        uf = price * 10000.0
        u = round(uf)
        if 0 < u < 10000 and -1e-7 < uf - u < 1e-7:
            if mode == 1:
                return u
            if mode == -1:
                return -u
            return (10000 - u) if mode == 2 else -(10000 - u)
    u = tick_units(price)
    if mode == 1:
        return u
    if mode == -1:
        return -u
    return (10000 - u) if mode == 2 else -(10000 - u)


def at(series: list[tuple[int, Any]], t: int, default: Any = None) -> Any:
    idx = bisect_right(series, t, key=lambda x: x[0]) - 1
    return series[idx][1] if idx >= 0 else default


def size(x: Any) -> float:
    tx = type(x)
    if tx is float and 0.0 <= x < _MAX_I64:
        return x
    if tx is int and 0 <= x < _MAX_I64:
        return float(x)
    require(number(x, "depth") >= 0, "depth")
    return float(x)


def _snapshot_from_lists(
    token: str,
    bid_prices: Any,
    bid_sizes: Any,
    ask_prices: Any,
    ask_sizes: Any,
) -> dict[int, float]:
    levels: dict[int, float] = {}
    for side_label, prices, sizes in (("BID", bid_prices, bid_sizes), ("ASK", ask_prices, ask_sizes)):
        require(prices is not None and sizes is not None and len(prices) == len(sizes), "snapshot")
        for p, v in zip(prices, sizes, strict=True):
            levels[level(token, side_label, p)] = size(v)
    return levels


def snapshot(row: dict[str, Any]) -> dict[int, float]:
    return _snapshot_from_lists(
        row["token_side"],
        row.get("bid_prices"),
        row.get("bid_sizes"),
        row.get("ask_prices"),
        row.get("ask_sizes"),
    )


def _iter_book_batches(rows: Any) -> Any:
    if hasattr(rows, "_iter_column_batches"):
        for n, col_map in rows._iter_column_batches():
            none_col = [None] * n
            yield n, tuple(col_map.get(c, none_col) for c in _BOOK_COLS)
        return
    buf: list[dict[str, Any]] = []
    for r in rows:
        buf.append(r)
        if len(buf) >= 4096:
            n = len(buf)
            yield n, tuple([row.get(c) for row in buf] for c in _BOOK_COLS)
            buf.clear()
    if buf:
        n = len(buf)
        yield n, tuple([row.get(c) for row in buf] for c in _BOOK_COLS)


class UnifiedBookReplayer:
    def __init__(self, meta: RoundMeta, rows: Any, matcher: TradeMatcher | None) -> None:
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
        if rows is not None and matcher is not None:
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

    def _record_l1_vals(
        self,
        t: int,
        typ: str,
        token: str,
        bid: Any,
        ask: Any,
        bsz: Any,
        asz: Any,
        book: dict[int, float],
        complete: bool,
    ) -> None:
        if bid is None and ask is None and complete and typ != "BBO":
            b = max((-k for k, v in book.items() if k < 0 and v), default=0)
            a = min((k for k, v in book.items() if k > 0 and v), default=0)
        else:
            if bid is not None:
                tb = type(bid)
                if not ((tb is float or tb is int) and -_MAX_I64 < bid < _MAX_I64):
                    number(bid, "best_bid")
                b = round(bid * 10000) if 0 < bid < 1 else 0
            else:
                b = 0
            if ask is not None:
                ta = type(ask)
                if not ((ta is float or ta is int) and -_MAX_I64 < ask < _MAX_I64):
                    number(ask, "best_ask")
                a = round(ask * 10000) if 0 < ask < 1 else 0
            else:
                a = 0
            if token == "DOWN":
                b, a = (10000 - a if a else 0), (10000 - b if b else 0)
        if token == "DOWN":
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
        seq = epoch = None
        seq_seen: dict[int, tuple[float | None, float]] = {}
        watermark = 0
        complete = broken = False
        close_ms = self.meta.close_ts_ms
        close_ns = close_ms * MS
        valid_types = ("SNAPSHOT", "DELTA", "BBO", "TICK_CHANGE")
        allocate = matcher.allocate
        change_fn = self._change
        quote_fn = self._quote
        record_l1 = self._record_l1_vals
        level_fn = level
        size_fn = size

        for n_rows, cols in _iter_book_batches(rows):
            (
                c_typ,
                c_ex,
                c_recv,
                c_ep,
                c_seq,
                c_tok,
                c_side,
                c_px,
                c_prev,
                c_new,
                c_bb,
                c_ba,
                c_bsz,
                c_asz,
                c_tick,
                c_gap,
                c_bp,
                c_bs,
                c_ap,
                c_as,
            ) = cols

            for idx in range(n_rows):
                typ = c_typ[idx]
                if typ not in valid_types:
                    require(False, "event_type")
                recv_raw = c_recv[idx]
                ex_raw = c_ex[idx]
                if type(recv_raw) is int and 0 < recv_raw < _MAX_I64:
                    recv = recv_raw
                else:
                    recv = int(number(recv_raw, "book receipt", integer=True))
                    require(recv > 0, "book clock")
                if type(ex_raw) is int and 0 < ex_raw < _MAX_I64:
                    exchange = ex_raw
                else:
                    exchange = int(number(ex_raw, "book exchange time", integer=True))
                    require(exchange > 0, "book clock")

                if exchange >= close_ms:
                    continue
                if recv > watermark:
                    watermark = recv
                t = watermark
                if t >= close_ns:
                    continue
                token = c_tok[idx]
                if token != "UP" and token != "DOWN":
                    require(False, "token_side")

                tick_val = c_tick[idx]
                if tick_val is not None:
                    units = tick_units(tick_val)
                    if self.ticks[-1][1] != units:
                        self.ticks.append((t, units))

                gap = bool(c_gap[idx])
                k = 0
                new = 0.0
                prev: float | None = None
                if typ == "DELTA" or typ == "SNAPSHOT":
                    cur = c_seq[idx]
                    ep = c_ep[idx]
                    if type(ep) is str and ep and type(cur) is int and 0 <= cur < _MAX_I64:
                        cur_int = cur
                    else:
                        require(isinstance(ep, str) and ep and number(cur, "seq", integer=True) >= 0, "sequence")
                        cur_int = int(cur)
                    if typ == "SNAPSHOT":
                        # Ignore delayed periodic WebSocket snapshots older than an already-complete contiguous sequence
                        if complete and not broken and not gap and ep == epoch and seq is not None and cur_int < seq:
                            continue
                        if epoch is not None:
                            gap |= ep != epoch or cur_int != seq
                        seq_seen.clear()
                    else:
                        k = level_fn(token, c_side[idx], c_px[idx])
                        new = size_fn(c_new[idx])
                        prev_raw = c_prev[idx]
                        if prev_raw is not None:
                            prev = size_fn(prev_raw)
                        if not gap and ep == epoch and cur_int == seq:
                            prior = seq_seen.get(k)
                            if prior is not None:
                                if prior[1] == new and (prior[0] is None or prev is None or prior[0] == prev):
                                    self.mirrors += 1
                                    continue
                                gap = True
                                seq_seen.clear()
                            else:
                                # Distinct price level inside the same atomic (epoch, seq) WS batch
                                seq_seen[k] = (prev, new)
                        else:
                            if epoch is not None:
                                gap |= ep != epoch or cur_int != seq + 1  # type: ignore[operator]
                            seq_seen.clear()
                            if not gap:
                                seq_seen[k] = (prev, new)
                    epoch, seq = ep, cur_int
                if gap:
                    self.gaps += 1
                    broken = True
                    complete = False
                    book.clear()
                    seq_seen.clear()
                    self.segments.append((t, (len(self.times), False)))
                    quote_fn(t)
                if typ == "TICK_CHANGE":
                    require(tick_val is not None, "tick change")
                    continue
                if broken and typ != "SNAPSHOT":
                    continue
                if typ == "SNAPSHOT":
                    fresh = _snapshot_from_lists(token, c_bp[idx], c_bs[idx], c_ap[idx], c_as[idx])
                    if not complete or any(
                        not isclose(book.get(lk, 0.0), fresh.get(lk, 0.0), abs_tol=1e-8)
                        for lk in book.keys() | fresh.keys()
                    ):
                        self.segments.append((t, (len(self.times), True)))
                        for lk, v in fresh.items():
                            change_fn(t, lk, -1.0, v, -1.0)
                        book = fresh
                    broken = False
                    complete = True
                elif typ == "DELTA":
                    old_val = book.get(k, 0.0 if complete else None)
                    if prev is None:
                        prev = old_val
                    elif old_val is not None and not (-1e-8 <= old_val - prev <= 1e-8):
                        self.conflicts += 1
                        prev = None
                    matched = 0.0
                    if prev is not None and new < prev:
                        mkey = ("ASK" if k > 0 else "BID", (k if k > 0 else -k) / 10000.0)
                        matched = allocate(recv, mkey, prev - new)
                    change_fn(t, k, prev if prev is not None else -1.0, new, matched)
                    book[k] = new
                record_l1(t, typ, token, c_bb[idx], c_ba[idx], c_bsz[idx], c_asz[idx], book, complete)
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
        times = self.times
        old_arr = self.old
        new_arr = self.new
        tr_arr = self.traded
        keys_arr = self.keys
        q_times = self.quote_times
        bids = self.bids
        asks = self.asks
        q_len = len(q_times)
        q_ptr = 0
        open_ns = self.meta.open_ts_ms * MS
        close_ns = self.meta.close_ts_ms * MS

        for i in range(len(times)):
            old_v = old_arr[i]
            tr_v = tr_arr[i]
            if old_v < 0 or tr_v < 0:
                continue
            if old_v - new_arr[i] <= 1e-6:
                continue
            ti = times[i] - 1
            if not open_ns <= ti < close_ns:
                continue
            while q_ptr < q_len and q_times[q_ptr] <= ti:
                q_ptr += 1
            qi = q_ptr - 1
            if qi < 0:
                continue
            b_q = bids[qi]
            a_q = asks[qi]
            if not (0 < b_q < a_q < 10000):
                continue
            k = keys_arr[i]
            if (k > 0 and k <= a_q + 100) or (k < 0 and -k >= b_q - 100):
                if tr_v <= 1e-4:
                    cancel_ev += 1
                else:
                    trade_ev += 1
        tot_ev = cancel_ev + trade_ev
        l1_cancel_pct = round(100.0 * cancel_ev / tot_ev, 1) if tot_ev else None

        spread_sum = 0.0
        spread_n = 0
        for i in range(q_len):
            b_q = bids[i]
            a_q = asks[i]
            if 0 < b_q < a_q < 10000:
                spread_sum += (a_q - b_q) / 100.0
                spread_n += 1
        mean_spread_c = round(spread_sum / spread_n, 2) if spread_n else None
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

    def with_plugins(self, *, use_cex: bool = True, use_settlement: bool = True) -> ForensicsEngine:
        """Zero-copy view sharing the immutable replayed orderbook while toggling optional plugins."""
        if (use_cex or not self.cex) and (use_settlement or not self.settlement):
            return self
        view = object.__new__(ForensicsEngine)
        view.meta = self.meta
        view.book = self.book
        view.cex = self.cex if use_cex else {}
        view.floor = self.floor if use_cex else None
        view.settlement = self.settlement if use_settlement else {}
        return view

    def to_cache_bytes(self, round_summary: dict[str, Any] | None = None) -> bytes:
        """Serialize precompiled C-array engine state to a safe, pickle-free binary buffer."""
        require(_ARRAY_SIZES_OK, "platform array layout")
        b = self.book
        blobs: list[bytes] = []
        offsets: dict[str, tuple[int, int]] = {}
        cursor = 0

        def push(tag: str, arr: Any) -> None:
            nonlocal cursor
            raw = arr.tobytes()
            ln = len(raw)
            offsets[tag] = (cursor, ln)
            blobs.append(raw)
            cursor += ln

        push("times", b.times)
        push("keys", b.keys)
        push("old", b.old)
        push("new", b.new)
        push("traded", b.traded)
        push("quote_times", b.quote_times)
        push("bids", b.bids)
        push("asks", b.asks)
        push("bid_sizes", b.bid_sizes)
        push("ask_sizes", b.ask_sizes)

        hist_meta: list[tuple[int, int, int]] = []
        for hk in sorted(b.history):
            raw_h = b.history[hk].tobytes()
            hist_meta.append((hk, cursor, len(raw_h)))
            blobs.append(raw_h)
            cursor += len(raw_h)

        cex_meta: dict[str, list[tuple[int, int]]] = {}
        for venue in sorted(self.cex):
            ts_a, mid_a, ex_a = self.cex[venue]
            v_offs: list[tuple[int, int]] = []
            for arr in (ts_a, mid_a, ex_a):
                raw_c = arr.tobytes()
                v_offs.append((cursor, len(raw_c)))
                blobs.append(raw_c)
                cursor += len(raw_c)
            cex_meta[venue] = v_offs

        header = {
            "meta": asdict(self.meta),
            "floor": self.floor,
            "settlement": [[sec, rec[0], rec[1], rec[2]] for sec, rec in sorted(self.settlement.items())],
            "ticks": b.ticks,
            "segments": [[t_s, [seg[0], seg[1]]] for t_s, seg in b.segments],
            "gaps": b.gaps,
            "conflicts": b.conflicts,
            "mirrors": b.mirrors,
            "events": b.events,
            "offsets": offsets,
            "history": hist_meta,
            "cex": cex_meta,
            "summary": round_summary if round_summary is not None else b.round_summary(),
        }
        hdr_bytes = json.dumps(header, separators=(",", ":"), allow_nan=False).encode("utf-8")
        payload = b"".join(blobs)
        crc = zlib.crc32(payload) & 0xFFFFFFFF
        return _CACHE_MAGIC + struct.pack("<II", len(hdr_bytes), crc) + hdr_bytes + payload

    @classmethod
    def from_cache_bytes(cls, blob: bytes) -> tuple[ForensicsEngine, dict[str, Any]]:
        """Restore a precompiled ForensicsEngine in ~5ms via zero-parse C-array slicing."""
        require(_ARRAY_SIZES_OK and len(blob) >= 16 and blob[:8] == _CACHE_MAGIC, "compiled cache header")
        hdr_len, expected_crc = struct.unpack("<II", blob[8:16])
        pay_start = 16 + hdr_len
        require(pay_start <= len(blob), "compiled cache length")
        header = json.loads(blob[16:pay_start].decode("utf-8"))
        mv = memoryview(blob)[pay_start:]
        require((zlib.crc32(mv) & 0xFFFFFFFF) == expected_crc, "compiled cache checksum")

        meta = RoundMeta(**header["meta"])
        book = UnifiedBookReplayer(meta, None, None)
        offs = header["offsets"]

        def load_arr(tag: str, code: str) -> array[Any]:
            off, ln = offs[tag]
            require(0 <= off and off + ln <= len(mv), "compiled array bounds")
            a: array[Any] = array(code)
            if ln:
                a.frombytes(mv[off : off + ln])
            return a

        book.times = load_arr("times", "q")
        book.keys = load_arr("keys", "h")
        book.old = load_arr("old", "d")
        book.new = load_arr("new", "d")
        book.traded = load_arr("traded", "d")
        book.quote_times = load_arr("quote_times", "q")
        book.bids = load_arr("bids", "H")
        book.asks = load_arr("asks", "H")
        book.bid_sizes = load_arr("bid_sizes", "d")
        book.ask_sizes = load_arr("ask_sizes", "d")
        book.history = {}
        for hk, off, ln in header["history"]:
            require(0 <= off and off + ln <= len(mv), "compiled history bounds")
            ha: array[int] = array("I")
            if ln:
                ha.frombytes(mv[off : off + ln])
            book.history[int(hk)] = ha

        book.ticks = [(int(t_s), int(u)) for t_s, u in header["ticks"]]
        book.segments = [(int(t_s), (int(seg[0]), bool(seg[1]))) for t_s, seg in header["segments"]]
        book.gaps = int(header["gaps"])
        book.conflicts = int(header["conflicts"])
        book.mirrors = int(header["mirrors"])
        book.events = int(header["events"])

        eng = object.__new__(cls)
        eng.meta = meta
        eng.book = book
        eng.floor = header["floor"]
        eng.settlement = {int(item[0]): (int(item[1]), item[2], item[3]) for item in header["settlement"]}
        eng.cex = {}
        for venue, v_offs in header["cex"].items():
            codes = ("q", "d", "q")
            arrs = []
            for (off, ln), code in zip(v_offs, codes, strict=True):
                require(0 <= off and off + ln <= len(mv), "compiled cex bounds")
                ca: array[Any] = array(code)
                if ln:
                    ca.frombytes(mv[off : off + ln])
                arrs.append(ca)
            eng.cex[str(venue)] = (arrs[0], arrs[1], arrs[2])
        return eng, dict(header["summary"])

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
        valid_tick = key % tick == 0
        seg_send = at(b.segments, send)
        seg_end = at(b.segments, ack) if ack is not None else seg_send
        tape_incomplete = (not seg_send[1]) or (seg_end != seg_send)
        depth = b.depth(send, key, maker) if valid_tick else None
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

        gap_affected = bool(
            o.status != "REJECTED"
            and (tape_incomplete or (code == "UNKNOWN" and valid_tick and depth is None))
        )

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
            gap_affected=gap_affected,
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
