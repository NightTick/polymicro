"""Pure domain orderbook microstructure and execution TCA primitives.

Zero network or disk I/O, zero vendor/brand coupling, zero prescriptive strategy advice.
"""

from __future__ import annotations

import bisect
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

MS_TO_NS = 1_000_000


@dataclass(frozen=True, slots=True)
class LevelDepletionEvent:
    """Canonical UP-projected price level liquidity reduction event."""

    recv_ts_ms: float
    exchange_ts_ms: int
    up_side: str  # "ASK" (available to UP buyers) or "BID" (available to UP sellers)
    up_price: float
    removed_size: float
    new_size: float
    matched_trade_size: float
    canceled_size: float
    classification: str  # "PURE_MAKER_CANCEL" | "COMPETING_TAKER" | "MIXED_SWEEP_AND_CANCEL"


@dataclass(frozen=True, slots=True)
class CexImpulse:
    """Optional cross-venue reference price jump observed prior to an orderbook event."""

    venue: str
    london_recv_ms: float
    exchange_ts_ms: int | None
    wire_latency_ms: float | None
    mid_before: float
    mid_after: float
    jump_bps: float
    lead_before_ref_ms: float
    confidence: str  # "HIGH_CONFIDENCE" | "JITTER_AMBIGUOUS"
    london_recv_ns: int | None = None


@dataclass(frozen=True, slots=True)
class ExecutionFrictionMetrics:
    """Orderbook spread, L1 imbalance, and volume-weighted microprice skew at reference quote time (in cents)."""

    quoted_spread_c: float
    mid_price_c: float
    microprice_c: float
    obi_l1: float  # [-1.0, +1.0] L1 order book imbalance
    effective_spread_vs_mid_c: float
    effective_edge_vs_micro_c: float


@dataclass(frozen=True, slots=True)
class SettlementWindowMetrics:
    """Strictly optional settlement-window state. Populated ONLY when settlement stream is supplied AND order falls inside final settlement window."""

    window_seconds: int
    locked_seconds: int
    locked_weight_pct: float
    reference_vs_anchor_bps: float | None
    window_avg_vs_anchor_bps: float | None
    required_remaining_move_bps: float | None


@dataclass(frozen=True, slots=True)
class OrderAttemptInput:
    attempt_id: str
    send_ts_ms: float
    ack_ts_ms: float | None
    token_side: str  # "UP" | "DOWN"
    role: str  # "TAKER" | "MAKER"
    side: str  # "BUY" | "SELL"
    limit_price: float
    size: float
    status: str  # "KILLED" | "UNFILLED" | "FILLED" | "REJECTED"
    filled_size: float | None = 0.0


@dataclass(slots=True)
class OrderMicrostructureVerdict:
    attempt_id: str
    role: str
    token_side: str
    side: str
    limit_price: float
    size: float
    status: str
    send_ts_ms: float
    ack_ts_ms: float | None
    # 1. Single MECE attribution outcome & epistemic certainty grade
    outcome_code: str
    certainty_grade: str | None
    # 2. Liquidity depletion accounting (Taker) or FIFO queue accounting (Maker)
    book_depth_at_send: float | None
    depletion_ts_ms: float | None
    delta_vs_send_ms: float | None
    vanished_cancel_shares: float | None
    vanished_trade_shares: float | None
    queue_ahead_bounds: tuple[float, float, float] | None
    volume_traded_at_price_while_resting: float | None
    gap_affected: bool = False
    # 3. Reference L1 quote snapshot (at send_ts_ms for unfilled; at ack_ts_ms for filled) & friction
    filled_size: float | None = None
    cancel_share_pct: float | None = None
    tick_size: float | None = None
    l1_bid_c: float | None = None
    l1_ask_c: float | None = None
    l1_bid_shares: float | None = None
    l1_ask_shares: float | None = None
    friction: ExecutionFrictionMetrics | None = None
    fee_rate_bps: int | None = None
    fee_exponent: int | None = None
    dynamic_fee_per_share_c: float | None = None
    offset_depth_shares: dict[int, float | None] = field(default_factory=dict)
    # 4. Post-event markout trajectory (anchored at event_ts_ms / event_basis)
    event_ts_ms: float | None = None
    event_basis: str | None = None
    mid_at_event_c: float | None = None
    volatility_bps: float | None = None
    markout_100ms_c: float | None = None
    markout_500ms_c: float | None = None
    markout_1s_c: float | None = None
    markout_5s_c: float | None = None
    markout_30s_c: float | None = None
    # 5. Settlement direction & realized PnL (realized PnL populated ONLY when status == FILLED)
    directional_win: bool | None = None
    settlement_pnl_per_share_gross_c: float | None = None
    settlement_pnl_per_share_net_c: float | None = None
    # 6. Strictly optional plugins
    primary_cex_impulse: dict[str, Any] | None = None
    all_cex_impulses: list[dict[str, Any]] = field(default_factory=list)
    settlement_window: SettlementWindowMetrics | None = None
    # 7. Chronological sequence for timeline visualization
    timeline: list[dict[str, Any]] = field(default_factory=list)


def compute_dynamic_fee_per_share(
    price: float,
    role: str,
    fee_rate_bps: int,
    fee_exponent: int,
) -> float:
    """Compute exact Polymarket per-share fee in dollars (supports exponent >= 0)."""
    if role.upper() == "MAKER" or fee_rate_bps <= 0 or price <= 0.0 or price >= 1.0:
        return 0.0
    rate = fee_rate_bps / 10_000.0
    exp = int(fee_exponent) if fee_exponent is not None and int(fee_exponent) >= 0 else 1
    return rate * ((price * (1.0 - price)) ** exp)


def compute_execution_friction(
    *,
    up_dir: int,
    up_exec_price: float,
    up_best_bid: float,
    up_bid_sz: float,
    up_best_ask: float,
    up_ask_sz: float,
    role: str,
    entry_token_price: float,
    fee_rate_bps: int,
    fee_exponent: int,
) -> ExecutionFrictionMetrics:
    """Decompose quoted spread, L1 OBI, volume-weighted microprice skew, and dynamic fee drag."""
    spread = max(0.0, up_best_ask - up_best_bid)
    mid = 0.5 * (up_best_bid + up_best_ask)
    tot_sz = max(0.0, up_bid_sz) + max(0.0, up_ask_sz)
    if tot_sz > 1e-6:
        micro = (up_best_bid * up_ask_sz + up_best_ask * up_bid_sz) / tot_sz
        obi = (up_bid_sz - up_ask_sz) / tot_sz
    else:
        micro = mid
        obi = 0.0

    edge_vs_mid_c = (mid - up_exec_price) * 100.0 * up_dir
    edge_vs_micro_c = (micro - up_exec_price) * 100.0 * up_dir

    return ExecutionFrictionMetrics(
        quoted_spread_c=round(spread * 100.0, 4),
        mid_price_c=round(mid * 100.0, 4),
        microprice_c=round(micro * 100.0, 4),
        obi_l1=round(obi, 4),
        effective_spread_vs_mid_c=round(-edge_vs_mid_c, 4),
        effective_edge_vs_micro_c=round(edge_vs_micro_c, 4),
    )


def compute_settlement_window(
    visible_samples: Mapping[int, tuple[float | None, float | None]],
    close_ts_s: int,
    window_s: int,
    anchor_price: float | None,
    event_ts_ms: float,
) -> SettlementWindowMetrics | None:
    """Strictly optional settlement-window state.

    Returns None if no settlement stream is provided OR if the order occurred before the final settlement window.
    """
    if not visible_samples or window_s <= 0:
        return None
    win_start_ms = (close_ts_s - window_s) * 1000.0
    if not (win_start_ms < event_ts_ms <= close_ts_s * 1000.0):
        return None

    ev_sec = int(event_ts_ms // 1000)
    locked_s = min(window_s, max(0, ev_sec - (close_ts_s - window_s)))
    weight_pct = round(100.0 * locked_s / window_s, 2)

    cur = visible_samples.get(ev_sec)
    ref_px = cur[0] if cur else None
    avg_px = cur[1] if cur else None

    ref_bps = round((ref_px - anchor_price) / anchor_price * 10_000.0, 2) if (ref_px and anchor_price) else None
    avg_bps = round((avg_px - anchor_price) / anchor_price * 10_000.0, 2) if (avg_px and anchor_price) else None

    req_move_bps = None
    rem_s = window_s - locked_s
    if anchor_price and ref_px and rem_s > 0 and locked_s > 0:
        win_secs = [close_ts_s - window_s + 1 + i for i in range(locked_s)]
        locked_vals = [visible_samples[s][0] for s in win_secs if s in visible_samples and visible_samples[s][0] is not None]
        if len(locked_vals) == locked_s:
            locked_sum = sum(locked_vals)  # type: ignore[arg-type]
            req_rem_avg = (window_s * anchor_price - locked_sum) / rem_s
            req_move_bps = round((req_rem_avg - ref_px) / ref_px * 10_000.0, 2)

    return SettlementWindowMetrics(
        window_seconds=window_s,
        locked_seconds=locked_s,
        locked_weight_pct=weight_pct,
        reference_vs_anchor_bps=ref_bps,
        window_avg_vs_anchor_bps=avg_bps,
        required_remaining_move_bps=req_move_bps,
    )


def canonicalize_to_up_ladder(token_side: str, side: str, price: float) -> tuple[str, float]:
    """Project UP and DOWN orders onto the unified UP order book ladder (1e-4 tick precision)."""
    ts = token_side.upper()
    sd = side.upper()
    if ts == "UP":
        up_px = round(float(price), 4)
        ladder_side = "ASK" if sd == "SELL" else "BID"
    else:
        up_px = round(1.0 - float(price), 4)
        ladder_side = "ASK" if sd == "BUY" else "BID"
    return ladder_side, up_px


class TradeMatcher:
    """Single-consumption public trade budget allocator on the unified UP ladder (nanosecond clock)."""

    def __init__(
        self,
        poly_trades: Iterable[dict[str, Any]],
        match_window_before_ms: float = 35.0,
        match_window_after_ms: float = 85.0,
    ) -> None:
        self.before_ns = round(match_window_before_ms * MS_TO_NS)
        self.after_ns = round(match_window_after_ms * MS_TO_NS)
        self.prints: dict[tuple[str, float], list[list[Any]]] = {}
        self._times: dict[tuple[str, float], list[int]] = {}

        for tr in poly_trades:
            r_ns = int(tr["recv_ts_ns"])
            ts = str(tr.get("token_side") or "UP").upper()
            taker_sd = str(tr.get("taker_side") or "BUY").upper()
            px = float(tr["price"])
            sz = float(tr["size"])
            if ts == "UP":
                consumed_side = "ASK" if taker_sd == "BUY" else "BID"
                up_px = round(px, 4)
            else:
                consumed_side = "BID" if taker_sd == "BUY" else "ASK"
                up_px = round(1.0 - px, 4)
            self.prints.setdefault((consumed_side, up_px), []).append([r_ns, sz])

        for key, group in self.prints.items():
            group.sort(key=lambda x: x[0])
            self._times[key] = [x[0] for x in group]

    def allocate(self, recv_ts_ns: int, key: tuple[str, float], needed_size: float) -> float:
        if needed_size <= 1e-8:
            return 0.0
        canonical_key = (key[0], round(float(key[1]), 4))
        group = self.prints.get(canonical_key)
        if not group:
            return 0.0
        times = self._times[canonical_key]
        lo = bisect.bisect_left(times, recv_ts_ns - self.before_ns)
        hi = bisect.bisect_right(times, recv_ts_ns + self.after_ns)
        matched = 0.0
        need = float(needed_size)
        for idx in range(lo, hi):
            avail = group[idx][1]
            if avail <= 1e-8:
                continue
            take = min(need, avail)
            matched += take
            group[idx][1] -= take
            need -= take
            if need <= 1e-8:
                break
        return matched


def classify_depletions(
    poly_deltas: Iterable[dict[str, Any]],
    poly_trades: Iterable[dict[str, Any]],
    match_window_before_ms: float = 35.0,
    match_window_after_ms: float = 85.0,
) -> list[LevelDepletionEvent]:
    """Conservation-of-volume classifier on the unified UP/DOWN mirror book."""
    matcher = TradeMatcher(poly_trades, match_window_before_ms, match_window_after_ms)
    unmatched: dict[tuple[Any, ...], int] = {}
    depletions: list[LevelDepletionEvent] = []

    for d in poly_deltas:
        prev_sz = d.get("prev_size")
        new_sz = d.get("new_size")
        if prev_sz is None or new_sz is None:
            continue
        removed = float(prev_sz) - float(new_sz)
        if removed <= 1e-6:
            continue
        ex_ms = int(d.get("exchange_ts_ms") or 0)
        r_ns = int(d["recv_ts_ns"])
        r_ms = r_ns / 1e6
        lad_side, up_px = canonicalize_to_up_ladder(
            str(d.get("token_side") or "UP"),
            str(d.get("side") or "SELL"),
            float(d["price"]),
        )
        key = (ex_ms, d.get("epoch"), d.get("seq"), lad_side, up_px, prev_sz, new_sz)
        sign = 1 if str(d.get("token_side") or "UP").upper() == "UP" else -1
        pending = unmatched.get(key, 0)
        if pending + sign:
            unmatched[key] = pending + sign
        else:
            del unmatched[key]
        if pending * sign < 0:
            continue

        matched_tr = matcher.allocate(r_ns, (lad_side, up_px), removed)
        canceled = max(0.0, removed - matched_tr)
        if matched_tr <= 1e-4:
            cls = "PURE_MAKER_CANCEL"
        elif canceled <= 1e-4:
            cls = "COMPETING_TAKER"
        else:
            cls = "MIXED_SWEEP_AND_CANCEL"

        depletions.append(
            LevelDepletionEvent(
                recv_ts_ms=r_ms,
                exchange_ts_ms=ex_ms,
                up_side=lad_side,
                up_price=up_px,
                removed_size=round(removed, 4),
                new_size=round(float(new_sz), 4),
                matched_trade_size=round(matched_tr, 4),
                canceled_size=round(canceled, 4),
                classification=cls,
            )
        )
    return depletions


def detect_cex_impulses_before(
    cex_by_venue: dict[str, tuple[Sequence[float | int], Sequence[float], Sequence[int | None]]] | None,
    ref_london_clock: float | int,
    lookback_ms: float = 300.0,
    min_jump_bps: float = 3.5,
    *,
    clock_scale: int = 1,
) -> list[CexImpulse]:
    """Optional cross-venue CEX jump detector. Returns [] when cex_by_venue is None or empty."""
    if not cex_by_venue:
        return []
    lookback_units = round(lookback_ms * clock_scale) if clock_scale > 1 else lookback_ms
    impulses: list[CexImpulse] = []

    for venue, (ts_list, mid_list, ex_list) in cex_by_venue.items():
        if not ts_list:
            continue
        hi = bisect.bisect_right(ts_list, ref_london_clock)
        lo = bisect.bisect_left(ts_list, ref_london_clock - lookback_units)
        if hi <= lo or (lo == 0 and hi < 2):
            continue
        base_idx = lo - 1 if lo > 0 else 0
        scan_start = lo if lo > 0 else 1
        base_mid = mid_list[base_idx]
        if base_mid <= 0:
            continue

        peak_idx = None
        peak_abs_bps = 0.0
        first_trigger_idx = None
        for idx in range(scan_start, hi):
            bps = (mid_list[idx] - base_mid) / base_mid * 10_000.0
            if abs(bps) >= min_jump_bps and first_trigger_idx is None:
                first_trigger_idx = idx
            if abs(bps) > peak_abs_bps:
                peak_abs_bps = abs(bps)
                peak_idx = idx

        if first_trigger_idx is None or peak_idx is None:
            continue
        chosen = first_trigger_idx

        t_raw = ts_list[chosen]
        t_ms = t_raw / clock_scale
        recv_ns = int(t_raw) if clock_scale == MS_TO_NS else round(float(t_ms) * MS_TO_NS)
        raw_ex = ex_list[chosen]
        ex_ms = int(raw_ex) if (raw_ex is not None and int(raw_ex) > 0) else None
        wire_lat = round(t_ms - ex_ms, 1) if ex_ms is not None else None
        jump_bps = round((mid_list[peak_idx] - base_mid) / base_mid * 10_000.0, 2)  # type: ignore[index]

        if clock_scale > 1:
            delta_units = int(ref_london_clock) - int(t_raw)
            is_high_conf = delta_units >= 15 * clock_scale
            lead_ms = round(delta_units / clock_scale, 6)
        else:
            lead_raw = float(ref_london_clock) - float(t_raw)
            is_high_conf = lead_raw >= 15.0
            lead_ms = round(lead_raw, 1)

        conf = "HIGH_CONFIDENCE" if is_high_conf else "JITTER_AMBIGUOUS"
        impulses.append(
            CexImpulse(
                venue=venue,
                london_recv_ms=round(t_ms, 3) if clock_scale > 1 else round(t_ms, 1),
                exchange_ts_ms=ex_ms,
                wire_latency_ms=wire_lat,
                mid_before=round(base_mid, 2),
                mid_after=round(mid_list[peak_idx], 2),  # type: ignore[index]
                jump_bps=jump_bps,
                lead_before_ref_ms=lead_ms,
                confidence=conf,
                london_recv_ns=recv_ns,
            )
        )

    impulses.sort(key=lambda x: -x.lead_before_ref_ms)
    return impulses


def estimate_fifo_queue_bounds(
    initial_ahead: float,
    events_on_level: list[tuple[str, float]],
) -> tuple[float, float, float]:
    """Compute [optimistic, log_weighted, pessimistic] queue shares ahead of a resting Maker order."""
    opt_ahead = max(0.0, initial_ahead)
    pes_ahead = max(0.0, initial_ahead)
    wgt_ahead = max(0.0, initial_ahead)
    behind_pes = 0.0
    behind_wgt = 0.0

    for kind, sz in events_on_level:
        if sz <= 0:
            continue
        if kind == "ADD":
            behind_pes += sz
            behind_wgt += sz
        elif kind == "TRADE":
            opt_ahead = max(0.0, opt_ahead - sz)
            pes_ahead = max(0.0, pes_ahead - sz)
            wgt_ahead = max(0.0, wgt_ahead - sz)
        elif kind == "CANCEL":
            opt_ahead = max(0.0, opt_ahead - sz)
            take_behind = min(behind_pes, sz)
            behind_pes -= take_behind
            pes_ahead = max(0.0, pes_ahead - (sz - take_behind))

            tot = wgt_ahead + behind_wgt
            if tot > 1e-6:
                front_share = math.log1p(wgt_ahead) / (math.log1p(wgt_ahead) + math.log1p(behind_wgt) * 1.25)
                rem_front = min(wgt_ahead, max(sz - behind_wgt, sz * front_share))
                rem_back = min(behind_wgt, sz - rem_front)
                wgt_ahead = max(0.0, wgt_ahead - rem_front)
                behind_wgt = max(0.0, behind_wgt - rem_back)

    return (round(opt_ahead, 1), round(wgt_ahead, 1), round(pes_ahead, 1))
