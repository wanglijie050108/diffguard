"""Self-contained dark-mode HTML dashboard for DiffGuard V2.0 (`diffguard serve`)."""


def render_dashboard_html() -> str:
    """Return a zero-dependency single-page dashboard rendered over the FastAPI API."""
    return """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>DiffGuard Quality Gate Console</title>
  <style>
    :root {
      --bg: #0b1120;
      --surface: #111827;
      --surface-2: #1e293b;
      --border: #334155;
      --text: #e2e8f0;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --pass: #22c55e;
      --warn: #f59e0b;
      --fail: #ef4444;
      --queued: #a855f7;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }
    header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding: 16px 24px;
      background: var(--surface);
      border-bottom: 1px solid var(--border);
    }
    header h1 { margin: 0; font-size: 20px; display: flex; align-items: center; gap: 10px; }
    .header-actions { display: flex; gap: 10px; align-items: center; }
    .btn {
      background: var(--surface-2);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px 14px;
      font-size: 13px;
      cursor: pointer;
      text-decoration: none;
    }
    .btn-primary { background: #0284c7; border-color: #0369a1; font-weight: 600; }
    .btn:hover { opacity: 0.92; }
    main { max-width: 1280px; margin: 0 auto; padding: 24px; display: grid; gap: 20px; }
    .kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 14px; }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 16px;
    }
    .kpi-label { font-size: 12px; color: var(--muted); text-transform: uppercase; }
    .kpi-value { font-size: 26px; font-weight: 700; margin-top: 4px; color: #f8fafc; }
    .form-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
      gap: 10px;
      align-items: end;
    }
    label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--muted); }
    input[type="text"], input[type="number"] {
      background: var(--bg);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 8px 10px;
      font-size: 13px;
    }
    .checkbox-label { flex-direction: row; align-items: center; gap: 8px; padding-bottom: 8px; }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td {
      padding: 10px 12px;
      border-bottom: 1px solid var(--border);
      text-align: left;
      vertical-align: top;
    }
    th { color: var(--muted); font-weight: 600; font-size: 12px; }
    tr.clickable { cursor: pointer; }
    tr.clickable:hover { background: rgba(56, 189, 248, 0.08); }
    tr.selected { background: rgba(56, 189, 248, 0.14); }
    .badge {
      display: inline-block;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
    }
    .b-PASS { background: rgba(34, 197, 94, 0.18); color: var(--pass); }
    .b-WARN { background: rgba(245, 158, 11, 0.18); color: var(--warn); }
    .b-FAIL { background: rgba(239, 68, 68, 0.18); color: var(--fail); }
    .b-QUEUED, .b-RUNNING { background: rgba(168, 85, 247, 0.2); color: var(--queued); }
    .tabs { display: flex; gap: 8px; border-bottom: 1px solid var(--border); margin-bottom: 14px; }
    .tab {
      background: transparent;
      color: var(--muted);
      border: none;
      padding: 8px 14px;
      cursor: pointer;
      border-bottom: 2px solid transparent;
      font-size: 13px;
      font-weight: 600;
    }
    .tab.active { color: var(--accent); border-bottom-color: var(--accent); }
    pre, code {
      background: var(--bg);
      padding: 2px 6px;
      border-radius: 4px;
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 12px;
    }
    pre { padding: 12px; overflow-x: auto; white-space: pre-wrap; border: 1px solid var(--border); }
    .diff-orig { color: #fca5a5; }
    .diff-mut { color: #86efac; }
    .muted { color: var(--muted); }
    .warn-banner {
      background: rgba(245, 158, 11, 0.14);
      border: 1px solid rgba(245, 158, 11, 0.55);
      color: #fde68a;
      border-radius: 10px;
      padding: 12px 16px;
      font-size: 13px;
    }
    .msg-error { color: #fca5a5 !important; }
    .msg-ok { color: #86efac !important; }
  </style>
</head>
<body>
  <header>
    <h1><span>DiffGuard</span><span class="badge b-PASS">V2.0 Console</span></h1>
    <div class="header-actions">
      <a class="btn" href="/docs" target="_blank" rel="noopener">OpenAPI Docs</a>
      <button class="btn" id="refreshBtn" type="button">Refresh</button>
    </div>
  </header>
  <main>
    <section class="kpis" id="kpiGrid">
      <div class="card">
        <div class="kpi-label">Total Runs</div>
        <div class="kpi-value" id="kTotal">-</div>
      </div>
      <div class="card">
        <div class="kpi-label">Pass Rate</div>
        <div class="kpi-value" id="kPass">-</div>
      </div>
      <div class="card">
        <div class="kpi-label">Avg Line Cov</div>
        <div class="kpi-value" id="kCov">-</div>
      </div>
      <div class="card">
        <div class="kpi-label">Avg Mutation Score</div>
        <div class="kpi-value" id="kMut">-</div>
      </div>
      <div class="card">
        <div class="kpi-label">Total LLM Cost</div>
        <div class="kpi-value" id="kCost">-</div>
      </div>
    </section>

    <div id="repoWarn" class="warn-banner" style="display:none;"></div>

    <section class="card">
      <h2 style="margin:0 0 12px 0;font-size:15px;">Trigger New Quality Gate Run</h2>
      <form id="triggerForm" class="form-grid">
        <label>Repository Path
          <input type="text" id="fRepo" value="." required />
        </label>
        <label>Base Ref
          <input type="text" id="fBase" value="HEAD~1" required />
        </label>
        <label>Head Ref
          <input type="text" id="fHead" value="HEAD" required />
        </label>
        <label>Budget (USD)
          <input type="number" id="fBudget" value="0.50" step="0.05" min="0" required />
        </label>
        <label class="checkbox-label">
          <input type="checkbox" id="fNoAi" checked />
          <span>--no-ai (RTS + Mutation Only)</span>
        </label>
        <button class="btn btn-primary" type="submit">Queue Gate Run</button>
      </form>
      <div id="triggerMsg" class="muted" style="margin-top:8px;font-size:12px;"></div>
    </section>

    <div id="repoWarn" class="warn-banner" style="display:none;"></div>

    <section class="card">
      <h2 style="margin:0 0 12px 0;font-size:15px;">Pipeline Run History</h2>
      <table>
        <thead>
          <tr>
            <th>Run ID</th>
            <th>Refs</th>
            <th>Status</th>
            <th>RTS Selected</th>
            <th>Inc Line Cov</th>
            <th>Mutation Score</th>
            <th>LLM Cost</th>
            <th>Created</th>
          </tr>
        </thead>
        <tbody id="runsBody">
          <tr><td colspan="8" class="muted">Loading runs...</td></tr>
        </tbody>
      </table>
    </section>

    <section class="card" id="detailCard" style="display:none;">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">
        <h2 style="margin:0;font-size:15px;" id="detailTitle">Run Details</h2>
        <a class="btn btn-primary" id="downloadPatchBtn" style="display:none;" download>
          Download ai_tests.patch
        </a>
      </div>
      <div class="tabs">
        <button class="tab active" data-tab="overview" type="button">Overview &amp; Report</button>
        <button class="tab" data-tab="traces" type="button">Agent FSM Trace</button>
        <button class="tab" data-tab="mutants" type="button">Survived Mutants &amp; Claims</button>
      </div>
      <div id="tabBody"></div>
    </section>
  </main>

  <script>
    const state = {
      runs: [],
      selectedId: null,
      activeTab: "overview",
      detail: null,
      traces: [],
      mutants: []
    };
    const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    }[c]));
    const pct = (v) => v === null || v === undefined ? "N/A" : (Number(v) * 100).toFixed(1) + "%";

    async function loadDashboard() {
      const [healthRes, statsRes, runsRes] = await Promise.all([
        fetch("/health"),
        fetch("/api/v1/stats"),
        fetch("/api/v1/runs?limit=50")
      ]);
      const health = await healthRes.json();
      const stats = await statsRes.json();
      const runs = await runsRes.json();
      state.runs = runs;

      const warnEl = document.getElementById("repoWarn");
      if (health && health.cwd_is_git_repo === false) {
        warnEl.style.display = "block";
        warnEl.innerHTML =
          `<strong>Directory Warning:</strong> Server cwd <code>${esc(health.cwd)}</code> ` +
          "is not a Git repo. Enter a valid Git repo path below or restart " +
          "<code>diffguard serve</code> inside your repository.";
      } else {
        warnEl.style.display = "none";
      }

      document.getElementById("kTotal").textContent = stats.total_runs;
      document.getElementById("kPass").textContent = pct(stats.pass_rate);
      document.getElementById("kCov").textContent = pct(stats.avg_line_coverage);
      document.getElementById("kMut").textContent = pct(stats.avg_mutation_score);
      const costUsd = Number(stats.total_cost_usd || 0).toFixed(4);
      document.getElementById("kCost").textContent = "$" + costUsd;

      const body = document.getElementById("runsBody");
      if (!runs.length) {
        body.innerHTML =
          '<tr><td colspan="8" class="muted">' +
          'No runs recorded yet. Trigger one above or run diffguard run in CLI.' +
          '</td></tr>';
      } else {
        body.innerHTML = runs.map((r) => {
          const badgeKey = r.gate_status || r.job_status;
          const selClass = r.run_id === state.selectedId ? "clickable selected" : "clickable";
          return `<tr class="${selClass}" data-id="${esc(r.run_id)}">
            <td><code>${esc(r.run_id)}</code></td>
            <td><code>${esc(r.base_ref)}..${esc(r.head_ref)}</code></td>
            <td><span class="badge b-${esc(badgeKey)}">${esc(badgeKey)}</span></td>
            <td>${r.selected_tests}/${r.total_tests} (${pct(r.reduction_ratio)})</td>
            <td>${pct(r.incremental_line_coverage)}</td>
            <td>${pct(r.mutation_score)}</td>
            <td>$${Number(r.total_cost_usd || 0).toFixed(4)}</td>
            <td class="muted">${esc(r.created_at)}</td>
          </tr>`;
        }).join("");
        body.querySelectorAll("tr[data-id]").forEach((tr) => {
          tr.addEventListener("click", () => selectRun(tr.dataset.id));
        });
        if (!state.selectedId && runs.length) {
          selectRun(runs[0].run_id);
        }
      }
      if (runs.some((r) => r.job_status === "QUEUED" || r.job_status === "RUNNING")) {
        setTimeout(loadDashboard, 3000);
      }
    }

    async function selectRun(runId) {
      state.selectedId = runId;
      document.querySelectorAll("#runsBody tr[data-id]").forEach((tr) => {
        tr.classList.toggle("selected", tr.dataset.id === runId);
      });
      document.getElementById("detailCard").style.display = "block";
      document.getElementById("detailTitle").textContent = "Run " + runId;
      const [dRes, tRes, mRes] = await Promise.all([
        fetch(`/api/v1/runs/${encodeURIComponent(runId)}`),
        fetch(`/api/v1/runs/${encodeURIComponent(runId)}/traces`),
        fetch(`/api/v1/runs/${encodeURIComponent(runId)}/mutants`),
      ]);
      state.detail = await dRes.json();
      state.traces = await tRes.json();
      state.mutants = await mRes.json();
      const patchBtn = document.getElementById("downloadPatchBtn");
      if (state.detail && state.detail.has_patch) {
        patchBtn.href = `/api/v1/runs/${encodeURIComponent(runId)}/patch`;
        patchBtn.download = `diffguard-${runId}.patch`;
        patchBtn.style.display = "inline-block";
      } else {
        patchBtn.style.display = "none";
      }
      renderTab();
    }

    function renderTab() {
      const box = document.getElementById("tabBody");
      const d = state.detail;
      if (!d) return;
      if (state.activeTab === "overview") {
        const fallbackMsg = d.error_message ? "Error: " + d.error_message : "Run in progress...";
        const md = d.report_markdown || fallbackMsg;
        const reasons = d.verdict?.summary_reasons || [];
        const reasonsHtml = reasons.length
          ? "<ul>" + reasons.map((x) => `<li>${esc(x)}</li>`).join("") + "</ul>"
          : "";
        box.innerHTML = reasonsHtml + `<pre>${esc(md)}</pre>`;
      } else if (state.activeTab === "traces") {
        if (!state.traces.length) {
          box.innerHTML = '<p class="muted">No Agent FSM traces recorded for this run.</p>';
          return;
        }
        box.innerHTML = `<table>
          <thead><tr><th>Step</th><th>State</th><th>Model</th><th>Exit</th><th>Cost</th><th>Note</th></tr></thead>
          <tbody>${state.traces.map((t) => `<tr>
            <td>${t.step_index}</td>
            <td><code>${esc(t.state)}</code></td>
            <td><code>${esc(t.model_used)}</code></td>
            <td>${t.sandbox_exit_code ?? "-"}</td>
            <td>$${Number(t.estimated_cost_usd || 0).toFixed(4)}</td>
            <td>${esc(t.note)}</td>
          </tr>`).join("")}</tbody></table>`;
      } else {
        if (!state.mutants.length) {
          box.innerHTML = '<p class="muted">No survived mutants recorded for this run.</p>';
          return;
        }
        box.innerHTML = `<table>
          <thead>
            <tr><th>File:Line</th><th>Operator</th><th>Diff</th><th>Equivalent Claim</th></tr>
          </thead>
          <tbody>${state.mutants.map((m) => `<tr>
            <td><code>${esc(m.file_path)}:${m.line_no}</code></td>
            <td><code>${esc(m.operator_name)}</code></td>
            <td>
              <div class="diff-orig">- ${esc(m.original_code)}</div>
              <div class="diff-mut">+ ${esc(m.mutated_code)}</div>
            </td>
            <td>${esc(m.suspected_equivalent_reason || "-")}</td>
          </tr>`).join("")}</tbody></table>`;
      }
    }

    document.querySelectorAll(".tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.activeTab = btn.dataset.tab;
        renderTab();
      });
    });

    document.getElementById("refreshBtn").addEventListener("click", loadDashboard);

    document.getElementById("triggerForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const msgEl = document.getElementById("triggerMsg");
      msgEl.className = "muted";
      msgEl.textContent = "Submitting...";
      const payload = {
        repo_path: document.getElementById("fRepo").value,
        base_ref: document.getElementById("fBase").value,
        head_ref: document.getElementById("fHead").value,
        budget_usd: Number(document.getElementById("fBudget").value),
        no_ai: document.getElementById("fNoAi").checked,
      };
      const res = await fetch("/api/v1/runs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const out = await res.json();
      if (res.ok) {
        msgEl.className = "msg-ok";
        msgEl.textContent = `Queued run ${out.run_id}`;
        state.selectedId = out.run_id;
        loadDashboard();
      } else {
        msgEl.className = "msg-error";
        msgEl.textContent = `Error: ${out.detail || JSON.stringify(out)}`;
      }
    });

    loadDashboard();
  </script>
</body>
</html>
"""
