from __future__ import annotations

from dataclasses import replace
from itertools import product

import pytest
from conftest import cex, event, make_tape, order, snap

from polymicro.core import (
    DataError,
    ForensicsEngine,
    canonicalize_to_up_ladder,
    classify_depletions,
    compute_dynamic_fee_per_share,
    compute_execution_friction,
    detect_cex_impulses_before,
    estimate_fifo_queue_bounds,
    parse_attempt,
)
from polymicro.core.replay import level


def evaluate(tape, **kw):
    return ForensicsEngine(tape).evaluate(parse_attempt(order(**kw)))


def test_mirror_conservation_and_phase_boundaries(tape):
    e = ForensicsEngine(tape)
    assert e.book.mirrors == 1
    assert e.floor == 16
    v = e.evaluate(parse_attempt(order()))
    assert v.outcome_code == "CANCELED_IN_FLIGHT" and v.delta_vs_send_ms == 100
    assert v.certainty_grade == "DETERMINISTIC"
    assert v.book_depth_at_send == 12
    assert (v.vanished_trade_shares, v.vanished_cancel_shares) == (5, 7)
    # Unfilled orders must NOT report realized settlement PnL, and L1/friction must match 1:1
    assert v.settlement_pnl_per_share_net_c is None and v.directional_win is True
    assert v.friction is not None and v.friction.quoted_spread_c == round(v.l1_ask_c - v.l1_bid_c, 4)
    assert v.primary_cex_impulse["confidence"] == "HIGH_CONFIDENCE"
    assert v.markout_100ms_c == -1 and v.markout_5s_c == -1
    assert v.settlement_window is None
    assert any(n["kind"] == "BOOK_DEPLETION" for n in v.timeline)

    assert evaluate(tape, ack=1099).outcome_code == "UNKNOWN"
    assert evaluate(tape, ack=None).outcome_code == "UNKNOWN"
    assert evaluate(tape, t=1100).outcome_code == "CANCELED_BEFORE_SEND"
    assert evaluate(tape, t=1101, ack=None).delta_vs_send_ms == -1
    assert evaluate(tape, side="SELL", limit_price=0.52).outcome_code == "NOT_MARKETABLE"
    # Depletion older than 1000ms with 0 depth at send is NOT_MARKETABLE, not a stale pre-send race
    stale_tape = make_tape([snap(), event(1100, 2, 12, 0)])
    v_stale = evaluate(stale_tape, t=3500, ack=3570)
    assert v_stale.outcome_code == "NOT_MARKETABLE"
    assert (v_stale.l1_bid_c, v_stale.l1_ask_c) == (48.0, 54.0)
    assert evaluate(tape, status="REJECTED").outcome_code == "REJECTED"
    assert evaluate(tape, token_side="DOWN", side="SELL", limit_price=0.48).book_depth_at_send == 12


def test_pure_clob_minimal_core_without_optional_plugins():
    pure_tape = make_tape(with_cex=False, with_settlement=False)
    e = ForensicsEngine(pure_tape)
    assert e.floor is None
    v = e.evaluate(parse_attempt(order()))
    assert v.outcome_code == "CANCELED_IN_FLIGHT"
    assert v.primary_cex_impulse is None and v.all_cex_impulses == []
    assert v.settlement_window is None
    assert all(n["kind"] != "CEX_IMPULSE" for n in v.timeline)
    assert detect_cex_impulses_before(None, 1000.0) == []


def test_optional_settlement_plugin_strictly_silent_outside_final_window():
    tape_with_settle = make_tape(with_cex=False, with_settlement=True)
    # 1. Order in first 240 seconds MUST have settlement_window == None (zero bloat!)
    v_early = evaluate(tape_with_settle, t=120_000, ack=120_080)
    assert v_early.settlement_window is None

    # 2. Order inside final 60s window (t = 285.1s -> 45s locked = 75%) populates neutral metrics
    v_final = evaluate(tape_with_settle, t=285_100, ack=None)
    assert v_final.settlement_window is not None
    assert v_final.settlement_window.locked_seconds == 45
    assert v_final.settlement_window.locked_weight_pct == 75.0
    assert v_final.settlement_window.window_avg_vs_anchor_bps == 0.0
    assert v_final.settlement_window.reference_vs_anchor_bps == -100.0
    assert v_final.settlement_window.required_remaining_move_bps == 404.04


def test_epoch_gap_snapshot_recovery_and_dynamic_tick_shift():
    deltas = [
        snap(1050),
        event(1020, 2),
        event(1200, 4, 0, 22),
        snap(1300, 4),
        event(1310, None, event_type="TICK_CHANGE", tick_size=0.001),
        event(1400, 5, epoch="new"),
    ]
    tape = make_tape(deltas)
    e = ForensicsEngine(tape)
    assert e.book.gaps == 2
    assert evaluate(tape).book_depth_at_send is None
    v = evaluate(tape, t=1320, ack=None)
    assert v.tick_size == 0.001 and v.book_depth_at_send == 12
    assert v.offset_depth_shares[-1] == 0 and v.offset_depth_shares[2] == 12
    assert evaluate(tape, t=1450, ack=None).mid_at_event_c is None


def test_fifo_queue_tracks_and_invariants():
    rows = [snap(), event(1020, 2, 12, 22), event(1100, 3, 22, 10)]
    v = evaluate(make_tape(rows), role="MAKER", side="SELL")
    lo, weighted, hi = v.queue_ahead_bounds
    assert lo == 0 and 0 < weighted < hi == 7 and v.volume_traded_at_price_while_resting == 5
    assert v.certainty_grade == "QUEUE_INTERVAL" and v.dynamic_fee_per_share_c == 0
    for add, cancel in product([0, 1, 10, 100], repeat=2):
        bounds = estimate_fifo_queue_bounds(10, [("ADD", add), ("CANCEL", cancel)])
        assert list(bounds) == sorted(bounds) and bounds[-1] <= 10


def test_execution_friction_and_fee_formulas(tape):
    v = evaluate(tape, status="FILLED", filled_size=1, side="SELL")
    assert v.markout_100ms_c == 1 and not v.directional_win and v.event_basis == "ACK"
    assert v.dynamic_fee_per_share_c == pytest.approx(2.5 * (0.52 * 0.48) ** 2)
    assert v.friction is not None
    assert v.friction.quoted_spread_c == 6.0  # 0.54 - 0.48 at t=1100

    fr = compute_execution_friction(
        up_dir=1,
        up_exec_price=0.52,
        up_best_bid=0.50,
        up_bid_sz=900.0,
        up_best_ask=0.52,
        up_ask_sz=100.0,
        role="TAKER",
        entry_token_price=0.52,
        fee_rate_bps=500,
        fee_exponent=1,
    )
    assert fr.microprice_c == 51.8 and fr.obi_l1 == 0.8
    assert compute_dynamic_fee_per_share(0.5, "TAKER", 200, 0) == 0.02
    assert canonicalize_to_up_ladder("DOWN", "SELL", 0.1234) == ("BID", 0.8766)
    assert level("DOWN", "ASK", 0.1234) == -8766


def test_same_ms_repeated_depletions_and_ns_jitter_boundary(tape):
    a = event(1100, 1, 6, 0)
    b = event(1100, 2, 6, 0)
    rows = classify_depletions([a, b], tape.poly_trades)
    assert len(rows) == 2 and sum(r.matched_trade_size for r in rows) == 5
    assert sum(r.canceled_size for r in rows) == 7

    tick = cex(1085, 101)
    tick["recv_ts_ns"] += 1
    v = evaluate(replace(tape, cex_ticks_ms=[cex(900, 100), tick]))
    assert v.primary_cex_impulse["confidence"] == "JITTER_AMBIGUOUS"
    assert v.primary_cex_impulse["lead_before_ref_ms"] == 14.999999


@pytest.mark.parametrize(
    "kw",
    [
        {"size": 0},
        {"ack_ts_ms": 1},
        {"limit_price": float("nan")},
        {"role": "INVALID"},
        {"filled_size": 2},
        {"send_ts_ms": True},
        {"side": None},
    ],
)
def test_malformed_orders_fail_closed(kw):
    with pytest.raises(DataError):
        parse_attempt(order(**kw))


def test_compiled_binary_cache_parity_zero_copy_plugins_and_corruption_guard():
    full_tape = make_tape(with_cex=True, with_settlement=True)
    eng = ForensicsEngine(full_tape)
    rsum = eng.book.round_summary()
    blob = eng.to_cache_bytes(rsum)

    restored, rsum_restored = ForensicsEngine.from_cache_bytes(blob)
    assert rsum_restored == rsum
    assert restored.floor == eng.floor

    for kw in ({}, {"t": 285_100, "ack": None}, {"role": "MAKER", "side": "SELL"}):
        att = parse_attempt(order(**kw))
        assert restored.evaluate(att) == eng.evaluate(att)

    # Zero-copy plugin view shares the immutable book without mutating the base engine
    stripped = restored.with_plugins(use_cex=False, use_settlement=False)
    assert stripped.book is restored.book
    assert stripped.cex == {} and stripped.floor is None and stripped.settlement == {}
    assert restored.cex and restored.settlement

    # Corrupted payload byte or invalid magic must fail closed with DataError
    tampered = bytearray(blob)
    tampered[-1] ^= 0xFF
    with pytest.raises(DataError):
        ForensicsEngine.from_cache_bytes(bytes(tampered))
    with pytest.raises(DataError):
        ForensicsEngine.from_cache_bytes(b"BADMAGIC" + blob[8:])
