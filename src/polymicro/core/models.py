"""Canonical domain contracts. Streams are single-use, in native book dependency order."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Protocol

from .engine import OrderAttemptInput

Row = dict[str, Any]
Rows = Iterable[Row]


class DataError(ValueError):
    """Invalid or incomplete evidence. Messages never reflect raw sensitive input values."""


_MAX_I64 = 1 << 63


def require(ok: Any, field: str) -> None:
    if not ok:
        raise DataError(f"invalid {field}")


def number(value: Any, field: str, *, integer: bool = False) -> int | float:
    t = type(value)
    if integer:
        if t is int and -_MAX_I64 < value < _MAX_I64:
            return value
    elif (t is float or t is int) and -_MAX_I64 < value < _MAX_I64:
        return value
    require(
        isinstance(value, (float, int))
        and not isinstance(value, bool)
        and abs(value) < _MAX_I64
        and math.isfinite(value),
        field,
    )
    if integer:
        require(isinstance(value, int), field)
    return value


def slug_parts(slug: str) -> tuple[str, str, int]:
    match = (
        re.fullmatch(r"([a-z0-9]{1,16})-updown-(5m|15m)-([0-9]{10})", slug)
        if isinstance(slug, str)
        else None
    )
    require(match, "slug")
    assert match is not None
    coin, period, start = match.groups()
    return coin.upper(), period, int(start)


def tick_units(x: Any) -> int:
    units = number(x, "tick size") * 10000
    require(0 < units < 10000 and abs(units - round(units)) < 1e-7, "tick size")
    return round(units)


@dataclass(frozen=True, slots=True)
class RoundMeta:
    slug: str
    condition_id: str
    coin: str
    period: str
    open_ts_ms: int
    close_ts_ms: int
    token_up_id: str
    token_down_id: str
    fee_rate_bps: int
    fee_exponent: int
    initial_tick_size: float
    settlement_outcome: int | None = None
    settlement_anchor_price: float | None = None
    settlement_window_s: int = 60

    def __post_init__(self) -> None:
        c, p, start = slug_parts(self.slug)
        require((c, p) == (self.coin, self.period), "round identity")
        require(
            number(self.open_ts_ms, "open", integer=True) == start * 1000
            and number(self.close_ts_ms, "close", integer=True) == (start + int(p[:-1]) * 60) * 1000,
            "round window",
        )
        require(
            all(
                isinstance(s, str) and s.strip()
                for s in (self.condition_id, self.token_up_id, self.token_down_id)
            )
            and self.token_up_id != self.token_down_id,
            "market IDs",
        )
        if self.settlement_outcome is not None:
            require(number(self.settlement_outcome, "outcome", integer=True) in (0, 1), "outcome")
        if self.settlement_anchor_price is not None:
            require(number(self.settlement_anchor_price, "anchor price") > 0, "anchor price")
        require(1 <= number(self.settlement_window_s, "settlement window", integer=True) <= 300, "settlement window")
        require(
            number(self.fee_rate_bps, "fee rate", integer=True) >= 0
            and number(self.fee_exponent, "fee exponent", integer=True) >= 0,
            "fee schedule",
        )
        tick_units(self.initial_tick_size)


@dataclass(frozen=True, slots=True)
class CanonicalRoundTape:
    meta: RoundMeta
    poly_deltas: Rows
    poly_trades: Rows
    cex_ticks_ms: Rows | None = ()
    settlement_ticks_1s: Rows | None = ()


class TapePort(Protocol):
    def load(self, slug: str) -> CanonicalRoundTape: ...


def parse_attempt(row: Row, index: int = 1) -> OrderAttemptInput:
    require(isinstance(row, dict), "order")
    role = row.get("role")
    token_side = row.get("token_side")
    side = row.get("side")
    status = row.get("status")
    for val, key, choices in (
        (role, "role", ("MAKER", "TAKER")),
        (token_side, "token_side", ("UP", "DOWN")),
        (side, "side", ("BUY", "SELL")),
        (status, "status", ("FILLED", "KILLED", "UNFILLED", "REJECTED")),
    ):
        require(val in choices, key)

    send = number(row.get("send_ts_ms"), "send_ts_ms")
    ack = row.get("ack_ts_ms")
    require(0 < send < 10**13 and (ack is None or send <= number(ack, "ack_ts_ms") < 10**13), "timestamps")
    price = float(number(row.get("limit_price"), "limit_price"))
    tick_units(price)
    sz = float(number(row.get("size"), "size"))
    require(sz > 0, "size")
    filled = row.get("filled_size")
    if filled is not None:
        filled_f = float(number(filled, "filled_size"))
        require(
            0 <= filled_f <= sz and (filled_f > 0) == (status == "FILLED"),
            "filled_size/status",
        )
    else:
        filled_f = None
    attempt_id = row.get("attempt_id") or f"ORD-{index}"
    require(isinstance(attempt_id, str) and len(attempt_id) <= 256, "attempt_id")
    return OrderAttemptInput(
        attempt_id=attempt_id,
        send_ts_ms=float(send),
        ack_ts_ms=float(ack) if ack is not None else None,
        token_side=str(token_side),
        role=str(role),
        side=str(side),
        limit_price=price,
        size=sz,
        status=str(status),
        filled_size=filled_f,
    )
