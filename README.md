# PolyMicro

**Orderbook microstructure and post-trade execution TCA engine for `5m / 15m` binary CLOB prediction markets.**

PolyMicro replays nanosecond-timestamped Polymarket L2 orderbook streams and public prints on a unified complementary (`1 - p`) price ladder to audit execution quality with zero private keys and zero prescriptive strategy advice:

- **Unfilled Taker Attribution:** Exact volume-conservation split (`|ΔDepth⁻| = Matched Trades + Maker Cancels`) partitioned strictly against client `[send_ts_ms, ack_ts_ms]` timestamps (`CANCELED_BEFORE_SEND`, `TAKEN_BEFORE_SEND`, `CANCELED_IN_FLIGHT`, `TAKEN_IN_FLIGHT`, `NOT_MARKETABLE`).
- **Maker FIFO Queue Bounds:** Three-track remaining queue interval `[Optimistic, Log-Weighted Estimate, Pessimistic]` on aggregated L2 feeds (`QUEUE_NOT_REACHED`).
- **Execution Friction & Post-Trade Markout:** Prevailing quoted spread, L1 Order Book Imbalance (`OBI`), volume-weighted `Microprice` skew, dynamic `p*(1-p)` fee drag, and signed mid-price drift at `+100ms`, `+500ms`, `+1s`, `+5s`, and `+30s`.
- **Single-Engine Architecture:** Both the offline streaming CLI (`polymicro analyze`) and the interactive Web Inspector (`polymicro serve`) invoke the exact same Python `ForensicsEngine`.
- **Minimal Core + Orthogonal Optional Plugins:** `round_meta + poly_deltas + poly_trades` run 100% standalone. Cross-venue millisecond BBO (`cex_ticks_ms`) and final-window settlement reference ticks (`settlement_ticks_1s`) are strictly optional and silently hidden when omitted.

---

## Quickstart (10 Seconds with Built-In Real Samples)

Requires Python `3.11+`. The `examples/` directory ships with two contiguous `BTC 5m` orderbook tapes (`btc-updown-5m-1798425300` and `btc-updown-5m-1798425600`, `0` sequence gaps) and sample order logs.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install '.[web,test]'

# 1. Run full test suite
pytest -q

# 2. Launch local interactive Web Inspector (auto-loads examples/tapes)
polymicro serve --port 18920

# 3. Generate a self-contained offline bilingual HTML or Parquet report over built-in samples
polymicro analyze \
  --orders examples/orders_taker.csv \
  --tape-dir examples/tapes \
  --out report.html

# 4. Private Local Execution against Live / Recent Rounds (Your orders NEVER leave your machine!)
export POLYMICRO_TAPE_URL="https://tca.velotickdata.com"
export POLYMICRO_API_KEY="pm_trial_..."
polymicro analyze \
  --orders my_private_orders.csv \
  --out report.html
```

Open `http://127.0.0.1:18920` in your browser (or visit **[https://tca.velotickdata.com](https://tca.velotickdata.com)**) to diagnose single orders or batches, switch between `中文 | EN`, and toggle `CEX Feed` vs. pure CLOB core. When running `polymicro analyze` or `polymicro serve` locally with `POLYMICRO_TAPE_URL` and `POLYMICRO_API_KEY`, only the public 5m/15m market `slug` is fetched and cached under `~/.cache/polymicro/tapes/` — your order timestamps, prices, and sizes never leave your computer.

For the complete white-box mathematical formulas, MECE `outcome_code` state machine, and CLI / REST API response field dictionary, see **[docs/FIELD_REFERENCE.md](docs/FIELD_REFERENCE.md)**.

---

## Importing Your Own Local Data (Parquet Schema Contract)

PolyMicro intentionally focuses on **deterministic replay and TCA math** rather than bundling exchange crawlers or ETL pipelines. Convert your own recordings into one directory per round (`<tape_dir>/<slug>/`) following the Parquet schemas below.

### 1. `round_meta.parquet` (Required · Exactly 1 Row)

| Column | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `slug` | `string` | Yes | Market slug matching `<coin>-updown-<5m\|15m>-<open_unix_s>` (e.g. `btc-updown-5m-1798425600`). |
| `condition_id` | `string` | Yes | Non-empty market condition identifier. |
| `coin` | `string` | Yes | Uppercase asset ticker matching slug prefix (`BTC`, `ETH`, `SOL`, ...). |
| `period` | `string` | Yes | `"5m"` or `"15m"`. |
| `open_ts_ms` | `int64` | Yes | Round open timestamp in Unix milliseconds (`open_unix_s * 1000`). |
| `close_ts_ms` | `int64` | Yes | Round close timestamp in Unix milliseconds (`open_ts_ms + 300_000` or `900_000`). |
| `token_up_id` | `string` | Yes | CLOB asset ID for the `UP` outcome token. |
| `token_down_id` | `string` | Yes | CLOB asset ID for the `DOWN` outcome token (`!= token_up_id`). |
| `fee_rate_bps` | `int64` | Yes | Base taker fee rate in basis points (e.g. `500` for `rate=0.05`). |
| `fee_exponent` | `int64` | Yes | Dynamic fee exponent (`>= 0`, e.g. `1` for `rate * p * (1 - p)`). |
| `initial_tick_size` | `float64` | Yes | Starting price tick size at round open (`0.01` or `0.001`). |
| `settlement_outcome` | `int64` | Optional | `1` if `UP` won, `0` if `DOWN` won, `null` if unsettled. |
| `settlement_anchor_price` | `float64` | Optional | Opening strike / benchmark price (`> 0`), used only if `settlement_ticks_1s` is supplied. |
| `settlement_window_s` | `int64` | Optional | Final settlement averaging window in seconds (default `60`). |

### 2. `poly_deltas.parquet` (Required · Native Book Dependency Order)

| Column | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `event_type` | `string` | Yes | `"SNAPSHOT"`, `"DELTA"`, `"BBO"`, or `"TICK_CHANGE"`. |
| `exchange_ts_ms` | `int64` | Yes | Exchange event timestamp in Unix milliseconds. |
| `recv_ts_ns` | `int64` | Yes | Collector receipt timestamp in Unix nanoseconds. |
| `token_side` | `string` | Yes | `"UP"` or `"DOWN"`. |
| `epoch` | `string` | SNAPSHOT/DELTA | Sequence epoch identifier from CLOB stream. |
| `seq` | `int64` | SNAPSHOT/DELTA | Contiguous integer sequence number within `epoch`. |
| `side` | `string` | DELTA | `"BUY"` / `"BID"` or `"SELL"` / `"ASK"`. |
| `price` | `float64` | DELTA | Price level in `(0, 1)`. |
| `prev_size` | `float64` | DELTA (opt) | Previous resting share size at level (verified against live book; conflicts counted in quality). |
| `new_size` | `float64` | DELTA | Updated resting share size at level (`>= 0`). |
| `bid_prices` / `bid_sizes` | `list<float64>` | SNAPSHOT | Full resting bid ladder prices and share sizes. |
| `ask_prices` / `ask_sizes` | `list<float64>` | SNAPSHOT | Full resting ask ladder prices and share sizes. |
| `best_bid` / `best_ask` | `float64` | Optional | Top-of-book quote prices in `(0, 1)`. |
| `bid_sz_1` / `ask_sz_1` | `float64` | Optional | Top-of-book resting sizes (inferred from ladder when omitted on complete snapshots). |
| `tick_size` | `float64` | TICK_CHANGE | Updated minimum price increment (e.g. `0.001`). |
| `gap_reset` | `bool` | Optional | Explicit sequence reset marker (`true` invalidates book until next `SNAPSHOT`). |

### 3. `poly_trades.parquet` (Required · May Contain 0 Rows)

| Column | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `recv_ts_ns` | `int64` | Yes | Collector receipt timestamp in Unix nanoseconds. |
| `exchange_ts_ms` | `int64` | Yes | Exchange match timestamp in Unix milliseconds. |
| `token_side` | `string` | Yes | `"UP"` or `"DOWN"`. |
| `taker_side` | `string` | Yes | Aggressor side (`"BUY"` or `"SELL"`). |
| `price` | `float64` | Yes | Executed trade price in `(0, 1)`. |
| `size` | `float64` | Yes | Executed share quantity (`> 0`). |

### 4. `cex_ticks_ms.parquet` (Optional Plugin · Omit or Disable with `--no-cex`)

| Column | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `venue` | `string` | Yes | `"BN_PERP"`, `"BN_SPOT"`, `"CB_SPOT"`, or `"OKX_SWAP"`. |
| `kind` | `string` | Yes | `"BBO"`, `"BBO_TRADE"`, or `"TRADE"`. |
| `recv_ts_ns` | `int64` | Yes | Monotonic collector receipt timestamp in Unix nanoseconds (ordered per venue). |
| `exchange_ts_ms` | `int64` | Optional | Venue timestamp in Unix milliseconds (`null` leaves wire latency blank). |
| `bid_px` / `ask_px` | `float64` | BBO | Best bid and best ask prices (`0 < bid_px <= ask_px`). |

### 5. `settlement_ticks_1s.parquet` (Optional Plugin · Omit or Disable with `--no-settlement`)

Evaluated **only** for orders occurring inside the final `(close_ts_ms - settlement_window_s * 1000, close_ts_ms]` window. Pre-window orders never emit settlement-window fields or placeholder notices.

| Column | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `ts_s` | `int64` | Yes | Observation Unix second. |
| `recv_ts_ns` | `int64` | Yes | Receipt timestamp in Unix nanoseconds (prevents lookahead). |
| `reference_price` | `float64` | Optional | Underlying spot/index price at `ts_s` (`> 0`). |
| `window_avg_price` | `float64` | Optional | Rolling settlement window average at `ts_s` (`> 0`). |
| `is_carried_forward` | `bool` | Optional | Forward-filled rows (`true`) are skipped automatically. |

---

## Order Log Input Format (`.csv` or `.jsonl`)

Both `polymicro analyze` and the Web UI accept CSV or JSONL with either canonical field names or trader CSV aliases:

```csv
order_id,asset,window,send_ts_ms,ack_ts_ms,type,side,outcome,limit_price,shares,status
ORD-T1,BTC,5m,1798425605816.4,1798425605890.4,TAKER,BUY,UP,0.57,100,KILLED
ORD-T2,BTC,5m,1798425305427.0,1798425305501.0,TAKER,BUY,UP,0.50,120,KILLED
```

- **`order_id` / `attempt_id`**: String identifier (auto-numbered if omitted).
- **`slug`** *(or `asset` + `window`)*: Routes each order to `<coin>-updown-<5m|15m>-<slot>` automatically when `send_ts_ms` falls within `[open_ts_ms, close_ts_ms)`.
- **`type` / `role`**: `TAKER` or `MAKER`.
- **`side`**: `BUY` or `SELL`.
- **`outcome` / `token_side`**: `UP` or `DOWN`.
- **`limit_price`**: Decimal probability in `(0, 1)` aligned to active tick grid (e.g. `0.57`).
- **`shares` / `size`**: Positive share quantity.
- **`status`**: `FILLED`, `KILLED`, `UNFILLED` (or `CANCELED`), `REJECTED`.
- **`ack_ts_ms`**: Optional exchange acknowledgement / fill receipt timestamp in Unix ms (`>= send_ts_ms`).

---

## License

Licensed under the **Elastic License 2.0 (ELv2)** — see [LICENSE](LICENSE).
You may freely view, modify, and run PolyMicro locally or internally for your own research and trading diagnostics. Providing PolyMicro to third parties as a hosted or managed SaaS / commercial data service is prohibited under ELv2.
