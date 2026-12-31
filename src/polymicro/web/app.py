"""Stateless single-engine Web API & static UI host.

Zero duplicate logic: every Web verdict and matrix table is computed by `polymicro.core.ForensicsEngine`.
Zero cloud SDK coupling in the open-source core: accepts any `TapePort` implementation.
"""

from __future__ import annotations

import csv
import json
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, fields, replace
import os
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from polymicro.cli.commands import normalize_order_dict
from polymicro.core import DataError, ForensicsEngine, OrderAttemptInput, TapePort, parse_attempt
from polymicro.core.models import require, slug_parts
from polymicro.core.stats import Matrices

STATIC_DIR = Path(__file__).resolve().parent / "static"
STRICT_ORDER_FIELDS = {f.name for f in fields(OrderAttemptInput)}
TTL = 24 * 60 * 60


def _resolve_examples_dir(port: TapePort | None) -> Path:
    candidates: list[Path] = []
    for attr in ("root", "samples_dir"):
        p = getattr(port, attr, None)
        if isinstance(p, Path):
            candidates.extend([p, p.parent])
    candidates.append(Path.cwd() / "examples")
    candidates.append(Path(__file__).resolve().parents[3] / "examples")
    for cand in candidates:
        if (cand / "orders_taker.csv").is_file():
            return cand
    return candidates[-1]


class RoundCache:
    """Thread-safe bounded LRU cache holding prepared read-only ForensicsEngine instances with per-slug locking."""

    def __init__(
        self,
        port: TapePort | None = None,
        capacity: int | None = None,
        clock: Any = monotonic,
        *,
        include_cex: bool = True,
        include_settlement: bool = True,
    ) -> None:
        self.port = port
        default_cap = int(os.environ.get("POLYMICRO_MEM_CACHE_ROUNDS", "48") or "48")
        self.capacity = max(1, capacity if capacity is not None else default_cap)
        self.clock = clock
        self.include_cex = include_cex
        self.include_settlement = include_settlement
        self.items: OrderedDict[str, tuple[float, ForensicsEngine, dict[str, Any]]] = OrderedDict()
        self.lock = Lock()
        self._slug_locks: dict[str, Lock] = {}

    def _lock_for(self, slug: str) -> Lock:
        with self.lock:
            lk = self._slug_locks.get(slug)
            if lk is None:
                if len(self._slug_locks) > 2048:
                    # Prune only unlocked entries so active loaders remain serialized
                    self._slug_locks = {k: v for k, v in self._slug_locks.items() if v.locked()}
                lk = self._slug_locks.setdefault(slug, Lock())
            return lk

    def _cached(self, slug: str) -> tuple[ForensicsEngine, dict[str, Any]] | None:
        with self.lock:
            if slug in self.items:
                expires, engine, summary = self.items.pop(slug)
                if self.clock() < expires:
                    self.items[slug] = (expires, engine, summary)
                    return engine, summary
        return None

    def get(
        self,
        slug: str,
        *,
        use_cex: bool | None = None,
        use_settlement: bool | None = None,
    ) -> tuple[ForensicsEngine, dict[str, Any]]:
        eff_cex = self.include_cex if use_cex is None else (self.include_cex and use_cex)
        eff_settle = self.include_settlement if use_settlement is None else (self.include_settlement and use_settlement)

        hit = self._cached(slug)
        if hit is not None:
            eng, round_sum = hit
            return eng.with_plugins(use_cex=eff_cex, use_settlement=eff_settle), round_sum

        slug_lock = self._lock_for(slug)
        with slug_lock:
            hit = self._cached(slug)
            if hit is not None:
                eng, round_sum = hit
                return eng.with_plugins(use_cex=eff_cex, use_settlement=eff_settle), round_sum
            if self.port is None:
                raise LookupError("tape_source_unconfigured")

            if hasattr(self.port, "load_compiled"):
                engine, round_sum = self.port.load_compiled(slug)  # type: ignore[attr-defined]
                if not self.include_cex or not self.include_settlement:
                    engine = engine.with_plugins(use_cex=self.include_cex, use_settlement=self.include_settlement)
            else:
                tape = self.port.load(slug)
                if not self.include_cex:
                    tape = replace(tape, cex_ticks_ms=())
                if not self.include_settlement:
                    tape = replace(tape, settlement_ticks_1s=())
                engine = ForensicsEngine(tape)
                round_sum = engine.book.round_summary()

            require(engine.meta.slug == slug, "market")
            with self.lock:
                self.items[slug] = (self.clock() + TTL, engine, round_sum)
                while len(self.items) > self.capacity:
                    self.items.popitem(last=False)
            return engine.with_plugins(use_cex=eff_cex, use_settlement=eff_settle), round_sum


def _json_resp(content: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(content, status_code=status, headers={"Cache-Control": "private, no-store"})


def _clean_verdict_dict(slug: str, v: Any) -> dict[str, Any]:
    d = asdict(v)
    if d.get("settlement_window") is None:
        d.pop("settlement_window", None)
    return {"slug": slug, **d}


def _resolve_slug(
    explicit_slug: str | None,
    coin: str | None,
    period: str | None,
    send_ts_ms: float,
    known_rounds: list[Any],
) -> str:
    if explicit_slug:
        slug_parts(explicit_slug)
        return explicit_slug
    matches = [
        r.slug
        for r in known_rounds
        if r.open_ts_ms <= send_ts_ms < r.close_ts_ms
        and (coin is None or r.coin == coin.upper())
        and (period is None or r.period == period.lower())
    ]
    if len(matches) == 1:
        return matches[0]
    require(len(matches) == 0, "market resolution")
    require(bool(coin) and period in ("5m", "15m"), "market resolution")
    assert coin is not None and period is not None
    c = coin.lower()
    p = period.lower()
    step_s = int(p[:-1]) * 60
    slot_s = int(send_ts_ms // 1000) // step_s * step_s
    derived = f"{c}-updown-{p}-{slot_s}"
    slug_parts(derived)
    return derived


def _load_sample_csv(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    with path.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def create_app(
    port: TapePort | None = None,
    *,
    include_cex: bool = True,
    include_settlement: bool = True,
) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    cache = RoundCache(port, include_cex=include_cex, include_settlement=include_settlement)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    @app.get("/index.html")
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/v1/samples")
    def get_samples() -> JSONResponse:
        rounds_info = []
        if port is not None and hasattr(port, "list_rounds"):
            try:
                rounds_info = [asdict(m) for m in port.list_rounds()]  # type: ignore[attr-defined]
            except Exception:
                rounds_info = []
        ex_dir = _resolve_examples_dir(cache.port)
        return _json_resp(
            {
                "rounds": rounds_info,
                "presets": {
                    "taker": _load_sample_csv(ex_dir / "orders_taker.csv"),
                    "maker": _load_sample_csv(ex_dir / "orders_maker.csv"),
                },
            }
        )

    @app.post("/api/v1/analyze")
    async def analyze_batch(request: Request) -> JSONResponse:
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            return _json_resp({"error": "json_required"}, 415)
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 512 * 1024:
                return _json_resp({"error": "body_too_large"}, 413)
            raw.extend(chunk)
        try:
            body = json.loads(raw)
            require(isinstance(body, dict) and "orders" in body, "request")
            raw_orders = body["orders"]
            require(isinstance(raw_orders, list) and 1 <= len(raw_orders) <= 512, "orders")
            use_cex = bool(body.get("include_cex", True))
            use_settle = bool(body.get("include_settlement", True))
            normalized = [normalize_order_dict(row, i) for i, row in enumerate(raw_orders, 1)]
        except (ValueError, TypeError, OverflowError, RecursionError):
            return _json_resp({"error": "invalid_order_payload"}, 422)

        def _run() -> JSONResponse:
            try:
                if cache.port is None:
                    return _json_resp({"error": "tape_source_unconfigured"}, 503)
                known = cache.port.list_rounds() if hasattr(cache.port, "list_rounds") else []  # type: ignore[attr-defined]
                resolved = [
                    (_resolve_slug(slug_hint, coin, period, attempt.send_ts_ms, known), attempt)
                    for slug_hint, coin, period, attempt in normalized
                ]
                distinct_slugs = list(dict.fromkeys(s for s, _ in resolved))
                uncached_slugs = [s for s in distinct_slugs if cache._cached(s) is None]
                if len(uncached_slugs) >= 2:
                    with ThreadPoolExecutor(max_workers=min(6, len(uncached_slugs))) as pool:
                        list(
                            pool.map(
                                lambda s: cache.get(s, use_cex=use_cex, use_settlement=use_settle),
                                uncached_slugs,
                            )
                        )

                matrices = Matrices()
                seen_rounds: dict[str, dict[str, Any]] = {}
                verdicts_out: list[dict[str, Any]] = []
                any_cex = False
                any_settle = False

                for slug, attempt in resolved:
                    engine, round_sum = cache.get(slug, use_cex=use_cex, use_settlement=use_settle)
                    if slug not in seen_rounds:
                        matrices.observe_round(engine.book)
                        seen_rounds[slug] = {
                            "meta": asdict(engine.meta),
                            "summary": round_sum,
                            "venues": sorted(engine.cex),
                            "min_impulse_to_print_ms": engine.floor,
                        }
                    verdict = engine.evaluate(attempt)
                    matrices.add(verdict)
                    if verdict.primary_cex_impulse is not None:
                        any_cex = True
                    if verdict.settlement_window is not None:
                        any_settle = True
                    verdicts_out.append(_clean_verdict_dict(slug, verdict))

                filled_n = sum(1 for v in verdicts_out if v["status"] == "FILLED")
                return _json_resp(
                    {
                        "summary": {
                            "attempts": matrices.total,
                            "filled": filled_n,
                            "unfilled": matrices.total - filled_n - matrices.rejected,
                            "rejected": matrices.rejected,
                            "unknown": matrices.unknown,
                            "gap_affected": matrices.gap_affected,
                            "gap_affected_pct": matrices.gap_affected_pct,
                            "rounds": matrices.rounds,
                            "sequence_resets": matrices.gaps,
                            "prev_size_conflicts": matrices.conflicts,
                            "has_cex": any_cex,
                            "cex_tape_loaded": any(bool(r["venues"]) for r in seen_rounds.values()),
                            "has_settlement_window": any_settle,
                        },
                        "rounds": seen_rounds,
                        "verdicts": verdicts_out,
                        "matrices": [{"title": title, "rows": rows} for title, rows in matrices.tables()],
                    }
                )
            except LookupError:
                return _json_resp({"error": "tape_source_unconfigured"}, 503)
            except FileNotFoundError:
                return _json_resp({"error": "round_unavailable"}, 404)
            except DataError:
                return _json_resp({"error": "invalid_order_window_or_market"}, 422)
            except Exception as exc:
                if exc.__class__.__name__ == "Unconfigured":
                    return _json_resp({"error": "tape_source_unconfigured"}, 503)
                resp_meta = getattr(exc, "response", None)
                if isinstance(resp_meta, dict) and resp_meta.get("Error", {}).get("Code") in ("NoSuchKey", "404", "NotFound"):
                    return _json_resp({"error": "round_unavailable"}, 404)
                return _json_resp({"error": "tape_unavailable"}, 502)

        return await run_in_threadpool(_run)

    @app.post("/api/v1/tca/round-sandbox")
    async def round_sandbox(request: Request) -> JSONResponse:
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            return _json_resp({"error": "json_required"}, 415)
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 256 * 1024:
                return _json_resp({"error": "body_too_large"}, 413)
            raw.extend(chunk)
        try:
            body = json.loads(raw)
            require(isinstance(body, dict) and body.keys() == {"slug", "orders"}, "request")
            slug = body["slug"]
            _, period, start = slug_parts(slug)
            rows = body["orders"]
            require(isinstance(rows, list) and 1 <= len(rows) <= 256, "orders")
            attempts = []
            for i, row in enumerate(rows, 1):
                require(isinstance(row, dict) and row.keys() <= STRICT_ORDER_FIELDS, "order schema")
                att = parse_attempt(row, i)
                require(start * 1000 <= att.send_ts_ms < (start + int(period[:-1]) * 60) * 1000, "order window")
                attempts.append(att)
        except (ValueError, TypeError, OverflowError, RecursionError):
            return _json_resp({"error": "invalid_round_request"}, 422)

        def _eval_single() -> JSONResponse:
            try:
                engine, _ = cache.get(slug)
                b = engine.book
                return _json_resp(
                    {
                        "slug": slug,
                        "round_meta": asdict(engine.meta),
                        "quality": {
                            "sequence_resets": b.gaps,
                            "prev_size_conflicts": b.conflicts,
                            "mirrors": b.mirrors,
                            "venues": sorted(engine.cex),
                        },
                        "round_min_impulse_to_print_ms": engine.floor,
                        "price_basis": "LIMIT",
                        "markout_basis": "SIGNED_MID_CHANGE",
                        "verdicts": [_clean_verdict_dict(slug, engine.evaluate(o)) for o in attempts],
                    }
                )
            except LookupError:
                return _json_resp({"error": "tape_source_unconfigured"}, 503)
            except FileNotFoundError:
                return _json_resp({"error": "round_unavailable"}, 404)
            except Exception as exc:
                if exc.__class__.__name__ == "Unconfigured":
                    return _json_resp({"error": "tape_source_unconfigured"}, 503)
                resp_meta = getattr(exc, "response", None)
                if isinstance(resp_meta, dict) and resp_meta.get("Error", {}).get("Code") in ("NoSuchKey", "404", "NotFound"):
                    return _json_resp({"error": "round_unavailable"}, 404)
                return _json_resp({"error": "tape_unavailable"}, 502)

        return await run_in_threadpool(_eval_single)

    return app
