"""Offline self-contained report writers (HTML Light Studio & Zstd Parquet)."""

from __future__ import annotations

import json
from html import escape
from pathlib import Path
from typing import Any

from polymicro.core.stats import FRICTION_TABLE, HORIZONS, Matrices

STYLE = """
:root{color-scheme:light;font:13px/1.5 -apple-system,BlinkMacSystemFont,"Inter","PingFang SC",sans-serif;background:#ffffff;color:#111827;font-variant-numeric:tabular-nums}
*{box-sizing:border-box}
body{margin:0 auto;padding:24px 28px 56px;max-width:1360px;background:#fff}
header{display:flex;justify-content:space-between;align-items:center;gap:16px;flex-wrap:wrap;padding-bottom:14px;border-bottom:1px solid #e4e6eb}
h1{font-size:16px;font-weight:600;letter-spacing:-.015em;margin:0;display:flex;align-items:center;gap:10px}
.badge{font-size:11px;font-weight:500;color:#374151;background:#f3f4f6;border:1px solid #e5e7eb;padding:2px 8px;border-radius:5px}
h2{font-size:13.5px;font-weight:600;margin:24px 0 8px;color:#111827}
p,summary{color:#6b7280;max-width:95ch;margin:4px 0}
.meta-strip{display:flex;gap:18px;flex-wrap:wrap;padding:10px 0;border-bottom:1px solid #eff0f3;font-size:12px;color:#4b5563}
.meta-strip b{color:#111827;font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
.method-drawer{margin:12px 0;padding:10px 14px;background:#fafafa;border:1px solid #e4e6eb;border-radius:8px}
.method-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:10px;margin-top:10px}
.method-card{padding:10px 12px;background:#fff;border:1px solid #eff0f3;border-radius:6px;font-size:12px}
.method-card code{display:inline-block;margin-top:5px;padding:2px 6px;background:#f3f4f6;color:#111827;border:1px solid #e5e7eb;border-radius:4px;font:11px/1.4 ui-monospace,SFMono-Regular,Menlo,monospace}
section.tbl{overflow:auto;background:#fff;border:1px solid #e4e6eb;border-radius:8px}
table{width:100%;border-collapse:collapse;text-align:right;font:12px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace}
td,th{white-space:nowrap;padding:8px 12px;border-bottom:1px solid #eff0f3}
th{font-family:-apple-system,BlinkMacSystemFont,"Inter",sans-serif;font-size:11.5px;font-weight:600;color:#6b7280;background:#fafafa;white-space:normal;min-width:72px;cursor:help}
tr:last-child td{border-bottom:none}
tr:hover td{background:#f9fafb}
td:first-child,th:first-child{text-align:left}
.seg{display:inline-flex;background:#f3f4f6;border-radius:6px;padding:2px}
button{font:11.5px/1.4 inherit;color:#6b7280;background:transparent;border:none;border-radius:4px;padding:3px 9px;cursor:pointer}
html[lang=zh-CN] button#zh,html[lang=en] button#en{background:#fff;color:#111827;font-weight:600;box-shadow:0 1px 2px rgba(0,0,0,.06)}
:lang(en) [data-zh],:lang(zh) [data-en]{display:none}
html[lang=en] [data-en],html[lang=zh-CN] [data-zh]{display:revert}
details.ledger-item{background:#fff;border-bottom:1px solid #eff0f3;padding:8px 4px}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font:11.5px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace;background:#fafafa;border:1px solid #eff0f3;padding:10px;border-radius:6px;margin-top:6px}
summary{cursor:pointer;font-weight:500;color:#111827}
"""

LABELS = {
    "Latency-bucket fill / markout": "按回报耗时分箱的成交率与事后价格变化 (Markout)",
    "Selection · P(Win|Filled) vs P(Win|Missed)": "成交单 vs. 未成交单的条件胜率对照",
    "UTC hour × volatility · filled markout": "UTC 小时 × 盘口实现波动率 · 成交单 +5s Markout",
    "Counterfactual limit offset · visible Taker depth": "委托限价偏移对照 · 发单时刻可见吃单深度覆盖率",
    FRICTION_TABLE: "买卖价差 × 一档失衡度 (L1 OBI) · 交易摩擦与 +5s Markout",
    "role": "订单类型",
    "ack_minus_send_ms": "回报耗时 (ms)",
    "attempts": "尝试笔数",
    "filled": "成交笔数",
    "fill_rate": "成交率",
    "group": "执行分组",
    "settled": "已结算样本",
    "wins": "方向正确笔数",
    "p_win": "条件胜率",
    "utc_hour": "UTC 小时",
    "volatility_bps": "60s 波动率 (bps)",
    "offset_ticks": "限价偏移档数",
    "observed": "双边有效笔数",
    "covered": "深度充足笔数",
    "coverage_rate": "深度覆盖率",
    "mean_depth_shares": "平均可见挂单量",
    "spread_band_c": "买卖价差区间 (¢)",
    "obi_band": "L1 失衡度区间",
    "quoted_spread_c": "买卖价差 (¢)",
    "mid_price_c": "UP 中间价 (¢)",
    "microprice_c": "UP 加权中间价 (¢)",
    "obi_l1": "L1 失衡度",
    "effective_spread_vs_mid_c": "较中间价成本 (¢)",
    "effective_edge_vs_micro_c": "较 Microprice 偏离 (¢)",
    "dynamic_fee_per_share_c": "动态手续费 (¢/股)",
    **{f"markout_{h}_c": f"+{h} Markout (¢)" for h in HORIZONS},
}

ENGLISH = {
    "spread_band_c": "Quoted spread band (¢)",
    "obi_band": "L1 OBI band",
    "quoted_spread_c": "Quoted spread (¢)",
    "mid_price_c": "UP mid (¢)",
    "microprice_c": "UP microprice (¢)",
    "obi_l1": "L1 OBI",
    "effective_spread_vs_mid_c": "Effective spread vs mid (¢)",
    "effective_edge_vs_micro_c": "Edge vs microprice (¢)",
    "dynamic_fee_per_share_c": "Dynamic fee / share (¢)",
    **{f"markout_{h}_c": f"+{h} markout (¢)" for h in HORIZONS},
}

TOOLTIPS_ZH = {
    "fill_rate": "成交笔数 / 该分箱总尝试笔数（已剔除 REJECTED）",
    "p_win": "结算方向一致笔数 / 已知结算结果笔数",
    "obi_l1": "(BidSz - AskSz) / (BidSz + AskSz)，正值表示买一挂单更厚",
    "microprice_c": "(Bid×AskSz + Ask×BidSz) / (BidSz + AskSz) 挂单量反比加权公允价",
    "effective_edge_vs_micro_c": "(Microprice - UP成交限价) × 方向，正值表示优于瞬时量加权公允价",
}


def bilingual(zh: str, en: str) -> str:
    return f"<span data-zh>{escape(zh)}</span><span data-en>{escape(en)}</span>"


def label(name: str) -> str:
    if name.endswith("_n"):
        metric = name[:-2]
        en_base = ENGLISH.get(metric, metric.replace("_", " ")).split(" (")[0]
        return bilingual(LABELS[metric].split(" (")[0] + " · N", en_base + " · N")
    return bilingual(LABELS[name], ENGLISH.get(name, name.replace("_", " ")))


def table(out: Any, title: str, rows: list[dict[str, Any]]) -> None:
    active_rows = [r for r in rows if r.get("attempts") is None or int(r.get("attempts", 0)) > 0]
    out.write(f"<h2>{label(title)}</h2>")
    if not active_rows:
        out.write("<p>" + bilingual("当前批次无此类订单样本", "No eligible orders in current batch") + "</p>")
        return
    cols = [k for k in active_rows[0] if not k.endswith("_n")]
    out.write('<section class="tbl"><table><thead><tr>')
    for name in cols:
        tip = escape(TOOLTIPS_ZH.get(name, name))
        out.write(f'<th title="{tip}">{label(name)}</th>')
    out.write("</tr></thead><tbody>")
    for row in active_rows:
        out.write("<tr>")
        for key in cols:
            value = row[key]
            if value is None or value == "unknown":
                out.write("<td>—</td>")
                continue
            if key in ("fill_rate", "p_win", "coverage_rate") and isinstance(value, (int, float)):
                out.write(f"<td>{value * 100:.1f}%</td>")
                continue
            text = str(value)
            zh = {
                "filled": "已成交",
                "missed": "未成交",
                "TAKER": "吃单",
                "MAKER": "挂单",
            }.get(text)
            out.write("<td>" + (bilingual(zh, text) if zh else escape(text)) + "</td>")
        out.write("</tr>")
    out.write("</tbody></table></section>")


def html(path: Path, summary: dict[str, Any], matrices: Matrices, ledger: Any) -> None:
    with path.open("w", encoding="utf-8") as out:
        out.write(
            '<!doctype html><html lang="zh-CN" translate="no" class="notranslate">'
            '<meta name="google" content="notranslate" /><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            "<title>PolyMicro — Execution TCA Report</title><style>" + STYLE + "</style><body>"
        )
        out.write(
            f"<header><h1>PolyMicro · {escape(summary['start'])} → {escape(summary['end'])} UTC <span class='badge'>Deterministic</span></h1>"
            '<div class="seg"><button id="zh">中文</button><button id="en">EN</button></div></header>'
            "<script>for(const id of ['zh','en'])document.getElementById(id).onclick=()=>{"
            "document.documentElement.lang=id==='zh'?'zh-CN':'en'}</script>"
        )
        out.write(
            f'<div class="meta-strip" data-zh>'
            f"<span>覆盖市场：<b>{summary['rounds']}</b> 局</span>"
            f"<span>诊断订单：<b>{summary['attempts']}</b> 笔</span>"
            f"<span>拒单剔除：<b>{summary['rejected']}</b> 笔</span>"
            f"<span>证据不足 (UNKNOWN)：<b>{summary['unknown']}</b> 笔</span>"
            f"<span>断号波及：<b>{summary.get('gap_affected', 0)}</b> 笔 ({summary.get('gap_affected_pct', 0.0)}%)</span>"
            f"<span>窗口外跳过：<b>{summary['excluded']}</b> 笔</span>"
            f"<span>盘口断序重置：<b>{summary['gaps']}</b> 次</span>"
            f"<span>前值冲突：<b>{summary['conflicts']}</b> 次</span></div>"
            f'<div class="meta-strip" data-en>'
            f"<span>Markets: <b>{summary['rounds']}</b></span>"
            f"<span>Orders: <b>{summary['attempts']}</b></span>"
            f"<span>Rejected: <b>{summary['rejected']}</b></span>"
            f"<span>Unclassified: <b>{summary['unknown']}</b></span>"
            f"<span>Gap-affected: <b>{summary.get('gap_affected', 0)}</b> ({summary.get('gap_affected_pct', 0.0)}%)</span>"
            f"<span>Outside window: <b>{summary['excluded']}</b></span>"
            f"<span>Seq resets: <b>{summary['gaps']}</b></span>"
            f"<span>prev_size conflicts: <b>{summary['conflicts']}</b></span></div>"
        )
        out.write(
            '<details class="method-drawer"><summary>'
            + bilingual("查看判定规则与数学计算口径 (Methodology)", "Methodology & Mathematical Definitions")
            + '</summary><div class="method-grid">'
            '<div class="method-card"><b>'
            + bilingual("互补账本水量守恒", "Mirror-Book Volume Conservation")
            + "</b><p>"
            + bilingual(
                "合并 UP @ p 与 DOWN @ (1-p) 镜像深度后，与 [-35ms, +85ms] 内真实成交单次核销，无成交对应的减少量归因为做市商撤单。",
                "Deduplicates UP @ p and DOWN @ (1-p) deltas and matches reductions once against prints in [-35ms, +85ms].",
            )
            + "</p><code>|ΔDepth⁻| = V_trade + V_cancel</code></div>"
            '<div class="method-card"><b>'
            + bilingual("发单前与在途消失划分", "Pre-Send vs. In-Flight Partition")
            + "</b><p>"
            + bilingual(
                "按客户端 [send_ts_ms, ack_ts_ms] 划分：Δt ≤ 0 为发单前消失 (CANCELED_BEFORE_SEND / TAKEN_BEFORE_SEND)，0 < Δt ≤ ack 为在途消失 (CANCELED_IN_FLIGHT / TAKEN_IN_FLIGHT)。",
                "Partitioned against [send_ts_ms, ack_ts_ms]: Δt ≤ 0 vanished before send; Δt > 0 vanished in flight.",
            )
            + "</p><code>Δt = ts_depletion - send_ts_ms</code></div>"
            '<div class="method-card"><b>'
            + bilingual("Maker 三轨 FIFO 排队区间", "Three-Track FIFO Queue Bounds")
            + "</b><p>"
            + bilingual(
                "输出乐观（撤单均在前排）、对数加权期望、悲观（仅真实成交消耗前排）三点剩余前排股数区间。",
                "Reports [optimistic, log-weighted, pessimistic] remaining shares ahead on aggregated L2 feeds.",
            )
            + "</p><code>Queue_ahead ∈ [Opt, Est, Pes]</code></div>"
            '<div class="method-card"><b>'
            + bilingual("Microprice 点差摩擦与 Markout", "Microprice Friction & Markout")
            + "</b><p>"
            + bilingual(
                "成交组以 ACK 为起点统计 +100ms 至 +30s 中间价顺逆向变化；动态费率按场次 rate 与 exponent 计算。全程零主观策略建议。",
                "Filled markouts measure signed mid changes from ACK. Pure objective telemetry with zero strategy advice.",
            )
            + "</p><code>Micro = (Bid·AskSz + Ask·BidSz)/(BidSz+AskSz)</code></div>"
            "</div></details>"
        )
        for title, rows in matrices.tables():
            table(out, title, rows)
        out.write("<h2>" + bilingual("逐笔订单执行明细", "Per-Order Execution Ledger") + "</h2>")
        for line in ledger:
            row = json.loads(line)
            description = " · ".join(
                str(row.get(k) or "unknown") for k in ("slug", "attempt_id", "outcome_code", "certainty_grade")
            )
            out.write(
                '<details class="ledger-item"><summary>'
                + escape(description)
                + "</summary><pre>"
                + escape(json.dumps(row, indent=2, ensure_ascii=False))
                + "</pre></details>"
            )
        out.write("</body></html>")


def parquet(path: Path, summary: dict[str, Any], matrices: Matrices, ledger: Any) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    schema = pa.schema([("section", pa.string()), ("record_json", pa.string())])
    with pq.ParquetWriter(path, schema, compression="zstd") as writer:

        def records() -> Any:
            yield "summary", json.dumps(summary)
            for title, rows in matrices.tables():
                for row in rows:
                    yield title, json.dumps(row, allow_nan=False)
            for line in ledger:
                yield "order", line.strip()

        batch: list[dict[str, str]] = []
        for section, payload in records():
            batch.append(dict(section=section, record_json=payload))
            if len(batch) == 1024:
                writer.write_table(pa.Table.from_pylist(batch, schema=schema))
                batch.clear()
        if batch:
            writer.write_table(pa.Table.from_pylist(batch, schema=schema))
