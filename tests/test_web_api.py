from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from conftest import order
from fastapi.testclient import TestClient

from polymicro.core import ForensicsEngine, parse_attempt
from polymicro.io import LocalParquetAdapter
from polymicro.web import RoundCache, create_app


class MemoryPort:
    def __init__(self, tape):
        self.tape = tape
        self.calls = []

    def list_rounds(self):
        return [self.tape.meta]

    def load(self, slug: str):
        self.calls.append(slug)
        if slug != self.tape.meta.slug:
            raise FileNotFoundError(slug)
        return self.tape


def test_single_engine_parity_between_web_and_core(tape):
    port = MemoryPort(tape)
    client = TestClient(create_app(port))

    assert client.get("/").status_code == 200
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/styles.css").status_code == 200
    assert client.get("/api/v1/samples").status_code == 200

    ord_payload = order(attempt_id="PARITY-1")
    resp = client.post("/api/v1/analyze", json={"orders": [ord_payload], "include_cex": True})
    assert resp.status_code == 200 and "no-store" in resp.headers["Cache-Control"]
    body = resp.json()
    web_v = body["verdicts"][0]

    # Direct core calculation must match 1:1
    direct_v = ForensicsEngine(tape).evaluate(parse_attempt(ord_payload))
    assert web_v["outcome_code"] == direct_v.outcome_code == "CANCELED_IN_FLIGHT"
    assert web_v["delta_vs_send_ms"] == direct_v.delta_vs_send_ms
    assert web_v["vanished_cancel_shares"] == direct_v.vanished_cancel_shares
    assert web_v["vanished_trade_shares"] == direct_v.vanished_trade_shares
    assert web_v["markout_5s_c"] == direct_v.markout_5s_c
    assert web_v["primary_cex_impulse"] == direct_v.primary_cex_impulse
    assert "settlement_window" not in web_v

    # Toggling include_cex=False cleanly strips CEX impulses via the same engine
    resp_pure = client.post("/api/v1/analyze", json={"orders": [ord_payload], "include_cex": False})
    assert resp_pure.status_code == 200
    pure_v = resp_pure.json()["verdicts"][0]
    assert pure_v["primary_cex_impulse"] is None
    assert resp_pure.json()["summary"]["has_cex"] is False


def test_real_examples_multi_round_batch_api():
    repo_root = Path(__file__).resolve().parents[1]
    port = LocalParquetAdapter(repo_root / "examples" / "tapes")
    client = TestClient(create_app(port))

    samples = client.get("/api/v1/samples").json()
    combined = samples["presets"]["taker"] + samples["presets"]["maker"]
    assert len(combined) == 7

    resp = client.post("/api/v1/analyze", json={"orders": combined, "include_cex": True})
    assert resp.status_code == 200
    data = resp.json()
    assert data["summary"]["attempts"] == 7
    assert data["summary"]["rounds"] == 2
    assert len(data["matrices"]) == 5


@pytest.mark.parametrize(
    "exc,expected_code",
    [
        (FileNotFoundError("missing"), 404),
        (LookupError("unconfigured"), 503),
        (RuntimeError("sensitive_internal_detail"), 502),
    ],
)
def test_error_redaction_and_round_sandbox_compat(tape, exc, expected_code):
    class FailingPort:
        def list_rounds(self):
            return []

        def load(self, slug: str):
            raise exc

    client = TestClient(create_app(FailingPort()))
    r = client.post("/api/v1/tca/round-sandbox", json={"slug": tape.meta.slug, "orders": [order()]})
    assert r.status_code == expected_code
    assert "sensitive_internal_detail" not in r.text

    unconf = TestClient(create_app(None))
    assert unconf.post("/api/v1/analyze", json={"orders": [order()]}).status_code == 503


def test_lru_cache_ttl_eviction(tape):
    calls = []

    class MultiPort:
        def load(self, slug: str):
            calls.append(slug)
            return replace(tape, meta=replace(tape.meta, slug=slug, coin=slug.split("-")[0].upper()))

    now = [0.0]
    cache = RoundCache(MultiPort(), capacity=2, clock=lambda: now[0])
    s1 = tape.meta.slug
    s2 = s1.replace("btc", "eth")
    s3 = s1.replace("btc", "sol")

    e1, _ = cache.get(s1)
    cache.get(s2)
    assert cache.get(s1)[0] is e1
    cache.get(s3)
    assert len(calls) == 3


def test_per_slug_concurrent_loading_and_coalescing(tape):
    import threading

    barrier = threading.Barrier(2, timeout=3.0)
    load_counts: dict[str, int] = {}
    cnt_lock = threading.Lock()

    s_btc = tape.meta.slug
    s_eth = s_btc.replace("btc", "eth")

    class BarrierPort:
        def load(self, slug: str):
            with cnt_lock:
                load_counts[slug] = load_counts.get(slug, 0) + 1
            # Prove two distinct slugs enter load() simultaneously (would deadlock under a single global lock!)
            if slug in (s_btc, s_eth):
                barrier.wait()
            return replace(tape, meta=replace(tape.meta, slug=slug, coin=slug.split("-")[0].upper()))

    cache = RoundCache(BarrierPort(), capacity=16)

    errs: list[Exception] = []

    def worker(target_slug: str):
        try:
            cache.get(target_slug)
        except Exception as exc:
            errs.append(exc)

    t1 = threading.Thread(target=worker, args=(s_btc,))
    t2 = threading.Thread(target=worker, args=(s_eth,))
    t1.start()
    t2.start()
    t1.join(timeout=4.0)
    t2.join(timeout=4.0)
    assert not errs
    assert load_counts[s_btc] == 1 and load_counts[s_eth] == 1

    # Toggling use_cex=False reuses cached book with 0 extra port.load() calls
    e_no_cex, _ = cache.get(s_btc, use_cex=False)
    e_with_cex, _ = cache.get(s_btc, use_cex=True)
    assert e_no_cex.book is e_with_cex.book
    assert load_counts[s_btc] == 1
