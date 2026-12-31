from __future__ import annotations

import json
import socket
import weakref
from dataclasses import replace
from pathlib import Path

import pyarrow.parquet as pq
import pytest
from conftest import order, write_tape

import polymicro.cli.commands as cli_mod
from polymicro.cli import analyze, main
from polymicro.core import DataError


def test_pure_three_table_offline_cli_html_and_parquet(tmp_path, tape, monkeypatch):
    # Write ONLY the 3 required CLOB tables (no cex_ticks_ms.parquet, no settlement_ticks_1s.parquet)
    rounds_dir = tmp_path / "tapes"
    write_tape(rounds_dir / tape.meta.slug, tape, write_cex=False, write_settlement=False)

    orders_file = tmp_path / "orders.jsonl"
    orders_file.write_text(json.dumps(order(attempt_id="<script>ord</script>")) + "\n", encoding="utf-8")
    out_html = tmp_path / "report.html"

    monkeypatch.setattr(
        "sys.argv",
        ["polymicro", "analyze", "--orders", str(orders_file), "--tape-dir", str(rounds_dir), "--out", str(out_html)],
    )
    monkeypatch.setattr(socket, "socket", lambda *a, **k: pytest.fail("network call prohibited in CLI"))
    main()

    html = out_html.read_text(encoding="utf-8")
    assert "CANCELED_IN_FLIGHT" in html and "&lt;script&gt;ord" in html
    assert 'translate="no"' in html and "Methodology" in html
    assert "settlement_window" not in html
    assert out_html.stat().st_mode & 0o777 == 0o600

    out_pq = tmp_path / "report.parquet"
    summary = analyze(orders_file, rounds_dir, out_pq)
    assert summary["attempts"] == 1 and summary["rounds"] == 1
    rows = pq.ParquetFile(out_pq).read().to_pylist()
    assert any(r["section"] == "Quoted spread × L1 OBI · execution friction & markout" for r in rows)


def test_builtin_london_examples_end_to_end(tmp_path):
    repo_root = Path(__file__).resolve().parents[1]
    ex_tapes = repo_root / "examples" / "tapes"
    ex_taker = repo_root / "examples" / "orders_taker.csv"
    ex_maker = repo_root / "examples" / "orders_maker.csv"

    out_t = tmp_path / "taker_report.html"
    s_t = analyze(ex_taker, ex_tapes, out_t)
    assert s_t["attempts"] == 5 and s_t["gaps"] == 0 and s_t["conflicts"] == 0

    out_m = tmp_path / "maker_report.html"
    s_m = analyze(ex_maker, ex_tapes, out_m, include_cex=False)
    assert s_m["attempts"] == 3 and s_m["gaps"] == 0 and s_m["conflicts"] == 0


def test_thirty_day_streaming_o1_round_release(tmp_path, tape, monkeypatch):
    orders_path = tmp_path / "orders.jsonl"
    out_path = tmp_path / "report.html"
    with orders_path.open("w", encoding="utf-8") as f:
        for day in reversed(range(30)):
            delta = day * 86_400_000
            start = tape.meta.open_ts_ms + delta
            m = replace(
                tape.meta,
                slug=f"btc-updown-5m-{start // 1000}",
                open_ts_ms=start,
                close_ts_ms=start + 300_000,
            )

            def shift(stream, d_ms=delta):
                for r in stream:
                    yield {
                        k: v + d_ms * 1_000_000
                        if k == "recv_ts_ns"
                        else v + d_ms
                        if k == "exchange_ts_ms"
                        else v
                        for k, v in r.items()
                    }

            daily = replace(
                tape,
                meta=m,
                poly_deltas=list(shift(tape.poly_deltas)),
                poly_trades=list(shift(tape.poly_trades)),
                cex_ticks_ms=(),
            )
            write_tape(tmp_path / m.slug, daily, write_cex=False)
            f.write(json.dumps(order(t=1000 + delta, ack=1100 + delta)) + "\n")

    prev_ref = None
    orig_engine = cli_mod.ForensicsEngine

    def tracked_engine(data):
        nonlocal prev_ref
        assert prev_ref is None or prev_ref() is None
        cur = orig_engine(data)
        prev_ref = weakref.ref(cur)
        return cur

    monkeypatch.setattr(cli_mod, "ForensicsEngine", tracked_engine)
    res = analyze(orders_path, tmp_path, out_path)
    assert res["rounds"] == res["attempts"] == 30 and prev_ref() is None


def test_ambiguous_multi_asset_window_resolved_by_asset_column(tmp_path, tape):
    eth_tape = replace(
        tape,
        meta=replace(tape.meta, slug=tape.meta.slug.replace("btc", "eth"), coin="ETH"),
    )
    write_tape(tmp_path / tape.meta.slug, tape, write_cex=False)
    write_tape(tmp_path / eth_tape.meta.slug, eth_tape, write_cex=False)

    ambig = tmp_path / "ambig.jsonl"
    ambig.write_text(json.dumps(order()) + "\n", encoding="utf-8")
    with pytest.raises(DataError, match="ambiguous"):
        analyze(ambig, tmp_path, tmp_path / "out.html")

    disambig = tmp_path / "disambig.jsonl"
    disambig.write_text(json.dumps(order(asset="ETH", window="5m")) + "\n", encoding="utf-8")
    res = analyze(disambig, tmp_path, tmp_path / "out.html")
    assert res["attempts"] == 1


def test_cli_non_btc_coins_json_array_and_fail_closed_inputs(tmp_path, tape):
    tapes_dir = tmp_path / "tapes"
    for coin in ("XRP", "BNB", "DOGE", "HYPE"):
        c_slug = f"{coin.lower()}-updown-5m-1798415700"
        c_tape = replace(tape, meta=replace(tape.meta, slug=c_slug, coin=coin), cex_ticks_ms=())
        write_tape(tapes_dir / c_slug, c_tape, write_cex=False)

    # JSON array file with 10-digit Unix seconds, ISO UTC, relative +ms ack, and all 4 non-BTC/ETH/SOL coins
    sec_send = (tape.meta.open_ts_ms + 1000) / 1000.0
    sec_ack = (tape.meta.open_ts_ms + 1100) / 1000.0
    orders_json = tmp_path / "four_coins.json"
    orders_json.write_text(
        json.dumps(
            [
                order(attempt_id="O-XRP", asset="XRP", window="5m", send_ts_ms=sec_send, ack_ts_ms=sec_ack),
                order(attempt_id="O-BNB", asset="BNB", window="5m", send_ts_ms="2026-12-27 23:55:01.000 UTC", ack_ts_ms="+100"),
                order(attempt_id="O-DOGE", slug="doge-updown-5m-1798415700"),
                order(attempt_id="O-HYPE", asset="HYPE", window="5m", send_ts_ms="2026-12-27T23:55:01.000+00:00", ack_ts_ms="+100ms"),
            ]
        ),
        encoding="utf-8",
    )
    out_pq = tmp_path / "four_coins.parquet"
    res = analyze(orders_json, tapes_dir, out_pq)
    assert res["attempts"] == 4 and res["rounds"] == 4

    # Empty JSON array [] fails closed cleanly
    empty_json = tmp_path / "empty.json"
    empty_json.write_text("[]", encoding="utf-8")
    with pytest.raises(DataError):
        analyze(empty_json, tapes_dir, tmp_path / "empty.html")

    # CSV with trailing blank Excel row ",,,,,,,,,," succeeds, while invalid outcome "NO" fails closed
    csv_trailing = tmp_path / "trailing.csv"
    csv_trailing.write_text(
        "order_id,asset,window,send_ts_ms,ack_ts_ms,type,side,outcome,limit_price,shares,status\n"
        f"O-XRP-CSV,XRP,5m,{sec_send},+100,TAKER,BUY,UP,0.52,10,KILLED\n"
        ",,,,,,,,,,\n",
        encoding="utf-8",
    )
    assert analyze(csv_trailing, tapes_dir, tmp_path / "trailing.html")["attempts"] == 1

    csv_bad = tmp_path / "bad_outcome.csv"
    csv_bad.write_text(
        "order_id,asset,window,send_ts_ms,ack_ts_ms,type,side,outcome,limit_price,shares,status\n"
        f"O-BAD,XRP,5m,{sec_send},+100,TAKER,BUY,NO,0.52,10,KILLED\n",
        encoding="utf-8",
    )
    with pytest.raises(DataError, match="line 2"):
        analyze(csv_bad, tapes_dir, tmp_path / "bad.html")
