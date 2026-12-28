# PolyMicro 开发者文档与接口字段参考

本文档说明 `polymicro` 执行微观归因引擎（`ForensicsEngine`）的系统架构、确定性数学计算模型、CLI 与 HTTP 接口调用方式，以及输入参数、响应对象、归因状态码与本地 Parquet 行情表的完整字段定义。

---

## 概述与架构边界

`polymicro` 面向 5 分钟与 15 分钟二元预测市场（Polymarket CLOB），基于纳秒级接收时钟（`recv_ts_ns`）回放公开 L2 增量订单簿与逐笔成交，对客户端订单执行结果做离线交易成本与微观归因分析。

- **单一计算内核**：命令行批处理（`polymicro analyze`）与本地交互服务（`polymicro serve`）调用同一个 Python `ForensicsEngine`，输出结构与数值 100% 一致。
- **最小必选核与可选插件正交**：仅需 `round_meta`、`poly_deltas`、`poly_trades` 三张基础表即可独立完成全部订单簿归因；跨所毫秒级最优报价（`cex_ticks_ms`）与结算窗口逐秒基准流（`settlement_ticks_1s`）均为可选插件，未提供或关闭时自动隐藏对应字段。
- **客观观测边界**：全程免私钥、免钱包地址、零硬编码平台延迟常数，仅输出确定性账本观测指标与三轨队列区间，不生成任何主观策略修改建议。

---

## 快速接入 (CLI & HTTP API)

### 命令行批处理 (`polymicro analyze`)

支持流式扫描多场次订单文件（`.csv` 或 `.jsonl`），生成自包含离线 HTML 报表或 Zstd 压缩 Parquet 明细：

```bash
# 生成离线中英双语 HTML 报告
polymicro analyze \
  --orders examples/orders_taker.csv \
  --tape-dir examples/tapes \
  --out report.html

# 仅使用纯 CLOB 核心表（关闭跨所与结算参考插件），输出结构化 Parquet
polymicro analyze \
  --orders examples/orders_taker.csv \
  --tape-dir examples/tapes \
  --no-cex \
  --no-settlement \
  --out report.parquet
```

### 本地 HTTP 诊断接口 (`POST /api/v1/analyze`)

启动本地服务 `polymicro serve --port 18920 --tape-dir examples/tapes` 后，可通过标准 JSON 请求提交单笔或批量订单：

```bash
curl -sS -X POST http://127.0.0.1:18920/api/v1/analyze \
  -H "Content-Type: application/json" \
  -d '{
    "include_cex": true,
    "include_settlement": true,
    "orders": [
      {
        "order_id": "ORD-T1",
        "asset": "BTC",
        "window": "5m",
        "send_ts_ms": 1798425605816.4,
        "ack_ts_ms": 1798425605890.4,
        "type": "TAKER",
        "side": "BUY",
        "outcome": "UP",
        "limit_price": 0.57,
        "shares": 100,
        "status": "KILLED"
      }
    ]
  }'
```

---

## 核心计算模型

### 二元互补账本统一映射 (`1 - p` Mirror Book)

二元预测市场中 `UP` 与 `DOWN` 合约共享同一撮合流动性池（`p_UP + p_DOWN = 1.0`）：

```text
BUY  DOWN @ q  <=>  SELL UP @ (1 - q)
SELL DOWN @ q  <=>  BUY  UP @ (1 - q)
```

回放器将双侧全量快照（`SNAPSHOT`）与增量帧（`DELTA`）按 `1e-4` 整数价格刻度统一投影至 `UP` 账本阶梯，并按 `(epoch, seq, level, prev_size, new_size)` 对同源镜像广播做单次去重，避免双侧消息将同一笔撤单或成交重复计入。遇到 `epoch` 切换或 `seq` 断号时立即进入断序保护，直至下一帧完整 `SNAPSHOT` 重建账本。

### 消失深度水量守恒核销 (Volume Conservation)

当统一账本某一价位发生挂单量减少 `delta_depth_neg = max(0, prev_size - new_size) > 0` 时，满足严格水量守恒恒等式：

```text
delta_depth_neg = V_trade + V_cancel
```

由于公开 CLOB WebSocket 的盘口增量（`price_change`）与逐笔成交（`last_trade_price`）分属独立消息帧，采集端接收时间存在毫秒级抖动。引擎采用单次消耗预算匹配器（`TradeMatcher`）：每笔同方向、同统一价位的公开成交仅允许在 `recv_ts_ns` 的 `[-35 ms, +85 ms]` 窗口内核销一次（计入 `V_trade`），未被真实成交核销的剩余减少量即为确定性做市商撤单量 `V_cancel`。

### 客户端时序窗口切分 (Pre-Send vs. In-Flight)

引擎不硬编码任何平台吃单停留常数，严格以订单自身的客户端时间轴 `[send_ts_ms, ack_ts_ms]` 为标尺。记 `depletion_ts_ms` 为限价内累计可成交对手深度跌破委托数量 `size` 的精确时刻：

```text
delta_vs_send_ms = depletion_ts_ms - send_ts_ms
```

- **发单前消失（`-1000 ms <= delta_vs_send_ms <= 0 ms`）**：客户端发出请求前目标深度已不足，按消失帧主导成因归入 `CANCELED_BEFORE_SEND` 或 `TAKEN_BEFORE_SEND`。
- **在途期间消失（`0 ms < delta_vs_send_ms <= ack_ts_ms - send_ts_ms`）**：`send_ts_ms` 时刻限价内深度 `>= size`，在网络传输或撮合等待期间跌破 `size`，按主导成因归入 `CANCELED_IN_FLIGHT` 或 `TAKEN_IN_FLIGHT`。
- **委托价未达对手盘（`NOT_MARKETABLE`）**：`send_ts_ms` 时刻限价内可成交深度为 `0.0`，且此前 `1000 ms` 内无该限价档位的深度消失事件。

### 聚合 L2 三轨 FIFO 排队区间 (Three-Track Queue Bounds)

公开聚合 L2 行情不区分单笔撤单发生在队首还是队尾。对入队时刻同价位已有前排深度 `Q_0 = book_depth_at_send` 的被动挂单（`MAKER`），引擎在驻留窗口 `(send_ts_ms, ack_ts_ms]` 内同步维护三条剩余前排股数轨迹 `[Q_opt, Q_est, Q_pes]`：

- **同价新增挂单（`ADD`）**：按时间优先原则排在当前订单之后（`Q_behind += sz`）。
- **同价真实成交（`TRADE`）**：从队首消耗，三条轨迹同步扣减 `max(0, Q - sz)`。
- **同价撤单（`CANCEL`）**：
  - `Q_opt`（乐观下界）：假设撤单全部位于前排，`Q_opt = max(0, Q_opt - sz)`；
  - `Q_pes`（悲观上界）：假设撤单优先发生在后排 `Q_behind`，仅超出后排部分扣减前排；
  - `Q_est`（对数加权期望）：按前后排挂单厚度的对数权重分配前排撤单量：

```text
w_front  = ln(1 + Q_est) / (ln(1 + Q_est) + 1.25 * ln(1 + Q_behind))
dQ_front = min(Q_est, max(sz - Q_behind, sz * w_front))
```

### 报价摩擦、动态手续费与多周期 Markout

设参考时刻（已成交单锚定 `ack_ts_ms`，未成交单锚定 `send_ts_ms`）统一 `UP` 账本一档买价与买量为 `(B, Q_b)`，一档卖价与卖量为 `(A, Q_a)`，统一 `UP` 委托限价为 `P_up`，持仓方向符号 `d` 取 `+1`（做多 `UP`）或 `-1`（做多 `DOWN`）：

```text
quoted_spread_c           = A - B
mid_price_c               = 0.5 * (A + B)
obi_l1                    = (Q_b - Q_a) / (Q_b + Q_a)
microprice_c              = (B * Q_a + A * Q_b) / (Q_b + Q_a)
effective_spread_vs_mid_c = (P_up - mid_price_c) * d
effective_edge_vs_micro_c = (microprice_c - P_up) * d
dynamic_fee_per_share_c   = 0                                                    (role == MAKER)
dynamic_fee_per_share_c   = 100 * (fee_rate_bps / 10000) * (p * (1 - p))^exp     (role == TAKER)
markout_h_c               = d * (Mid_UP(event_ts + h) - Mid_UP(event_ts)) * 100  (h in 100ms..30s)
```

---

## 接口与数据字典

### 订单输入参数 (`orders[]` / CSV / JSONL)

HTTP 接口 `orders[]` 数组元素与本地 `.csv` / `.jsonl` 文件共用同一套输入字段（兼容常用别名）：

| 参数名称 | 类型 | 必填 | 示例值 | 描述 |
| :--- | :--- | :--- | :--- | :--- |
| `order_id` | `string` | 可选 | `"ORD-T1"` | 订单唯一标识（兼容别名 `attempt_id`）；缺省时按序号生成 `ORD-1..N`。 |
| `slug` | `string` | 条件必填 | `"btc-updown-5m-1798425600"` | 目标市场分片标识。未提供 `slug` 时必须提供 `asset` + `window`。 |
| `asset` | `string` | 条件必填 | `"BTC"` | 标的资产代码（如 `BTC`、`ETH`、`SOL`），配合 `window` 与 `send_ts_ms` 自动推导 `slug`。 |
| `window` | `string` | 条件必填 | `"5m"` | 市场周期，支持 `"5m"` 或 `"15m"`。 |
| `send_ts_ms` | `float64` | 必填 | `1798425605816.4` | 客户端发出订单的 Unix 毫秒时间戳，须落在目标场次 `[open_ts_ms, close_ts_ms)` 内。 |
| `ack_ts_ms` | `float64` | 可选 | `1798425605890.4` | 客户端收到交易所成交/撤单确认的 Unix 毫秒时间戳（须 `>= send_ts_ms`）。 |
| `type` | `string` | 必填 | `"TAKER"` | 订单执行角色（兼容别名 `role`），取值 `"TAKER"` 或 `"MAKER"`。 |
| `side` | `string` | 必填 | `"BUY"` | 买卖方向，取值 `"BUY"` 或 `"SELL"`。 |
| `outcome` | `string` | 必填 | `"UP"` | 目标二元合约方向（兼容别名 `token_side`），取值 `"UP"` 或 `"DOWN"`。 |
| `limit_price` | `float64` | 必填 | `0.57` | 美元制委托限价，取值区间 `(0, 1)` 且须对齐当前生效 `tick_size`。 |
| `shares` | `float64` | 必填 | `100` | 委托合约股数（兼容别名 `size`），须 `> 0`。 |
| `status` | `string` | 必填 | `"KILLED"` | 客户端记录的最终订单状态：`"FILLED"`、`"KILLED"`、`"UNFILLED"`（兼容 `"CANCELED"`）、`"REJECTED"`。 |
| `filled_size` | `float64` | 可选 | `100` | 实际成交股数；`status == "FILLED"` 且未传时默认等于 `shares`。 |

### 归因状态码 (`outcome_code`)

引擎严格区分客户端输入的订单状态（`status`）与回放推导出的物理归因码（`outcome_code`）。`outcome_code` 采用互斥完备（MECE）的 `9` 个枚举值，不包含任何人为设定的涨跌价格阈值：

| 状态码 (`outcome_code`) | 适用角色 | 判定条件与物理含义 |
| :--- | :--- | :--- |
| `FILLED` | `TAKER` / `MAKER` | 输入 `status == "FILLED"`。成交后的顺向/逆向价格漂移由连续指标 `markout_100ms_c .. markout_30s_c` 定量给出。 |
| `CANCELED_BEFORE_SEND` | `TAKER` | 未成交吃单在发单前 `[-1000ms, 0ms]` 内限价可成交深度已跌破 `size`，且触发帧中 `vanished_cancel_shares >= vanished_trade_shares`。 |
| `TAKEN_BEFORE_SEND` | `TAKER` | 未成交吃单在发单前 `[-1000ms, 0ms]` 内限价可成交深度已跌破 `size`，且触发帧中 `vanished_trade_shares > vanished_cancel_shares`。 |
| `CANCELED_IN_FLIGHT` | `TAKER` | `send_ts_ms` 时刻限价内深度 `>= size`，在 `(0ms, ack_ts_ms]` 在途窗口内跌破 `size`，且 `vanished_cancel_shares >= vanished_trade_shares`。 |
| `TAKEN_IN_FLIGHT` | `TAKER` | `send_ts_ms` 时刻限价内深度 `>= size`，在 `(0ms, ack_ts_ms]` 在途窗口内跌破 `size`，且 `vanished_trade_shares > vanished_cancel_shares`。 |
| `NOT_MARKETABLE` | `TAKER` | `send_ts_ms` 时刻限价内可成交深度为 `0.0`，且此前 `1000ms` 内无深度消失事件（委托限价未触及对手盘最优报价）。 |
| `QUEUE_NOT_REACHED` | `MAKER` | 未成交被动挂单在 `(send_ts_ms, ack_ts_ms]` 驻留期间未排到 FIFO 队首完成撮合。 |
| `REJECTED` | 任意 | 输入 `status == "REJECTED"`（柜台或参数拒单，不计入聚合统计矩阵分母）。 |
| `UNKNOWN` | 任意 | 订单窗口跨越盘口断序重置区间（`gap_reset`），或公开聚合 L2 帧内缺少边界跨越证据。 |

### 单笔诊断对象 (`OrderMicrostructureVerdict`)

`POST /api/v1/analyze` 响应中的 `verdicts[]` 元素与 CLI `report.parquet`（`section = "order"`）结构完全一致：

| 字段名称 | 类型 | 可空 | 示例值 | 描述 |
| :--- | :--- | :--- | :--- | :--- |
| `slug` | `string` | 否 | `"btc-updown-5m-1798425600"` | 匹配的市场分片标识。 |
| `attempt_id` | `string` | 否 | `"ORD-T1"` | 订单唯一标识。 |
| `role` | `string` | 否 | `"TAKER"` | 订单角色：`"TAKER"` 或 `"MAKER"`。 |
| `token_side` | `string` | 否 | `"UP"` | 合约方向：`"UP"` 或 `"DOWN"`。 |
| `side` | `string` | 否 | `"BUY"` | 买卖方向：`"BUY"` 或 `"SELL"`。 |
| `limit_price` | `float64` | 否 | `0.57` | 原始美元制委托限价 `(0, 1)`。 |
| `size` | `float64` | 否 | `100.0` | 委托合约股数。 |
| `filled_size` | `float64` | 是 | `null` | 实际成交股数；未成交单为 `null`。 |
| `status` | `string` | 否 | `"KILLED"` | 输入订单执行状态：`FILLED`、`KILLED`、`UNFILLED`、`REJECTED`。 |
| `send_ts_ms` | `float64` | 否 | `1798425605816.4` | 客户端发单 Unix 毫秒时间戳。 |
| `ack_ts_ms` | `float64` | 是 | `1798425605890.4` | 客户端回执 Unix 毫秒时间戳。 |
| `outcome_code` | `string` | 否 | `"CANCELED_BEFORE_SEND"` | 单一 MECE 物理归因状态码。 |
| `certainty_grade` | `string` | 是 | `"DETERMINISTIC"` | 证据确定度等级：`DETERMINISTIC`（确定性核销）或 `QUEUE_INTERVAL`（聚合 L2 三轨队列区间）。 |
| `gap_affected` | `boolean` | 否 | `false` | 订单观测/在途窗口是否跨越了未恢复的 L2 序号断层（用于将录制断号导致的 `UNKNOWN` 与完整盘口下的客户端时钟偏移分离）。 |
| `book_depth_at_send` | `float64` | 是 | `0.0` | `send_ts_ms` 时刻限价内可成交对手深度（`TAKER`）或同价位前排挂单深度（`MAKER`），单位 `shares`。 |
| `depletion_ts_ms` | `float64` | 是 | `1798425605794.83` | 限价内可成交深度跌破 `size` 的精确接收毫秒时间戳（仅消失类未成交吃单非空）。 |
| `delta_vs_send_ms` | `float64` | 是 | `-21.57` | `depletion_ts_ms - send_ts_ms`（单位 `ms`；负数表示发单前已消失，正数表示在途消失）。 |
| `vanished_cancel_shares` | `float64` | 是 | `160.0` | 消失事件中做市商主动撤单减少的股数。 |
| `vanished_trade_shares` | `float64` | 是 | `0.0` | 消失事件 `[-35ms, +85ms]` 内被公开逐笔成交单次核销的股数。 |
| `cancel_share_pct` | `float64` | 是 | `100.0` | 消失深度中的撤单占比 `100 * cancel / (cancel + trade)`。 |
| `queue_ahead_bounds` | `float64[3]` | 是 | `[120.0, 295.4, 410.0]` | `MAKER` 挂单结束时刻剩余前排股数三轨估算 `[Q_opt, Q_est, Q_pes]`。 |
| `volume_traded_at_price_while_resting` | `float64` | 是 | `85.0` | `MAKER` 在 `(send_ts_ms, ack_ts_ms]` 驻留窗口内同价位累计公开成交股数。 |
| `tick_size` | `float64` | 是 | `0.01` | `send_ts_ms` 时刻生效的最小报价步长（`0.01` 或 `0.001`）。 |
| `l1_bid_c` / `l1_ask_c` | `float64` | 是 | `57.0` / `59.0` | 参考时刻（成交单取 `ack_ts_ms`，未成交单取 `send_ts_ms`）统一 `UP` 账本最优买一/卖一价（美分 `¢`）。 |
| `l1_bid_shares` / `l1_ask_shares` | `float64` | 是 | `1075.0` / `421.0` | 与 `l1_bid_c / l1_ask_c` 同源时刻的统一 `UP` 最优买一/卖一挂单股数。 |
| `friction.quoted_spread_c` | `float64` | 是 | `2.0` | 同源参考时刻报价点差 `l1_ask_c - l1_bid_c`（美分 `¢`）。 |
| `friction.mid_price_c` | `float64` | 是 | `58.0` | 同源参考时刻统一 `UP` 算术中间价 `0.5 * (l1_bid_c + l1_ask_c)`（美分 `¢`）。 |
| `friction.microprice_c` | `float64` | 是 | `58.4372` | 同源参考时刻挂单量反比加权公允价（美分 `¢`）。 |
| `friction.obi_l1` | `float64` | 是 | `0.4372` | 同源参考时刻一档挂单失衡度 `(Q_b - Q_a) / (Q_b + Q_a)`，取值 `[-1, 1]`。 |
| `friction.effective_spread_vs_mid_c` | `float64` | 是 | `-1.0` | 委托限价相对于算术中间价的有效点差成本（美分 `¢`）。 |
| `friction.effective_edge_vs_micro_c` | `float64` | 是 | `1.4372` | 委托限价相对于 `Microprice` 的瞬时价格优势（美分 `¢`，正值表示优于加权公允价）。 |
| `fee_rate_bps` / `fee_exponent` | `int64` | 是 | `500` / `1` | 场次基础费率（基点）与动态费率指数参数。 |
| `dynamic_fee_per_share_c` | `float64` | 是 | `1.2255` | 该委托限价对应的每股动态吃单手续费（美分 `¢`；`MAKER` 恒为 `0.0`）。 |
| `offset_depth_shares` | `object` | 否 | `{"-1": 0, "0": 0, "1": 0, "2": 421}` | `TAKER` 在 `send_ts_ms` 若将限价偏移 `{-2, -1, 0, +1, +2}` 个 tick 时的瞬时可见可成交股数。 |
| `event_ts_ms` / `event_basis` | `float64/str` | 是 | `1798425605794.83` / `"DEPLETION"` | Markout 起算时间戳与基准（成交单为 `ACK`，消失单为 `DEPLETION`，其余为 `SEND`）。 |
| `mid_at_event_c` | `float64` | 是 | `56.5` | `event_ts_ms` 时刻目标合约（`UP` 或 `DOWN`）算术中间价（美分 `¢`）。 |
| `volatility_bps` | `float64` | 是 | `42.15` | 发单前 `60s` 逐秒中间价对数收益标准差（基点 `bps`；开盘不足 `60s` 时为 `null`）。 |
| `markout_100ms_c` .. `markout_30s_c` | `float64` | 是 | `3.0` / `5.0` / `-3.0` / `23.0` | 自 `event_ts_ms` 起 `+100ms`、`+500ms`、`+1s`、`+5s`、`+30s` 沿持仓方向的中间价变化（美分 `¢`）。 |
| `directional_win` | `boolean` | 是 | `true` | 订单意图持仓方向是否与该场次最终结算结果一致。 |
| `settlement_pnl_per_share_gross_c` | `float64` | 是 | `null` | 持有至结算的每股实现毛盈亏（美分 `¢`）；**仅 `status == "FILLED"` 且已结算时计算**，未成交单恒为 `null`。 |
| `settlement_pnl_per_share_net_c` | `float64` | 是 | `null` | 扣除 `dynamic_fee_per_share_c` 后的每股实现净盈亏（美分 `¢`）；未成交单恒为 `null`。 |
| `primary_cex_impulse` | `object` | 是 | `{"venue": "BN_PERP", "jump_bps": -0.88}` | 可选插件：`event_ts_ms` 前 `300ms` 内最早触发跳变的外盘快照（含 `venue`、`jump_bps`、`lead_before_ref_ms`、`confidence`）。 |
| `timeline` | `array<object>` | 否 | `[{"offset_ms": -21.57, "kind": "BOOK_DEPLETION"}]` | 以 `send_ts_ms` 为 `0.0 ms` 原点的局部毫秒级关键事件序列。 |

#### 诊断响应 JSON 示例

```json
{
  "slug": "btc-updown-5m-1798425600",
  "attempt_id": "ORD-T1",
  "role": "TAKER",
  "token_side": "UP",
  "side": "BUY",
  "limit_price": 0.57,
  "size": 100.0,
  "filled_size": null,
  "status": "KILLED",
  "send_ts_ms": 1798425605816.4,
  "ack_ts_ms": 1798425605890.4,
  "outcome_code": "CANCELED_BEFORE_SEND",
  "certainty_grade": "DETERMINISTIC",
  "book_depth_at_send": 0.0,
  "depletion_ts_ms": 1798425605794.8298,
  "delta_vs_send_ms": -21.57,
  "vanished_cancel_shares": 160.0,
  "vanished_trade_shares": 0.0,
  "cancel_share_pct": 100.0,
  "l1_bid_c": 57.0,
  "l1_ask_c": 59.0,
  "l1_bid_shares": 1075.0,
  "l1_ask_shares": 421.0,
  "friction": {
    "quoted_spread_c": 2.0,
    "mid_price_c": 58.0,
    "microprice_c": 58.4372,
    "obi_l1": 0.4372,
    "effective_spread_vs_mid_c": -1.0,
    "effective_edge_vs_micro_c": 1.4372
  },
  "fee_rate_bps": 500,
  "fee_exponent": 1,
  "dynamic_fee_per_share_c": 1.2255,
  "event_ts_ms": 1798425605794.8298,
  "event_basis": "DEPLETION",
  "mid_at_event_c": 56.5,
  "markout_100ms_c": 3.0,
  "markout_500ms_c": 7.0,
  "markout_1s_c": 5.0,
  "markout_5s_c": -3.0,
  "markout_30s_c": 23.0,
  "directional_win": true,
  "settlement_pnl_per_share_gross_c": null,
  "settlement_pnl_per_share_net_c": null
}
```

### 多维聚合统计矩阵 (`matrices[]`)

批量运行多笔订单时，引擎同步输出 5 张统计矩阵（自动剔除 `REJECTED` 订单）：

| 矩阵标识 (`title`) | 聚合维度 | 核心输出指标与诊断用途 |
| :--- | :--- | :--- |
| `Latency-bucket fill / markout` | `role` x `ack_minus_send_ms` | 统计不同往返延迟分箱下的 `attempts`、`filled`、`fill_rate`，以及已成交订单自 `ACK` 起算的各周期平均 `markout_*_c`。 |
| `Selection · P(Win\|Filled) vs P(Win\|Missed)` | `role` x `group` (`filled` / `missed`) | 对照已成交组与未成交组的最终结算胜率 `p_win`（`wins / settled`），定量衡量条件成交选择偏差。 |
| `UTC hour × volatility · filled markout` | `utc_hour` x `volatility_bps` | 按发单所属 UTC 小时与前 `60s` 实现波动率分箱，统计已成交订单数量与 `+5s` 平均价格漂移 `markout_5s_c`。 |
| `Counterfactual limit offset · visible Taker depth` | `offset_ticks` (`-2..+2`) | 对 `TAKER` 订单评估发单瞬间若将限价调整 `-2` 至 `+2` 个 tick，盘口可见深度 `>= size` 的覆盖率 `coverage_rate` 与平均股数 `mean_depth_shares`。 |
| `Quoted spread × L1 OBI · execution friction & markout` | `spread_band_c` x `obi_band` | 按报价点差区间与一档挂单失衡度（`OBI`）交叉分箱，输出平均 `microprice_c`、`effective_spread_vs_mid_c`、`effective_edge_vs_micro_c`、`dynamic_fee_per_share_c` 与 `markout_5s_c`。 |

### 本地 Parquet 行情存储规范 (`<tape_dir>/<slug>/`)

每个场次对应 `<tape_dir>/<slug>/` 下的一个独立目录，包含 3 张必选核心表与 2 张可选插件表。

#### 1. `round_meta.parquet`（必选 · 单行）

| 列名 | 类型 | 必填 | 说明 |
| :--- | :--- | :--- | :--- |
| `slug` | `string` | 是 | 场次标识，格式为 `<coin>-updown-<5m\|15m>-<open_unix_s>`（如 `btc-updown-5m-1798425600`）。 |
| `condition_id` | `string` | 是 | 非空市场条件标识。 |
| `coin` | `string` | 是 | 大写标的资产代码，与 `slug` 前缀一致（`BTC`、`ETH`、`SOL` 等）。 |
| `period` | `string` | 是 | `"5m"` 或 `"15m"`。 |
| `open_ts_ms` | `int64` | 是 | 场次开盘 Unix 毫秒时间戳（`open_unix_s * 1000`）。 |
| `close_ts_ms` | `int64` | 是 | 场次收盘 Unix 毫秒时间戳（`open_ts_ms + 300_000` 或 `900_000`）。 |
| `token_up_id` | `string` | 是 | `UP` 方向合约资产 ID。 |
| `token_down_id` | `string` | 是 | `DOWN` 方向合约资产 ID（须与 `token_up_id` 不同）。 |
| `fee_rate_bps` | `int64` | 是 | 基础吃单费率基点（例如 `rate=0.05` 记为 `500`）。 |
| `fee_exponent` | `int64` | 是 | 动态费率指数（`>= 0`，例如 `rate * p * (1 - p)` 记为 `1`）。 |
| `initial_tick_size` | `float64` | 是 | 开盘初始最小报价步长（`0.01` 或 `0.001`）。 |
| `settlement_outcome` | `int64` | 可选 | `1` 表示 `UP` 胜出，`0` 表示 `DOWN` 胜出，未结算填 `null`。 |
| `settlement_anchor_price` | `float64` | 可选 | 开盘结算基准锚点价（`> 0`，仅在提供 `settlement_ticks_1s` 时使用）。 |
| `settlement_window_s` | `int64` | 可选 | 尾盘结算均价统计窗口秒数（默认 `60`）。 |

#### 2. `poly_deltas.parquet`（必选 · 原生账本依赖序）

| 列名 | 类型 | 必填 | 说明 |
| :--- | :--- | :--- | :--- |
| `event_type` | `string` | 是 | `"SNAPSHOT"`、`"DELTA"`、`"BBO"` 或 `"TICK_CHANGE"`。 |
| `exchange_ts_ms` | `int64` | 是 | 交易所事件 Unix 毫秒时间戳。 |
| `recv_ts_ns` | `int64` | 是 | 采集端接收 Unix 纳秒时间戳。 |
| `token_side` | `string` | 是 | `"UP"` 或 `"DOWN"`。 |
| `epoch` | `string` | SNAPSHOT/DELTA | CLOB 序号周期标识。 |
| `seq` | `int64` | SNAPSHOT/DELTA | 同一 `epoch` 内连续递增序号。 |
| `side` | `string` | DELTA | `"BUY"` / `"BID"` 或 `"SELL"` / `"ASK"`。 |
| `price` | `float64` | DELTA | 报价档位，取值 `(0, 1)`。 |
| `prev_size` | `float64` | DELTA（可选） | 变更前挂单股数（与内存账本冲突时计入 `conflicts` 质量统计）。 |
| `new_size` | `float64` | DELTA | 变更后挂单股数（`>= 0`）。 |
| `bid_prices` / `bid_sizes` | `list<float64>` | SNAPSHOT | 全量买盘价格数组与股数数组。 |
| `ask_prices` / `ask_sizes` | `list<float64>` | SNAPSHOT | 全量卖盘价格数组与股数数组。 |
| `best_bid` / `best_ask` | `float64` | 可选 | 最优买一与卖一报价，取值 `(0, 1)`。 |
| `bid_sz_1` / `ask_sz_1` | `float64` | 可选 | 最优买一与卖一挂单股数（完整快照缺省时由全档数组自动推导）。 |
| `tick_size` | `float64` | TICK_CHANGE | 更新后的最小报价步长（如 `0.001`）。 |
| `gap_reset` | `bool` | 可选 | 显式断序重置标记（`true` 时清空账本等待下一帧 `SNAPSHOT`）。 |

#### 3. `poly_trades.parquet`（必选 · 允许 0 行空表，按 `recv_ts_ns` 升序）

| 列名 | 类型 | 必填 | 说明 |
| :--- | :--- | :--- | :--- |
| `recv_ts_ns` | `int64` | 是 | 采集端接收 Unix 纳秒时间戳。 |
| `exchange_ts_ms` | `int64` | 是 | 交易所撮合成交 Unix 毫秒时间戳。 |
| `token_side` | `string` | 是 | `"UP"` 或 `"DOWN"`。 |
| `taker_side` | `string` | 是 | 主动吃单方向：`"BUY"` 或 `"SELL"`。 |
| `price` | `float64` | 是 | 成交价格，取值 `(0, 1)`。 |
| `size` | `float64` | 是 | 成交股数（`> 0`）。 |

#### 4. `cex_ticks_ms.parquet`（可选插件 · 按 `venue` 内 `recv_ts_ns` 升序）

| 列名 | 类型 | 必填 | 说明 |
| :--- | :--- | :--- | :--- |
| `venue` | `string` | 是 | `"BN_PERP"`、`"BN_SPOT"`、`"CB_SPOT"` 或 `"OKX_SWAP"`。 |
| `kind` | `string` | 是 | `"BBO"`、`"BBO_TRADE"` 或 `"TRADE"`。 |
| `recv_ts_ns` | `int64` | 是 | 采集端单调接收 Unix 纳秒时间戳。 |
| `exchange_ts_ms` | `int64` | 可选 | 外盘事件 Unix 毫秒时间戳（`null` 时不计算跨所线路延迟）。 |
| `bid_px` / `ask_px` | `float64` | BBO | 最优买一价与最优卖一价（`0 < bid_px <= ask_px`）。 |

#### 5. `settlement_ticks_1s.parquet`（可选插件 · 按 `ts_s` 升序）

仅对落在尾盘结算窗口 `(close_ts_ms - settlement_window_s * 1000, close_ts_ms]` 内的订单计算；窗口外订单不输出任何尾盘结算字段或提示文案。

| 列名 | 类型 | 必填 | 说明 |
| :--- | :--- | :--- | :--- |
| `ts_s` | `int64` | 是 | 观测整秒 Unix 时间戳。 |
| `recv_ts_ns` | `int64` | 是 | 接收 Unix 纳秒时间戳（防未来函数越界读取）。 |
| `reference_price` | `float64` | 可选 | 该秒标的参考现价（`> 0`）。 |
| `window_avg_price` | `float64` | 可选 | 该秒对应的滚动结算窗口均价（`> 0`）。 |
| `is_carried_forward` | `bool` | 可选 | 前向填充行标记（`true` 时自动跳过）。 |
