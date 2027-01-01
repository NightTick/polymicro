# PolyMicro

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-3776ab.svg)](pyproject.toml)
[![License: ELv2](https://img.shields.io/badge/license-ELv2-475569.svg)](LICENSE)
[![Web Inspector](https://img.shields.io/badge/web-tca.velotickdata.com-0f766e.svg)](https://tca.velotickdata.com)

**English** | [简体中文](README.zh-CN.md) · [API & Schema Docs](docs/FIELD_REFERENCE.md) · [Online Inspector](https://tca.velotickdata.com)

`PolyMicro` is an offline post-trade execution analyzer for Polymarket 5-minute and 15-minute binary CLOB markets, available as a Python library, command-line tool (`polymicro analyze`), and local web inspector (`polymicro serve`).

Exchange order receipts only report final states such as `FILLED` or `KILLED`, leaving out whether vanished liquidity was pulled by a market maker or swept by a competing taker, or how much size remained ahead in a resting FIFO queue. `PolyMicro` replays millisecond L2 book updates and public prints against exported order logs to reconstruct each order's exact book state, queue bounds, fee drag, and post-order price drift.

![PolyMicro Web Inspector](assets/web-inspector-en.png)

## Features

- **Unfilled taker attribution**: Separates maker cancellations from competing taker sweeps across pre-send (`CANCELED_BEFORE_SEND`, `TAKEN_BEFORE_SEND`), in-flight (`CANCELED_IN_FLIGHT`, `TAKEN_IN_FLIGHT`), and unmarketable limits (`NOT_MARKETABLE`).
- **Maker FIFO queue bounds**: Tracks optimistic, log-weighted, and pessimistic remaining ahead-depth intervals (`QUEUE_NOT_REACHED`) on aggregated L2 feeds.
- **Spread friction, dynamic fees, and markout**: Computes prevailing quoted spread, volume-weighted microprice skew, exact `p * (1 - p)` per-share taker fees, and mid-price drift from +100 ms to +30 s.
- **Optional cross-venue CEX lead-lag**: Aligns millisecond Binance, Coinbase, and OKX top-of-book ticks to check whether an external move of at least 3.5 bps preceded the cancel or fill within 300 ms.
- **Single deterministic engine**: CLI batch reports, the local Web UI, and the Python API all invoke the same `ForensicsEngine` with zero private keys and zero strategy modifications.

## Installation & Quickstart

### Install

```bash
git clone https://github.com/NightTick/polymicro.git
cd polymicro
python3 -m venv .venv && source .venv/bin/activate
python -m pip install '.[web,test]'
```

### Command Line & Local Web UI

Two contiguous zero-gap BTC 5-minute tapes (`btc-updown-5m-1798425300` and `btc-updown-5m-1798425600`) and sample order logs ship under `examples/`:

```bash
# Generate a self-contained offline HTML or Parquet report from built-in tapes
polymicro analyze \
  --orders examples/orders_taker.csv \
  --tape-dir examples/tapes \
  --out report.html

# Start the local interactive Web UI & REST server on http://127.0.0.1:18920
polymicro serve --port 18920

# Run locally against recent live rounds (only public slugs are cached; order files stay local)
export POLYMICRO_TAPE_URL="https://tca.velotickdata.com"
export POLYMICRO_API_KEY="pm_trial_..."
polymicro analyze --orders my_orders.csv --out report.html
```

### Execution & Data Modes

- **Offline local Parquet tapes (`--tape-dir`)**: Run reproducible offline diagnostics on the built-in `examples/tapes/` fixtures or self-recorded Polymarket L2 and CEX Parquet directories with zero network calls.
- **Local CLI + remote round tape cache (`POLYMICRO_TAPE_URL` + `POLYMICRO_API_KEY`)**: Pull public market round tapes on demand into `~/.cache/polymicro/tapes/` so you can analyze live rounds without running a 24/7 London Polymarket L2 and 4-CEX WebSocket recorder. Your private `orders.csv` or `.jsonl` file stays on local disk and is never uploaded.
- **Interactive Web Inspector (`polymicro serve` or [tca.velotickdata.com](https://tca.velotickdata.com))**: Start the single-order waterfall and queue inspector locally on `http://127.0.0.1:18920` over `--tape-dir` or `POLYMICRO_TAPE_URL`, or inspect rounds directly in the browser at [tca.velotickdata.com](https://tca.velotickdata.com).

### Python API

Evaluating two real `KILLED` taker attempts from `btc-updown-5m-1798425300` (~74 ms round-trip ack):

```python
from polymicro import ForensicsEngine, parse_attempt
from polymicro.io import LocalParquetAdapter

port = LocalParquetAdapter("examples/tapes")
engine = ForensicsEngine(port.load("btc-updown-5m-1798425300"))

orders = [
    {
        "attempt_id": "ORD-T2",
        "role": "TAKER",
        "side": "BUY",
        "token_side": "UP",
        "limit_price": 0.50,
        "size": 120,
        "status": "KILLED",
        "send_ts_ms": 1798425305427.0,
        "ack_ts_ms": 1798425305501.0,
    },
    {
        "attempt_id": "ORD-T3",
        "role": "TAKER",
        "side": "BUY",
        "token_side": "UP",
        "limit_price": 0.41,
        "size": 50,
        "status": "KILLED",
        "send_ts_ms": 1798425319650.0,
        "ack_ts_ms": 1798425319725.0,
    },
]

for raw in orders:
    v = engine.evaluate(parse_attempt(raw))
    print(
        f"[{v.attempt_id}] {v.outcome_code}: depth_at_send={v.book_depth_at_send} sh, "
        f"dt={v.delta_vs_send_ms:+.2f} ms, cancel={v.vanished_cancel_shares} sh, "
        f"trade={v.vanished_trade_shares} sh, +5s_markout={v.markout_5s_c:+.1f}c"
    )
```

```text
[ORD-T2] CANCELED_IN_FLIGHT: depth_at_send=439.16 sh, dt=+18.41 ms, cancel=299.91 sh, trade=0.0 sh, +5s_markout=-5.0c
[ORD-T3] TAKEN_IN_FLIGHT: depth_at_send=60.0 sh, dt=+14.76 ms, cancel=5.0 sh, trade=55.0 sh, +5s_markout=-0.5c
```

## How It Works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/hero-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/hero-light.svg">
  <img alt="Millisecond replay mechanics: in-flight maker cancel, competing taker sweep, and three-track Maker FIFO queue bounds" src="assets/hero-light.svg" width="100%">
</picture>

1. **Unified binary ladder (`p_UP + p_DOWN = 1`)**: Buying `DOWN` at `q` matches against selling `UP` at `1 - q`. Both token streams are projected onto one 0.01-cent integer `UP` grid and deduplicated by `(epoch, seq)` so mirrored broadcasts never double-count trades or cancels.
2. **Sequence order vs. receipt clock**: Book state advances strictly in native `(epoch, seq)` dependency order while client visibility is gated by collector receipt timestamp `recv_ts_ns`. Sequence gaps (`gap_reset`) invalidate the book until the next full `SNAPSHOT` and mark overlapping orders `UNKNOWN`.
3. **Volume conservation on depth drops**: Every negative L2 size change equals matched public trades plus maker cancellations. Each public print at the same unified price and side is consumed at most once within a -35 ms to +85 ms receipt jitter window; unmatched reductions are deterministic maker cancels.
4. **Direct client window split**: Contains zero hardcoded exchange hold constants, comparing the exact millisecond `depletion_ts_ms` when fillable depth fell below order size directly against `[send_ts_ms, ack_ts_ms]`.

## Requirements & Data Format

- **Runtime**: Python 3.11 or newer. Core replay and CLI require only `pyarrow>=17`; `polymicro[web]` adds `fastapi` and `uvicorn` for the local browser UI.
- **Privacy & non-intrusion**: Operates offline on exported `.csv` or `.jsonl` order logs without private keys, API secrets, or wallet addresses.
- **Order log columns**: Supports either explicit `slug` or `asset` + `window` auto-routing:

```csv
order_id,asset,window,send_ts_ms,ack_ts_ms,type,side,outcome,limit_price,shares,status
ORD-T1,BTC,5m,1798425605816.4,1798425605890.4,TAKER,BUY,UP,0.57,100,KILLED
ORD-T2,BTC,5m,1798425305427.0,1798425305501.0,TAKER,BUY,UP,0.50,120,KILLED
```

- **Local market tape layout (`<tape_dir>/<slug>/`)**: Three core Parquet tables run standalone; external CEX ticks and final-window settlement ticks are optional plugins (`--no-cex`, `--no-settlement`):

| File | Required | Ordering Invariant | Contents |
|---|---|---|---|
| `round_meta.parquet` | Yes (1 row) | `slug` | Open/close bounds, token IDs, fee schedule, initial tick size, settlement outcome |
| `poly_deltas.parquet` | Yes | Native `(epoch, seq)` order | L2 `SNAPSHOT`, `DELTA`, `BBO`, and `TICK_CHANGE` events with `recv_ts_ns` |
| `poly_trades.parquet` | Yes (0+ rows) | `recv_ts_ns` ascending | Public executed trades used for volume-conservation matching |
| `cex_ticks_ms.parquet` | Optional | Per-venue `recv_ts_ns` ascending | Millisecond BBO ticks (`BN_PERP`, `BN_SPOT`, `CB_SPOT`, `OKX_SWAP`) |
| `settlement_ticks_1s.parquet` | Optional | `ts_s` ascending | Final settlement window 1-second reference and rolling average ticks |

Full column-by-column Parquet schemas, formulas, `outcome_code` rules, and JSON output fields are documented in [docs/FIELD_REFERENCE.md](docs/FIELD_REFERENCE.md).

## License

Licensed under the [Elastic License 2.0 (ELv2)](LICENSE). Source code is free to read, modify, and run locally or internally for research and trading diagnostics; offering PolyMicro to third parties as a hosted SaaS or commercial data service is not permitted.
