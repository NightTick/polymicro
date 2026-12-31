from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_copy_and_punctuation_hygiene():
    index_html = (REPO_ROOT / "src/polymicro/web/static/index.html").read_text(encoding="utf-8")
    app_js = (REPO_ROOT / "src/polymicro/web/static/app.js").read_text(encoding="utf-8")
    field_ref = (REPO_ROOT / "docs/FIELD_REFERENCE.md").read_text(encoding="utf-8")

    # Zero em-dashes across UI template, JS bundle, and FIELD_REFERENCE.md
    for label, content in (("index.html", index_html), ("app.js", app_js), ("FIELD_REFERENCE.md", field_ref)):
        assert "—" not in content and "——" not in content, f"Em-dash found in {label}"

    # Specific copy fix at app.js TAKEN_IN_FLIGHT
    assert "但在在途期间" not in app_js
    assert "但在途期间被其他交易者抢先吃掉。" in app_js

    # Zero backtick pockmarks around bare numbers/units in FIELD_REFERENCE.md prose & table descriptions
    no_fenced = re.sub(r"```[\s\S]*?```", "", field_ref)
    for ln_no, line in enumerate(no_fenced.splitlines(), 1):
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            target = cells[-1] if cells else ""
        else:
            target = line
        for span in re.findall(r"`([^`]+)`", target):
            assert not re.fullmatch(
                r"[\d.\-+%\s/<>=,()\[\]{}]+(ms|s|¢|bps|shares)?", span
            ), f"Line {ln_no} has numeric/unit backtick pockmark: `{span}`"


@pytest.mark.skipif(shutil.which("node") is None, reason="node runtime required for frontend JS harness")
def test_app_js_seven_coins_slug_preservation_paste_parser_cex_provenance_and_fail_closed():
    app_js_path = REPO_ROOT / "src/polymicro/web/static/app.js"
    harness = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

function makeElement(id, tag = "DIV", initVal = "") {
  const listeners = {};
  const classSet = new Set();
  const options = [];
  let val = initVal;
  const el = {
    id,
    tagName: tag,
    dataset: {},
    style: {},
    textContent: "",
    placeholder: "",
    disabled: false,
    checked: id === "chkCex",
    files: [],
    options,
    classList: {
      add: (...c) => c.forEach((x) => classSet.add(x)),
      remove: (...c) => c.forEach((x) => classSet.delete(x)),
      toggle: (c, force) => {
        const on = force === undefined ? !classSet.has(c) : Boolean(force);
        if (on) classSet.add(c); else classSet.delete(c);
      },
      contains: (c) => classSet.has(c),
    },
    appendChild(child) {
      if (tag === "SELECT" && child && child.tagName === "OPTION") {
        options.push(child);
      }
      return child;
    },
    setAttribute() {},
    getAttribute(k) { return this[k] || null; },
    addEventListener(ev, fn) {
      (listeners[ev] = listeners[ev] || []).push(fn);
    },
    dispatchEvent(evObj) {
      const fns = listeners[evObj.type] || [];
      fns.forEach((fn) => fn(evObj));
    },
    click() {
      this.dispatchEvent({ type: "click", target: this, preventDefault() {} });
    },
    focus() {},
    scrollIntoView() {},
    querySelectorAll(sel) {
      if (sel === "tr[data-ridx]") return this._rows || [];
      if (sel === "[data-sflt]") return [];
      return [];
    },
  };
  let html = "";
  Object.defineProperty(el, "innerHTML", {
    get() { return html; },
    set(v) {
      html = String(v);
      if (id === "blotterTbody") {
        const matches = [...html.matchAll(/<tr data-ridx="(\d+)"/g)];
        el._rows = matches.map((m) => {
          const rowListeners = {};
          return {
            getAttribute: (a) => (a === "data-ridx" ? m[1] : null),
            addEventListener: (ev, fn) => { (rowListeners[ev] = rowListeners[ev] || []).push(fn); },
            click: () => (rowListeners.click || []).forEach((fn) => fn()),
          };
        });
      }
    },
  });
  Object.defineProperty(el, "value", {
    get() { return val; },
    set(next) {
      const s = String(next ?? "");
      if (tag === "SELECT" && options.length > 0) {
        val = options.some((o) => o.value === s) ? s : "";
      } else {
        val = s;
      }
    },
  });
  return el;
}

const elements = {};
function getEl(id) {
  if (!elements[id]) {
    const selectIds = new Set(["sAsset", "sWindow", "sType", "sDir", "sStatus", "selPreset"]);
    const inputIds = new Set(["sPrice", "sShares", "sSendTs", "sAckTs", "inpOrderSearch", "orderFileInput", "chkCex"]);
    const tag = selectIds.has(id) ? "SELECT" : (id === "batchTextarea" ? "TEXTAREA" : (inputIds.has(id) ? "INPUT" : "DIV"));
    elements[id] = makeElement(id, tag);
  }
  return elements[id];
}

// Deliberately start #sAsset with ONLY BTC/ETH/SOL to prove dynamic non-BTC option injection works too
["BTC", "ETH", "SOL"].forEach((c) => getEl("sAsset").appendChild({ tagName: "OPTION", value: c, textContent: c }));
["5m", "15m"].forEach((w) => getEl("sWindow").appendChild({ tagName: "OPTION", value: w, textContent: w }));
["TAKER", "MAKER"].forEach((t) => getEl("sType").appendChild({ tagName: "OPTION", value: t, textContent: t }));
["BUY_UP", "BUY_DOWN", "SELL_UP", "SELL_DOWN"].forEach((d) => getEl("sDir").appendChild({ tagName: "OPTION", value: d, textContent: d }));
["KILLED", "FILLED", "UNFILLED", "REJECTED"].forEach((s) => getEl("sStatus").appendChild({ tagName: "OPTION", value: s, textContent: s }));

getEl("sAsset").value = "BTC";
getEl("sWindow").value = "5m";
getEl("sType").value = "TAKER";
getEl("sDir").value = "BUY_UP";
getEl("sPrice").value = "0.50";
getEl("sShares").value = "120";
getEl("sSendTs").value = "1798425651137.5";
getEl("sAckTs").value = "1798425651211.5";
getEl("sStatus").value = "KILLED";

let analyzePayloads = [];
let mockNextResponse = null;

const sandbox = {
  console,
  setTimeout: (fn) => { fn(); return 1; },
  clearTimeout: () => {},
  URLSearchParams,
  Blob: class {},
  URL: { createObjectURL: () => "blob:test" },
  Event: class { constructor(t) { this.type = t; } },
  navigator: { clipboard: { writeText: async () => {} } },
  fetch: async (url, opts) => {
    if (url === "/api/v1/samples") {
      return {
        ok: true,
        json: async () => ({
          rounds: [],
          presets: {
            taker: [
              {
                order_id: "PRE-XRP",
                slug: "xrp-updown-5m-1798425600",
                send_ts_ms: "1798425651137.5",
                ack_ts_ms: "1798425651211.5",
                type: "TAKER",
                side: "BUY",
                outcome: "UP",
                limit_price: "0.55",
                shares: "100",
                status: "KILLED",
              },
              {
                order_id: "PRE-HYPE",
                asset: "HYPE",
                window: "5m",
                send_ts_ms: "1798425652000",
                ack_ts_ms: "1798425652080",
                type: "TAKER",
                side: "BUY",
                outcome: "DOWN",
                limit_price: "0.45",
                shares: "120",
                status: "KILLED",
              },
            ],
            maker: [],
          },
        }),
      };
    }
    if (url === "/api/v1/analyze") {
      const body = JSON.parse(opts.body);
      analyzePayloads.push(body);
      return { ok: true, status: 200, json: async () => mockNextResponse(body) };
    }
    throw new Error("Unexpected fetch: " + url);
  },
  document: {
    documentElement: { lang: "zh-CN" },
    activeElement: { tagName: "BODY" },
    getElementById: getEl,
    createElement: (t) => ({ tagName: t.toUpperCase(), value: "", textContent: "", click() {} }),
    querySelectorAll: () => [],
    addEventListener: () => {},
  },
  window: null,
};
sandbox.window = {
  location: { search: "?lang=en", hash: "" },
  scrollTo: () => {},
};

const code = fs.readFileSync(process.argv[1], "utf8");
vm.runInNewContext(code, sandbox);

(async () => {
  mockNextResponse = (reqBody) => ({
    summary: { attempts: reqBody.orders.length, gap_affected: 0, gap_affected_pct: 0 },
    rounds: {
      "xrp-updown-5m-1798425600": { venues: [] },
      "hype-updown-5m-1798425600": { venues: ["OKX_SWAP"] },
    },
    verdicts: reqBody.orders.map((o) => ({
      slug: o.slug || `${o.asset.toLowerCase()}-updown-${o.window}-1798425600`,
      attempt_id: o.order_id,
      role: o.type,
      side: o.side,
      token_side: o.outcome,
      limit_price: o.limit_price,
      size: o.shares,
      send_ts_ms: o.send_ts_ms,
      ack_ts_ms: o.ack_ts_ms,
      status: o.status,
      outcome_code: "CANCELED_IN_FLIGHT",
      delta_vs_send_ms: 18.0,
      book_depth_at_send: 200,
      vanished_cancel_shares: 150,
      vanished_trade_shares: 0,
      primary_cex_impulse: o.asset === "HYPE" ? { venue: "OKX_SWAP", jump_bps: 7.19, lead_before_ref_ms: 82.5 } : null,
      timeline: [],
    })),
  });
  await new Promise((r) => setImmediate(r));
  // Verify rowsToCsv via btnFillCsvTpl preserves both slug and non-BTC assets (XRP, HYPE)
  getEl("btnFillCsvTpl").click();
  const csvTpl = getEl("batchTextarea").value;
  assert.match(csvTpl, /^order_id,slug,asset,window,/);
  assert.match(csvTpl, /PRE-XRP,xrp-updown-5m-1798425600,XRP,5m,/);
  assert.match(csvTpl, /PRE-HYPE,,HYPE,5m,/);
  // Also verify State 1 CEX provenance (impulse rendered on HYPE preset boot order)
  assert.match(getEl("summaryPane").innerHTML, /OKX_SWAP \+7\.19 bps/);
  analyzePayloads = [];

  const parseOrder = sandbox.window.polymicroParseOrderText;
  assert.equal(typeof parseOrder, "function", "window.polymicroParseOrderText must be exposed");

  // 1. All non-BTC coins (XRP, BNB, DOGE, HYPE + generic [A-Z0-9]{1,16}) & timestamp formats
  for (const coin of ["XRP", "BNB", "DOGE", "HYPE", "AVAX1"]) {
    const pJson = parseOrder(JSON.stringify({
      order_id: `O-${coin}`,
      asset: coin,
      window: "15m",
      send_ts_ms: 1798425651.1375, // 10-digit Unix seconds float
      ack_ts_ms: "+74",            // relative +ms ack
      type: "TAKER",
      side: "BUY",
      outcome: "DOWN",
      limit_price: 0.48,
      shares: 250,
      status: "KILLED",
    }));
    assert.equal(pJson.asset, coin);
    assert.equal(pJson.window, "15m");
    assert.equal(pJson.outcome, "DOWN");
    assert.equal(pJson.send_ts_ms, 1798425651137.5);
    assert.equal(pJson.ack_ts_ms, 1798425651211.5);
  }

  // 2. Python dict log line, key=val log snippet, 2-line CSV, and 1-line headerless CSV
  const pyLog = "2026-12-28 00:00:51.211 INFO [bot] order_done {'attempt_id': 'PY-1', 'slug': 'xrp-updown-5m-1798425600', 'role': 'TAKER', 'side': 'SELL', 'token_side': 'UP', 'limit_price': 0.63, 'size': 80, 'send_ts_ms': '2026-12-28 00:00:51.1375 UTC', 'ack_ts_ms': '74', 'status': 'CANCELED', 'filled_size': None}";
  const pPy = parseOrder(pyLog);
  assert.equal(pPy.order_id, "PY-1");
  assert.equal(pPy.slug, "xrp-updown-5m-1798425600");
  assert.equal(pPy.asset, "XRP");
  assert.equal(pPy.status, "UNFILLED");
  assert.equal(pPy.send_ts_ms, 1798416051137.5);
  assert.equal(pPy.ack_ts_ms, 1798416051211.5);

  const kvLog = "ts=123 order_id=KV-7 symbol=HYPE period=5m role=MAKER side=BUY outcome=UP px=0.44 qty=300 send_ts=2026-12-28T00:00:51.1375+00:00 rtt_ms=125.5 status=UNFILLED";
  const pKv = parseOrder(kvLog);
  assert.equal(pKv.asset, "HYPE");
  assert.equal(pKv.type, "MAKER");
  assert.equal(pKv.send_ts_ms, 1798416051137.5);
  assert.equal(pKv.ack_ts_ms, 1798416051263);

  const oneLineCsv = "ORD-T5,DOGE,5m,1798425651.1375,74,TAKER,BUY,UP,0.81,600,KILLED";
  const pCsv1 = parseOrder(oneLineCsv);
  assert.equal(pCsv1.asset, "DOGE");
  assert.equal(pCsv1.send_ts_ms, 1798425651137.5);
  assert.equal(pCsv1.ack_ts_ms, 1798425651211.5);

  const twoLineCsv = "order_id,asset,window,send_ts_ms,ack_ts_ms,type,side,outcome,limit_price,shares,status\nORD-BNB,BNB,15m,1798425651137.5,+80,TAKER,BUY,DOWN,0.35,90,KILLED";
  const pCsv2 = parseOrder(twoLineCsv);
  assert.equal(pCsv2.asset, "BNB");
  assert.equal(pCsv2.window, "15m");
  assert.equal(pCsv2.outcome, "DOWN");

  // 3. Batch modal: clicking non-BTC blotter row + reopening Edit Batch preserves XRP & slug, AND changing asset drops stale slug
  mockNextResponse = (reqBody) => ({
    summary: { attempts: reqBody.orders.length, gap_affected: 0, gap_affected_pct: 0 },
    rounds: {
      "xrp-updown-5m-1798425600": { venues: [] }, // zero CEX archive loaded
      "bnb-updown-5m-1798425600": { venues: ["BN_PERP", "OKX_SWAP"] }, // CEX archive loaded, no jump
    },
    verdicts: reqBody.orders.map((o) => ({
      slug: o.slug || `${o.asset.toLowerCase()}-updown-${o.window}-1798425600`,
      attempt_id: o.order_id,
      role: o.type,
      side: o.side,
      token_side: o.outcome,
      limit_price: o.limit_price,
      size: o.shares,
      send_ts_ms: o.send_ts_ms,
      ack_ts_ms: o.ack_ts_ms,
      status: o.status,
      outcome_code: "CANCELED_IN_FLIGHT",
      delta_vs_send_ms: 18.0,
      book_depth_at_send: 200,
      vanished_cancel_shares: 150,
      vanished_trade_shares: 0,
      primary_cex_impulse: null,
      timeline: [],
    })),
  });

  getEl("batchTextarea").value = JSON.stringify([
    {
      order_id: "B-XRP",
      slug: "xrp-updown-5m-1798425600",
      send_ts_ms: 1798425651137.5,
      ack_ts_ms: 1798425651211.5,
      type: "TAKER",
      side: "BUY",
      outcome: "UP",
      limit_price: 0.55,
      shares: 100,
      status: "KILLED",
    },
    {
      order_id: "B-BNB",
      asset: "BNB",
      window: "5m",
      send_ts_ms: 1798425652000,
      ack_ts_ms: 1798425652080,
      type: "TAKER",
      side: "BUY",
      outcome: "DOWN",
      limit_price: 0.45,
      shares: 120,
      status: "KILLED",
    },
  ]);

  getEl("btnRunBatchModal").click();
  await new Promise((r) => setImmediate(r));
  assert.equal(getEl("batchModalErr").textContent, "");
  assert.equal(analyzePayloads.length, 1);
  assert.equal(analyzePayloads[0].orders[0].asset, "XRP");
  assert.equal(analyzePayloads[0].orders[0].slug, "xrp-updown-5m-1798425600");
  assert.equal(analyzePayloads[0].orders[1].asset, "BNB");

  // 3-state CEX provenance check on row 0 (XRP: venues == []) vs row 1 (BNB: venues == ["BN_PERP", "OKX_SWAP"])
  const summaryRow0 = getEl("summaryPane").innerHTML;
  assert.match(summaryRow0, /CLOB-only attribution/);
  assert.doesNotMatch(summaryRow0, /No significant CEX jump/);

  // Click blotter row 1 (BNB), then click blotter row 0 (XRP) and verify query bar + single Diagnose keeps XRP & slug!
  getEl("blotterTbody")._rows[1].click();
  assert.equal(getEl("sAsset").value, "BNB");
  const summaryRow1 = getEl("summaryPane").innerHTML;
  assert.match(summaryRow1, /No significant CEX jump in prior 300ms/);

  getEl("blotterTbody")._rows[0].click();
  assert.equal(getEl("sAsset").value, "XRP");
  assert.equal(getEl("sAsset").dataset.slug, "xrp-updown-5m-1798425600");

  // Reopen Edit Batch when batchTextarea is cleared -> rowsToCsv(lastSubmittedOrders) preserves slug & XRP/BNB!
  // Note: clear lastBatchText by testing batch submit then single run: first check rowsToCsv via Edit Batch before single run
  getEl("batchTextarea").value = "";
  // Click Diagnose on single query bar -> sends XRP with preserved slug!
  getEl("btnRunSingle").click();
  await new Promise((r) => setImmediate(r));
  assert.equal(analyzePayloads.length, 2);
  assert.equal(analyzePayloads[1].orders[0].asset, "XRP");
  assert.equal(analyzePayloads[1].orders[0].slug, "xrp-updown-5m-1798425600");

  // Now change #sAsset from XRP to ETH -> stale xrp slug MUST be dropped!
  getEl("sAsset").value = "ETH";
  getEl("btnRunSingle").click();
  await new Promise((r) => setImmediate(r));
  assert.equal(analyzePayloads.length, 3);
  assert.equal(analyzePayloads[2].orders[0].asset, "ETH");
  assert.equal(analyzePayloads[2].orders[0].slug, undefined);

  // 4. Fail-closed validation in Batch Modal & single-order parser (zero fabrication of BTC / 5m / UP / 0.50 / 100 / KILLED!)
  const invalidBatchInputs = [
    "[]",
    '{"orders": []}',
    "order_id,asset,window,send_ts_ms,ack_ts_ms,type,side,outcome,limit_price,shares,status\nO1,XRP,5m,1798425651137,1798425651211,TAKER,BUY,NO,0.52,100,KILLED",
    "order_id,asset,window,send_ts_ms,ack_ts_ms,type,side,outcome,limit_price,shares,status\nO1,XRP,1h,1798425651137,1798425651211,TAKER,BUY,UP,0.52,100,KILLED",
    "order_id,asset,window,send_ts_ms,ack_ts_ms,type,side,outcome,limit_price,shares,status\nO1,XRP,5m,1798425651137,1798425651211,TAKER,LONG,UP,0.52,100,KILLED",
    "order_id,asset,window,send_ts_ms,ack_ts_ms,type,side,outcome,limit_price,shares,status\nO1,XRP,5m,1798425651137,1798425651211,TAKER,BUY,UP,0.52,100,PARTIAL",
    "order_id,asset,window,send_ts_ms,ack_ts_ms,type,side,outcome,limit_price,shares,status\nO1,,5m,1798425651137,1798425651211,TAKER,BUY,UP,0.52,100,KILLED",
    "order_id,asset,window,send_ts_ms,ack_ts_ms,type,side,outcome,limit_price,shares,status\nO1,XRP,5m,1798425651137,1798425651211,TAKER,BUY,UP,,100,KILLED",
    "order_id,asset,window,send_ts_ms,ack_ts_ms,type,side,outcome,limit_price,shares,status\nO1,XRP,5m,1798425651137,1798425651211,TAKER,BUY,UP,0.52,,KILLED",
    "order_id,asset,window,send_ts_ms,ack_ts_ms,type,side,outcome,limit_price,shares,status\nO1,XRP,5m,1798425651137,600000,TAKER,BUY,UP,0.52,100,KILLED",
  ];

  const prevCalls = analyzePayloads.length;
  for (const badTxt of invalidBatchInputs) {
    getEl("batchModalErr").textContent = "";
    getEl("batchTextarea").value = badTxt;
    getEl("btnRunBatchModal").click();
    await new Promise((r) => setImmediate(r));
    assert.notEqual(getEl("batchModalErr").textContent, "", `Expected fail-closed error for: ${badTxt}`);
  }
  assert.equal(analyzePayloads.length, prevCalls, "Invalid batches must never invoke /api/v1/analyze");

  console.log("ALL_JS_CHECKS_PASSED");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        ["node", "-e", harness, str(app_js_path)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"JS harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "ALL_JS_CHECKS_PASSED" in proc.stdout
