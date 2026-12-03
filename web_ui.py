#!/usr/bin/env python3
"""
Flask HTTP Control & Monitoring UI for Solana Watcher Bot.
Listens on 0.0.0.0:8080 by default.
"""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from flask import Flask, jsonify, render_template_string, request, send_file

BASE = os.path.dirname(os.path.abspath(__file__))
STATE_F = os.path.join(BASE, "state.json")
TRADES_F = os.path.join(BASE, "trades.jsonl")
STRATEGY_F = os.path.join(BASE, "strategy.json")
STRATEGIES_DIR = os.path.join(BASE, "strategies")
CAND_F = os.path.join(BASE, "candidates.json")
PRICE_F = os.path.join(BASE, "prices.json")
DASH_F = os.path.join(BASE, "dashboard.html")
LIVE_CFG_F = os.path.join(BASE, "live_config.json")
HISTORY_F = os.path.join(BASE, "equity_history.jsonl")

app = Flask(__name__)

# Background auto-loop state
_loop_lock = threading.Lock()
_loop_running = False
_loop_interval = 60
_loop_thread = None
_last_run_result = None
_last_run_at = None
_logs = []


def add_log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    _logs.append(f"[{ts}] {msg}")
    if len(_logs) > 200:
        del _logs[: len(_logs) - 200]


def read_json_safe(path: str, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def read_trades_safe(limit: int = 50):
    if not os.path.exists(TRADES_F):
        return []
    rows = []
    try:
        with open(TRADES_F, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:
                    pass
    except Exception:
        return []
    return list(reversed(rows[-limit:]))


def get_active_strategy() -> str:
    data = read_json_safe(STRATEGY_F, {})
    if isinstance(data, dict) and data.get("name"):
        return str(data["name"])
    return "balanced (default)"


def get_presets():
    if not os.path.isdir(STRATEGIES_DIR):
        return []
    return sorted(
        f[:-5] for f in os.listdir(STRATEGIES_DIR) if f.endswith(".json")
    )


def run_engine_cycle():
    global _last_run_result, _last_run_at
    try:
        collector_path = os.path.join(BASE, "collector.py")
        if os.path.exists(collector_path):
            cproc = subprocess.run(
                [sys.executable, collector_path],
                cwd=BASE,
                capture_output=True,
                text=True,
                timeout=60,
            )
            cout = (cproc.stdout or "").strip()
            cerr = (cproc.stderr or "").strip()
            add_log(f"Collector rc={cproc.returncode}: {cout.splitlines()[-1] if cout else cerr}")

        proc = subprocess.run(
            [sys.executable, os.path.join(BASE, "engine.py")],
            cwd=BASE,
            capture_output=True,
            text=True,
            timeout=60,
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        _last_run_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        if out:
            try:
                _last_run_result = json.loads(out.splitlines()[-1])
            except Exception:
                _last_run_result = {"raw": out}
        else:
            _last_run_result = {"ok": proc.returncode == 0, "stderr": err}

        if os.path.exists(os.path.join(BASE, "build_dashboard.py")):
            subprocess.run(
                [sys.executable, os.path.join(BASE, "build_dashboard.py")],
                cwd=BASE,
                capture_output=True,
                text=True,
                timeout=30,
            )
        add_log(f"Engine run rc={proc.returncode}: {out.splitlines()[-1] if out else err}")
        if isinstance(_last_run_result, dict) and _last_run_result.get("ok"):
            prices_data = read_json_safe(PRICE_F, {})
            hist_pt = {
                "ts": _last_run_at,
                "equity": _last_run_result.get("equity", 0),
                "cash": _last_run_result.get("cash", 0),
                "candidates": _last_run_result.get("candidates", 0),
                "passed": _last_run_result.get("passed", 0),
                "positions": _last_run_result.get("positions", 0),
                "sol_h1_pct": prices_data.get("sol_h1_pct"),
            }
            try:
                with open(HISTORY_F, "a", encoding="utf-8") as hf:
                    hf.write(json.dumps(hist_pt) + "\n")
            except Exception:
                pass
        return _last_run_result
    except Exception as e:
        add_log(f"Engine error: {e}")
        return {"ok": False, "error": str(e)}


def _loop_worker():
    global _loop_running
    add_log(f"Auto-loop started (interval={_loop_interval}s)")
    while True:
        with _loop_lock:
            if not _loop_running:
                break
            interval = _loop_interval
        run_engine_cycle()
        for _ in range(interval):
            with _loop_lock:
                if not _loop_running:
                    break
            time.sleep(1)
    add_log("Auto-loop stopped")


HTML_TEMPLATE = """<!doctype html>
<html lang="id">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Solami Watcher Bot — Control & Monitor</title>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet" />
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
  <style>
    :root {
      --bg: #f8fafc;
      --card: #ffffff;
      --border: #e2e8f0;
      --text: #0f172a;
      --muted: #64748b;
      --accent: #2563eb;
      --accent-hover: #1d4ed8;
      --green: #16a34a;
      --green-bg: #dcfce7;
      --red: #dc2626;
      --red-bg: #fee2e2;
      --amber: #d97706;
      --amber-bg: #fef3c7;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: 'Inter', 'Segoe UI', 'Roboto', sans-serif;
      font-variant-numeric: tabular-nums;
      line-height: 1.5;
    }
    .container {
      max-width: 1180px;
      margin: 0 auto;
      padding: 24px 20px 48px;
    }
    header {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      margin-bottom: 20px;
    }
    h1 {
      margin: 0;
      font-size: 22px;
      font-weight: 700;
      letter-spacing: -0.02em;
    }
    .sub {
      color: var(--muted);
      font-size: 13px;
      margin-top: 2px;
    }
    .badges {
      display: flex;
      gap: 8px;
      align-items: center;
      flex-wrap: wrap;
    }
    .badge {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 5px 11px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
      border: 1px solid var(--border);
      background: var(--card);
    }
    .badge.ok { background: var(--green-bg); color: var(--green); border-color: #bbf7d0; }
    .badge.warn { background: var(--amber-bg); color: var(--amber); border-color: #fde68a; }
    .badge.off { background: #f1f5f9; color: var(--muted); }
    .grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
      gap: 14px;
      margin-bottom: 20px;
    }
    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 16px 18px;
      box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
    }
    .card-label {
      font-size: 12px;
      font-weight: 600;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0.04em;
    }
    .card-val {
      font-size: 24px;
      font-weight: 700;
      margin-top: 6px;
    }
    .controls {
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      align-items: center;
      margin-bottom: 20px;
    }
    button, select, input {
      font-family: inherit;
      font-size: 13px;
      border-radius: 8px;
      border: 1px solid var(--border);
      padding: 8px 14px;
      background: var(--card);
      color: var(--text);
    }
    button {
      cursor: pointer;
      font-weight: 600;
      transition: background 0.15s, border-color 0.15s;
    }
    button.primary {
      background: var(--accent);
      color: #ffffff;
      border-color: var(--accent);
    }
    button.primary:hover { background: var(--accent-hover); }
    button.danger {
      background: var(--red);
      color: #ffffff;
      border-color: var(--red);
    }
    button.secondary:hover { background: #f1f5f9; }
    .section {
      margin-bottom: 20px;
    }
    .section-title {
      font-size: 15px;
      font-weight: 700;
      margin: 0 0 10px;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 13px;
    }
    th, td {
      text-align: left;
      padding: 10px 12px;
      border-bottom: 1px solid var(--border);
    }
    th {
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      color: var(--muted);
      background: #f8fafc;
    }
    .pos { color: var(--green); font-weight: 600; }
    .neg { color: var(--red); font-weight: 600; }
    pre.logs {
      margin: 0;
      background: #f8fafc;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px;
      font-family: 'Inter', 'Segoe UI', sans-serif;
      font-size: 12px;
      max-height: 240px;
      overflow-y: auto;
      white-space: pre-wrap;
      word-break: break-word;
    }
    .empty {
      color: var(--muted);
      font-size: 13px;
      padding: 12px 0;
    }
    a.link-btn {
      text-decoration: none;
      font-size: 12px;
      font-weight: 600;
      color: var(--accent);
    }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div>
        <h1>Solami Watcher Bot</h1>
        <div class="sub">HTTP Control &amp; Monitoring Panel (Paper Mode Default)</div>
      </div>
      <div class="badges">
        <span id="loopBadge" class="badge off">Loop: Stopped</span>
        <span id="modeBadge" class="badge warn">Mode: PAPER</span>
        <a class="link-btn" href="/forwardtest_simulation">Forward Test</a>
        <a class="link-btn" href="/backtest_simulation">Backtest</a>
        <a class="link-btn" href="/dashboard" target="_blank">Static Dashboard &rarr;</a>
      </div>
    </header>

    <div class="grid">
      <div class="card">
        <div class="card-label">Equity (Paper)</div>
        <div class="card-val" id="equityVal">$0.00</div>
      </div>
      <div class="card">
        <div class="card-label">Cash Tersedia</div>
        <div class="card-val" id="cashVal">$0.00</div>
      </div>
      <div class="card">
        <div class="card-label">Open Positions</div>
        <div class="card-val" id="posCount">0</div>
      </div>
      <div class="card">
        <div class="card-label">Active Strategy</div>
        <div class="card-val" style="font-size:18px" id="strategyVal">-</div>
      </div>
    </div>

    <div class="card section">
      <div class="section-title">Kontrol Bot</div>
      <div class="controls">
        <button class="secondary" onclick="runSetup()">Init Setup</button>
        <button class="primary" onclick="runOnce()">Run Engine Sekali</button>
        <label style="font-size:13px; color:var(--muted)">Interval (detik):</label>
        <input id="intervalInput" type="number" min="15" max="900" value="60" style="width:84px" />
        <button id="startLoopBtn" class="primary" onclick="startLoop()">Start Auto-Loop</button>
        <button id="stopLoopBtn" class="danger" onclick="stopLoop()">Stop Auto-Loop</button>
        <select id="strategySelect"></select>
        <button class="secondary" onclick="applyStrategy()">Terapkan Strategy</button>
        <button class="secondary" onclick="refreshStatus()">Refresh</button>
      </div>
      <div id="actionMsg" class="sub">Siap.</div>
    </div>

    <div class="grid" style="grid-template-columns: repeat(auto-fit, minmax(340px, 1fr));">
      <div class="card">
        <div class="section-title">
          <span>Peta Kandidat (Liquidity vs Change 1h %)</span>
          <span id="solRegimeBadge" class="badge off">SOL 1h: -</span>
        </div>
        <div style="height:240px; position:relative;"><canvas id="scatterChart"></canvas></div>
      </div>
      <div class="card">
        <div class="section-title">
          <span>Pipeline Penyaringan Bot</span>
          <span class="sub">Candidates &rarr; Watchlist &rarr; Positions</span>
        </div>
        <div style="height:240px; position:relative;"><canvas id="funnelChart"></canvas></div>
      </div>
      <div class="card">
        <div class="section-title">
          <span>Kurva Equity &amp; Cash (USD)</span>
          <span class="sub">Histori per Siklus</span>
        </div>
        <div style="height:240px; position:relative;"><canvas id="equityChart"></canvas></div>
      </div>
    </div>

    <div class="card section">
      <div class="section-title">
        <span>Open Positions</span>
        <span class="sub" id="lastRunAt">Belum pernah dijalankan</span>
      </div>
      <div id="positionsWrap"></div>
    </div>

    <div class="card section">
      <div class="section-title">Riwayat Trades Terbaru</div>
      <div id="tradesWrap"></div>
    </div>

    <div class="card section">
      <div class="section-title">Log Aktivitas</div>
      <pre id="logsBox" class="logs">Memuat log...</pre>
    </div>
  </div>

  <script>
    async function api(url, opts = {}) {
      const res = await fetch(url, {
        headers: { "Content-Type": "application/json" },
        ...opts,
      });
      return res.json();
    }

    function fmtUsd(v) {
      if (v === null || v === undefined || isNaN(v)) return "-";
      return "$" + Number(v).toFixed(2);
    }

    async function refreshStatus() {
      const d = await api("/api/status");
      document.getElementById("equityVal").textContent = fmtUsd(d.equity);
      document.getElementById("cashVal").textContent = fmtUsd(d.cash);
      document.getElementById("posCount").textContent = String(d.positions.length);
      document.getElementById("strategyVal").textContent = d.strategy;
      document.getElementById("lastRunAt").textContent = d.last_run_at ? ("Last run: " + d.last_run_at) : "Belum ada eksekusi di sesi ini";

      const lb = document.getElementById("loopBadge");
      if (d.loop_running) {
        lb.className = "badge ok";
        lb.textContent = "Loop: Running (" + d.loop_interval + "s)";
      } else {
        lb.className = "badge off";
        lb.textContent = "Loop: Stopped";
      }

      const sel = document.getElementById("strategySelect");
      if (sel.options.length === 0 && d.presets) {
        d.presets.forEach(p => {
          const opt = document.createElement("option");
          opt.value = p;
          opt.textContent = "Preset: " + p;
          sel.appendChild(opt);
        });
      }

      // Positions table
      const pw = document.getElementById("positionsWrap");
      if (!d.positions.length) {
        pw.innerHTML = '<div class="empty">Belum ada posisi terbuka.</div>';
      } else {
        let html = "<table><thead><tr><th>Symbol / Mint</th><th>Entry Price</th><th>Cost USD</th><th>Tokens</th><th>Probe</th></tr></thead><tbody>";
        d.positions.forEach(p => {
          html += `<tr>
            <td><strong>${p.symbol || "-"}</strong><div class="sub">${p.mint || ""}</div></td>
            <td>${p.entry_price ?? "-"}</td>
            <td>${fmtUsd(p.cost_usd)}</td>
            <td>${p.tokens ?? "-"}</td>
            <td>${p.is_probe ? "Probe ($1)" : "Full"}</td>
          </tr>`;
        });
        html += "</tbody></table>";
        pw.innerHTML = html;
      }

      // Trades table
      const tw = document.getElementById("tradesWrap");
      if (!d.trades.length) {
        tw.innerHTML = '<div class="empty">Belum ada riwayat trade.</div>';
      } else {
        let html = "<table><thead><tr><th>Waktu</th><th>Side</th><th>Symbol</th><th>USD</th><th>PnL</th><th>Alasan</th></tr></thead><tbody>";
        d.trades.forEach(t => {
          const pnl = t.pnl_usd;
          const cls = pnl > 0 ? "pos" : (pnl < 0 ? "neg" : "");
          html += `<tr>
            <td>${t.ts || t.time || "-"}</td>
            <td>${t.side || t.action || "-"}</td>
            <td>${t.symbol || t.mint || "-"}</td>
            <td>${fmtUsd(t.usd || t.amount_usd)}</td>
            <td class="${cls}">${pnl !== undefined ? fmtUsd(pnl) : "-"}</td>
            <td>${t.reason || "-"}</td>
          </tr>`;
        });
        html += "</tbody></table>";
        tw.innerHTML = html;
      }

      document.getElementById("logsBox").textContent = (d.logs && d.logs.length) ? d.logs.join("\\n") : "Belum ada log.";
      renderCharts(d);
    }

    let scatterChart = null;
    let funnelChart = null;
    let equityChart = null;
    Chart.defaults.font.family = "'Inter', 'Segoe UI', 'Roboto', sans-serif";
    Chart.defaults.color = "#475569";

    function renderCharts(d) {
      const sb = document.getElementById("solRegimeBadge");
      if (d.sol_h1_pct === null || d.sol_h1_pct === undefined) {
        sb.className = "badge off";
        sb.textContent = "SOL 1h: N/A";
      } else {
        const ok = Number(d.sol_h1_pct) > -3.0;
        sb.className = ok ? "badge ok" : "badge warn";
        sb.textContent = "SOL 1h: " + Number(d.sol_h1_pct).toFixed(2) + "%" + (ok ? " (Aman)" : " (Halt <= -3%)");
      }

      // 1. Scatter: Liquidity (USD) vs Price Change 1h (%)
      const cands = d.candidates || [];
      const normalPts = [];
      const watchPts = [];
      const posPts = [];
      cands.forEach(c => {
        if (c.liquidity_usd == null || c.price_change_h1_pct == null) return;
        const pt = {
          x: Number(c.liquidity_usd),
          y: Math.max(-95, Math.min(350, Number(c.price_change_h1_pct))),
          rawY: Number(c.price_change_h1_pct),
          symbol: c.symbol || "?",
          vol: c.volume_1h_usd || 0,
          age: c.age_min,
          txns: c.txns_h1 || 0,
        };
        if (c.in_pos) posPts.push(pt);
        else if (c.in_watch) watchPts.push(pt);
        else normalPts.push(pt);
      });

      const scatterCtx = document.getElementById("scatterChart").getContext("2d");
      if (scatterChart) scatterChart.destroy();
      scatterChart = new Chart(scatterCtx, {
        type: "scatter",
        data: {
          datasets: [
            { label: "Kandidat Lain", data: normalPts, backgroundColor: "#94a3b8", pointRadius: 4 },
            { label: "Watchlist (Pass)", data: watchPts, backgroundColor: "#16a34a", pointRadius: 6 },
            { label: "Open Position", data: posPts, backgroundColor: "#2563eb", pointRadius: 7 },
          ],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          animation: false,
          scales: {
            x: { type: "logarithmic", title: { display: true, text: "Liquidity (USD, log)" }, grid: { color: "#f1f5f9" } },
            y: { title: { display: true, text: "Change 1h (%)" }, grid: { color: "#f1f5f9" } },
          },
          plugins: {
            tooltip: {
              callbacks: {
                label: (ctx) => {
                  const r = ctx.raw;
                  return `${r.symbol}: Liq $${Math.round(r.x).toLocaleString()} | 1h ${r.rawY.toFixed(1)}% | Vol $${Math.round(r.vol).toLocaleString()} | Txns ${r.txns}`;
                },
              },
            },
          },
        },
      });

      // 2. Funnel bar chart
      const funnelCtx = document.getElementById("funnelChart").getContext("2d");
      if (funnelChart) funnelChart.destroy();
      funnelChart = new Chart(funnelCtx, {
        type: "bar",
        data: {
          labels: ["Candidates", "Watchlist", "Open Positions"],
          datasets: [{
            label: "Jumlah Token",
            data: [cands.length, d.watch_count || 0, (d.positions || []).length],
            backgroundColor: ["#64748b", "#16a34a", "#2563eb"],
            borderRadius: 6,
          }],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          animation: false,
          plugins: { legend: { display: false } },
          scales: {
            y: { beginAtZero: true, ticks: { precision: 0 }, grid: { color: "#f1f5f9" } },
            x: { grid: { display: false } },
          },
        },
      });

      // 3. Equity & Cash curve
      const hist = d.history || [];
      const labels = hist.length ? hist.map(h => (h.ts || "").slice(11, 19)) : ["Now"];
      const eqData = hist.length ? hist.map(h => h.equity) : [d.equity];
      const cashData = hist.length ? hist.map(h => h.cash) : [d.cash];
      const eqCtx = document.getElementById("equityChart").getContext("2d");
      if (equityChart) equityChart.destroy();
      equityChart = new Chart(eqCtx, {
        type: "line",
        data: {
          labels,
          datasets: [
            { label: "Equity ($)", data: eqData, borderColor: "#2563eb", backgroundColor: "rgba(37,99,235,0.08)", fill: true, tension: 0.25 },
            { label: "Cash ($)", data: cashData, borderColor: "#16a34a", borderDash: [4, 4], fill: false, tension: 0.25 },
          ],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          animation: false,
          scales: {
            y: { grid: { color: "#f1f5f9" } },
            x: { grid: { display: false } },
          },
        },
      });
    }

    async function runSetup() {
      document.getElementById("actionMsg").textContent = "Menjalankan setup.py...";
      const r = await api("/api/setup", { method: "POST" });
      document.getElementById("actionMsg").textContent = r.message || JSON.stringify(r);
      refreshStatus();
    }

    async function runOnce() {
      document.getElementById("actionMsg").textContent = "Menjalankan engine.py...";
      const r = await api("/api/run-once", { method: "POST" });
      document.getElementById("actionMsg").textContent = "Selesai: " + JSON.stringify(r.result);
      refreshStatus();
    }

    async function startLoop() {
      const interval = parseInt(document.getElementById("intervalInput").value || "60", 10);
      const r = await api("/api/loop/start", { method: "POST", body: JSON.stringify({ interval }) });
      document.getElementById("actionMsg").textContent = r.message;
      refreshStatus();
    }

    async function stopLoop() {
      const r = await api("/api/loop/stop", { method: "POST" });
      document.getElementById("actionMsg").textContent = r.message;
      refreshStatus();
    }

    async function applyStrategy() {
      const preset = document.getElementById("strategySelect").value;
      const r = await api("/api/strategy", { method: "POST", body: JSON.stringify({ preset }) });
      document.getElementById("actionMsg").textContent = r.message;
      refreshStatus();
    }

    refreshStatus();
    setInterval(refreshStatus, 5000);
  </script>
</body>
</html>
"""


@app.route("/")
def index():
    return render_template_string(HTML_TEMPLATE)


@app.route("/dashboard")
def static_dashboard():
    if os.path.exists(DASH_F):
        return send_file(DASH_F)
    return "dashboard.html belum dibuat. Klik 'Init Setup' atau 'Run Engine Sekali' dulu.", 404


@app.route("/api/status")
def api_status():
    state = read_json_safe(STATE_F, {})
    positions_raw = state.get("positions") or {}
    if isinstance(positions_raw, dict):
        positions = [{"mint": k, **v} for k, v in positions_raw.items()]
        pos_mints = set(positions_raw.keys())
    elif isinstance(positions_raw, list):
        positions = positions_raw
        pos_mints = {p.get("mint") for p in positions_raw if isinstance(p, dict)}
    else:
        positions = []
        pos_mints = set()

    watch_raw = state.get("watch") or {}
    watch_mints = set(watch_raw.keys()) if isinstance(watch_raw, dict) else set()

    cands_raw = read_json_safe(CAND_F, [])
    candidates = []
    if isinstance(cands_raw, list):
        for c in cands_raw:
            if not isinstance(c, dict):
                continue
            m = c.get("mint")
            buys = c.get("txns_h1_buys")
            sells = c.get("txns_h1_sells")
            txns = (buys or 0) + (sells or 0) if (buys is not None or sells is not None) else None
            candidates.append({
                "mint": m,
                "symbol": c.get("symbol"),
                "price_usd": c.get("price_usd"),
                "liquidity_usd": c.get("liquidity_usd"),
                "volume_1h_usd": c.get("volume_1h_usd"),
                "price_change_h1_pct": c.get("price_change_h1_pct"),
                "age_min": c.get("age_min"),
                "txns_h1": txns,
                "in_watch": m in watch_mints,
                "in_pos": m in pos_mints,
            })

    prices_data = read_json_safe(PRICE_F, {})
    history = []
    if os.path.exists(HISTORY_F):
        try:
            with open(HISTORY_F, "r", encoding="utf-8") as hf:
                for line in hf:
                    line = line.strip()
                    if line:
                        try:
                            history.append(json.loads(line))
                        except Exception:
                            pass
        except Exception:
            pass

    with _loop_lock:
        running = _loop_running
        interval = _loop_interval

    return jsonify({
        "ok": True,
        "mode": "PAPER",
        "live_configured": os.path.exists(LIVE_CFG_F),
        "equity": state.get("equity", 100.0 if not state else 0.0),
        "cash": state.get("cash", 100.0 if not state else 0.0),
        "positions": positions,
        "trades": read_trades_safe(30),
        "strategy": get_active_strategy(),
        "presets": get_presets(),
        "candidates_exists": os.path.exists(CAND_F),
        "prices_exists": os.path.exists(PRICE_F),
        "candidates": candidates,
        "watch_count": len(watch_mints),
        "sol_h1_pct": prices_data.get("sol_h1_pct") if isinstance(prices_data, dict) else None,
        "history": history[-60:],
        "loop_running": running,
        "loop_interval": interval,
        "last_run_at": _last_run_at,
        "last_run_result": _last_run_result,
        "logs": _logs[-60:],
    })


@app.route("/api/setup", methods=["POST"])
def api_setup():
    try:
        proc = subprocess.run(
            [sys.executable, os.path.join(BASE, "setup.py")],
            cwd=BASE,
            capture_output=True,
            text=True,
            timeout=60,
        )
        msg = (proc.stdout or proc.stderr or "").strip()
        add_log(f"setup.py rc={proc.returncode}")
        return jsonify({"ok": proc.returncode == 0, "message": msg[:500]})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)}), 500


@app.route("/api/run-once", methods=["POST"])
def api_run_once():
    result = run_engine_cycle()
    return jsonify({"ok": True, "result": result})


@app.route("/api/loop/start", methods=["POST"])
def api_loop_start():
    global _loop_running, _loop_interval, _loop_thread
    body = request.get_json(silent=True) or {}
    interval = max(15, min(900, int(body.get("interval", 60))))
    with _loop_lock:
        _loop_interval = interval
        if _loop_running:
            return jsonify({"ok": True, "message": f"Auto-loop sudah berjalan ({interval}s)."})
        _loop_running = True
        _loop_thread = threading.Thread(target=_loop_worker, daemon=True)
        _loop_thread.start()
    return jsonify({"ok": True, "message": f"Auto-loop dimulai (interval {interval}s)."})


@app.route("/api/loop/stop", methods=["POST"])
def api_loop_stop():
    global _loop_running
    with _loop_lock:
        _loop_running = False
    return jsonify({"ok": True, "message": "Permintaan stop auto-loop dikirim."})


@app.route("/api/strategy", methods=["POST"])
def api_strategy():
    body = request.get_json(silent=True) or {}
    preset = str(body.get("preset", "")).strip()
    src = os.path.join(STRATEGIES_DIR, f"{preset}.json")
    if not preset or not os.path.exists(src):
        return jsonify({"ok": False, "message": f"Preset '{preset}' tidak ditemukan."}), 400
    shutil.copyfile(src, STRATEGY_F)
    add_log(f"Strategy switched to preset '{preset}'")
    return jsonify({"ok": True, "message": f"Strategy diubah ke '{preset}'."})


SIM_TEMPLATE = """<!doctype html>
<html lang="id">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{{ title }} — Solami Watcher Bot</title>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet" />
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
  <style>
    :root {
      --bg: #f8fafc; --card: #ffffff; --border: #e2e8f0;
      --text: #0f172a; --muted: #64748b; --accent: #2563eb; --accent-hover: #1d4ed8;
      --green: #16a34a; --green-bg: #dcfce7; --red: #dc2626; --amber: #d97706; --amber-bg: #fef3c7;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; background: var(--bg); color: var(--text);
      font-family: 'Inter', 'Segoe UI', 'Roboto', sans-serif;
      font-variant-numeric: tabular-nums; line-height: 1.5;
    }
    .container { max-width: 1200px; margin: 0 auto; padding: 24px 20px 48px; }
    header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 20px; }
    h1 { margin: 0; font-size: 22px; font-weight: 700; letter-spacing: -0.02em; }
    .sub { color: var(--muted); font-size: 13px; margin-top: 2px; }
    .nav { display: flex; gap: 12px; align-items: center; flex-wrap: wrap; }
    .nav a { text-decoration: none; font-size: 13px; font-weight: 600; color: var(--accent); padding: 6px 10px; border-radius: 8px; }
    .nav a.active { background: #dbeafe; color: #1e40af; }
    .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px 18px; box-shadow: 0 1px 2px rgba(15,23,42,0.04); margin-bottom: 16px; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 12px; margin-bottom: 16px; }
    .card-label { font-size: 11px; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }
    .card-val { font-size: 22px; font-weight: 700; margin-top: 4px; }
    .controls { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
    button, select, input {
      font-family: inherit; font-size: 13px; border-radius: 8px;
      border: 1px solid var(--border); padding: 7px 12px; background: var(--card); color: var(--text);
    }
    button { cursor: pointer; font-weight: 600; }
    button.primary { background: var(--accent); color: #fff; border-color: var(--accent); }
    button.primary:hover { background: var(--accent-hover); }
    button.secondary:hover { background: #f1f5f9; }
    .badge { display: inline-flex; align-items: center; padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; border: 1px solid var(--border); }
    .badge.ok { background: var(--green-bg); color: var(--green); border-color: #bbf7d0; }
    .badge.warn { background: var(--amber-bg); color: var(--amber); border-color: #fde68a; }
    .badge.off { background: #f1f5f9; color: var(--muted); }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; padding: 9px 10px; border-bottom: 1px solid var(--border); }
    th { font-size: 11px; text-transform: uppercase; color: var(--muted); background: #f8fafc; }
    .pos { color: var(--green); font-weight: 600; }
    .neg { color: var(--red); font-weight: 600; }
    .slider-row { display: flex; align-items: center; gap: 12px; margin-top: 12px; }
    input[type=range] { flex: 1; padding: 0; border: none; }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div>
        <h1>{{ title }}</h1>
        <div class="sub">{{ subtitle }}</div>
      </div>
      <div class="nav">
        <a href="/">Monitor</a>
        <a href="/forwardtest_simulation" class="{{ 'active' if mode == 'forwardtest' else '' }}">Forward Test</a>
        <a href="/backtest_simulation" class="{{ 'active' if mode == 'backtest' else '' }}">Backtest</a>
      </div>
    </header>

    <div class="card">
      <div class="controls">
        {% if mode == 'backtest' %}
        <label class="sub">Lookback:</label>
        <select id="hoursSelect">
          <option value="6">6 Jam</option>
          <option value="12">12 Jam</option>
          <option value="24" selected>24 Jam</option>
          <option value="48">48 Jam</option>
        </select>
        <button class="secondary" onclick="fetchBacktest()">Ambil Data Historis (GeckoTerminal)</button>
        {% endif %}
        <label class="sub">Mulai:</label>
        <select id="startSelect"></select>
        <label class="sub">Selesai:</label>
        <select id="endSelect"></select>
        <label class="sub">Strategi:</label>
        <select id="presetSelect">
          <option value="balanced">balanced</option>
          <option value="aggressive" selected>aggressive</option>
          <option value="conservative">conservative</option>
        </select>
        <label class="sub">Max Down 1h:</label>
        <select id="downSelect">
          <option value="-20">Default (-20%)</option>
          <option value="0">Hanya Hijau (0%)</option>
        </select>
        <button class="primary" onclick="runSimulation()">Jalankan Simulasi</button>
      </div>
      <div id="simStatus" class="sub" style="margin-top:8px;">Memuat info dataset...</div>
    </div>

    <div class="card">
      <div class="controls">
        <button class="primary" onclick="playSim()">Play</button>
        <button class="secondary" onclick="pauseSim()">Pause</button>
        <button class="secondary" onclick="resetSim()">Reset</button>
        <label class="sub">Kecepatan:</label>
        <select id="speedSelect" onchange="updateSpeed()">
          <option value="1000">1x (1s/frame)</option>
          <option value="500" selected>2x (0.5s/frame)</option>
          <option value="200">5x (0.2s/frame)</option>
          <option value="100">10x (0.1s/frame)</option>
        </select>
        <span id="frameLabel" class="badge off">Frame: 0 / 0</span>
        <span id="timeLabel" class="badge off">-</span>
        <span id="solBadge" class="badge off">SOL 1h: -</span>
      </div>
      <div class="slider-row">
        <input id="timelineSlider" type="range" min="0" max="0" value="0" oninput="seekFrame(this.value)" />
      </div>
    </div>

    <div class="grid">
      <div class="card"><div class="card-label">Equity Simulasi</div><div class="card-val" id="eqVal">$100.00</div></div>
      <div class="card"><div class="card-label">Cash</div><div class="card-val" id="cashVal">$100.00</div></div>
      <div class="card"><div class="card-label">Open Positions</div><div class="card-val" id="posVal">0</div></div>
      <div class="card"><div class="card-label">Watchlist</div><div class="card-val" id="watchVal">0</div></div>
    </div>

    <div class="grid" style="grid-template-columns: repeat(auto-fit, minmax(360px, 1fr));">
      <div class="card">
        <div class="card-label" style="margin-bottom:8px;">Kurva Equity &amp; Cash</div>
        <div style="height:240px; position:relative;"><canvas id="simEqChart"></canvas></div>
      </div>
      <div class="card">
        <div class="card-label" style="margin-bottom:8px;">Peta Kandidat (Liquidity vs Change 1h %)</div>
        <div style="height:240px; position:relative;"><canvas id="simScatterChart"></canvas></div>
      </div>
    </div>

    <div class="card">
      <div class="card-label" style="margin-bottom:8px;">Open Positions pada Frame Ini</div>
      <div id="simPosWrap" class="sub">Belum ada posisi.</div>
    </div>

    <div class="card">
      <div class="card-label" style="margin-bottom:8px;">Riwayat Eksekusi Simulasi (Fills)</div>
      <div id="simFillsWrap" class="sub">Belum ada transaksi.</div>
    </div>
  </div>

  <script>
    const SIM_MODE = "{{ mode }}";
    let frames = [];
    let curIdx = 0;
    let timer = null;
    let eqChart = null;
    let scChart = null;
    Chart.defaults.font.family = "'Inter', 'Segoe UI', 'Roboto', sans-serif";
    Chart.defaults.color = "#475569";

    async function api(url, opts = {}) {
      const res = await fetch(url, { headers: { "Content-Type": "application/json" }, ...opts });
      return res.json();
    }

    function fmtUsd(v) {
      if (v === null || v === undefined || isNaN(v)) return "-";
      return "$" + Number(v).toFixed(2);
    }

    async function loadInfo() {
      const d = await api("/api/sim/info?mode=" + SIM_MODE);
      const ss = document.getElementById("startSelect");
      const es = document.getElementById("endSelect");
      ss.innerHTML = ""; es.innerHTML = "";
      if (!d.timestamps || !d.timestamps.length) {
        document.getElementById("simStatus").textContent = SIM_MODE === "backtest"
          ? "Belum ada cache backtest. Klik 'Ambil Data Historis (GeckoTerminal)' terlebih dahulu."
          : "Belum ada rekaman forward test. Tunggu auto-loop collector berjalan beberapa siklus.";
        return;
      }
      d.timestamps.forEach((t, i) => {
        const o1 = new Option(t.ts_iso, t.ts);
        const o2 = new Option(t.ts_iso, t.ts);
        ss.add(o1); es.add(o2);
      });
      ss.selectedIndex = 0;
      es.selectedIndex = d.timestamps.length - 1;
      document.getElementById("simStatus").textContent = `Tersedia ${d.timestamps.length} frame nyata` + (d.fetched_at ? ` (diambil ${d.fetched_at})` : "") + ".";
    }

    async function fetchBacktest() {
      const hours = parseInt(document.getElementById("hoursSelect").value, 10);
      document.getElementById("simStatus").textContent = "Mengambil data historis 5m OHLCV dari GeckoTerminal + RugCheck (sekitar 10-20 detik)...";
      const r = await api("/api/sim/fetch-backtest", { method: "POST", body: JSON.stringify({ hours }) });
      if (!r.ok) {
        document.getElementById("simStatus").textContent = "Gagal: " + (r.error || "error");
        return;
      }
      await loadInfo();
      await runSimulation();
    }

    async function runSimulation() {
      pauseSim();
      const start_ts = document.getElementById("startSelect").value;
      const end_ts = document.getElementById("endSelect").value;
      const preset = document.getElementById("presetSelect").value;
      const max_down_h1 = parseFloat(document.getElementById("downSelect").value);
      document.getElementById("simStatus").textContent = "Menjalankan simulasi engine.py...";
      const r = await api("/api/sim/run", {
        method: "POST",
        body: JSON.stringify({ mode: SIM_MODE, preset, max_down_h1, start_ts, end_ts }),
      });
      if (!r.ok) {
        document.getElementById("simStatus").textContent = "Error: " + r.error;
        return;
      }
      frames = r.frames || [];
      curIdx = 0;
      const sl = document.getElementById("timelineSlider");
      sl.max = Math.max(0, frames.length - 1);
      sl.value = 0;
      document.getElementById("simStatus").textContent = `Simulasi siap: ${frames.length} frame (${r.start_iso} s.d. ${r.end_iso}) | Equity akhir: ${fmtUsd(r.final_equity)}`;
      renderFrame(0);
    }

    function renderFrame(idx) {
      if (!frames.length) return;
      curIdx = Math.max(0, Math.min(frames.length - 1, idx));
      document.getElementById("timelineSlider").value = curIdx;
      const f = frames[curIdx];
      document.getElementById("frameLabel").textContent = `Frame: ${curIdx + 1} / ${frames.length}`;
      document.getElementById("timeLabel").textContent = f.ts_iso || "-";
      document.getElementById("eqVal").textContent = fmtUsd(f.equity);
      document.getElementById("cashVal").textContent = fmtUsd(f.cash);
      document.getElementById("posVal").textContent = String((f.positions || []).length);
      document.getElementById("watchVal").textContent = String(f.watch_count || 0);

      const sb = document.getElementById("solBadge");
      if (f.sol_h1_pct === null || f.sol_h1_pct === undefined) {
        sb.className = "badge off"; sb.textContent = "SOL 1h: N/A";
      } else {
        const ok = Number(f.sol_h1_pct) > -3.0;
        sb.className = ok ? "badge ok" : "badge warn";
        sb.textContent = `SOL 1h: ${Number(f.sol_h1_pct).toFixed(2)}%`;
      }

      // Equity curve up to curIdx
      const slice = frames.slice(0, curIdx + 1);
      const eqCtx = document.getElementById("simEqChart").getContext("2d");
      if (eqChart) eqChart.destroy();
      eqChart = new Chart(eqCtx, {
        type: "line",
        data: {
          labels: slice.map(s => (s.ts_iso || "").slice(11, 16)),
          datasets: [
            { label: "Equity ($)", data: slice.map(s => s.equity), borderColor: "#2563eb", backgroundColor: "rgba(37,99,235,0.08)", fill: true, tension: 0.2 },
            { label: "Cash ($)", data: slice.map(s => s.cash), borderColor: "#16a34a", borderDash: [4, 4], fill: false, tension: 0.2 },
          ],
        },
        options: { responsive: true, maintainAspectRatio: false, animation: false, scales: { y: { grid: { color: "#f1f5f9" } }, x: { grid: { display: false } } } },
      });

      // Scatter chart for current frame
      const norm = [], watch = [], pos = [];
      (f.candidates || []).forEach(c => {
        if (!c.liquidity_usd || c.price_change_h1_pct == null) return;
        const pt = { x: Number(c.liquidity_usd), y: Math.max(-95, Math.min(350, Number(c.price_change_h1_pct))), rawY: Number(c.price_change_h1_pct), symbol: c.symbol || "?" };
        if (c.in_pos) pos.push(pt);
        else if (c.in_watch) watch.push(pt);
        else norm.push(pt);
      });
      const scCtx = document.getElementById("simScatterChart").getContext("2d");
      if (scChart) scChart.destroy();
      scChart = new Chart(scCtx, {
        type: "scatter",
        data: {
          datasets: [
            { label: "Kandidat", data: norm, backgroundColor: "#94a3b8", pointRadius: 4 },
            { label: "Watchlist", data: watch, backgroundColor: "#16a34a", pointRadius: 6 },
            { label: "Position", data: pos, backgroundColor: "#2563eb", pointRadius: 7 },
          ],
        },
        options: {
          responsive: true, maintainAspectRatio: false, animation: false,
          scales: { x: { type: "logarithmic", grid: { color: "#f1f5f9" } }, y: { grid: { color: "#f1f5f9" } } },
          plugins: { tooltip: { callbacks: { label: (ctx) => `${ctx.raw.symbol}: Liq $${Math.round(ctx.raw.x).toLocaleString()} | 1h ${ctx.raw.rawY.toFixed(1)}%` } } },
        },
      });

      // Open positions
      const pw = document.getElementById("simPosWrap");
      if (!f.positions || !f.positions.length) {
        pw.innerHTML = '<div class="sub">Tidak ada posisi terbuka pada frame ini.</div>';
      } else {
        let h = "<table><thead><tr><th>Symbol</th><th>Entry</th><th>Last Price</th><th>Cost USD</th><th>Probe</th></tr></thead><tbody>";
        f.positions.forEach(p => {
          h += `<tr><td><strong>${p.symbol || "-"}</strong></td><td>${p.entry_price}</td><td>${p.last_price}</td><td>${fmtUsd(p.cost_usd)}</td><td>${p.probe ? "Probe ($1)" : "Full"}</td></tr>`;
        });
        pw.innerHTML = h + "</tbody></table>";
      }

      // Accumulated fills up to curIdx
      const allFills = [];
      slice.forEach(s => (s.fills || []).forEach(fl => allFills.push({ ...fl, frame_iso: s.ts_iso })));
      const fw = document.getElementById("simFillsWrap");
      if (!allFills.length) {
        fw.innerHTML = '<div class="sub">Belum ada eksekusi hingga frame ini.</div>';
      } else {
        let h = "<table><thead><tr><th>Waktu</th><th>Side</th><th>Symbol</th><th>Price</th><th>Size USD</th><th>PnL</th><th>Alasan</th></tr></thead><tbody>";
        allFills.slice().reverse().slice(0, 40).forEach(t => {
          const pnl = t.pnl_usd;
          const cls = pnl > 0 ? "pos" : (pnl < 0 ? "neg" : "");
          h += `<tr><td>${t.frame_iso}</td><td>${t.side}</td><td>${t.symbol}</td><td>${t.price}</td><td>${fmtUsd(t.size_usd)}</td><td class="${cls}">${pnl !== undefined ? fmtUsd(pnl) : "-"}</td><td>${t.reason || "-"}</td></tr>`;
        });
        fw.innerHTML = h + "</tbody></table>";
      }
    }

    function playSim() {
      if (!frames.length) return;
      pauseSim();
      const ms = parseInt(document.getElementById("speedSelect").value, 10);
      timer = setInterval(() => {
        if (curIdx >= frames.length - 1) { pauseSim(); return; }
        renderFrame(curIdx + 1);
      }, ms);
    }

    function pauseSim() { if (timer) { clearInterval(timer); timer = null; } }
    function resetSim() { pauseSim(); renderFrame(0); }
    function seekFrame(val) { pauseSim(); renderFrame(parseInt(val, 10)); }
    function updateSpeed() { if (timer) playSim(); }

    loadInfo();
  </script>
</body>
</html>
"""


@app.route("/forwardtest_simulation")
def forwardtest_simulation():
    return render_template_string(
        SIM_TEMPLATE,
        mode="forwardtest",
        title="Forward Test Simulation",
        subtitle="Replay visual dari rekaman data nyata DexScreener & RugCheck yang terkumpul",
    )


@app.route("/backtest_simulation")
def backtest_simulation():
    return render_template_string(
        SIM_TEMPLATE,
        mode="backtest",
        title="Backtest Simulation",
        subtitle="Simulasi historis 5-menit menggunakan data nyata OHLCV GeckoTerminal & RugCheck",
    )


@app.route("/api/sim/info")
def api_sim_info():
    from sim_engine import load_backtest_cache, load_forwardtest_snapshots

    mode = request.args.get("mode", "forwardtest")
    if mode == "backtest":
        cache = load_backtest_cache() or {}
        snaps = cache.get("snapshots") or []
        fetched_at = cache.get("fetched_at")
    else:
        snaps = load_forwardtest_snapshots()
        fetched_at = None

    timestamps = [{"ts": s["ts"], "ts_iso": s["ts_iso"]} for s in snaps if "ts" in s]
    return jsonify({"ok": True, "mode": mode, "fetched_at": fetched_at, "timestamps": timestamps})


@app.route("/api/sim/fetch-backtest", methods=["POST"])
def api_sim_fetch_backtest():
    from sim_engine import build_backtest_dataset

    body = request.get_json(silent=True) or {}
    hours = max(6, min(48, int(body.get("hours", 24))))
    try:
        payload = build_backtest_dataset(hours=hours)
        return jsonify({
            "ok": True,
            "fetched_at": payload.get("fetched_at"),
            "snapshots": len(payload.get("snapshots") or []),
            "pools": payload.get("pool_count", 0),
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/sim/run", methods=["POST"])
def api_sim_run():
    from sim_engine import load_backtest_cache, load_forwardtest_snapshots, simulate_snapshots

    body = request.get_json(silent=True) or {}
    mode = body.get("mode", "forwardtest")
    preset = body.get("preset", "balanced")
    max_down_h1 = body.get("max_down_h1")
    start_ts = body.get("start_ts")
    end_ts = body.get("end_ts")

    if mode == "backtest":
        cache = load_backtest_cache() or {}
        snaps = cache.get("snapshots") or []
    else:
        snaps = load_forwardtest_snapshots()

    res = simulate_snapshots(
        snaps,
        preset=preset,
        max_down_h1=max_down_h1,
        start_ts=start_ts,
        end_ts=end_ts,
    )
    return jsonify(res)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    add_log(f"Flask UI started on 0.0.0.0:{port}")
    app.run(host="0.0.0.0", port=port, debug=False)
