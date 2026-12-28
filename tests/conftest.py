from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from polymicro.core import CanonicalRoundTape, RoundMeta

START = 1798415700000


def order(t: float = 1000, ack: float | None = 1100, **kw):
    row = dict(
        send_ts_ms=START + t,
        token_side="UP",
        role="TAKER",
        side="BUY",
        limit_price=0.52,
        size=10,
        status="KILLED",
    )
    if ack is not None:
        row["ack_ts_ms"] = START + ack
    row.update(kw)
    return row


def event(t: int, seq: int | None, prev: float | None = 12, new: float | None = 0, **kw):
    r = dict(
        exchange_ts_ms=START + t,
        recv_ts_ns=(START + t) * 10**6,
        epoch="e",
        seq=seq,
        event_type="DELTA",
        token_side="UP",
        side="SELL",
        price=0.52,
        prev_size=prev,
        new_size=new,
        best_bid=0.48,
        best_ask=0.52 if new else 0.54,
        bid_sz_1=80.0,
        ask_sz_1=float(new) if new else 25.0,
        bid_prices=None,
        ask_prices=None,
        bid_sizes=None,
        ask_sizes=None,
        tick_size=None,
    )
    r.update(kw)
    return r


def snap(t: int = 0, seq: int = 1, **kw):
    x = event(
        t,
        seq,
        None,
        None,
        event_type="SNAPSHOT",
        side=None,
        price=None,
        bid_prices=[0.48],
        bid_sizes=[80.0],
        ask_prices=[0.52, 0.54],
        ask_sizes=[12.0, 25.0],
        best_ask=0.52,
        bid_sz_1=80.0,
        ask_sz_1=12.0,
        tick_size=0.01,
    )
    x.update(kw)
    return x


def cex(t: int, mid: float, venue: str = "CB_SPOT"):
    return dict(
        venue=venue,
        recv_ts_ns=(START + t) * 10**6,
        exchange_ts_ms=START + t - 40,
        kind="BBO",
        bid_px=mid - 0.1,
        ask_px=mid + 0.1,
    )


def make_tape(rows=None, *, with_cex: bool = True, with_settlement: bool = False, **overrides):
    settle_rows = (
        [
            dict(
                ts_s=START // 1000 + i,
                recv_ts_ns=(START + i * 1000 + 100) * 10**6,
                reference_price=99.0,
                window_avg_price=100.0,
            )
            for i in range(240, 300)
        ]
        if with_settlement
        else ()
    )
    data = dict(
        meta=RoundMeta(
            slug="btc-updown-5m-1798415700",
            condition_id="fixture_cond",
            coin="BTC",
            period="5m",
            open_ts_ms=START,
            close_ts_ms=START + 300000,
            token_up_id="up_tok",
            token_down_id="down_tok",
            fee_rate_bps=250,
            fee_exponent=2,
            initial_tick_size=0.01,
            settlement_outcome=1,
            settlement_anchor_price=100.0 if with_settlement else None,
            settlement_window_s=60,
        ),
        poly_deltas=[
            snap(),
            event(1100, 2),
            event(1100, 2, token_side="DOWN", side="BUY", price=0.48, best_ask=0.52, best_bid=0.46),
            event(1200, 3, 0, 20),
        ],
        poly_trades=[
            dict(
                recv_ts_ns=(START + 1101) * 10**6,
                exchange_ts_ms=START + 1098,
                token_side="DOWN",
                taker_side="SELL",
                price=0.48,
                size=5.0,
            )
        ],
        cex_ticks_ms=[cex(820, 100), cex(1085, 101), cex(1097, 101, "BN_PERP")] if with_cex else (),
        settlement_ticks_1s=settle_rows,
    )
    if rows is not None:
        data["poly_deltas"] = rows
    data.update(overrides)
    return CanonicalRoundTape(**data)


def write_tape(path: Path, tape: CanonicalRoundTape, *, write_cex: bool = True, write_settlement: bool = False):
    path.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist([asdict(tape.meta)]), path / "round_meta.parquet")
    pq.write_table(pa.Table.from_pylist(list(tape.poly_deltas)), path / "poly_deltas.parquet")
    pq.write_table(pa.Table.from_pylist(list(tape.poly_trades)), path / "poly_trades.parquet")
    if write_cex and tape.cex_ticks_ms:
        pq.write_table(pa.Table.from_pylist(list(tape.cex_ticks_ms)), path / "cex_ticks_ms.parquet")
    if write_settlement and tape.settlement_ticks_1s:
        pq.write_table(pa.Table.from_pylist(list(tape.settlement_ticks_1s)), path / "settlement_ticks_1s.parquet")


@pytest.fixture
def tape():
    return make_tape()
