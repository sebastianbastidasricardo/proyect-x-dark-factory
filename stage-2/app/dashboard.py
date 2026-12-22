"""GET /dashboard: the operations team's page.

Self-contained by construction (stage-1 carry-forward #1): browser checks run from a peer
container on an internal Docker network, reaching the service only at its own base_url, so
the page embeds every font, style and script inline and never names a host, a port or
``localhost``. All data comes from same-origin fetches the page itself makes once a token is
entered.
"""

from __future__ import annotations

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Exposure &mdash; operations dashboard</title>
<style>
  :root {
    color-scheme: light;
    --surface-1: #fcfcfb;
    --page: #f9f9f7;
    --ink-primary: #0b0b0b;
    --ink-secondary: #52514e;
    --ink-muted: #898781;
    --hairline: #e1e0d9;
    --border: rgba(11, 11, 11, 0.10);
    --accent: #2a78d6;
    --accent-ink: #ffffff;
    --status-warning: #fab219;
    --status-critical: #d03b3b;
    --status-warning-bg: #fff4de;
    --status-critical-bg: #fbe4e4;
    --status-open-bg: #eceae4;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      color-scheme: dark;
      --surface-1: #1a1a19;
      --page: #0d0d0d;
      --ink-primary: #ffffff;
      --ink-secondary: #c3c2b7;
      --ink-muted: #898781;
      --hairline: #2c2c2a;
      --border: rgba(255, 255, 255, 0.10);
      --accent: #3987e5;
      --accent-ink: #ffffff;
      --status-warning-bg: #3a2f10;
      --status-critical-bg: #3a1414;
      --status-open-bg: #2a2a28;
    }
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
    background: var(--page);
    color: var(--ink-primary);
  }
  main {
    max-width: 960px;
    margin: 0 auto;
    padding: 24px 20px 48px;
  }
  h1 {
    font-size: 1.375rem;
    margin: 0 0 4px;
  }
  .subtitle {
    color: var(--ink-secondary);
    margin: 0 0 24px;
    font-size: 0.9rem;
  }
  .panel {
    background: var(--surface-1);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 16px;
    margin-bottom: 16px;
  }
  .toolbar {
    display: flex;
    flex-wrap: wrap;
    align-items: end;
    gap: 12px;
  }
  .field {
    display: flex;
    flex-direction: column;
    gap: 4px;
  }
  .field label {
    font-size: 0.8rem;
    color: var(--ink-secondary);
  }
  input[type="text"], select {
    font: inherit;
    font-size: 0.95rem;
    padding: 8px 10px;
    border-radius: 6px;
    border: 1px solid var(--hairline);
    background: var(--surface-1);
    color: var(--ink-primary);
    min-width: 220px;
  }
  input[type="text"]:focus, select:focus, button:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 1px;
  }
  button {
    font: inherit;
    font-size: 0.9rem;
    font-weight: 600;
    padding: 9px 16px;
    border-radius: 6px;
    border: 1px solid transparent;
    cursor: pointer;
  }
  button[data-testid="dashboard-open"] {
    background: var(--accent);
    color: var(--accent-ink);
  }
  button[data-testid="dashboard-refresh"] {
    background: var(--surface-1);
    color: var(--ink-primary);
    border-color: var(--hairline);
  }
  button:hover { filter: brightness(1.05); }
  .error {
    margin: 0 0 16px;
    padding: 12px 14px;
    border-radius: 8px;
    background: var(--status-critical-bg);
    color: var(--status-critical);
    font-size: 0.9rem;
    border: 1px solid var(--status-critical);
  }
  .stat-row {
    display: flex;
    flex-wrap: wrap;
    gap: 12px;
    margin-bottom: 16px;
  }
  .stat-tile {
    flex: 1 1 140px;
    background: var(--surface-1);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px 16px;
  }
  .stat-label {
    display: block;
    font-size: 0.78rem;
    color: var(--ink-muted);
    margin-bottom: 4px;
  }
  .stat-value {
    display: block;
    font-size: 1.6rem;
    font-weight: 600;
    color: var(--ink-primary);
  }
  .filter-row {
    display: flex;
    align-items: center;
    gap: 8px;
    margin-bottom: 12px;
  }
  .filter-row label {
    font-size: 0.85rem;
    color: var(--ink-secondary);
  }
  .table-wrap {
    overflow-x: auto;
    border: 1px solid var(--hairline);
    border-radius: 10px;
  }
  table.exposures-table {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.9rem;
    min-width: 520px;
  }
  .exposures-table thead th {
    text-align: left;
    font-weight: 600;
    color: var(--ink-secondary);
    font-size: 0.78rem;
    text-transform: uppercase;
    letter-spacing: 0.02em;
    padding: 10px 14px;
    border-bottom: 1px solid var(--hairline);
    position: sticky;
    top: 0;
    background: var(--surface-1);
  }
  .exposures-table td {
    padding: 10px 14px;
    border-bottom: 1px solid var(--hairline);
    vertical-align: middle;
  }
  .exposures-table tbody tr:last-child td { border-bottom: none; }
  .exposures-table td.col-due, .exposures-table td.col-version {
    font-variant-numeric: tabular-nums;
  }
  .badge {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    font-size: 0.78rem;
    font-weight: 600;
    padding: 3px 9px;
    border-radius: 999px;
  }
  .badge::before {
    content: "";
    width: 7px;
    height: 7px;
    border-radius: 50%;
  }
  .badge-open { background: var(--status-open-bg); color: var(--ink-secondary); }
  .badge-open::before { background: var(--ink-muted); }
  .badge-overdue { background: var(--status-warning-bg); color: #8a5a00; }
  .badge-overdue::before { background: var(--status-warning); }
  .badge-exploited { background: var(--status-critical-bg); color: var(--status-critical); }
  .badge-exploited::before { background: var(--status-critical); }
  @media (prefers-color-scheme: dark) {
    .badge-overdue { color: var(--status-warning); }
  }
  .empty-state {
    padding: 28px 14px;
    text-align: center;
    color: var(--ink-muted);
    font-size: 0.9rem;
  }
  [hidden] { display: none !important; }
  @media (max-width: 560px) {
    .field, input[type="text"], select { min-width: 0; width: 100%; }
    .toolbar { flex-direction: column; align-items: stretch; }
    .stat-tile { flex-basis: 100%; }
  }
</style>
</head>
<body>
<main>
  <h1>Exposure</h1>
  <p class="subtitle">Operations dashboard &mdash; fleet exposures and the day's risk</p>

  <section class="panel">
    <div class="toolbar">
      <div class="field">
        <label for="token-input">Ops token</label>
        <input id="token-input" type="text" autocomplete="off" data-testid="dashboard-token"
               placeholder="Paste the ops token">
      </div>
      <button type="button" id="open-btn" data-testid="dashboard-open">Open</button>
      <button type="button" id="refresh-btn" data-testid="dashboard-refresh">Refresh</button>
    </div>
  </section>

  <p class="error" id="error-banner" data-testid="dashboard-error" hidden></p>

  <section id="fleet" hidden>
    <div class="stat-row">
      <div class="stat-tile">
        <span class="stat-label">Day</span>
        <span class="stat-value" data-testid="summary-day">0</span>
      </div>
      <div class="stat-tile">
        <span class="stat-label">Open exposures</span>
        <span class="stat-value" data-testid="summary-open-exposures">0</span>
      </div>
      <div class="stat-tile">
        <span class="stat-label">Overdue</span>
        <span class="stat-value" data-testid="summary-overdue">0</span>
      </div>
      <div class="stat-tile">
        <span class="stat-label">Exploited, open</span>
        <span class="stat-value" data-testid="summary-exploited-open">0</span>
      </div>
      <div class="stat-tile">
        <span class="stat-label">Risk</span>
        <span class="stat-value" data-testid="summary-risk">0</span>
      </div>
    </div>

    <div class="filter-row">
      <label for="ecosystem-select">Ecosystem</label>
      <select id="ecosystem-select" data-testid="exposures-ecosystem">
        <option value="">All ecosystems</option>
        <option value="plain">plain</option>
        <option value="wren">wren</option>
        <option value="heron">heron</option>
        <option value="crane">crane</option>
      </select>
    </div>

    <div class="table-wrap">
      <table class="exposures-table">
        <thead>
          <tr>
            <th scope="col">Package</th>
            <th scope="col">Version</th>
            <th scope="col">Fix by</th>
            <th scope="col">State</th>
          </tr>
        </thead>
        <tbody id="exposures-body" data-testid="exposures"></tbody>
      </table>
      <p class="empty-state" id="empty-state" hidden>No open exposures for this ecosystem.</p>
    </div>
  </section>
</main>

<script>
(function () {
  "use strict";

  var tokenInput = document.getElementById("token-input");
  var openBtn = document.getElementById("open-btn");
  var refreshBtn = document.getElementById("refresh-btn");
  var errorBanner = document.getElementById("error-banner");
  var fleet = document.getElementById("fleet");
  var ecosystemSelect = document.getElementById("ecosystem-select");
  var exposuresBody = document.getElementById("exposures-body");
  var emptyState = document.getElementById("empty-state");

  function showError(message) {
    errorBanner.textContent = message;
    errorBanner.hidden = false;
    fleet.hidden = true;
  }

  function hideError() {
    errorBanner.hidden = true;
    errorBanner.textContent = "";
  }

  function setStat(testid, value) {
    var el = fleet.querySelector('[data-testid="' + testid + '"]');
    if (el) { el.textContent = String(value); }
  }

  function renderSummary(summary) {
    setStat("summary-day", summary.day);
    setStat("summary-open-exposures", summary.open_exposures);
    setStat("summary-overdue", summary.overdue);
    setStat("summary-exploited-open", summary.exploited_open);
    setStat("summary-risk", summary.risk);
  }

  function exposureState(exposure) {
    if (exposure.exploited) { return "exploited"; }
    if (exposure.overdue) { return "overdue"; }
    return "open";
  }

  function renderExposures(rows) {
    exposuresBody.innerHTML = "";
    for (var i = 0; i < rows.length; i++) {
      var exposure = rows[i];
      var rowId = exposure.deployment_id + "/" + exposure.advisory_id;
      var state = exposureState(exposure);

      var tr = document.createElement("tr");
      tr.setAttribute("data-testid", "exposure-" + rowId);

      var tdPackage = document.createElement("td");
      tdPackage.setAttribute("data-testid", "exposure-" + rowId + "-package");
      tdPackage.textContent = exposure.ecosystem + " " + exposure.package;

      var tdVersion = document.createElement("td");
      tdVersion.className = "col-version";
      tdVersion.setAttribute("data-testid", "exposure-" + rowId + "-version");
      tdVersion.textContent = exposure.version;

      var tdDue = document.createElement("td");
      tdDue.className = "col-due";
      tdDue.setAttribute("data-testid", "exposure-" + rowId + "-due");
      tdDue.textContent = String(exposure.fix_by);

      var tdState = document.createElement("td");
      var badge = document.createElement("span");
      badge.className = "badge badge-" + state;
      badge.setAttribute("data-testid", "exposure-" + rowId + "-state");
      badge.textContent = state;
      tdState.appendChild(badge);

      tr.appendChild(tdPackage);
      tr.appendChild(tdVersion);
      tr.appendChild(tdDue);
      tr.appendChild(tdState);
      exposuresBody.appendChild(tr);
    }
    emptyState.hidden = rows.length !== 0;
  }

  function authHeader(token) {
    return { Authorization: "Bearer " + token };
  }

  function loadFleet() {
    var token = tokenInput.value;
    var ecosystem = ecosystemSelect.value;
    var exposuresUrl = "/exposures?limit=50" +
      (ecosystem ? "&ecosystem=" + encodeURIComponent(ecosystem) : "");

    return Promise.all([
      fetch("/summary", { headers: authHeader(token) }),
      fetch(exposuresUrl, { headers: authHeader(token) }),
    ]).then(function (responses) {
      var summaryRes = responses[0];
      var exposuresRes = responses[1];
      if (!summaryRes.ok || !exposuresRes.ok) {
        showError("The token is not the ops token.");
        return;
      }
      return Promise.all([summaryRes.json(), exposuresRes.json()]).then(function (bodies) {
        renderSummary(bodies[0]);
        renderExposures(bodies[1].exposures || []);
        hideError();
        fleet.hidden = false;
      });
    }).catch(function () {
      showError("Could not reach the service.");
    });
  }

  openBtn.addEventListener("click", loadFleet);
  refreshBtn.addEventListener("click", loadFleet);
  ecosystemSelect.addEventListener("change", function () {
    if (!fleet.hidden) { loadFleet(); }
  });
})();
</script>
</body>
</html>
"""

_PAGE_BYTES = _PAGE.encode("utf-8")


async def serve(send) -> None:
    """Send the dashboard page. ``send`` is the ASGI send callable; matches the raw
    http.response.start/http.response.body pattern main.py uses for every other route."""
    headers = [
        (b"content-type", b"text/html; charset=utf-8"),
        (b"content-length", str(len(_PAGE_BYTES)).encode("ascii")),
    ]
    await send({"type": "http.response.start", "status": 200, "headers": headers})
    await send({"type": "http.response.body", "body": _PAGE_BYTES})
