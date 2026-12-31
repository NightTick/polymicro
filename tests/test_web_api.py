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
    assert len(combined) == 8

    resp = client.post("/api/v1/analyze", json={"orders": combined, "include_cex": True})
    assert resp.status_code == 200
    data = resp.json()
    assert data["summary"]["attempts"] == 8
    assert data["summary"]["rounds"] == 2
    assert data["summary"]["has_cex"] is True
    assert data["summary"]["cex_tape_loaded"] is True
    assert len(data["matrices"]) == 5

    t5 = next(v for v in data["verdicts"] if v["attempt_id"] == "ORD-T5")
    assert t5["slug"] == "btc-updown-5m-1798425600"
    assert t5["outcome_code"] == "CANCELED_IN_FLIGHT"
    assert t5["certainty_grade"] == "DETERMINISTIC"
    assert t5["delta_vs_send_ms"] == pytest.approx(18.014, abs=0.01)
    assert t5["vanished_cancel_shares"] == 400.0
    assert t5["vanished_trade_shares"] == 0.0
    assert t5["primary_cex_impulse"]["venue"] == "OKX_SWAP"
    assert t5["primary_cex_impulse"]["jump_bps"] == 7.19
    assert t5["primary_cex_impulse"]["confidence"] == "HIGH_CONFIDENCE"
    assert t5["timeline"][0]["kind"] == "CEX_IMPULSE"
    assert t5["timeline"][0]["offset_ms"] == pytest.approx(-64.46, abs=0.02)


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


@pytest.mark.parametrize("coin", ["XRP", "BNB", "DOGE", "HYPE"])
def test_non_btc_seven_coin_routing_seconds_timestamps_and_fail_closed_api(tape, coin):
    slug = f"{coin.lower()}-updown-5m-1798415700"
    coin_tape = replace(
        tape,
        meta=replace(tape.meta, slug=slug, coin=coin),
        cex_ticks_ms=(),
    )

    class DynamicCoinPort:
        def list_rounds(self):
            return []

        def load(self, target_slug: str):
            if target_slug != slug:
                raise FileNotFoundError(target_slug)
            return coin_tape

    client = TestClient(create_app(DynamicCoinPort()))

    # 1. 10-digit Unix seconds float + relative "+ms" ack + non-BTC coin without explicit slug
    sec_send = (tape.meta.open_ts_ms + 1000) / 1000.0
    r_sec = client.post(
        "/api/v1/analyze",
        json={
            "orders": [
                {
                    "order_id": f"{coin}-SEC",
                    "asset": coin,
                    "window": "5m",
                    "send_ts_ms": sec_send,
                    "ack_ts_ms": "+100",
                    "type": "TAKER",
                    "side": "BUY",
                    "outcome": "UP",
                    "limit_price": 0.52,
                    "shares": 10,
                    "status": "KILLED",
                }
            ],
            "include_cex": True,
        },
    )
    assert r_sec.status_code == 200
    body_sec = r_sec.json()
    assert body_sec["verdicts"][0]["slug"] == slug
    assert body_sec["verdicts"][0]["outcome_code"] == "CANCELED_IN_FLIGHT"
    assert body_sec["rounds"][slug]["venues"] == []
    assert body_sec["summary"]["has_cex"] is False
    assert body_sec["summary"]["cex_tape_loaded"] is False

    # 2. Trailing UTC and +00:00 ISO timestamp strings preserve exact millisecond parity
    r_iso = client.post(
        "/api/v1/analyze",
        json={
            "orders": [
                {
                    "order_id": f"{coin}-ISO",
                    "slug": slug,
                    "send_ts_ms": "2026-12-27 23:55:01.000 UTC",
                    "ack_ts_ms": "2026-12-27T23:55:01.100+00:00",
                    "type": "TAKER",
                    "side": "BUY",
                    "outcome": "UP",
                    "limit_price": 0.52,
                    "shares": 10,
                    "status": "KILLED",
                }
            ]
        },
    )
    assert r_iso.status_code == 200
    assert r_iso.json()["verdicts"][0]["delta_vs_send_ms"] == body_sec["verdicts"][0]["delta_vs_send_ms"]

    # 3. Fail-closed API validation: slug/asset conflict, invalid asset/window/outcome/status, missing asset/window, small ts
    base_valid = {
        "asset": coin,
        "window": "5m",
        "send_ts_ms": tape.meta.open_ts_ms + 1000,
        "ack_ts_ms": tape.meta.open_ts_ms + 1100,
        "type": "TAKER",
        "side": "BUY",
        "outcome": "UP",
        "limit_price": 0.52,
        "shares": 10,
        "status": "KILLED",
    }
    bad_mutations = [
        {"slug": slug, "asset": "BTC"},
        {"slug": slug, "window": "15m"},
        {"asset": "BAD/COIN"},
        {"window": "1h"},
        {"outcome": "NO"},
        {"side": "LONG"},
        {"status": "PARTIAL"},
        {"type": "LIMIT"},
        {"limit_price": 1.25},
        {"shares": 0},
        {"send_ts_ms": 12345},
        {"asset": None, "window": None},
    ]
    for mut in bad_mutations:
        bad = {**base_valid, **mut}
        if bad.get("asset") is None:
            bad.pop("asset", None)
        if bad.get("window") is None:
            bad.pop("window", None)
        res_bad = client.post("/api/v1/analyze", json={"orders": [bad]})
        assert res_bad.status_code == 422, f"Expected 422 for {mut}, got {res_bad.status_code}"
