import csv
import io
import os
import sqlite3

from flask import Flask, Response, jsonify, render_template_string, request

DB_FILE = "/home/f2f/Documents/wq_system/testing_scripts/db/exo2_data.db"
app = Flask(__name__)

# Columns to hide from chart dropdowns (metadata/clock fields)
NON_PLOT_COLS = {"id", "timestamp_local", "timestamp_utc", "sonde_date", "sonde_time"}

HTML_TEMPLATE = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>YSI EXO2 Water Quality Dashboard</title>
  <script src="https://jsdelivr.net"></script>
  <style>
    body { font-family: system-ui, -apple-system, sans-serif; margin: 0; background: #0f172a; color: #e2e8f0; }
    header { background: #1e293b; padding: 1rem 1.5rem; display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid #334155; }
    h1 { margin: 0; font-size: 1.25rem; }
    .controls { display: flex; gap: 0.75rem; align-items: center; }
    select, a.btn { background: #334155; color: #f8fafc; border: 1px solid #475569; padding: 0.45rem 0.75rem; border-radius: 6px; text-decoration: none; font-size: 0.9rem; cursor: pointer; }
    a.btn:hover { background: #475569; }
    .container { max-width: 1200px; margin: 1.5rem auto; padding: 0 1rem; }
    .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 1rem; margin-bottom: 1.5rem; }
    .card { background: #1e293b; border: 1px solid #334155; border-radius: 8px; padding: 1rem; }
    .card .label { font-size: 0.8rem; color: #94a3b8; text-transform: uppercase; letter-spacing: 0.04em; }
    .card .value { font-size: 1.5rem; font-weight: 700; margin-top: 0.35rem; color: #38bdf8; }
    .panel { background: #1e293b; border: 1px solid #334155; border-radius: 8px; padding: 1rem; margin-bottom: 1.5rem; }
    .panel-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 0.75rem; }
    table { width: 100%; border-collapse: collapse; font-size: 0.88rem; overflow-x: auto; display: block; }
    th, td { padding: 0.55rem 0.75rem; text-align: left; border-bottom: 1px solid #334155; white-space: nowrap; }
    th { color: #94a3b8; font-weight: 600; }
    .status { font-size: 0.82rem; color: #94a3b8; }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>YSI EXO2 Water Quality Monitor</h1>
      <div class="status" id="lastUpdated">Loading data...</div>
    </div>
    <div class="controls">
      <select id="limitSelect" onchange="loadData()">
        <option value="72">Last 6 Hours (72 pts)</option>
        <option value="288" selected>Last 24 Hours (288 pts)</option>
        <option value="2016">Last 7 Days (2016 pts)</option>
      </select>
      <a class="btn" href="/export.csv">Download CSV</a>
    </div>
  </header>

  <div class="container">
    <div class="cards" id="cards"></div>

    <div class="panel">
      <div class="panel-header">
        <strong>Parameter Trend</strong>
        <select id="paramSelect" onchange="renderChart()"></select>
      </div>
      <canvas id="trendChart" height="95"></canvas>
    </div>

    <div class="panel">
      <div class="panel-header"><strong>Recent Readings</strong></div>
      <table id="dataTable"></table>
    </div>
  </div>

<script>
let cachedRows = [];
let plotCols = [];
let chartInstance = null;

async function loadData() {
  const limit = document.getElementById("limitSelect").value;
  const res = await fetch(`/api/readings?limit=${limit}`);
  const payload = await res.json();

  if (payload.error) {
    document.getElementById("lastUpdated").innerText = payload.error;
    return;
  }

  cachedRows = payload.rows; // chronological order
  plotCols = payload.plot_cols;

  if (cachedRows.length === 0) {
    document.getElementById("lastUpdated").innerText = "Database initialized, waiting for first reading...";
    return;
  }

  const latest = cachedRows[cachedRows.length - 1];
  document.getElementById("lastUpdated").innerText = `Last reading: ${latest.timestamp_local} (auto-refreshes every 60s)`;

  // Populate parameter dropdown once
  const paramSelect = document.getElementById("paramSelect");
  if (paramSelect.options.length === 0) {
    plotCols.forEach(col => {
      const opt = document.createElement("option");
      opt.value = col;
      opt.text = col;
      paramSelect.appendChild(opt);
    });
  }

  // Render latest value cards
  const cardsDiv = document.getElementById("cards");
  cardsDiv.innerHTML = plotCols.map(col => `
    <div class="card">
      <div class="label">${col}</div>
      <div class="value">${latest[col] !== null ? latest[col] : "--"}</div>
    </div>
  `).join("");

  renderChart();
  renderTable(payload.all_cols);
}

function renderChart() {
  const selectedCol = document.getElementById("paramSelect").value;
  if (!selectedCol || cachedRows.length === 0) return;

  const labels = cachedRows.map(r => r.timestamp_local);
  const values = cachedRows.map(r => r[selectedCol]);

  if (chartInstance) chartInstance.destroy();
  const ctx = document.getElementById("trendChart").getContext("2d");
  chartInstance = new Chart(ctx, {
    type: "line",
    data: {
      labels: labels,
      datasets: [{
        label: selectedCol,
        data: values,
        borderColor: "#38bdf8",
        backgroundColor: "rgba(56, 189, 248, 0.15)",
        borderWidth: 2,
        pointRadius: 2,
        tension: 0.2,
        fill: true
      }]
    },
    options: {
      responsive: true,
      scales: {
        x: { ticks: { color: "#94a3b8", maxTicksLimit: 10 }, grid: { color: "#334155" } },
        y: { ticks: { color: "#94a3b8" }, grid: { color: "#334155" } }
      },
      plugins: { legend: { labels: { color: "#f8fafc" } } }
    }
  });
}

function renderTable(allCols) {
  const recent = [...cachedRows].reverse().slice(0, 15);
  const thead = `<thead><tr>${allCols.map(c => `<th>${c}</th>`).join("")}</tr></thead>`;
  const tbody = `<tbody>${recent.map(r =>
    `<tr>${allCols.map(c => `<td>${r[c] !== null ? r[c] : ""}</td>`).join("")}</tr>`
  ).join("")}</tbody>`;
  document.getElementById("dataTable").innerHTML = thead + tbody;
}

loadData();
setInterval(loadData, 60000);
</script>
</body>
</html>
"""


def get_db_connection():
    conn = sqlite3.connect(f"file:{DB_FILE}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


@app.route("/")
def index():
    return render_template_string(HTML_TEMPLATE)


@app.route("/api/readings")
def api_readings():
    if not os.path.exists(DB_FILE):
        return jsonify({"error": f"Database not found yet at {DB_FILE}"})

    limit = min(int(request.args.get("limit", 288)), 10000)
    with get_db_connection() as conn:
        cursor = conn.execute(
            "SELECT * FROM exo2_readings ORDER BY id DESC LIMIT ?;", (limit,)
        )
        rows = [dict(r) for r in cursor.fetchall()]

    rows.reverse()  # Chronological order for charting
    all_cols = list(rows[0].keys()) if rows else []
    plot_cols = [c for c in all_cols if c not in NON_PLOT_COLS]
    return jsonify({"rows": rows, "all_cols": all_cols, "plot_cols": plot_cols})


@app.route("/export.csv")
def export_csv():
    if not os.path.exists(DB_FILE):
        return Response("Database not found.", status=404)

    with get_db_connection() as conn:
        cursor = conn.execute("SELECT * FROM exo2_readings ORDER BY id ASC;")
        rows = cursor.fetchall()
        headers = [desc[0] for desc in cursor.description]

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(headers)
    writer.writerows(rows)

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=exo2_export.csv"},
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
