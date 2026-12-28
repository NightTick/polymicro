from __future__ import annotations

import io
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from conftest import cex

from polymicro.cli.commands import analyze
from polymicro.core import DataError, detect_cex_impulses_before
from polymicro.io import RemoteTapeAdapter


def _build_tar_bytes(round_dir: Path, extra_evil_member: str | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for p in sorted(round_dir.glob("*.parquet")):
            tf.add(p, arcname=p.name)
        if extra_evil_member:
            info = tarfile.TarInfo(name=extra_evil_member)
            data = b"evil"
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_cex_micro_jitter_below_threshold_is_suppressed():
    # 0.88 bps micro-jiggle ($8 on $91k BTC) must NOT emit noisy CexImpulse
    s1 = cex(900, 100.0000)
    s2 = cex(1050, 100.0088)
    ref_ns = s1["recv_ts_ns"] + 200 * 1_000_000
    series = {"BN_PERP": ([s1["recv_ts_ns"], s2["recv_ts_ns"]], [100.0, 100.0088], [900, 1050])}
    assert detect_cex_impulses_before(series, ref_ns, clock_scale=1_000_000) == []

    # Genuine >= 3.5 bps jump (+6.0 bps) is detected cleanly
    s3 = cex(1050, 100.0600)
    series_real = {"BN_PERP": ([s1["recv_ts_ns"], s3["recv_ts_ns"]], [100.0, 100.0600], [900, 1050])}
    imp = detect_cex_impulses_before(series_real, ref_ns, clock_scale=1_000_000)
    assert len(imp) == 1 and imp[0].jump_bps == 6.0


def test_remote_tape_adapter_caches_locally_and_preserves_order_privacy(tmp_path):
    repo_root = Path(__file__).resolve().parents[1]
    tapes_root = repo_root / "examples" / "tapes"
    calls: list[tuple[str, str | None]] = []
    inject_evil = [False]

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            auth = self.headers.get("Authorization")
            calls.append((self.path, auth))
            if auth != "Bearer pm_trial_secret123":
                self.send_response(401)
                self.end_headers()
                return
            slug = self.path.rsplit("/", 1)[-1]
            rdir = tapes_root / slug
            if not rdir.is_dir():
                self.send_response(404)
                self.end_headers()
                return
            payload = _build_tar_bytes(rdir, "../escape.parquet" if inject_evil[0] else None)
            self.send_response(200)
            self.send_header("Content-Type", "application/gzip")
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            return

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base_url = f"http://127.0.0.1:{srv.server_port}"

    try:
        cache_dir = tmp_path / "cache"

        # 1. Invalid key -> fails closed with DataError
        bad_port = RemoteTapeAdapter(base_url, api_key="wrong", cache_dir=cache_dir)
        with pytest.raises(DataError):
            bad_port.load("btc-updown-5m-1798425300")

        # 2. Zip-slip / unexpected archive member -> fails closed before writing cache
        inject_evil[0] = True
        good_port = RemoteTapeAdapter(base_url, api_key="pm_trial_secret123", cache_dir=cache_dir)
        with pytest.raises(DataError):
            good_port.load("btc-updown-5m-1798425300")
        assert not (cache_dir / "btc-updown-5m-1798425300").exists()
        inject_evil[0] = False

        # 3. End-to-end CLI `analyze` with zero pre-existing --tape-dir (fetches 2 slugs & caches locally)
        calls.clear()
        out_html = tmp_path / "private_report.html"
        res = analyze(
            repo_root / "examples" / "orders_taker.csv",
            None,
            out_html,
            tape_url=base_url,
            api_key="pm_trial_secret123",
            cache_dir=cache_dir,
        )
        assert res["attempts"] == 4 and res["rounds"] == 2 and out_html.is_file()
        assert len(calls) == 2

        # 4. Second run hits 100% local disk cache (0 network calls!)
        calls.clear()
        out_html2 = tmp_path / "private_report_cached.html"
        analyze(
            repo_root / "examples" / "orders_taker.csv",
            None,
            out_html2,
            tape_url=base_url,
            api_key="pm_trial_secret123",
            cache_dir=cache_dir,
        )
        assert len(calls) == 0
    finally:
        srv.shutdown()
