"""Bounded, order-weighted reductions. Missing observations never enter means."""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime
from typing import Any

from .engine import ExecutionFrictionMetrics, OrderMicrostructureVerdict
from .replay import OFFSETS, UnifiedBookReplayer

LATENCY = (25, 100, 250, 500, 1000)
VOLATILITY = (100, 500, 1000, 2500, 5000)
HORIZONS = ("100ms", "500ms", "1s", "5s", "30s")
FRICTION_TABLE = "Quoted spread × L1 OBI · execution friction & markout"
FRICTION_FIELDS = tuple(f.name for f in fields(ExecutionFrictionMetrics))
SPREAD_EDGES_C = (1, 2, 3)
OBI_EDGES = (-0.5, 0, 0.5)
OBI_BANDS = ("[-1,-0.5)", "[-0.5,0)", "[0,0.5)", "[0.5,1]", "unknown")


def bucket(value: float | None, edges: tuple[float, ...]) -> str:
    if value is None:
        return "unknown"
    i = bisect_right(edges, value)
    return f"[{edges[i - 1] if i else 0},{edges[i] if i < len(edges) else '∞'})"


@dataclass
class Cell:
    n: int = 0
    sums: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    counts: dict[str, int] = field(default_factory=lambda: defaultdict(int))

    def add(self, **values: Any) -> None:
        self.n += 1
        for k, value in values.items():
            if value is not None:
                self.sums[k] += float(value)
                self.counts[k] += 1

    def mean(self, name: str) -> float | None:
        if self.counts[name]:
            return round(self.sums[name] / self.counts[name], 6)
        return None

    def means(self, names: list[str]) -> dict[str, Any]:
        return {
            k: v for name in names for k, v in ((name + "_n", self.counts[name]), (name, self.mean(name)))
        }


class Matrices:
    def __init__(self) -> None:
        self.latency: dict[tuple[str, str], Cell] = defaultdict(Cell)
        self.selection: dict[tuple[str, str], Cell] = defaultdict(Cell)
        self.grid: dict[tuple[int, str], Cell] = defaultdict(Cell)
        self.offsets: dict[int, Cell] = {o: Cell() for o in OFFSETS}
        self.friction: dict[tuple[str, int], Cell] = defaultdict(Cell)
        self.total = self.rejected = self.unknown = self.gap_affected = 0
        self.rounds = self.conflicts = self.gaps = 0

    @property
    def gap_affected_pct(self) -> float:
        return round(100.0 * self.gap_affected / self.total, 2) if self.total else 0.0

    def observe_round(self, book: UnifiedBookReplayer) -> None:
        self.rounds += 1
        self.gaps += book.gaps
        self.conflicts += book.conflicts

    def add(self, v: OrderMicrostructureVerdict) -> None:
        self.total += 1
        self.unknown += int(v.outcome_code == "UNKNOWN")
        self.gap_affected += int(bool(v.gap_affected))
        if v.status == "REJECTED":
            self.rejected += 1
            return
        filled = v.status == "FILLED"
        when = datetime.fromtimestamp(v.send_ts_ms / 1000, UTC)
        delay = None if v.ack_ts_ms is None else v.ack_ts_ms - v.send_ts_ms
        marks = {
            f"markout_{h}_c": getattr(v, f"markout_{h}_c") if filled and v.event_basis == "ACK" else None
            for h in HORIZONS
        }
        self.latency[v.role, bucket(delay, LATENCY)].add(fill=filled, **(marks if filled else {}))
        self.selection[v.role, "filled" if filled else "missed"].add(win=v.directional_win)
        if filled:
            self.grid[when.hour, bucket(v.volatility_bps, VOLATILITY)].add(
                markout_5s_c=marks["markout_5s_c"]
            )
        for offset, depth in v.offset_depth_shares.items():
            self.offsets[offset].add(depth_shares=depth, covered=None if depth is None else depth >= v.size)
        f = v.friction
        if f is None:
            bands = ("unknown", len(OBI_BANDS) - 1)
            values: dict[str, Any] = {}
        else:
            bands = (
                bucket(f.quoted_spread_c, SPREAD_EDGES_C),
                bisect_right(OBI_EDGES, f.obi_l1),
            )
            values = {name: getattr(f, name) for name in FRICTION_FIELDS}
            values["dynamic_fee_per_share_c"] = v.dynamic_fee_per_share_c
        self.friction[bands].add(fill=filled, **values, markout_5s_c=marks["markout_5s_c"])

    def tables(self) -> Any:
        yield (
            "Latency-bucket fill / markout",
            [
                dict(
                    role=r,
                    ack_minus_send_ms=b,
                    attempts=c.n,
                    filled=int(c.sums["fill"]),
                    fill_rate=c.mean("fill"),
                    **c.means([f"markout_{h}_c" for h in HORIZONS]),
                )
                for (r, b), c in sorted(self.latency.items())
            ],
        )
        yield (
            "Selection · P(Win|Filled) vs P(Win|Missed)",
            [
                dict(
                    role=r,
                    group=g,
                    attempts=c.n,
                    settled=c.counts["win"],
                    wins=int(c.sums["win"]),
                    p_win=c.mean("win"),
                )
                for (r, g), c in sorted(self.selection.items())
            ],
        )
        yield (
            "UTC hour × volatility · filled markout",
            [
                dict(utc_hour=h, volatility_bps=b, filled=c.n, **c.means(["markout_5s_c"]))
                for (h, b), c in sorted(self.grid.items())
            ],
        )
        yield (
            "Counterfactual limit offset · visible Taker depth",
            [
                dict(
                    offset_ticks=o,
                    attempts=c.n,
                    observed=c.counts["covered"],
                    covered=int(c.sums["covered"]),
                    coverage_rate=c.mean("covered"),
                    mean_depth_shares=c.mean("depth_shares"),
                )
                for o, c in self.offsets.items()
            ],
        )
        yield (
            FRICTION_TABLE,
            [
                dict(
                    spread_band_c=spread,
                    obi_band=OBI_BANDS[obi],
                    attempts=c.n,
                    filled=int(c.sums["fill"]),
                    observed=c.counts["quoted_spread_c"],
                    **{name: c.mean(name) for name in FRICTION_FIELDS},
                    dynamic_fee_per_share_c=c.mean("dynamic_fee_per_share_c"),
                    **c.means(["markout_5s_c"]),
                )
                for (spread, obi), c in sorted(self.friction.items())
            ],
        )
