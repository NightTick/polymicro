# PolyMicro

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-3776ab.svg)](pyproject.toml)
[![License: ELv2](https://img.shields.io/badge/license-ELv2-475569.svg)](LICENSE)
[![Web Inspector](https://img.shields.io/badge/web-tca.velotickdata.com-0f766e.svg)](https://tca.velotickdata.com)

[English](README.md) | **简体中文** · [接口与字段文档](docs/FIELD_REFERENCE.md) · [在线检视台](https://tca.velotickdata.com)

`PolyMicro` 是面向 Polymarket 5 分钟与 15 分钟二元合约的离线事后执行分析工具，提供 Python 库、命令行工具 `polymicro analyze` 与本地网页检视器 `polymicro serve`。

实盘交易中，交易所回执只返回 `FILLED` 或 `KILLED` 等最终状态，无法说明缺失的对手盘是被做市商主动撤走还是被其他吃单抢先扫空，也看不到被动挂单在聚合档位里的剩余排队厚度。`PolyMicro` 将导出的订单记录对齐毫秒级 L2 订单簿增量与公开逐笔成交回放，逐笔还原盘口状态、排队区间、点差与动态费率损耗以及事后价格漂移。

![PolyMicro 本地网页检视器](assets/web-inspector-zh.png)

## 核心功能

- **未成交吃单去向归因**：区分对手盘减少来自做市商撤单还是竞争吃单成交，按客户端收发窗口划分为发单前消失 `CANCELED_BEFORE_SEND`、`TAKEN_BEFORE_SEND`，在途消失 `CANCELED_IN_FLIGHT`、`TAKEN_IN_FLIGHT`，以及委托限价未达对手盘 `NOT_MARKETABLE`。
- **被动挂单 FIFO 排队区间**：针对按价位聚合的公开 L2 行情，同步跟踪乐观、对数加权期望、悲观三条剩余前排股数边界 `QUEUE_NOT_REACHED` 与驻留期同价成交量。
- **点差摩擦、动态手续费与价格漂移**：按订单发生时刻的一档报价拆算点差、一档加权中价偏差、`p * (1 - p)` 动态吃单费，以及事件后 +100 毫秒至 +30 秒的中间价变化。
- **可选跨所毫秒异动对齐**：接入币安、Coinbase 或 OKX 毫秒级最优买卖报价时，自动检索事件前 300 毫秒窗口内是否先出现 3.5 基点以上的外部跳价。
- **单一确定性计算引擎**：命令行批处理报表、本地网页检视器与 Python 接口共用同一个 `ForensicsEngine`，全程免私钥、不侵入实盘代码。

## 安装与快速开始

### 安装

```bash
git clone https://github.com/NightTick/polymicro.git
cd polymicro
python3 -m venv .venv && source .venv/bin/activate
python -m pip install '.[web,test]'
```

### 命令行与本地网页

仓库 `examples/` 目录内置两场连续零断号的真实 BTC 5 分钟盘口（`btc-updown-5m-1798425300` 与 `btc-updown-5m-1798425600`）及示例订单日志：

```bash
# 基于内置样本生成自包含离线报告，支持 .html 或 .parquet
polymicro analyze \
  --orders examples/orders_taker.csv \
  --tape-dir examples/tapes \
  --out report.html

# 启动本地交互网页检视器与 HTTP 接口 http://127.0.0.1:18920
polymicro serve --port 18920

# 本地按需缓存近期实盘公开场次分片，私有订单文件全程留在本地
export POLYMICRO_TAPE_URL="https://tca.velotickdata.com"
export POLYMICRO_API_KEY="pm_trial_..."
polymicro analyze --orders my_orders.csv --out report.html
```

### 运行与数据源模式

- **离线本地 Parquet 回放**：传 `--tape-dir` 直接读取内置 `examples/tapes/` 样本，或自行录制的 Polymarket L2 与外盘 Parquet 目录，全程离线复现。
- **本地 CLI + 远程场次按需缓存**：配置 `POLYMICRO_TAPE_URL` 与 `POLYMICRO_API_KEY`，按需拉取公开场次行情至本地 `~/.cache/polymicro/tapes/`，免去自建伦敦 7×24 小时 Polymarket L2 与四所 CEX WebSocket 录制端。私有 `orders.csv` 或 `.jsonl` 订单文件全程留在本地磁盘，不上传服务器。
- **交互式网页检视器**：运行 `polymicro serve` 在本地 `http://127.0.0.1:18920` 查看单笔盘口变动与排队区间，或直接访问在线检视台 [tca.velotickdata.com](https://tca.velotickdata.com)。

### Python 调用示例

对内置样本 `btc-updown-5m-1798425300` 中两笔回执耗时约 74 毫秒且同返 `KILLED` 的吃单做回放核对：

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

## 工作原理

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/hero-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/hero-light.svg">
  <img alt="毫秒级订单簿回放原理：在途做市商撤单、在途竞争吃单抢跑与被动挂单三轨 FIFO 排队区间" src="assets/hero-light.svg" width="100%">
</picture>

1. **二元镜像盘口统一映射**：同一市场内 `UP` 与 `DOWN` 合约价格之和恒为 1，按 `q` 买入 `DOWN` 等价于按 `1 - q` 卖出 `UP`。回放器把双侧快照与增量统一投影至 0.01 美分精度的 `UP` 价格网格，并按 `(epoch, seq)` 过滤双侧镜像广播，避免同一笔撤单或成交重复计入。
2. **原生序号推进与接收时钟分离**：盘口状态严格按交易所原生 `(epoch, seq)` 依赖序推进，客户端物理可见时刻以采集端接收时间 `recv_ts_ns` 为准。遇到断号或 `gap_reset` 时盘口立即失效直至下一帧完整 `SNAPSHOT` 重建，跨越断序区间的订单诚实返回 `UNKNOWN`。
3. **挂单减少量逐笔拆解**：任意价位挂单减少量恒等于同价公开成交量与做市商撤单量之和。匹配器在 -35 毫秒至 +85 毫秒接收抖动窗内对每笔同方向同价位公开成交最多配对抵扣一次，未被成交抵扣的剩余减少量即为确定性撤单。
4. **客户端收发窗口直接切分**：引擎内部不预设任何交易所停留延迟常数，直接比对限价内可成交深度跌破委托股数的毫秒时刻 `depletion_ts_ms` 与订单 `[send_ts_ms, ack_ts_ms]` 区间。

## 运行环境与数据要求

- **运行环境**：Python 3.11 及以上版本。核心回放与 CLI 批处理仅依赖 `pyarrow>=17`；本地网页检视器通过 `polymicro[web]` 按需安装 `fastapi` 与 `uvicorn`。
- **免私钥与隐私边界**：离线读取导出的 `.csv` 或 `.jsonl` 订单日志，不需要钱包私钥、API 密钥或钱包地址。
- **订单日志格式**：支持显式传 `slug`，或传 `asset` + `window` 按 `send_ts_ms` 自动路由对应场次：

```csv
order_id,asset,window,send_ts_ms,ack_ts_ms,type,side,outcome,limit_price,shares,status
ORD-T1,BTC,5m,1798425605816.4,1798425605890.4,TAKER,BUY,UP,0.57,100,KILLED
ORD-T2,BTC,5m,1798425305427.0,1798425305501.0,TAKER,BUY,UP,0.50,120,KILLED
```

- **本地行情目录规范（`<tape_dir>/<slug>/`）**：三张核心 Parquet 表即可独立运行，跨所毫秒行情与尾盘结算基准表为可选插件（可通过 `--no-cex`、`--no-settlement` 关闭）：

| 文件名 | 是否必选 | 排序约束 | 内容说明 |
|---|---|---|---|
| `round_meta.parquet` | 必选，单行 | `slug` | 场次起止时间、合约资产 ID、动态费率参数、初始最小价位与结算结果 |
| `poly_deltas.parquet` | 必选 | 原生 `(epoch, seq)` 依赖序 | 含 `recv_ts_ns` 的 L2 `SNAPSHOT`、`DELTA`、`BBO` 与 `TICK_CHANGE` 事件流 |
| `poly_trades.parquet` | 必选，可空表 | `recv_ts_ns` 升序 | 用于挂单减少量逐笔拆解的公开逐笔成交 |
| `cex_ticks_ms.parquet` | 可选插件 | 各所内 `recv_ts_ns` 升序 | 毫秒级外盘最优报价：`BN_PERP`、`BN_SPOT`、`CB_SPOT`、`OKX_SWAP` |
| `settlement_ticks_1s.parquet` | 可选插件 | `ts_s` 升序 | 尾盘结算窗口逐秒参考现价与滚动结算均价 |

完整的 Parquet 逐列类型定义、数学公式、`outcome_code` 判定边界与 JSON 响应字段字典见 [docs/FIELD_REFERENCE.md](docs/FIELD_REFERENCE.md)。

## 许可证

仓库采用 [Elastic License 2.0 (ELv2)](LICENSE) 许可协议。允许个人或团队免费阅读源码、修改并在本地或内部环境运行自用；禁止第三方将其包装为托管 SaaS 或商业数据服务对外提供。
