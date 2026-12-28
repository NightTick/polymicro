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

import pyarrow as pa
import pyarrow.compute as pc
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


def _validate_batch_identity(batch: pa.RecordBatch, meta: RoundMeta) -> None:
    if batch.num_rows == 0:
        return
    names = set(batch.schema.names)
    for key in ("slug", "coin", "condition_id"):
        if key in names:
            col = batch.column(key)
            if len(col) > col.null_count:
                eq = pc.equal(col, getattr(meta, key))
                require(bool(pc.all(eq).as_py()), "round identity")
    if "token_id" in names:
        tcol = batch.column("token_id")
        if len(tcol) > tcol.null_count:
            require("token_side" in names, "token identity")
            scol = batch.column("token_side")
            t_list = tcol.to_pylist()
            s_list = scol.to_pylist()
            up_id, dn_id = meta.token_up_id, meta.token_down_id
            for tid, side in zip(t_list, s_list):
                if tid is not None:
                    expected = up_id if side == "UP" else (dn_id if side == "DOWN" else None)
                    require(tid == expected, "token identity")


class _ColumnarParquetStream:
    """Dual-interface Parquet stream: yields dicts on standard iteration, or raw column lists on fast replay."""

    __slots__ = ("path", "columns", "meta", "_consumed")

    def __init__(self, path: Path, columns: list[str], meta: RoundMeta) -> None:
        self.path = path
        self.columns = columns
        self.meta = meta
        self._consumed = False

    def _iter_column_batches(self) -> Iterable[tuple[int, dict[str, list[Any]]]]:
        require(not self._consumed, "stream already consumed")
        self._consumed = True
        if not self.path.is_file():
            raise FileNotFoundError(self.path.name)
        with pq.ParquetFile(self.path, pre_buffer=True) as file:
            names = set(file.schema_arrow.names)
            read_cols = [n for n in dict.fromkeys(self.columns + IDENTITY) if n in names]
            out_cols = [n for n in self.columns if n in names]
            for batch in file.iter_batches(batch_size=65536, columns=read_cols, use_threads=False):
                _validate_batch_identity(batch, self.meta)
                if batch.num_rows:
                    yield batch.num_rows, {n: batch.column(n).to_pylist() for n in out_cols}

    def __iter__(self) -> Iterable[dict[str, Any]]:
        for n_rows, col_map in self._iter_column_batches():
            keys = list(col_map.keys())
            cols = [col_map[k] for k in keys]
            for i in range(n_rows):
                yield {keys[j]: cols[j][i] for j in range(len(keys))}


def batches(file: pq.ParquetFile, columns: list[str], groups: list[int] | None = None) -> Iterable[Any]:
    names = set(file.schema_arrow.names)
    yield from file.iter_batches(
        batch_size=16384,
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
    with pq.ParquetFile(path, pre_buffer=True) as file:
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
        require(meta.slug == slug, "metadata slug")

        def col_stream(name: str, cols: list[str]) -> Iterable[dict[str, Any]]:
            p = path / (name + ".parquet")
            if not p.is_file():
                raise FileNotFoundError(p.name)
            return _ColumnarParquetStream(p, cols, meta)

        cex_file = path / "cex_ticks_ms.parquet"
        settle_file = path / "settlement_ticks_1s.parquet"

        return CanonicalRoundTape(
            meta=meta,
            poly_deltas=col_stream("poly_deltas", BOOK),
            poly_trades=col_stream("poly_trades", TRADES),
            cex_ticks_ms=col_stream("cex_ticks_ms", CEX) if (self.include_cex and cex_file.is_file()) else (),
            settlement_ticks_1s=col_stream("settlement_ticks_1s", SETTLEMENT)
            if (self.include_settlement and settle_file.is_file())
            else (),
        )
