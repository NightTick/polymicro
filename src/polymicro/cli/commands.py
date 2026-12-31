"""Unified CLI entrypoint: `polymicro analyze` and `polymicro serve`."""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import sqlite3
import tempfile
from collections.abc import Iterable
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from polymicro.core import DataError, ForensicsEngine, OrderAttemptInput, TapePort, parse_attempt
from polymicro.core.models import require, slug_parts
from polymicro.core.stats import Matrices
from polymicro.io.parquet import LocalParquetAdapter, read_meta
from polymicro.io.remote import RemoteTapeAdapter, default_cache_dir

from . import report

RESERVED_PARQUET_STEMS = {
    "round_meta",
    "poly_trades",
    "poly_deltas",
    "cex_ticks_ms",
    "settlement_ticks_1s",
}


_ASSET_RE = re.compile(r"^[A-Z0-9]{1,16}$")
_NUM_RE = re.compile(r"^[+\-]?\d+(?:\.\d+)?$")
_REL_PLUS_RE = re.compile(r"^\+(\d+(?:\.\d+)?)\s*(?:ms)?$", re.IGNORECASE)
_ISO_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[T\s]+(\d{2}:\d{2}:\d{2})(?:\.(\d+))?\s*(Z|UTC|[+\-]\d{2}:?\d{2}|[+\-]\d{2})?$",
    re.IGNORECASE,
)


def _parse_timestamp_ms(val: Any, field: str) -> float:
    require(not isinstance(val, bool), field)
    if isinstance(val, (int, float)):
        f = float(val)
        require(math.isfinite(f), field)
        if 1_000_000_000.0 <= f < 100_000_000_000.0:
            f = round(f * 1000.0, 4)
        return f
    if isinstance(val, str):
        s = val.strip()
        require(bool(s), field)
        if _NUM_RE.fullmatch(s):
            f = float(s)
            require(math.isfinite(f), field)
            if 1_000_000_000.0 <= f < 100_000_000_000.0:
                f = round(f * 1000.0, 4)
            return f
        m = _ISO_TS_RE.fullmatch(s)
        if m:
            date_part, hms_part, frac_part, tz_raw = m.groups()
            tz_s = (tz_raw or "Z").upper()
            if tz_s in ("Z", "UTC"):
                tz_info = UTC
            else:
                raw_off = tz_s.replace(":", "")
                if len(raw_off) == 3:
                    raw_off += "00"
                sign = -1 if raw_off[0] == "-" else 1
                hh, mm = int(raw_off[1:3]), int(raw_off[3:5])
                require(hh <= 23 and mm <= 59, field)
                tz_info = timezone(timedelta(minutes=sign * (hh * 60 + mm)))
            dt = datetime.fromisoformat(f"{date_part}T{hms_part}").replace(tzinfo=tz_info)
            sec_ms = dt.timestamp() * 1000.0
            frac_ms = float("0." + frac_part) * 1000.0 if frac_part else 0.0
            return round(sec_ms + frac_ms, 4)
    raise DataError(f"invalid {field}")


def normalize_order_dict(raw: dict[str, Any], line: int = 1) -> tuple[str | None, str | None, str | None, OrderAttemptInput]:
    """Normalize canonical JSON or trader CSV fields into a strict OrderAttemptInput."""
    require(isinstance(raw, dict), "order")
    row = {str(k).strip(): v for k, v in raw.items() if v is not None and (not isinstance(v, str) or v.strip() != "")}

    canonical: dict[str, Any] = {}
    aid = row.get("attempt_id") if "attempt_id" in row else row.get("order_id")
    if aid is not None:
        canonical["attempt_id"] = str(aid).strip()

    role = row.get("role") if "role" in row else (row.get("type") if "type" in row else row.get("order_type"))
    if isinstance(role, str):
        canonical["role"] = role.strip().upper()
    else:
        canonical["role"] = role

    tok = row.get("token_side") if "token_side" in row else (row.get("outcome") if "outcome" in row else row.get("token"))
    if isinstance(tok, str):
        canonical["token_side"] = tok.strip().upper()
    else:
        canonical["token_side"] = tok

    sd = row.get("side")
    if isinstance(sd, str):
        canonical["side"] = sd.strip().upper()
    else:
        canonical["side"] = sd

    st = row.get("status")
    if isinstance(st, str):
        st_up = st.strip().upper()
        canonical["status"] = "UNFILLED" if st_up in ("CANCELED", "CANCELLED") else st_up
    else:
        canonical["status"] = st

    if "send_ts_ms" in row:
        send_ms = _parse_timestamp_ms(row["send_ts_ms"], "send_ts_ms")
        require(send_ms >= 1_000_000_000_000.0, "send_ts_ms")
        canonical["send_ts_ms"] = send_ms

    if "ack_ts_ms" in row:
        ack_val = row["ack_ts_ms"]
        rel_m = _REL_PLUS_RE.fullmatch(ack_val.strip()) if isinstance(ack_val, str) else None
        if rel_m and "send_ts_ms" in canonical:
            off_ms = float(rel_m.group(1))
            require(math.isfinite(off_ms) and 0.0 <= off_ms < 3_600_000.0, "ack_ts_ms")
            canonical["ack_ts_ms"] = round(canonical["send_ts_ms"] + off_ms, 4)
        else:
            canonical["ack_ts_ms"] = _parse_timestamp_ms(ack_val, "ack_ts_ms")

    for num_src, num_dst in (
        ("limit_price", "limit_price"),
        ("size", "size"),
        ("shares", "size"),
        ("filled_size", "filled_size"),
    ):
        if num_src in row and num_dst not in canonical:
            val = row[num_src]
            require(not isinstance(val, bool), num_dst)
            canonical[num_dst] = float(val.strip()) if isinstance(val, str) else val

    if "limit_price" not in canonical and "limit_price_c" in row:
        raw_c = row["limit_price_c"]
        require(not isinstance(raw_c, bool), "limit_price_c")
        val_c = float(raw_c.strip()) if isinstance(raw_c, str) else float(raw_c)
        canonical["limit_price"] = round(val_c / 100.0, 4)

    order = parse_attempt(canonical, line)
    slug = str(row["slug"]).strip().lower() if "slug" in row else None
    coin = str(row["asset"] if "asset" in row else row.get("coin", "")).strip().upper() or None
    period = str(row["window"] if "window" in row else row.get("period", "")).strip().lower() or None
    if coin is not None:
        require(bool(_ASSET_RE.fullmatch(coin)), "asset")
    if period is not None:
        require(period in ("5m", "15m"), "window")
    if slug is not None:
        s_coin, s_period, _ = slug_parts(slug)
        if coin is not None:
            require(coin == s_coin, "slug/asset mismatch")
        if period is not None:
            require(period == s_period, "slug/window mismatch")
    return slug, coin, period, order


def orders_from_file(path: Path) -> Iterable[tuple[str | None, str | None, str | None, OrderAttemptInput]]:
    with path.open(encoding="utf-8-sig", newline="") as src:
        suffix = path.suffix.lower()
        if suffix == ".csv":
            reader = csv.DictReader(src)
            require(reader.fieldnames is not None and any(h.strip() for h in reader.fieldnames), "CSV header")
            for line, value in enumerate(reader, 2):
                try:
                    if all(v is None or (isinstance(v, str) and v.strip() == "") for k, v in value.items() if k is not None):
                        if None not in value or all(str(x).strip() == "" for x in (value[None] or [])):
                            continue
                    require(
                        None not in value and reader.fieldnames is not None and len(value) == len(reader.fieldnames),
                        "CSV columns",
                    )
                    yield normalize_order_dict(value, line)
                except (ValueError, TypeError, KeyError, OverflowError) as exc:
                    raise DataError(f"invalid order at line {line}") from exc
        elif suffix == ".json":
            try:
                payload = json.load(src)
            except (ValueError, TypeError, RecursionError) as exc:
                raise DataError("invalid JSON orders payload") from exc
            items = payload.get("orders") if isinstance(payload, dict) and "orders" in payload else payload
            if isinstance(items, dict):
                items = [items]
            require(isinstance(items, list) and len(items) > 0, "empty orders")
            for line, raw in enumerate(items, 1):
                try:
                    yield normalize_order_dict(raw, line)
                except (ValueError, TypeError, KeyError, OverflowError) as exc:
                    raise DataError(f"invalid order at line {line}") from exc
        else:
            for line, text_line in enumerate(src, 1):
                if not text_line.strip():
                    continue
                try:
                    raw = json.loads(text_line)
                    yield normalize_order_dict(raw, line)
                except (ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
                    raise DataError(f"invalid order at line {line}") from exc


def catalog(db: sqlite3.Connection, root: Path) -> None:
    db.execute("CREATE TABLE rounds(slug TEXT PRIMARY KEY, coin TEXT, period TEXT, start INTEGER, stop INTEGER)")
    db.execute("CREATE INDEX by_time ON rounds(start)")

    def insert(path: Path) -> None:
        m = read_meta(path)
        require(path == root or m.slug == path.name, "round directory")
        db.execute("INSERT INTO rounds VALUES(?,?,?,?,?)", (m.slug, m.coin, m.period, m.open_ts_ms, m.close_ts_ms))

    if (root / "round_meta.parquet").is_file():
        insert(root)
    elif root.is_dir():
        with os.scandir(root) as entries:
            for entry in entries:
                p = Path(entry.path)
                if entry.is_dir(follow_symlinks=False) and (p / "round_meta.parquet").is_file():
                    insert(p)


def group_orders(
    db: sqlite3.Connection,
    root: Path | None,
    path: Path,
    days: int,
    end: date | None,
    *,
    allow_derived_slug: bool = False,
) -> dict[str, Any]:
    db.executescript("""
        PRAGMA cache_size=-2048;
        PRAGMA temp_store=FILE;
        CREATE TABLE attempts(t REAL, slug TEXT, coin TEXT, period TEXT, payload TEXT);
    """)
    db.executemany(
        "INSERT INTO attempts VALUES(?,?,?,?,?)",
        (
            (o.send_ts_ms, slug, coin, period, json.dumps(asdict(o), allow_nan=False))
            for slug, coin, period, o in orders_from_file(path)
        ),
    )
    latest, count = db.execute("SELECT max(t), count(*) FROM attempts").fetchone()
    require(count, "empty orders")
    end_date = end or datetime.fromtimestamp(latest / 1000, UTC).date()
    start_date = end_date - timedelta(days=days - 1)
    lo = (start_date - date(1970, 1, 1)).days * 86_400_000
    db.execute("DELETE FROM attempts WHERE t < ? OR t >= ?", (lo, lo + days * 86_400_000))
    included = db.execute("SELECT count(*) FROM attempts").fetchone()[0]
    require(included, "empty analysis window")
    if root is not None and root.exists():
        catalog(db, root)
    else:
        db.execute("CREATE TABLE rounds(slug TEXT PRIMARY KEY, coin TEXT, period TEXT, start INTEGER, stop INTEGER)")

    db.execute("CREATE TABLE routing(id INTEGER PRIMARY KEY, slug TEXT)")
    for rowid, t, slug, coin, period in db.execute("SELECT rowid, t, slug, coin, period FROM attempts"):
        matches = db.execute(
            """SELECT slug FROM rounds
               WHERE start <= ? AND start > ? AND stop > ?
                 AND (? IS NULL OR slug = ?)
                 AND (? IS NULL OR coin = ?)
                 AND (? IS NULL OR period = ?)
               LIMIT 2""",
            (t, t - 900_000, t, slug, slug, coin, coin, period, period),
        ).fetchall()
        if not matches and allow_derived_slug:
            if slug:
                c_part, p_part, slot_s = slug_parts(slug)
                step_ms = int(p_part[:-1]) * 60_000
                require(slot_s * 1000 <= t < slot_s * 1000 + step_ms, "order outside slug window")
                matches = [(slug,)]
            elif coin and period in ("5m", "15m"):
                step_s = int(period[:-1]) * 60
                slot_s = int(t // 1000) // step_s * step_s
                derived = f"{coin.lower()}-updown-{period}-{slot_s}"
                slug_parts(derived)
                matches = [(derived,)]
        require(matches, "no tape for order")
        require(len(matches) == 1, "ambiguous market, include slug or asset/window")
        db.execute("INSERT INTO routing VALUES(?,?)", (rowid, matches[0][0]))
    db.execute("UPDATE attempts SET slug = (SELECT slug FROM routing WHERE id = attempts.rowid)")
    db.execute("CREATE INDEX by_round ON attempts(slug, t)")
    return dict(start=start_date.isoformat(), end=end_date.isoformat(), excluded=count - included)


def reduce_orders(db: sqlite3.Connection, port: TapePort, ledger: Any) -> Matrices:
    matrices = Matrices()
    for (slug,) in db.execute("SELECT DISTINCT slug FROM attempts ORDER BY slug"):
        engine = ForensicsEngine(port.load(slug))
        matrices.observe_round(engine.book)
        for (payload,) in db.execute("SELECT payload FROM attempts WHERE slug = ? ORDER BY t, rowid", (slug,)):
            verdict = engine.evaluate(parse_attempt(json.loads(payload)))
            matrices.add(verdict)
            row_dict = asdict(verdict)
            if row_dict.get("settlement_window") is None:
                row_dict.pop("settlement_window", None)
            ledger.write(json.dumps(dict(slug=slug, **row_dict), allow_nan=False) + "\n")
        del engine
    return matrices


def analyze(
    orders_path: Path,
    tape_dir: Path | None,
    out: Path,
    days: int = 30,
    end: date | None = None,
    *,
    tape_url: str | None = None,
    api_key: str | None = None,
    cache_dir: Path | None = None,
    include_cex: bool = True,
    include_settlement: bool = True,
) -> dict[str, Any]:
    require(1 <= days <= 30, "days")
    require(tape_dir is not None or bool(tape_url), "specify --tape-dir or --tape-url")
    require(out.suffix in (".html", ".parquet") and out.resolve() != orders_path.resolve(), "output path")
    require(not (out.suffix == ".parquet" and out.stem in RESERVED_PARQUET_STEMS), "output name")

    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        target = Path(tmp) / "report"
        with (
            closing(sqlite3.connect(Path(tmp) / "groups.db")) as db,
            tempfile.TemporaryFile(mode="w+", encoding="utf8", dir=tmp) as ledger,
        ):
            summary = group_orders(
                db,
                tape_dir,
                orders_path,
                days,
                end,
                allow_derived_slug=bool(tape_url),
            )
            port: TapePort
            if tape_url:
                port = RemoteTapeAdapter(
                    tape_url,
                    api_key=api_key,
                    cache_dir=cache_dir or default_cache_dir(),
                    local_dir=tape_dir,
                    include_cex=include_cex,
                    include_settlement=include_settlement,
                )
            else:
                assert tape_dir is not None
                port = LocalParquetAdapter(
                    tape_dir,
                    include_cex=include_cex,
                    include_settlement=include_settlement,
                )
            matrices = reduce_orders(db, port, ledger)
            summary.update(
                attempts=matrices.total,
                rounds=matrices.rounds,
                rejected=matrices.rejected,
                unknown=matrices.unknown,
                gap_affected=matrices.gap_affected,
                gap_affected_pct=matrices.gap_affected_pct,
                gaps=matrices.gaps,
                conflicts=matrices.conflicts,
            )
            ledger.seek(0)
            writer = report.html if out.suffix == ".html" else report.parquet
            writer(target, summary, matrices, ledger)
        target.chmod(0o600)
        target.replace(out)
    return summary


def _default_examples_tape_dir() -> Path | None:
    candidate = Path(__file__).resolve().parents[3] / "examples" / "tapes"
    if candidate.is_dir():
        return candidate
    cwd_cand = Path.cwd() / "examples" / "tapes"
    if cwd_cand.is_dir():
        return cwd_cand
    return None


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="polymicro",
        description="PolyMicro orderbook microstructure & post-trade execution TCA CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    cmd_analyze = sub.add_parser("analyze", help="Run local streaming TCA report over local or authenticated remote tapes")
    cmd_analyze.add_argument("--orders", type=Path, required=True, help="Order attempts (.csv or .jsonl), never uploaded")
    cmd_analyze.add_argument("--tape-dir", type=Path, default=None, help="Local directory of round Parquet tapes")
    cmd_analyze.add_argument(
        "--tape-url",
        type=str,
        default=os.environ.get("POLYMICRO_TAPE_URL"),
        help="Remote tape server URL (or set POLYMICRO_TAPE_URL)",
    )
    cmd_analyze.add_argument(
        "--api-key",
        type=str,
        default=os.environ.get("POLYMICRO_API_KEY"),
        help="Bearer API key for remote tape fetch (or set POLYMICRO_API_KEY)",
    )
    cmd_analyze.add_argument("--cache-dir", type=Path, default=None, help="Local cache directory for fetched tapes")
    cmd_analyze.add_argument("--out", type=Path, required=True, help="Output report path (.html or .parquet)")
    cmd_analyze.add_argument("--no-cex", action="store_true", help="Disable optional cex_ticks_ms stream")
    cmd_analyze.add_argument("--no-settlement", action="store_true", help="Disable optional settlement_ticks_1s stream")
    cmd_analyze.add_argument("--days", type=int, default=30, help="Trailing UTC calendar days (1..30)")
    cmd_analyze.add_argument("--through", type=date.fromisoformat, help="Inclusive UTC end date (YYYY-MM-DD)")

    cmd_serve = sub.add_parser("serve", help="Start local single-engine Web UI & REST inspector")
    cmd_serve.add_argument("--port", type=int, default=18920, help="Bind port (default: 18920)")
    cmd_serve.add_argument("--host", type=str, default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    cmd_serve.add_argument("--tape-dir", type=Path, default=None, help="Directory of round Parquet tapes")
    cmd_serve.add_argument(
        "--tape-url",
        type=str,
        default=os.environ.get("POLYMICRO_TAPE_URL"),
        help="Remote tape server URL for on-demand local caching (or POLYMICRO_TAPE_URL)",
    )
    cmd_serve.add_argument(
        "--api-key",
        type=str,
        default=os.environ.get("POLYMICRO_API_KEY"),
        help="Bearer API key for remote tape fetch (or POLYMICRO_API_KEY)",
    )
    cmd_serve.add_argument("--cache-dir", type=Path, default=None, help="Local cache directory for fetched tapes")
    cmd_serve.add_argument("--no-cex", action="store_true", help="Disable optional cex_ticks_ms stream")
    cmd_serve.add_argument("--no-settlement", action="store_true", help="Disable optional settlement_ticks_1s stream")

    args = parser.parse_args()
    if args.command == "analyze":
        if args.tape_dir is None and not args.tape_url:
            parser.error("either --tape-dir or --tape-url (POLYMICRO_TAPE_URL) is required")
        try:
            res = analyze(
                args.orders,
                args.tape_dir,
                args.out,
                args.days,
                args.through,
                tape_url=args.tape_url,
                api_key=args.api_key,
                cache_dir=args.cache_dir,
                include_cex=not args.no_cex,
                include_settlement=not args.no_settlement,
            )
            print(json.dumps(res))
        except DataError as exc:
            parser.error(str(exc))
        except (OSError, ValueError, KeyError, TypeError, csv.Error, sqlite3.Error):
            parser.error("unable to read inputs or write report")
    elif args.command == "serve":
        import uvicorn
        from polymicro.web.app import create_app

        tape_dir = args.tape_dir or _default_examples_tape_dir()
        port_adapter: TapePort | None
        if args.tape_url:
            port_adapter = RemoteTapeAdapter(
                args.tape_url,
                api_key=args.api_key,
                cache_dir=args.cache_dir or default_cache_dir(),
                local_dir=tape_dir,
                include_cex=not args.no_cex,
                include_settlement=not args.no_settlement,
            )
        elif tape_dir is not None:
            port_adapter = LocalParquetAdapter(
                tape_dir,
                include_cex=not args.no_cex,
                include_settlement=not args.no_settlement,
            )
        else:
            port_adapter = None
        app = create_app(
            port_adapter,
            include_cex=not args.no_cex,
            include_settlement=not args.no_settlement,
        )
        uvicorn.run(app, host=args.host, port=args.port, access_log=False)


if __name__ == "__main__":
    main()
