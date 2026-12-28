"""Standard local Parquet round directory reader.

One directory per round (<root>/<slug>/), one Parquet file per logical stream:
- Required: round_meta.parquet, poly_deltas.parquet, poly_trades.parquet
- Strictly optional: cex_ticks_ms.parquet, settlement_ticks_1s.parquet
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import MISSING, fields
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

from polymicro.core import CanonicalRoundTape, RoundMeta
from polymicro.core.adapters import QualityGate
from polymicro.core.models import require, slug_parts

META = [f.name for f in fields(RoundMeta)]
REQUIRED_META = {f.name for f in fields(RoundMeta) if f.default is MISSING}
BOOK = (
    "event_type exchange_ts_ms recv_ts_ns epoch seq token_side side price "
    "prev_size new_size best_bid best_ask bid_sz_1 ask_sz_1 tick_size "
    "gap_reset bid_prices bid_sizes ask_prices ask_sizes"
).split()
TRADES = "recv_ts_ns exchange_ts_ms token_side taker_side price size".split()
CEX = "venue kind recv_ts_ns exchange_ts_ms bid_px ask_px".split()
SETTLEMENT = "ts_s recv_ts_ns reference_price window_avg_price is_carried_forward".split()
IDENTITY = "slug coin condition_id token_id".split()


def batches(file: pq.ParquetFile, columns: list[str], groups: list[int] | None = None) -> Iterable[Any]:
    names = set(file.schema_arrow.names)
    yield from file.iter_batches(
        batch_size=2048,
        row_groups=groups,
        columns=[n for n in dict.fromkeys(columns + IDENTITY) if n in names],
        use_threads=False,
    )


def records(file: pq.ParquetFile, columns: list[str], groups: list[int] | None = None) -> Iterable[dict[str, Any]]:
    for batch in batches(file, columns, groups):
        yield from batch.to_pylist()


def local_rows(path: Path, columns: list[str]) -> Iterable[dict[str, Any]]:
    if not path.is_file():
        raise FileNotFoundError(path.name)
    with pq.ParquetFile(path, pre_buffer=False) as file:
        yield from records(file, columns)


def read_meta(path: Path) -> RoundMeta:
    rows = local_rows(path / "round_meta.parquet", META)
    first = next(rows, None)
    require(first and next(rows, None) is None, "one round_meta row")
    assert first is not None
    require(REQUIRED_META <= first.keys(), "round_meta schema")
    return RoundMeta(**{k: first[k] for k in META if k in first and first[k] is not None})


class LocalParquetAdapter:
    def __init__(
        self,
        root: str | Path,
        *,
        include_cex: bool = True,
        include_settlement: bool = True,
    ) -> None:
        self.root = Path(root)
        self.include_cex = include_cex
        self.include_settlement = include_settlement

    def list_rounds(self) -> list[RoundMeta]:
        if not self.root.exists():
            return []
        if (self.root / "round_meta.parquet").is_file():
            return [read_meta(self.root)]
        found: list[RoundMeta] = []
        with os.scandir(self.root) as entries:
            for entry in entries:
                p = Path(entry.path)
                if entry.is_dir(follow_symlinks=False) and (p / "round_meta.parquet").is_file():
                    m = read_meta(p)
                    require(m.slug == p.name, "round directory")
                    found.append(m)
        found.sort(key=lambda m: (m.open_ts_ms, m.slug))
        return found

    def load(self, slug: str) -> CanonicalRoundTape:
        slug_parts(slug)
        path = self.root if (self.root / "round_meta.parquet").is_file() else self.root / slug
        if not (path / "round_meta.parquet").is_file():
            raise FileNotFoundError(slug)
        meta = read_meta(path)
        gate = QualityGate(meta, slug)

        def stream(name: str, cols: list[str]) -> Iterable[dict[str, Any]]:
            return gate.rows(local_rows(path / (name + ".parquet"), cols))

        cex_file = path / "cex_ticks_ms.parquet"
        settle_file = path / "settlement_ticks_1s.parquet"

        return CanonicalRoundTape(
            meta=meta,
            poly_deltas=stream("poly_deltas", BOOK),
            poly_trades=stream("poly_trades", TRADES),
            cex_ticks_ms=stream("cex_ticks_ms", CEX) if (self.include_cex and cex_file.is_file()) else (),
            settlement_ticks_1s=stream("settlement_ticks_1s", SETTLEMENT)
            if (self.include_settlement and settle_file.is_file())
            else (),
        )
