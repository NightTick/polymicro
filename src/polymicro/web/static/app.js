/* PolyMicro — Unified Single-Sheet Order Inspector & API Documentation.
   - Single cohesive architectural sheet:
     1) Top single-row Order Query Bar + "Batch Import" Modal Popup
     2) Clean Orders Table Band (shown seamlessly when >= 2 orders are diagnosed)
     3) Master-Detail Split: Left = Plain-Language Summary & 3-Step Timeline | Right = Syntax-Highlighted Raw JSON
   - Zero duplicate math: 100% of diagnostics are computed by Python `ForensicsEngine`. */

(function () {
  let lang = "zh";
  let activeView = "workbench"; // "workbench" | "docs"
  let activeDocSec = "doc-quickstart";
  let includeCex = true;

  let loadedRounds = [];
  let samplePresets = { taker: [], maker: [] };
  let lastBatchText = "";
  let lastSubmittedOrders = [];
  let apiData = null;

  let statusFilter = "ALL"; // "ALL" | "FILLED" | "UNFILLED"
  let searchQuery = "";
  let selectedIdx = 0;
  let jsonScope = "order"; // "order" | "full"

  const OUTCOME_LABELS = {
    FILLED: { zh: "正常成交", en: "Filled" },
    CANCELED_IN_FLIGHT: { zh: "在途被对手撤单", en: "Canceled in flight" },
    TAKEN_IN_FLIGHT: { zh: "在途被抢先成交", en: "Taken in flight" },
    CANCELED_BEFORE_SEND: { zh: "发单前对手已撤单", en: "Canceled before send" },
    TAKEN_BEFORE_SEND: { zh: "发单前已被买走", en: "Taken before send" },
    QUEUE_NOT_REACHED: { zh: "挂单排队未成交", en: "Queue not reached" },
    NOT_MARKETABLE: { zh: "委托价未触及对手盘", en: "Price not marketable" },
    REJECTED: { zh: "订单被拒绝", en: "Order rejected" },
    UNKNOWN: { zh: "盘口证据不足", en: "Insufficient book data" }
  };

  function outcomeText(code) {
    const item = OUTCOME_LABELS[code] || OUTCOME_LABELS.UNKNOWN;
    return lang === "zh" ? item.zh : item.en;
  }

  function escHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtUtc(ms) {
    const num = Number(ms);
    if (!Number.isFinite(num)) return "-";
    const d = new Date(num);
    const hh = String(d.getUTCHours()).padStart(2, "0");
    const mm = String(d.getUTCMinutes()).padStart(2, "0");
    const ss = String(d.getUTCSeconds()).padStart(2, "0");
    const f = String(Math.floor(((num % 1000) + 1000) % 1000)).padStart(3, "0");
    return `${hh}:${mm}:${ss}.${f}`;
  }

  function fmtDate(ms) {
    const num = Number(ms);
    if (!Number.isFinite(num)) return "-";
    return new Date(num).toISOString().slice(0, 10);
  }

  function fmtNum(v, digits = 1) {
    if (v == null || !Number.isFinite(Number(v))) return "-";
    const n = Number(v);
    return Math.abs(n - Math.round(n)) < 0.05 ? String(Math.round(n)) : n.toFixed(digits);
  }

  function fmtSignedMs(ms) {
    if (ms == null || !Number.isFinite(Number(ms))) return "-";
    const n = Number(ms);
    if (n === 0) return "0.0 ms";
    return `${n > 0 ? "+" : "-"}${Math.abs(n).toFixed(1)} ms`;
  }

  function fmtCentsHtml(v, digits = 1) {
    if (v == null || !Number.isFinite(Number(v))) return `<span class="t-muted">-</span>`;
    const n = Number(v);
    const cls = n > 0.08 ? "t-pos" : n < -0.08 ? "t-neg" : "t-muted";
    return `<span class="${cls}">${n >= 0 ? "+" : ""}${n.toFixed(digits)}¢</span>`;
  }

  function highlightJson(obj) {
    const raw = JSON.stringify(obj, null, 2);
    const tokenRe = /("(\\u[a-zA-Z0-9]{4}|\\[^u]|[^\\"])*"(\s*:)?|\b(true|false|null)\b|-?\d+(?:\.\d*)?(?:[eE][+\-]?\d+)?)/g;
    let out = "";
    let last = 0;
    let m;
    while ((m = tokenRe.exec(raw)) !== null) {
      out += escHtml(raw.slice(last, m.index));
      const tok = m[0];
      if (tok.startsWith('"')) {
        if (tok.endsWith(":")) {
          const colonIdx = tok.lastIndexOf('"') + 1;
          out += `<span class="jk">${escHtml(tok.slice(0, colonIdx))}</span>${escHtml(tok.slice(colonIdx))}`;
        } else {
          out += `<span class="js">${escHtml(tok)}</span>`;
        }
      } else if (tok === "true" || tok === "false") {
        out += `<span class="jb">${tok}</span>`;
      } else if (tok === "null") {
        out += `<span class="jl">${tok}</span>`;
      } else {
        out += `<span class="jn">${tok}</span>`;
      }
      last = tokenRe.lastIndex;
    }
    out += escHtml(raw.slice(last));
    return out;
  }

  /* =========================================================
     INPUT PARSING & SERIALIZATION
     ========================================================= */
  function parseTimestampInput(raw) {
    const s = String(raw ?? "").trim();
    if (!s) return NaN;
    if (/^\d{12,13}(\.\d+)?$/.test(s)) return Number(s);
    const iso = s.match(/^(\d{4}-\d{2}-\d{2})[T\s]+(\d{2}:\d{2}:\d{2}(?:\.\d+)?)Z?$/i);
    if (iso) {
      const t = Date.parse(`${iso[1]}T${iso[2]}Z`);
      if (Number.isFinite(t)) return t;
    }
    const hm = s.match(/^(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?$/);
    if (hm) {
      const baseDate = loadedRounds.length ? fmtDate(loadedRounds[0].open_ts_ms) : "2026-12-28";
      const base = new Date(`${baseDate}T00:00:00Z`);
      base.setUTCHours(Number(hm[1]), Number(hm[2]), Number(hm[3]), 0);
      const frac = hm[4] ? Number("0." + hm[4]) * 1000 : 0;
      return +(base.getTime() + frac).toFixed(1);
    }
    return NaN;
  }

  function parseAckInput(rawAck, sendMs) {
    const s = String(rawAck ?? "").trim();
    if (!s) return null;
    if (/^\+\d+(\.\d+)?$/.test(s) && Number.isFinite(sendMs)) {
      return +(sendMs + Number(s.slice(1))).toFixed(1);
    }
    const parsed = parseTimestampInput(s);
    if (Number.isFinite(parsed)) return parsed;
    if (/^\d{1,5}(\.\d+)?$/.test(s) && Number.isFinite(sendMs)) {
      return +(sendMs + Number(s)).toFixed(1);
    }
    return NaN;
  }

  function normalizeOrderObj(raw, idx = 1) {
    let asset = String(raw.asset || raw.coin || "BTC").toUpperCase();
    let win = String(raw.window || raw.period || "5m").toLowerCase();
    if (raw.slug && typeof raw.slug === "string") {
      const m = raw.slug.match(/^([a-z0-9]+)-updown-(5m|15m)-\d+$/i);
      if (m) {
        asset = m[1].toUpperCase();
        win = m[2].toLowerCase();
      }
    }
    let px = Number(raw.limit_price);
    if (Number.isFinite(px) && px > 1 && px < 100) px = +(px / 100).toFixed(4);
    const stRaw = String(raw.status || "KILLED").toUpperCase();
    const st = stRaw === "CANCELED" ? "UNFILLED" : stRaw;

    return {
      order_id: String(raw.order_id || raw.attempt_id || `ORD-${idx}`).trim(),
      slug: raw.slug ? String(raw.slug).trim() : undefined,
      asset: ["BTC", "ETH", "SOL"].includes(asset) ? asset : "BTC",
      window: win === "15m" ? "15m" : "5m",
      type: String(raw.type || raw.role || "TAKER").toUpperCase() === "MAKER" ? "MAKER" : "TAKER",
      side: String(raw.side || "BUY").toUpperCase() === "SELL" ? "SELL" : "BUY",
      outcome: String(raw.outcome || raw.token_side || "UP").toUpperCase() === "DOWN" ? "DOWN" : "UP",
      limit_price: Number.isFinite(px) ? px : 0.50,
      shares: Number.isFinite(Number(raw.shares ?? raw.size)) ? Number(raw.shares ?? raw.size) : 100,
      send_ts_ms: raw.send_ts_ms !== undefined ? String(raw.send_ts_ms) : "",
      ack_ts_ms: raw.ack_ts_ms !== undefined && raw.ack_ts_ms !== null ? String(raw.ack_ts_ms) : "",
      status: ["FILLED", "KILLED", "UNFILLED", "REJECTED"].includes(st) ? st : "KILLED"
    };
  }

  function toApiOrderPayload(r, idx) {
    const sendMs = parseTimestampInput(r.send_ts_ms);
    if (!Number.isFinite(sendMs)) {
      throw new Error(lang === "zh" ? `第 ${idx} 条订单发单时间格式无效` : `Row ${idx}: invalid send_ts_ms`);
    }
    const ackMs = parseAckInput(r.ack_ts_ms, sendMs);
    if (ackMs !== null && (!Number.isFinite(ackMs) || ackMs < sendMs)) {
      throw new Error(lang === "zh" ? `第 ${idx} 条订单回执时间须大于等于发单时间` : `Row ${idx}: ack_ts_ms must be >= send_ts_ms`);
    }
    const px = Number(r.limit_price);
    if (!Number.isFinite(px) || px <= 0 || px >= 1) {
      throw new Error(lang === "zh" ? `第 ${idx} 条订单价格须在 0 到 1 美元之间（如 0.52）` : `Row ${idx}: limit_price must be in (0, 1)`);
    }
    const sh = Number(r.shares);
    if (!Number.isFinite(sh) || sh <= 0) {
      throw new Error(lang === "zh" ? `第 ${idx} 条订单数量须大于 0` : `Row ${idx}: shares must be > 0`);
    }
    const out = {
      order_id: r.order_id || `ORD-${idx}`,
      asset: r.asset,
      window: r.window,
      send_ts_ms: sendMs,
      type: r.type,
      side: r.side,
      outcome: r.outcome,
      limit_price: px,
      shares: sh,
      status: r.status
    };
    if (r.slug) out.slug = r.slug;
    if (ackMs !== null) out.ack_ts_ms = ackMs;
    return out;
  }

  function parseBatchInputText(text) {
    const trimmed = String(text || "").trim();
    if (!trimmed) throw new Error(lang === "zh" ? "请输入或粘贴至少 1 条订单" : "Paste at least 1 order");

    if (trimmed.startsWith("[")) {
      const arr = JSON.parse(trimmed);
      if (!Array.isArray(arr) || !arr.length) throw new Error(lang === "zh" ? "JSON 数组为空" : "JSON array is empty");
      return arr;
    }
    if (trimmed.startsWith("{")) {
      try {
        const obj = JSON.parse(trimmed);
        if (obj && Array.isArray(obj.orders)) return obj.orders;
        return [obj];
      } catch (_) {
        return trimmed.split(/\r?\n/).map((l) => l.trim()).filter(Boolean).map((l) => JSON.parse(l));
      }
    }
    const lines = trimmed.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
    if (lines.length < 2) {
      throw new Error(lang === "zh" ? "CSV 须包含首行表头和至少 1 行数据" : "CSV requires a header line and at least 1 row");
    }
    const headers = lines[0].split(",").map((h) => h.trim());
    return lines.slice(1).map((line) => {
      const vals = line.split(",").map((x) => x.trim());
      const obj = {};
      headers.forEach((h, idx) => {
        if (vals[idx] !== undefined && vals[idx] !== "") obj[h] = vals[idx];
      });
      return obj;
    });
  }

  function rowsToCsv(rows) {
    const cols = ["order_id", "asset", "window", "send_ts_ms", "ack_ts_ms", "type", "side", "outcome", "limit_price", "shares", "status"];
    const body = rows.map((raw, i) => {
      const r = normalizeOrderObj(raw, i + 1);
      return [r.order_id, r.asset, r.window, r.send_ts_ms, r.ack_ts_ms, r.type, r.side, r.outcome, r.limit_price, r.shares, r.status].join(",");
    });
    return [cols.join(","), ...body].join("\n");
  }

  function rowsToJson(rows) {
    const clean = rows.map((raw, i) => toApiOrderPayload(normalizeOrderObj(raw, i + 1), i + 1));
    return JSON.stringify(clean, null, 2);
  }

  /* =========================================================
     TOP QUERY BAR HELPERS
     ========================================================= */
  function loadIntoQueryBar(rawRow) {
    const r = normalizeOrderObj(rawRow, 1);
    document.getElementById("sAsset").value = r.asset;
    document.getElementById("sWindow").value = r.window;
    document.getElementById("sType").value = r.type;
    document.getElementById("sDir").value = `${r.side}_${r.outcome}`;
    document.getElementById("sPrice").value = r.limit_price;
    document.getElementById("sShares").value = r.shares;
    document.getElementById("sSendTs").value = r.send_ts_ms;
    document.getElementById("sAckTs").value = r.ack_ts_ms;
    document.getElementById("sStatus").value = r.status;
    document.getElementById("sAsset").dataset.orderId = r.order_id;
    updateResolvedHint();
  }

  function readQueryBarOrder(orderIdOverride = null) {
    const [side, outcome] = document.getElementById("sDir").value.split("_");
    return {
      order_id: orderIdOverride || document.getElementById("sAsset").dataset.orderId || "ORD-1",
      asset: document.getElementById("sAsset").value,
      window: document.getElementById("sWindow").value,
      type: document.getElementById("sType").value,
      side,
      outcome,
      limit_price: document.getElementById("sPrice").value,
      shares: document.getElementById("sShares").value,
      send_ts_ms: document.getElementById("sSendTs").value,
      ack_ts_ms: document.getElementById("sAckTs").value,
      status: document.getElementById("sStatus").value
    };
  }

  function updateResolvedHint() {
    const hintEl = document.getElementById("singleResolvedHint");
    const r = readQueryBarOrder();
    const sendMs = parseTimestampInput(r.send_ts_ms);
    if (!Number.isFinite(sendMs)) {
      hintEl.textContent = lang === "zh" ? "输入 Unix 毫秒时间戳或 YYYY-MM-DD HH:MM:SS UTC" : "Enter Unix ms or YYYY-MM-DD HH:MM:SS UTC";
      return;
    }
    const stepS = r.window === "15m" ? 900 : 300;
    const slotS = Math.floor(sendMs / 1000 / stepS) * stepS;
    const slug = `${r.asset.toLowerCase()}-updown-${r.window}-${slotS}`;
    const ackMs = parseAckInput(r.ack_ts_ms, sendMs);
    const rttTxt = ackMs !== null && Number.isFinite(ackMs) && ackMs >= sendMs
      ? ` · RTT +${(ackMs - sendMs).toFixed(1)} ms`
      : "";
    const pxTxt = Number.isFinite(Number(r.limit_price)) ? ` · ${(Number(r.limit_price) * 100).toFixed(1)}¢` : "";
    hintEl.textContent = `${slug} · ${fmtDate(sendMs)} ${fmtUtc(sendMs)} UTC${rttTxt}${pxTxt}`;
  }

  /* =========================================================
     PLAIN-LANGUAGE SUMMARY & RAW JSON RENDERERS
     ========================================================= */
  function describeBookCheck(v) {
    const zh = lang === "zh";
    const c = v.outcome_code;
    const depth = fmtNum(v.book_depth_at_send);
    const cxl = fmtNum(v.vanished_cancel_shares);
    const trd = fmtNum(v.vanished_trade_shares);
    const dt = v.delta_vs_send_ms != null ? Math.abs(v.delta_vs_send_ms).toFixed(1) : "-";

    if (c === "CANCELED_IN_FLIGHT") {
      return zh
        ? `发单时可成交挂单 ${depth} 股；发单后 +${dt} ms 对手撤单 ${cxl} 股（期间成交 ${trd} 股）`
        : `Depth at send: ${depth} sh; depleted at +${dt} ms by ${cxl} sh canceled (${trd} sh traded)`;
    }
    if (c === "TAKEN_IN_FLIGHT") {
      return zh
        ? `发单时可成交挂单 ${depth} 股；发单后 +${dt} ms 被其他订单抢先成交 ${trd} 股（撤单 ${cxl} 股）`
        : `Depth at send: ${depth} sh; depleted at +${dt} ms by ${trd} sh traded (${cxl} sh canceled)`;
    }
    if (c === "CANCELED_BEFORE_SEND") {
      return zh
        ? `发单前 ${dt} ms 挂单已撤空（撤单 ${cxl} 股 / 成交 ${trd} 股，发单时剩余 ${depth} 股）`
        : `Depleted ${dt} ms before send (${cxl} sh canceled / ${trd} sh traded; ${depth} sh left at send)`;
    }
    if (c === "TAKEN_BEFORE_SEND") {
      return zh
        ? `发单前 ${dt} ms 挂单已被其他订单吃掉（成交 ${trd} 股 / 撤单 ${cxl} 股）`
        : `Depleted ${dt} ms before send by competing trades (${trd} sh traded / ${cxl} sh canceled)`;
    }
    if (c === "NOT_MARKETABLE") {
      return zh
        ? `发单时限价内可成交挂单为 0 股（当时 UP 买一/卖一：${v.l1_bid_c ?? "-"}¢ / ${v.l1_ask_c ?? "-"}¢）`
        : `Zero marketable depth at limit price (UP L1 bid/ask: ${v.l1_bid_c ?? "-"}¢ / ${v.l1_ask_c ?? "-"}¢)`;
    }
    if (c === "QUEUE_NOT_REACHED") {
      const q = v.queue_ahead_bounds || [0, 0, 0];
      const traded = fmtNum(v.volume_traded_at_price_while_resting ?? 0);
      return zh
        ? `入队时前排挂单 ${depth} 股，挂单期间同价位仅成交 ${traded} 股（撤单时预计前排仍余 ${fmtNum(q[1])} 股）`
        : `Initial queue ahead: ${depth} sh; ${traded} sh traded while resting (~${fmtNum(q[1])} sh still ahead)`;
    }
    if (c === "FILLED") {
      const feeTxt = v.dynamic_fee_per_share_c != null ? `${v.dynamic_fee_per_share_c.toFixed(2)}¢` : "0.00¢";
      return zh
        ? `成交时刻 UP 买一/卖一 ${v.l1_bid_c ?? "-"}¢ / ${v.l1_ask_c ?? "-"}¢ · 手续费 ${feeTxt}/股`
        : `UP L1 bid/ask at fill: ${v.l1_bid_c ?? "-"}¢ / ${v.l1_ask_c ?? "-"}¢ · Fee ${feeTxt}/sh`;
    }
    if (c === "REJECTED") {
      return zh ? "柜台拒绝，未进入盘口撮合" : "Rejected before matching";
    }
    if (v.gap_affected) {
      return zh
        ? "订单窗口跨越 L2 盘口断序重置区间，已按 Fail-Closed 跳过归因"
        : "Order window spans an L2 sequence gap; skipped fail-closed";
    }
    return zh
      ? `发单时 UP 买一/卖一 ${v.l1_bid_c ?? "-"}¢ / ${v.l1_ask_c ?? "-"}¢，公开 L2 帧无跨越记录`
      : `UP L1 bid/ask ${v.l1_bid_c ?? "-"}¢ / ${v.l1_ask_c ?? "-"}¢; no L2 depletion boundary observed`;
  }

  function buildTimelineRowsHtml(v) {
    const zh = lang === "zh";
    const items = Array.isArray(v.timeline) ? v.timeline : [];
    if (!items.length) return "";
    return items.map((ev) => {
      const off = fmtSignedMs(ev.offset_ms);
      let label = ev.kind;
      let detail = "";
      if (ev.kind === "ORDER_SEND") {
        label = zh ? "发出订单" : "Order sent";
        detail = `${ev.role} ${ev.side} ${ev.token_side} @ ${ev.limit_price_c}¢ × ${fmtNum(ev.size)}`;
      } else if (ev.kind === "BOOK_DEPLETION") {
        label = zh ? "挂单减少" : "Book depleted";
        detail = zh
          ? `撤单 ${fmtNum(ev.canceled_shares)} 股 · 成交 ${fmtNum(ev.traded_shares)} 股`
          : `Cancel ${fmtNum(ev.canceled_shares)} sh · Trade ${fmtNum(ev.traded_shares)} sh`;
      } else if (ev.kind === "ORDER_ACK") {
        label = zh ? "收到回执" : "Order ack";
        detail = `status = ${ev.status}`;
      } else if (ev.kind === "CEX_IMPULSE") {
        label = zh ? "外部异动" : "CEX move";
        detail = `${ev.venue} ${ev.jump_bps >= 0 ? "+" : ""}${ev.jump_bps} bps`;
      }
      return `
        <div class="tl-row mono">
          <span class="tl-offset">${escHtml(off)}</span>
          <span class="tl-label">${escHtml(label)}</span>
          <span class="tl-detail">${escHtml(detail)}</span>
        </div>
      `;
    }).join("");
  }

  function renderSummaryPane(v) {
    const pane = document.getElementById("summaryPane");
    const zh = lang === "zh";
    const isFilled = v.status === "FILLED";
    const rtt = v.ack_ts_ms != null ? `+${(v.ack_ts_ms - v.send_ts_ms).toFixed(1)} ms` : (zh ? "未提供" : "N/A");

    const rows = [
      [zh ? "市场场次" : "Market", `<span class="mono">${escHtml(v.slug)}</span>`],
      [
        zh ? "委托参数" : "Order",
        `<span class="mono">${escHtml(v.role)} · ${escHtml(v.side)} ${escHtml(v.token_side)} @ ${(v.limit_price * 100).toFixed(1)}¢ × ${fmtNum(v.size)}</span>`
      ],
      [
        zh ? "发单与回执" : "Timestamps",
        `<span class="mono">${fmtDate(v.send_ts_ms)} ${fmtUtc(v.send_ts_ms)} UTC (${zh ? "回执 " : "Ack "}${rtt})</span>`
      ],
      [zh ? "盘口核对" : "Book Check", escHtml(describeBookCheck(v))]
    ];

    if (includeCex) {
      const imp = v.primary_cex_impulse;
      const cexTxt = imp
        ? `<span class="mono">${escHtml(imp.venue)} ${imp.jump_bps >= 0 ? "+" : ""}${imp.jump_bps} bps (${zh ? "提前 " : "-"}${imp.lead_before_ref_ms.toFixed(1)} ms)</span>`
        : `<span class="t-muted">${zh ? "前 300ms 无显著跨所异动" : "No significant CEX jump in prior 300ms"}</span>`;
      rows.push([zh ? "外部行情" : "External Feed", cexTxt]);
    }

    rows.push([
      zh ? "后续价格变化" : "Post-Order Drift",
      `<span class="mono">+1s ${fmtCentsHtml(v.markout_1s_c)} &nbsp;·&nbsp; +5s ${fmtCentsHtml(v.markout_5s_c)} &nbsp;·&nbsp; +30s ${fmtCentsHtml(v.markout_30s_c)}</span>`
    ]);

    if (v.settlement_pnl_per_share_net_c != null) {
      rows.push([
        zh ? "结算净盈亏" : "Settlement PnL",
        `<span class="mono">${fmtCentsHtml(v.settlement_pnl_per_share_net_c, 2)} / ${zh ? "股" : "sh"}</span>`
      ]);
    }

    const tlHtml = buildTimelineRowsHtml(v);

    pane.innerHTML = `
      <div class="sum-header">
        <div class="sum-headline">
          <span class="sum-verdict-title ${isFilled ? "is-filled" : ""}">${escHtml(outcomeText(v.outcome_code))}</span>
          <span class="sum-order-id mono">${escHtml(v.attempt_id)} · ${escHtml(v.status)}</span>
        </div>
        <div class="sum-subcode mono">outcome_code: ${escHtml(v.outcome_code)}</div>
      </div>

      <div class="kv-table">
        ${rows.map(([k, valHtml]) => `
          <div class="kv-row">
            <div class="kv-key">${escHtml(k)}</div>
            <div class="kv-val">${valHtml}</div>
          </div>
        `).join("")}
      </div>

      ${tlHtml ? `
        <div class="timeline-block">
          <div class="sec-caption">${zh ? "事件时间线 (0.0 ms = 发单时刻)" : "Event Timeline (0.0 ms = send_ts_ms)"}</div>
          <div class="tl-table">${tlHtml}</div>
        </div>
      ` : ""}
    `;
  }

  function currentJsonTarget() {
    if (!apiData || !apiData.verdicts || !apiData.verdicts.length) return {};
    if (apiData.verdicts.length >= 2 && jsonScope === "full") {
      return apiData;
    }
    return apiData.verdicts[selectedIdx] || apiData.verdicts[0];
  }

  function renderJsonPane() {
    const isBatch = Boolean(apiData && apiData.verdicts && apiData.verdicts.length >= 2);
    if (!isBatch) jsonScope = "order";
    document.getElementById("jsonScopeSeg").classList.toggle("hidden", !isBatch);
    document.getElementById("jscopeOrder").classList.toggle("active", jsonScope === "order");
    document.getElementById("jscopeFull").classList.toggle("active", jsonScope === "full");

    const target = currentJsonTarget();
    document.getElementById("rawJsonPre").innerHTML = highlightJson(target);
  }

  function renderBatchListBand() {
    const band = document.getElementById("batchListBand");
    if (!apiData || !apiData.verdicts || apiData.verdicts.length < 2) {
      band.classList.add("hidden");
      return;
    }
    band.classList.remove("hidden");

    const zh = lang === "zh";
    const verdicts = apiData.verdicts;
    const filledN = verdicts.filter((v) => v.status === "FILLED").length;
    const unfilledN = verdicts.length - filledN;

    const gapN = apiData.summary && apiData.summary.gap_affected ? apiData.summary.gap_affected : 0;
    const gapPct = apiData.summary && apiData.summary.gap_affected_pct ? apiData.summary.gap_affected_pct : 0;
    const gapSuffix = gapN > 0
      ? (zh ? ` · 断号波及 ${gapN} (${gapPct}%)` : ` · ${gapN} gap-affected (${gapPct}%)`)
      : "";

    document.getElementById("batchSummaryTitle").textContent = zh
      ? `订单列表（共 ${verdicts.length} 笔 · 成交 ${filledN} · 未成交 ${unfilledN}${gapSuffix}）`
      : `Orders (${verdicts.length} total · ${filledN} filled · ${unfilledN} unfilled${gapSuffix})`;

    const segs = [
      ["ALL", zh ? `全部 (${verdicts.length})` : `All (${verdicts.length})`],
      ["FILLED", zh ? `已成交 (${filledN})` : `Filled (${filledN})`],
      ["UNFILLED", zh ? `未成交 (${unfilledN})` : `Unfilled (${unfilledN})`]
    ];
    const segEl = document.getElementById("statusFilterSeg");
    segEl.innerHTML = segs.map(([id, lbl]) => `
      <button type="button" class="seg-opt ${statusFilter === id ? "active" : ""}" data-sflt="${id}">${escHtml(lbl)}</button>
    `).join("");
    segEl.querySelectorAll("[data-sflt]").forEach((btn) => {
      btn.addEventListener("click", () => {
        statusFilter = btn.getAttribute("data-sflt");
        renderBatchListBand();
      });
    });

    const cols = zh
      ? ["订单 ID", "发单时间 (UTC)", "委托参数", "状态", "诊断结果", "关键时差", "1s / 5s 价格变化"]
      : ["Order ID", "Send Time (UTC)", "Order", "Status", "Result", "Timing", "1s / 5s Drift"];
    document.getElementById("blotterThead").innerHTML = `<tr>${cols.map((c) => `<th>${escHtml(c)}</th>`).join("")}</tr>`;

    const q = searchQuery.trim().toLowerCase();
    const visibleIdx = [];
    verdicts.forEach((v, i) => {
      if (statusFilter === "FILLED" && v.status !== "FILLED") return;
      if (statusFilter === "UNFILLED" && v.status === "FILLED") return;
      if (q) {
        const hay = `${v.attempt_id} ${v.slug} ${v.status} ${v.outcome_code} ${outcomeText(v.outcome_code)}`.toLowerCase();
        if (!hay.includes(q)) return;
      }
      visibleIdx.push(i);
    });

    if (visibleIdx.length && !visibleIdx.includes(selectedIdx)) {
      selectedIdx = visibleIdx[0];
    }

    const tbody = document.getElementById("blotterTbody");
    const empty = document.getElementById("blotterEmpty");
    if (!visibleIdx.length) {
      tbody.innerHTML = "";
      empty.textContent = zh ? "没有匹配的订单" : "No matching orders";
      empty.classList.remove("hidden");
      return;
    }
    empty.classList.add("hidden");

    tbody.innerHTML = visibleIdx.map((idx) => {
      const v = verdicts[idx];
      const isFilled = v.status === "FILLED";
      const timingTxt = v.delta_vs_send_ms != null
        ? fmtSignedMs(v.delta_vs_send_ms)
        : (v.ack_ts_ms != null ? `RTT +${(v.ack_ts_ms - v.send_ts_ms).toFixed(1)} ms` : "-");

      return `
        <tr data-ridx="${idx}" class="${idx === selectedIdx ? "selected-row" : ""}">
          <td class="mono" style="font-weight:600">${escHtml(v.attempt_id)}</td>
          <td class="mono t-muted">${fmtUtc(v.send_ts_ms)}</td>
          <td class="mono">${escHtml(v.role)} · ${escHtml(v.side)} ${escHtml(v.token_side)} @ ${(v.limit_price * 100).toFixed(1)}¢ × ${fmtNum(v.size)}</td>
          <td><span class="status-text ${isFilled ? "is-filled" : ""}">${escHtml(v.status)}</span></td>
          <td>
            <span class="result-main">${escHtml(outcomeText(v.outcome_code))}</span>
            <span class="result-code">${escHtml(v.outcome_code)}</span>
          </td>
          <td class="mono">${escHtml(timingTxt)}</td>
          <td class="mono">${fmtCentsHtml(v.markout_1s_c)} <span class="t-muted">/</span> ${fmtCentsHtml(v.markout_5s_c)}</td>
        </tr>
      `;
    }).join("");

    tbody.querySelectorAll("tr[data-ridx]").forEach((tr) => {
      tr.addEventListener("click", () => {
        selectedIdx = Number(tr.getAttribute("data-ridx"));
        const chosen = verdicts[selectedIdx];
        if (chosen) {
          loadIntoQueryBar({
            order_id: chosen.attempt_id,
            slug: chosen.slug,
            type: chosen.role,
            side: chosen.side,
            outcome: chosen.token_side,
            limit_price: chosen.limit_price,
            shares: chosen.size,
            send_ts_ms: chosen.send_ts_ms,
            ack_ts_ms: chosen.ack_ts_ms,
            status: chosen.status
          });
        }
        renderWorkbench();
      });
    });
  }

  function renderWorkbench() {
    if (!apiData || !apiData.verdicts || !apiData.verdicts.length) return;
    if (selectedIdx >= apiData.verdicts.length) selectedIdx = 0;
    renderBatchListBand();
    renderSummaryPane(apiData.verdicts[selectedIdx]);
    renderJsonPane();
  }

  /* =========================================================
     SERVER EXECUTION
     ========================================================= */
  async function runServerAnalysis(ordersPayload) {
    const btns = ["btnRunSingle", "btnRunBatchModal"].map((id) => document.getElementById(id));
    btns.forEach((b) => { if (b) b.disabled = true; });
    try {
      const resp = await fetch("/api/v1/analyze", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({
          orders: ordersPayload,
          include_cex: includeCex,
          include_settlement: true
        })
      });
      const data = await resp.json();
      if (!resp.ok) {
        if (typeof window.__onPolyMicroAnalyzeError === "function") {
          window.__onPolyMicroAnalyzeError(data.error, resp.status, lang);
        }
        const errMap = {
          round_unavailable: lang === "zh" ? "未找到对应时间窗口的行情分片" : "Market tape not found for timestamp",
          invalid_order_payload: lang === "zh" ? "订单字段格式或价格刻度无效" : "Invalid order field or tick alignment",
          invalid_order_window_or_market: lang === "zh" ? "订单时间戳超出目标场次窗口" : "Order timestamp outside round window"
        };
        const extra = window.__polyMicroExtraErrors ? window.__polyMicroExtraErrors(lang) : {};
        throw new Error(extra[data.error] || errMap[data.error] || data.message || data.error || `HTTP ${resp.status}`);
      }
      if (typeof window.__onPolyMicroAnalyzeSuccess === "function") {
        window.__onPolyMicroAnalyzeSuccess(data);
      }
      lastSubmittedOrders = ordersPayload;
      apiData = data;
      statusFilter = "ALL";
      selectedIdx = 0;
      renderWorkbench();
      return true;
    } finally {
      btns.forEach((b) => { if (b) b.disabled = false; });
    }
  }

  /* =========================================================
     BATCH IMPORT MODAL
     ========================================================= */
  function updateBatchCountHint() {
    const txt = document.getElementById("batchTextarea").value;
    const hint = document.getElementById("batchCountHint");
    if (!txt.trim()) {
      hint.textContent = "";
      return;
    }
    try {
      const parsed = parseBatchInputText(txt);
      hint.textContent = lang === "zh" ? `已识别 ${parsed.length} 条订单` : `${parsed.length} orders detected`;
      document.getElementById("batchModalErr").textContent = "";
    } catch (_) {
      hint.textContent = "";
    }
  }

  function openBatchModal() {
    const ta = document.getElementById("batchTextarea");
    if (!ta.value.trim()) {
      if (lastBatchText) {
        ta.value = lastBatchText;
      } else if (lastSubmittedOrders.length >= 2) {
        ta.value = rowsToCsv(lastSubmittedOrders);
      } else if (samplePresets.taker.length) {
        ta.value = rowsToCsv(samplePresets.taker);
      }
    }
    document.getElementById("batchModalErr").textContent = "";
    updateBatchCountHint();
    document.getElementById("batchModalBackdrop").classList.remove("hidden");
    setTimeout(() => ta.focus(), 30);
  }

  function closeBatchModal() {
    document.getElementById("batchModalBackdrop").classList.add("hidden");
  }

  /* =========================================================
     CLEAN DEVELOPER DOCUMENTATION (VIEW 2)
     ========================================================= */
  function renderDocs() {
    const zh = lang === "zh";
    const navGroups = [
      {
        title: zh ? "使用指南" : "Guides",
        items: [
          ["doc-quickstart", zh ? "快速调用 (CLI / HTTP)" : "Quickstart (CLI / HTTP)"],
          ["doc-input", zh ? "请求参数 (Order Input)" : "Order Input Parameters"]
        ]
      },
      {
        title: zh ? "响应与数据格式" : "Response & Schema",
        items: [
          ["doc-outcomes", zh ? "诊断状态码 (outcome_code)" : "Outcome Codes"],
          ["doc-verdict", zh ? "响应 JSON 字段说明" : "Response JSON Fields"],
          ["doc-parquet", zh ? "本地 Parquet 表结构" : "Parquet Table Schema"]
        ]
      }
    ];

    const inputRows = [
      ["order_id", "string", false, '"ORD-T1"', zh ? "订单自定义编号（兼容别名 attempt_id）；未填时自动按序号生成。" : "Order identifier (alias: attempt_id); auto-numbered when omitted."],
      ["slug", "string", false, '"btc-updown-5m-1798425600"', zh ? "市场场次标识；未填时由 asset + window + send_ts_ms 自动计算。" : "Round slug; derived automatically from asset + window + send_ts_ms when omitted."],
      ["asset", "string", true, '"BTC"', zh ? "币种代码（BTC / ETH / SOL，已传 slug 时可省）。" : "Asset ticker (BTC / ETH / SOL; optional if slug is set)."],
      ["window", "string", true, '"5m"', zh ? "市场周期：5m 或 15m（已传 slug 时可省）。" : "Round window: 5m or 15m (optional if slug is set)."],
      ["send_ts_ms", "float64", true, "1798425605816.4", zh ? "客户端发单 Unix 毫秒时间戳。" : "Client order send timestamp in Unix milliseconds."],
      ["ack_ts_ms", "float64", false, "1798425605890.4", zh ? "客户端收到交易所成交或撤单回执的 Unix 毫秒时间戳。" : "Client exchange receipt timestamp in Unix milliseconds."],
      ["type", "string", true, '"TAKER"', zh ? "订单类型（兼容别名 role）：TAKER（吃单）或 MAKER（挂单）。" : "Order type (alias: role): TAKER or MAKER."],
      ["side", "string", true, '"BUY"', zh ? "买卖方向：BUY 或 SELL。" : "Order side: BUY or SELL."],
      ["outcome", "string", true, '"UP"', zh ? "合约方向（兼容别名 token_side）：UP 或 DOWN。" : "Outcome token (alias: token_side): UP or DOWN."],
      ["limit_price", "float64", true, "0.57", zh ? "委托限价（美元，0 到 1 之间，例如 0.57 代表 57¢）。" : "Decimal limit price in (0, 1), e.g. 0.57 for 57¢."],
      ["shares", "float64", true, "100", zh ? "委托股数（兼容别名 size）。" : "Order quantity in shares (alias: size)."],
      ["status", "string", true, '"KILLED"', zh ? "订单最终状态：FILLED | KILLED | UNFILLED | REJECTED。" : "Final order status: FILLED | KILLED | UNFILLED | REJECTED."]
    ];

    const outcomeRows = [
      ["FILLED", "TAKER / MAKER", zh ? "订单正常成交（status == FILLED）。" : "Order filled (status == FILLED)."],
      ["CANCELED_IN_FLIGHT", "TAKER", zh ? "发单时刻盘口挂单充足，但在订单飞往交易所途中（send_ts_ms 之后、ack_ts_ms 之前）被做市商撤单。" : "Sufficient depth at send_ts_ms, removed by maker cancels while order was in flight."],
      ["TAKEN_IN_FLIGHT", "TAKER", zh ? "发单时刻盘口挂单充足，但在在途期间被其他交易者的吃单抢先成交。" : "Sufficient depth at send_ts_ms, consumed by competing trades while in flight."],
      ["CANCELED_BEFORE_SEND", "TAKER", zh ? "客户端发出订单前 1 秒内，目标价位挂单已被对手撤空。" : "Target depth was already canceled within 1000ms prior to send_ts_ms."],
      ["TAKEN_BEFORE_SEND", "TAKER", zh ? "客户端发出订单前 1 秒内，目标价位挂单已被其他吃单买走。" : "Target depth was already taken within 1000ms prior to send_ts_ms."],
      ["NOT_MARKETABLE", "TAKER", zh ? "发单时刻委托限价未达到对手盘最优报价，且前 1 秒无挂单消失事件。" : "Limit price did not cross prevailing best quote at send_ts_ms."],
      ["QUEUE_NOT_REACHED", "MAKER", zh ? "挂单驻留期间同价位成交量不足以排到当前挂单。" : "Resting maker order did not reach the front of the FIFO queue before cancel."],
      ["REJECTED", "ANY", zh ? "输入状态为 REJECTED，未进入撮合。" : "Input status is REJECTED."],
      ["UNKNOWN", "ANY", zh ? "跨越行情断线重置窗口或公开 L2 数据缺少跨越记录。" : "Spans a feed sequence reset or lacks L2 depletion boundary evidence."]
    ];

    const verdictRows = [
      ["slug", "string", zh ? "匹配的市场场次标识（如 btc-updown-5m-1798425300）。" : "Matched market round slug."],
      ["attempt_id", "string", zh ? "订单编号。" : "Order identifier."],
      ["outcome_code", "string", zh ? "上述 9 种诊断状态码之一。" : "One of the 9 diagnostic outcome codes above."],
      ["book_depth_at_send", "float64", zh ? "发单时刻限价内可成交股数（TAKER）或同价位前排挂单股数（MAKER）。" : "Marketable shares (Taker) or ahead queue shares (Maker) at send_ts_ms."],
      ["depletion_ts_ms", "float64 | null", zh ? "盘口可成交股数跌破委托量的毫秒时间戳。" : "Timestamp in ms when marketable depth dropped below order size."],
      ["delta_vs_send_ms", "float64 | null", zh ? "depletion_ts_ms - send_ts_ms（负数表示发单前已消失，正数表示发单后在途消失）。" : "depletion_ts_ms - send_ts_ms in milliseconds."],
      ["vanished_cancel_shares", "float64 | null", zh ? "挂单减少事件中属于做市商主动撤单的股数。" : "Shares removed via maker cancellation."],
      ["vanished_trade_shares", "float64 | null", zh ? "挂单减少事件中匹配到公开成交记录的股数。" : "Shares matched to public trade prints."],
      ["queue_ahead_bounds", "float64[3] | null", zh ? "挂单撤单时刻预计剩余前排股数 [乐观下界, 估算值, 悲观上界]。" : "Estimated remaining queue shares [optimistic, estimate, pessimistic]."],
      ["l1_bid_c / l1_ask_c", "float64 | null", zh ? "统一 UP 合约视角下的买一价 / 卖一价（美分 ¢）。" : "Unified UP L1 best bid / ask in cents (¢)."],
      ["dynamic_fee_per_share_c", "float64", zh ? "按场次费率公式计算的每股吃单手续费（美分 ¢；挂单为 0）。" : "Dynamic taker fee per share in cents (0 for Maker)."],
      ["friction", "object | null", zh ? "包含点差 quoted_spread_c、中间价 mid_price_c、量加权价 microprice_c 与一档买卖比 obi_l1。" : "Spread, mid-price, volume-weighted microprice, and L1 imbalance."],
      ["offset_depth_shares", "object | null", zh ? "模拟发单时刻限价上下偏移 -2..+2 tick 时的盘口可见股数。" : "Visible book shares across {-2, -1, 0, +1, +2} tick limit offsets."],
      ["markout_{100ms..30s}_c", "float64 | null", zh ? "事件发生后 +100ms、+500ms、+1s、+5s、+30s 沿买/卖方向的中间价变化（美分 ¢）。" : "Signed mid-price change at +100ms, +500ms, +1s, +5s, +30s in cents."],
      ["primary_cex_impulse", "object | null", zh ? "事件前 300ms 内外部交易所（BN_PERP / BN_SPOT / CB_SPOT / OKX_SWAP）>= 3.5 bps 的最早价格跳变。" : "Earliest >= 3.5 bps cross-venue price jump within 300ms prior to event."],
      ["timeline", "array", zh ? "按相对发单时刻毫秒偏移排列的事件数组。" : "Chronological event trace anchored at send_ts_ms = 0.0 ms."]
    ];

    const sidebarHtml = navGroups.map((grp) => `
      <div class="doc-nav-group">
        <div class="doc-nav-heading">${escHtml(grp.title)}</div>
        ${grp.items.map(([id, lbl]) => `
          <button type="button" class="doc-nav-link ${activeDocSec === id ? "active" : ""}" data-doc-jump="${id}">${escHtml(lbl)}</button>
        `).join("")}
      </div>
    `).join("");

    document.getElementById("docsContainer").innerHTML = `
      <aside class="docs-sidebar">${sidebarHtml}</aside>
      <article class="docs-sheet">
        <header class="doc-header">
          <h1 class="doc-h1">${zh ? "接口与 JSON 字段文档" : "API & JSON Field Reference"}</h1>
          <p class="doc-lead">
            ${zh
              ? "Web 诊断台与本地 CLI 共用同一套 Python 回放引擎，界面仅做最基础的事实展示，完整细分指标均直接输出在标准响应 JSON 中。"
              : "Both the Web Inspector and local CLI invoke the exact same Python engine. All detailed metrics are exposed directly in the response JSON."}
          </p>
        </header>

        <section class="doc-section" id="doc-quickstart">
          <h2 class="doc-h2">${zh ? "快速调用 (CLI 与 HTTP JSON)" : "Quickstart (CLI & HTTP JSON)"}</h2>
          <pre class="doc-code"># 1. 本地命令行批量运行（私有订单无需上传，仅按需缓存公开场次行情）
pip install "polymicro[web] @ git+https://github.com/NightTick/polymicro.git"
polymicro analyze --orders examples/orders_taker.csv --tape-dir examples/tapes --out report.html

# 2. HTTP JSON 接口调用
curl -sS -X POST http://127.0.0.1:18920/api/v1/analyze \\
  -H "Content-Type: application/json" \\
  -d '{"include_cex":true,"orders":[{"order_id":"ORD-T2","asset":"BTC","window":"5m","send_ts_ms":1798425305427.0,"ack_ts_ms":1798425305501.0,"type":"TAKER","side":"BUY","outcome":"UP","limit_price":0.50,"shares":120,"status":"KILLED"}]}'</pre>
        </section>

        <section class="doc-section" id="doc-input">
          <h2 class="doc-h2">${zh ? "请求参数 (Order Input)" : "Order Input Parameters"}</h2>
          <div class="doc-table-wrap">
            <table class="doc-api-table">
              <thead><tr><th>${zh ? "字段" : "Field"}</th><th>${zh ? "类型" : "Type"}</th><th>${zh ? "必填" : "Required"}</th><th>${zh ? "示例" : "Example"}</th><th>${zh ? "说明" : "Description"}</th></tr></thead>
              <tbody>
                ${inputRows.map(([p, t, req, ex, d]) => `
                  <tr>
                    <td class="mono" style="font-weight:600">${escHtml(p)}</td>
                    <td class="mono">${escHtml(t)}</td>
                    <td><span class="${req ? "req-tag" : "opt-tag"}">${req ? (zh ? "必填" : "Required") : (zh ? "可选" : "Optional")}</span></td>
                    <td class="mono">${escHtml(ex)}</td>
                    <td>${escHtml(d)}</td>
                  </tr>
                `).join("")}
              </tbody>
            </table>
          </div>
        </section>

        <section class="doc-section" id="doc-outcomes">
          <h2 class="doc-h2">${zh ? "诊断状态码 (outcome_code)" : "Diagnostic Outcome Codes"}</h2>
          <div class="doc-table-wrap">
            <table class="doc-api-table">
              <thead><tr><th>outcome_code</th><th>${zh ? "适用类型" : "Type"}</th><th>${zh ? "判定条件" : "Condition"}</th></tr></thead>
              <tbody>
                ${outcomeRows.map(([code, role, desc]) => `
                  <tr>
                    <td class="mono" style="font-weight:600">${escHtml(code)}</td>
                    <td class="mono">${escHtml(role)}</td>
                    <td>${escHtml(desc)}</td>
                  </tr>
                `).join("")}
              </tbody>
            </table>
          </div>
        </section>

        <section class="doc-section" id="doc-verdict">
          <h2 class="doc-h2">${zh ? "响应 JSON 字段说明" : "Response JSON Fields"}</h2>
          <div class="doc-table-wrap">
            <table class="doc-api-table">
              <thead><tr><th>${zh ? "JSON 字段" : "JSON Field"}</th><th>${zh ? "类型" : "Type"}</th><th>${zh ? "含义" : "Description"}</th></tr></thead>
              <tbody>
                ${verdictRows.map(([f, t, d]) => `
                  <tr>
                    <td class="mono" style="font-weight:600">${escHtml(f)}</td>
                    <td class="mono">${escHtml(t)}</td>
                    <td>${escHtml(d)}</td>
                  </tr>
                `).join("")}
              </tbody>
            </table>
          </div>
        </section>

        <section class="doc-section" id="doc-parquet">
          <h2 class="doc-h2">${zh ? "本地自定义 Parquet 数据目录结构" : "Local Parquet Directory Schema"}</h2>
          <p class="doc-p">
            ${zh
              ? "自备行情按 <tape_dir>/<slug>/ 存放：必选表为 round_meta.parquet、poly_deltas.parquet、poly_trades.parquet；可选表为 cex_ticks_ms.parquet（跨所毫秒 BBO）与 settlement_ticks_1s.parquet（尾盘 60 秒结算均价）。完整列类型定义见仓库 docs/FIELD_REFERENCE.md。"
              : "Store local round recordings under <tape_dir>/<slug>/ with 3 required files (round_meta.parquet, poly_deltas.parquet, poly_trades.parquet) and 2 optional files (cex_ticks_ms.parquet, settlement_ticks_1s.parquet)."}
          </p>
        </section>
      </article>
    `;

    document.querySelectorAll("[data-doc-jump]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const id = btn.getAttribute("data-doc-jump");
        activeDocSec = id;
        document.querySelectorAll("[data-doc-jump]").forEach((b) => {
          b.classList.toggle("active", b.getAttribute("data-doc-jump") === id);
        });
        document.getElementById(id)?.scrollIntoView({ behavior: "smooth", block: "start" });
      });
    });
  }

  /* =========================================================
     LANGUAGE & VIEW SYNC
     ========================================================= */
  function switchView(view) {
    activeView = view;
    document.getElementById("viewWorkbench").classList.toggle("hidden", view !== "workbench");
    document.getElementById("viewDocs").classList.toggle("hidden", view !== "docs");
    document.querySelectorAll(".nav-tab").forEach((b) => {
      b.classList.toggle("active", b.getAttribute("data-view") === view);
    });
    window.scrollTo(0, 0);
    if (view === "docs") {
      renderDocs();
    } else {
      renderWorkbench();
    }
  }

  function syncStaticLabels() {
    const zh = lang === "zh";
    document.documentElement.lang = zh ? "zh-CN" : "en";
    document.getElementById("langZh").classList.toggle("active", zh);
    document.getElementById("langEn").classList.toggle("active", !zh);

    document.getElementById("tabWorkbench").textContent = zh ? "订单诊断" : "Inspector";
    document.getElementById("tabDocs").textContent = zh ? "接口与字段文档" : "API & Schema";
    document.getElementById("lblCex").textContent = zh ? "跨所行情" : "CEX Feed";

    if (loadedRounds.length) {
      const minO = Math.min(...loadedRounds.map((r) => r.open_ts_ms));
      const maxC = Math.max(...loadedRounds.map((r) => r.close_ts_ms));
      const coins = [...new Set(loadedRounds.map((r) => `${r.coin} ${r.period}`))].join(", ");
      document.getElementById("topTapeBadge").textContent = `${coins} · ${fmtUtc(minO).slice(0, 5)}-${fmtUtc(maxC).slice(0, 5)} UTC`;
    }

    document.getElementById("lblSAsset").textContent = zh ? "币种" : "Asset";
    document.getElementById("lblSWindow").textContent = zh ? "周期" : "Period";
    document.getElementById("lblSType").textContent = zh ? "类型" : "Type";
    document.getElementById("lblSDir").textContent = zh ? "方向" : "Side";
    document.getElementById("lblSPrice").textContent = zh ? "委托价 ($)" : "Price ($)";
    document.getElementById("lblSShares").textContent = zh ? "数量" : "Shares";
    document.getElementById("lblSSend").textContent = zh ? "发单时间 (Unix ms / UTC)" : "Send Time (ms / UTC)";
    document.getElementById("lblSAck").textContent = zh ? "回执时间 (ms / +ms)" : "Ack Time (ms / +ms)";
    document.getElementById("lblSStatus").textContent = zh ? "订单状态" : "Status";

    document.getElementById("btnRunSingle").textContent = zh ? "诊断" : "Diagnose";
    document.getElementById("btnOpenBatchModal").textContent = zh ? "批量导入" : "Batch Import";

    document.getElementById("optPresetPlaceholder").textContent = zh ? "示例数据..." : "Examples...";
    document.getElementById("optInFlight").textContent = zh ? "示例：在途被撤单" : "Example: Canceled in flight";
    document.getElementById("optPreSend").textContent = zh ? "示例：发单前已撤" : "Example: Canceled pre-send";
    document.getElementById("optSweep").textContent = zh ? "示例：在途被抢单" : "Example: Taken in flight";
    document.getElementById("optFilled").textContent = zh ? "示例：正常成交单" : "Example: Filled order";
    document.getElementById("optBatchTaker").textContent = zh ? "示例：批量吃单 (4 笔)" : "Example: Taker batch (4)";
    document.getElementById("optBatchMaker").textContent = zh ? "示例：批量挂单 (3 笔)" : "Example: Maker batch (3)";

    document.getElementById("inpOrderSearch").placeholder = zh ? "搜索订单 ID 或结果..." : "Filter by ID or result...";
    document.getElementById("btnEditCurrentBatch").textContent = zh ? "编辑列表" : "Edit Batch";
    document.getElementById("btnExportCsv").textContent = zh ? "导出 CSV" : "Export CSV";

    document.getElementById("lblRawJsonTitle").textContent = zh ? "原始 JSON" : "Response JSON";
    document.getElementById("jscopeOrder").textContent = zh ? "当前订单" : "Selected Order";
    document.getElementById("jscopeFull").textContent = zh ? "完整响应" : "Full Response";
    document.getElementById("btnCopyJson").textContent = zh ? "复制 JSON" : "Copy JSON";

    document.getElementById("batchModalTitle").textContent = zh ? "批量导入订单" : "Batch Import Orders";
    document.getElementById("batchModalSub").textContent = zh
      ? "粘贴 CSV、JSON 数组或 JSONL 日志，或直接上传本地订单文件"
      : "Paste CSV, JSON array, or JSONL lines, or upload a local order log file";
    document.getElementById("btnFillCsvTpl").textContent = zh ? "填入 CSV 模板" : "CSV Template";
    document.getElementById("btnFillJsonTpl").textContent = zh ? "填入 JSON 模板" : "JSON Template";
    document.getElementById("btnUploadFile").textContent = zh ? "选择文件 (.csv / .jsonl)" : "Choose File (.csv / .jsonl)";
    document.getElementById("btnCancelBatchModal").textContent = zh ? "取消" : "Cancel";
    document.getElementById("btnRunBatchModal").textContent = zh ? "开始批量诊断" : "Run Batch";

    updateResolvedHint();
    updateBatchCountHint();
    if (activeView === "docs") renderDocs();
    else renderWorkbench();
  }

  /* =========================================================
     EVENT BINDINGS
     ========================================================= */
  document.querySelectorAll(".nav-tab").forEach((b) => {
    b.addEventListener("click", () => switchView(b.getAttribute("data-view")));
  });
  document.getElementById("brandHome").addEventListener("click", (e) => {
    e.preventDefault();
    switchView("workbench");
  });

  document.querySelectorAll(".lang-btn").forEach((b) => {
    b.addEventListener("click", () => {
      lang = b.getAttribute("data-lang");
      syncStaticLabels();
    });
  });

  document.getElementById("chkCex").addEventListener("change", async (e) => {
    includeCex = e.target.checked;
    if (lastSubmittedOrders.length) {
      try {
        await runServerAnalysis(lastSubmittedOrders);
      } catch (err) {
        document.getElementById("singleErr").textContent = err.message;
      }
    }
  });

  ["sAsset", "sWindow", "sType", "sDir", "sPrice", "sShares", "sSendTs", "sAckTs", "sStatus"].forEach((id) => {
    const el = document.getElementById(id);
    el.addEventListener(el.tagName === "SELECT" ? "change" : "input", () => {
      document.getElementById("selPreset").value = "";
      updateResolvedHint();
    });
    if (el.tagName === "INPUT") {
      el.addEventListener("keydown", (e) => {
        if (e.key === "Enter") document.getElementById("btnRunSingle").click();
      });
    }
  });

  document.getElementById("btnRunSingle").addEventListener("click", async () => {
    try {
      const payload = toApiOrderPayload(readQueryBarOrder(), 1);
      document.getElementById("singleErr").textContent = "";
      await runServerAnalysis([payload]);
    } catch (e) {
      document.getElementById("singleErr").textContent = e.message;
    }
  });

  document.getElementById("selPreset").addEventListener("change", async (e) => {
    const key = e.target.value;
    if (!key) return;
    const t = samplePresets.taker;
    const m = samplePresets.maker;
    document.getElementById("singleErr").textContent = "";
    try {
      if (key.startsWith("s_") && t.length >= 4) {
        const idxMap = { s_presend: 0, s_inflight: 1, s_sweep: 2, s_filled: 3 };
        const chosen = t[idxMap[key] ?? 1];
        loadIntoQueryBar(chosen);
        await runServerAnalysis([toApiOrderPayload(readQueryBarOrder(chosen.order_id), 1)]);
      } else if (key === "b_taker" && t.length) {
        lastBatchText = rowsToCsv(t);
        document.getElementById("batchTextarea").value = lastBatchText;
        const payload = t.map((r, i) => toApiOrderPayload(normalizeOrderObj(r, i + 1), i + 1));
        loadIntoQueryBar(t[0]);
        await runServerAnalysis(payload);
      } else if (key === "b_maker" && m.length) {
        lastBatchText = rowsToCsv(m);
        document.getElementById("batchTextarea").value = lastBatchText;
        const payload = m.map((r, i) => toApiOrderPayload(normalizeOrderObj(r, i + 1), i + 1));
        loadIntoQueryBar(m[0]);
        await runServerAnalysis(payload);
      }
    } catch (err) {
      document.getElementById("singleErr").textContent = err.message;
    }
  });

  // Batch Modal actions
  document.getElementById("btnOpenBatchModal").addEventListener("click", openBatchModal);
  document.getElementById("btnEditCurrentBatch").addEventListener("click", openBatchModal);
  document.getElementById("btnCloseBatchModal").addEventListener("click", closeBatchModal);
  document.getElementById("btnCancelBatchModal").addEventListener("click", closeBatchModal);
  document.getElementById("batchModalBackdrop").addEventListener("click", (e) => {
    if (e.target.id === "batchModalBackdrop") closeBatchModal();
  });

  document.getElementById("batchTextarea").addEventListener("input", updateBatchCountHint);

  document.getElementById("btnFillCsvTpl").addEventListener("click", () => {
    const src = samplePresets.taker.length ? samplePresets.taker : [readQueryBarOrder("ORD-1")];
    document.getElementById("batchTextarea").value = rowsToCsv(src);
    updateBatchCountHint();
  });

  document.getElementById("btnFillJsonTpl").addEventListener("click", () => {
    const src = samplePresets.taker.length ? samplePresets.taker : [readQueryBarOrder("ORD-1")];
    document.getElementById("batchTextarea").value = rowsToJson(src);
    updateBatchCountHint();
  });

  document.getElementById("btnUploadFile").addEventListener("click", () => {
    document.getElementById("orderFileInput").value = "";
    document.getElementById("orderFileInput").click();
  });

  document.getElementById("orderFileInput").addEventListener("change", (e) => {
    const file = e.target.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      document.getElementById("batchTextarea").value = String(reader.result || "");
      updateBatchCountHint();
    };
    reader.readAsText(file);
  });

  document.getElementById("btnRunBatchModal").addEventListener("click", async () => {
    try {
      const txt = document.getElementById("batchTextarea").value;
      const parsed = parseBatchInputText(txt);
      const norm = parsed.map((r, i) => normalizeOrderObj(r, i + 1));
      const payload = norm.map((r, i) => toApiOrderPayload(r, i + 1));
      document.getElementById("batchModalErr").textContent = "";
      lastBatchText = txt;
      loadIntoQueryBar(norm[0]);
      document.getElementById("selPreset").value = "";
      await runServerAnalysis(payload);
      closeBatchModal();
    } catch (err) {
      document.getElementById("batchModalErr").textContent = err.message;
    }
  });

  // Batch table filter, keyboard navigation & CSV export
  document.getElementById("inpOrderSearch").addEventListener("input", (e) => {
    searchQuery = e.target.value;
    renderBatchListBand();
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !document.getElementById("batchModalBackdrop").classList.contains("hidden")) {
      closeBatchModal();
      return;
    }
    if (
      activeView === "workbench" &&
      apiData &&
      apiData.verdicts &&
      apiData.verdicts.length >= 2 &&
      !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName || "")
    ) {
      if (e.key === "ArrowDown" && selectedIdx < apiData.verdicts.length - 1) {
        e.preventDefault();
        selectedIdx += 1;
        renderWorkbench();
      } else if (e.key === "ArrowUp" && selectedIdx > 0) {
        e.preventDefault();
        selectedIdx -= 1;
        renderWorkbench();
      }
    }
  });

  document.getElementById("btnExportCsv").addEventListener("click", () => {
    if (!apiData || !apiData.verdicts) return;
    const hdr = "order_id,slug,send_utc,role,side,outcome,limit_c,shares,status,outcome_code,delta_vs_send_ms,markout_1s_c,markout_5s_c,fee_c";
    const lines = apiData.verdicts.map((v) => [
      v.attempt_id, v.slug, fmtUtc(v.send_ts_ms), v.role, v.side, v.token_side,
      (v.limit_price * 100).toFixed(2), v.size, v.status, v.outcome_code,
      v.delta_vs_send_ms ?? "", v.markout_1s_c ?? "", v.markout_5s_c ?? "", v.dynamic_fee_per_share_c ?? ""
    ].join(","));
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([[hdr, ...lines].join("\n")], { type: "text/csv;charset=utf-8" }));
    a.download = "polymicro_verdicts.csv";
    a.click();
  });

  // JSON Scope toggle & Copy JSON
  document.querySelectorAll("[data-jscope]").forEach((btn) => {
    btn.addEventListener("click", () => {
      jsonScope = btn.getAttribute("data-jscope") || "order";
      renderJsonPane();
    });
  });

  document.getElementById("btnCopyJson").addEventListener("click", () => {
    const target = currentJsonTarget();
    navigator.clipboard.writeText(JSON.stringify(target, null, 2)).catch(() => {});
    const btn = document.getElementById("btnCopyJson");
    btn.textContent = lang === "zh" ? "已复制 ✓" : "Copied ✓";
    setTimeout(() => { btn.textContent = lang === "zh" ? "复制 JSON" : "Copy JSON"; }, 1200);
  });

  /* Boot: Default to single-order inspection (`ORD-T2` Canceled in Flight), honoring optional URL hash/query */
  fetch("/api/v1/samples")
    .then((r) => r.json())
    .then(async (data) => {
      loadedRounds = data.rounds || [];
      samplePresets = data.presets || { taker: [], maker: [] };
      const params = new URLSearchParams(window.location.search);
      if (params.get("lang") === "en" || params.get("lang") === "zh") {
        lang = params.get("lang");
      }
      const hashView = window.location.hash === "#docs" ? "docs" : "workbench";
      syncStaticLabels();
      if (hashView === "docs") {
        switchView("docs");
      }
      const presetParam = params.get("preset");
      if (presetParam && ["s_inflight", "s_presend", "s_sweep", "s_filled", "b_taker", "b_maker"].includes(presetParam)) {
        const sel = document.getElementById("selPreset");
        sel.value = presetParam;
        sel.dispatchEvent(new Event("change"));
      } else if (samplePresets.taker.length) {
        const defaultOrder = samplePresets.taker[1] || samplePresets.taker[0];
        loadIntoQueryBar(defaultOrder);
        document.getElementById("selPreset").value = "s_inflight";
        await runServerAnalysis([toApiOrderPayload(readQueryBarOrder(defaultOrder.order_id), 1)]);
      }
      if (params.get("modal") === "batch") {
        openBatchModal();
      }
    })
    .catch(() => {
      syncStaticLabels();
    });
})();
