"""Bootstrap / connection screen served while ``pi-web`` inside the sandbox is starting."""

from __future__ import annotations

import html


def render_bootstrap_html(*, title: str = "Wilhelm Künstlich — Connecting to Pi Web") -> str:
    """Return a self-contained HTML page that monitors sandbox bringup and Docker login."""
    safe_title = html.escape(title)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{safe_title}</title>
<style>
  :root {{
    color-scheme: light dark;
    --bg: #f6f7f9;
    --surface: #ffffff;
    --border: #e2e6ed;
    --text: #15181e;
    --muted: #5a6373;
    --accent: #2563eb;
    --accent-hover: #1d4ed8;
    --ok: #059669;
    --warn: #d97706;
    --err: #dc2626;
    --mono: "Cascadia Code", "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, monospace;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      --bg: #0f1115;
      --surface: #161920;
      --border: #262c38;
      --text: #eceff4;
      --muted: #98a2b3;
      --accent: #4c8bf5;
      --accent-hover: #679ef7;
      --ok: #34d399;
      --warn: #fbbf24;
      --err: #f87171;
    }}
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    min-height: 100vh;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 24px;
    background: var(--bg);
    color: var(--text);
    font-family: "Inter", "Segoe UI", system-ui, -apple-system, sans-serif;
  }}
  .card {{
    width: 100%;
    max-width: 680px;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 24px 28px;
    box-shadow: 0 8px 30px rgba(0, 0, 0, 0.08);
  }}
  .head {{
    display: flex;
    align-items: center;
    gap: 12px;
    margin-bottom: 14px;
  }}
  .mark {{
    width: 34px;
    height: 34px;
    border-radius: 9px;
    background: var(--text);
    color: var(--surface);
    display: inline-flex;
    align-items: center;
    justify-content: center;
    font-weight: 700;
    font-size: 16px;
  }}
  h1 {{ margin: 0; font-size: 18px; letter-spacing: -0.02em; }}
  .sub {{ margin: 2px 0 0; font-size: 12.5px; color: var(--muted); }}
  .status-row {{
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 12px 14px;
    border-radius: 10px;
    border: 1px solid var(--border);
    margin: 14px 0;
    font-size: 13.5px;
  }}
  .dot {{
    width: 10px;
    height: 10px;
    border-radius: 50%;
    flex-shrink: 0;
    background: var(--accent);
    animation: pulse 1.4s ease-in-out infinite;
  }}
  .dot.ready {{ background: var(--ok); animation: none; }}
  .dot.warn {{ background: var(--warn); animation: none; }}
  .dot.err {{ background: var(--err); animation: none; }}
  @keyframes pulse {{ 0%, 100% {{ opacity: 1; }} 50% {{ opacity: 0.35; }} }}
  .actions {{
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin: 12px 0 16px;
    align-items: center;
  }}
  select, button {{
    height: 36px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--text);
    padding: 0 12px;
    font-size: 13px;
    cursor: pointer;
  }}
  button.primary {{
    background: var(--accent);
    color: #fff;
    border-color: transparent;
    font-weight: 500;
  }}
  button.primary:hover {{ background: var(--accent-hover); }}
  button:disabled {{ opacity: 0.55; cursor: default; }}
  .auth-box {{
    display: none;
    padding: 12px 14px;
    border-radius: 10px;
    border: 1px solid var(--warn);
    margin: 12px 0;
    font-size: 13px;
    line-height: 1.5;
  }}
  .auth-box.visible {{ display: block; }}
  .auth-box code {{
    font-family: var(--mono);
    font-size: 14px;
    padding: 2px 6px;
    border-radius: 6px;
    background: rgba(127, 127, 127, 0.16);
  }}
  pre {{
    margin: 10px 0 0;
    padding: 12px;
    border-radius: 10px;
    border: 1px solid var(--border);
    background: rgba(127, 127, 127, 0.08);
    font-family: var(--mono);
    font-size: 11.5px;
    line-height: 1.45;
    max-height: 220px;
    overflow: auto;
    white-space: pre-wrap;
    word-break: break-word;
  }}
  .meta {{ font-size: 12px; color: var(--muted); margin-top: 10px; }}
</style>
</head>
<body>
  <div class="card">
    <div class="head">
      <div class="mark">W</div>
      <div>
        <h1>{safe_title}</h1>
        <div class="sub" id="wk-sub">Pi Web inside Docker Sandbox · Local speech &amp; host Chrome MCP</div>
      </div>
    </div>

    <div class="status-row">
      <span class="dot" id="wk-dot"></span>
      <span id="wk-msg">Connecting to Pi Web in Docker Sandbox…</span>
    </div>

    <div class="auth-box" id="wk-auth-box"></div>

    <div class="actions">
      <select id="wk-sandbox-select" aria-label="Docker Sandbox"></select>
      <button id="wk-connect-btn">Connect sandbox</button>
      <button id="wk-restart-btn">Restart Pi Web</button>
      <button class="primary" id="wk-docker-login-btn" style="display:none">Sign in to Docker (get code)</button>
    </div>

    <pre id="wk-logs">Waiting for bridge status…</pre>
    <div class="meta">This page will load Pi Web automatically once the sandbox server is ready.</div>
  </div>

<script>
(() => {{
  const dot = document.getElementById("wk-dot");
  const msg = document.getElementById("wk-msg");
  const sub = document.getElementById("wk-sub");
  const logs = document.getElementById("wk-logs");
  const authBox = document.getElementById("wk-auth-box");
  const select = document.getElementById("wk-sandbox-select");
  const connectBtn = document.getElementById("wk-connect-btn");
  const restartBtn = document.getElementById("wk-restart-btn");
  const dockerLoginBtn = document.getElementById("wk-docker-login-btn");

  let sandboxesLoaded = false;

  function escapeHtml(value) {{
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }}

  function isSafeHttpUrl(url) {{
    return typeof url === "string" && /^https?:\\/\\//i.test(url.trim());
  }}

  async function refreshSandboxes(activeSandbox) {{
    try {{
      const res = await fetch("/wk/api/host/sandboxes");
      if (!res.ok) return;
      const data = await res.json();
      const items = Array.isArray(data.sandboxes) ? data.sandboxes : [];
      select.innerHTML = "";
      if (!items.length && activeSandbox) {{
        const opt = document.createElement("option");
        opt.value = activeSandbox;
        opt.textContent = activeSandbox;
        select.appendChild(opt);
      }}
      for (const item of items) {{
        const opt = document.createElement("option");
        opt.value = item.name;
        opt.textContent = `${{item.name}} (${{item.status || "?"}})`;
        if (item.name === activeSandbox) opt.selected = true;
        select.appendChild(opt);
      }}
      sandboxesLoaded = true;
    }} catch (e) {{}}
  }}

  async function poll() {{
    try {{
      const res = await fetch("/wk/api/status", {{ cache: "no-store" }});
      if (!res.ok) return;
      const data = await res.json();
      const bridge = data.bridge || {{}};
      if (data.instance && data.instance.label) {{
        sub.textContent = `Instance: ${{data.instance.label}} · Sandbox: ${{bridge.sandbox || "—"}} · Local speech & host Chrome MCP`;
      }}
      if (!sandboxesLoaded) void refreshSandboxes(bridge.sandbox);

      msg.textContent = bridge.message || "Starting…";
      dot.className = "dot" + (
        bridge.status === "ready" ? " ready"
        : bridge.status === "auth_required" ? " warn"
        : bridge.status === "error" ? " err" : ""
      );

      if (bridge.status === "auth_required") {{
        dockerLoginBtn.style.display = "inline-flex";
        authBox.classList.add("visible");
        const da = data.docker_auth || {{}};
        let htmlText = `<strong>Docker Sandboxes login required.</strong><br>${{escapeHtml(da.message || bridge.message || "")}}`;
        if (da.confirmation_code) {{
          htmlText += `<br>Confirmation code: <code>${{escapeHtml(da.confirmation_code)}}</code>`;
        }}
        if (isSafeHttpUrl(da.verification_url)) {{
          htmlText += ` · <a href="${{escapeHtml(da.verification_url)}}" target="_blank" rel="noopener noreferrer">Open Docker login</a>`;
        }}
        authBox.innerHTML = htmlText;
      }} else {{
        dockerLoginBtn.style.display = "none";
        authBox.classList.remove("visible");
      }}

      const tail = Array.isArray(bridge.log_tail) ? bridge.log_tail : [];
      logs.textContent = tail.length ? tail.join("\\n") : (bridge.message || "Waiting…");

      if (bridge.status === "ready") {{
        window.location.reload();
        return;
      }}
    }} catch (e) {{
      msg.textContent = "Waiting for Wilhelm host server…";
    }}
    window.setTimeout(poll, 1200);
  }}

  connectBtn.addEventListener("click", async () => {{
    const sandbox = select.value;
    if (!sandbox) return;
    connectBtn.disabled = true;
    try {{
      await fetch("/wk/api/host/sandbox/connect", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ sandbox }}),
      }});
      void refreshSandboxes(sandbox);
    }} finally {{
      connectBtn.disabled = false;
    }}
  }});

  restartBtn.addEventListener("click", async () => {{
    restartBtn.disabled = true;
    try {{
      await fetch("/wk/api/host/sandbox/restart", {{ method: "POST" }});
    }} finally {{
      restartBtn.disabled = false;
    }}
  }});

  dockerLoginBtn.addEventListener("click", async () => {{
    dockerLoginBtn.disabled = true;
    try {{
      const res = await fetch("/wk/api/host/auth/docker/login", {{ method: "POST" }});
      const data = await res.json();
      if (data && data.html) {{
        authBox.classList.add("visible");
        authBox.innerHTML = data.html;
      }}
    }} finally {{
      dockerLoginBtn.disabled = false;
    }}
  }});

  void poll();
}})();
</script>
</body>
</html>
"""
