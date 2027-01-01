"""Manage ``@agegr/pi-web`` inside a Docker Sandbox (or external URL) for ``pi-web-voice``."""

from __future__ import annotations

import json
import logging
import queue
import shlex
import socket
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from pi_web_voice.bridge import BridgeSnapshot, _probe_http_ready
from pi_web_voice.docker_auth import DockerSandboxAuthManager

__all__ = [
    "DEFAULT_PI_WEB_PACKAGE",
    "DEFAULT_PI_WEB_SANDBOX_PORT",
    "SandboxPiWebBridge",
    "list_docker_sandboxes",
    "validate_sandbox_name",
]

logger = logging.getLogger(__name__)

DEFAULT_PI_WEB_SANDBOX_PORT = 30141
DEFAULT_PI_WEB_PACKAGE = "@agegr/pi-web"
DEFAULT_PDF_PROXY_PATH = "/home/agent/.local/bin/pi-web-pdf-proxy.mjs"
_SANDBOX_INSTALL_PREFIX = "$HOME/.pi-web-voice-pi-web"
_LOG_TAIL_MAX = 80


def validate_sandbox_name(sandbox: str) -> str:
    """Validate a Docker Sandbox name against empty/flag-injection values."""
    cleaned = str(sandbox or "").strip()
    if not cleaned:
        raise ValueError("Invalid sandbox name: must not be empty.")
    if cleaned.startswith("-"):
        raise ValueError(f"Invalid sandbox name {cleaned!r}: must not start with '-'.")
    if any(ch in cleaned for ch in ("\x00", "\r", "\n")):
        raise ValueError(
            f"Invalid sandbox name {cleaned!r}: must not contain null or newline characters."
        )
    return cleaned


def _pick_free_loopback_port(preferred: int | None = None) -> int:
    if preferred is not None and 1 <= int(preferred) <= 65535:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("127.0.0.1", int(preferred)))
                return int(preferred)
            except OSError:
                pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def list_docker_sandboxes(
    *,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    timeout: float = 10.0,
) -> list[dict[str, Any]]:
    """Return local Docker Sandboxes via ``sbx ls --json``."""
    try:
        proc = run_cmd(
            ["sbx", "ls", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
        logger.debug("sbx ls --json failed: %s", exc)
        return []
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        parsed = json.loads(proc.stdout)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    sandboxes: list[dict[str, Any]] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        workspaces = item.get("workspaces")
        workspace = (
            str(workspaces[0])
            if isinstance(workspaces, list) and workspaces
            else str(item.get("effective_working_dir") or "")
        )
        sandboxes.append(
            {
                "name": name,
                "agent": str(item.get("agent") or "pi"),
                "status": str(item.get("status") or "unknown"),
                "workspace": workspace,
                "working_dir": str(item.get("effective_working_dir") or ""),
            }
        )
    return sandboxes


class SandboxPiWebBridge:
    """Starts and tracks ``@agegr/pi-web`` inside a Docker Sandbox or connects to an external URL."""

    def __init__(
        self,
        *,
        sandbox: str | None = None,
        external_url: str | None = None,
        sandbox_port: int = DEFAULT_PI_WEB_SANDBOX_PORT,
        preferred_host_port: int | None = None,
        app_name: str = "Pi Web Voice",
        allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost"),
        package_spec: str = DEFAULT_PI_WEB_PACKAGE,
        docker_auth: DockerSandboxAuthManager | None = None,
        system_prompt_getter: Callable[[], str] | None = None,
        startup_timeout: float = 120.0,
        run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        popen_factory: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
        probe_fn: Callable[[str], bool] | None = None,
    ) -> None:
        cleaned_url = (external_url or "").strip().rstrip("/")
        self._external_url = cleaned_url or None
        self._sandbox = validate_sandbox_name(sandbox) if (sandbox and not cleaned_url) else sandbox
        self._sandbox_port = int(sandbox_port)
        self._preferred_host_port = preferred_host_port
        self._app_name = app_name
        self._allowed_hosts = tuple(dict.fromkeys(h.strip() for h in allowed_hosts if h.strip()))
        self._package_spec = package_spec
        self._docker_auth = docker_auth or DockerSandboxAuthManager(sandbox_name=self._sandbox)
        self._system_prompt_getter = system_prompt_getter
        self._startup_timeout = max(5.0, float(startup_timeout))
        self._run_cmd = run_cmd
        self._popen_factory = popen_factory
        self._probe_fn = probe_fn or (lambda url: _probe_http_ready(url, timeout=1.5))

        self._lock = threading.RLock()
        self._log_tail: deque[str] = deque(maxlen=_LOG_TAIL_MAX)
        self._proc: subprocess.Popen[str] | None = None
        self._install_proc: subprocess.Popen[str] | None = None
        self._pi_web_bin: str | None = None
        self._pdf_proxy_bin: str | None = None
        self._published_spec: str | None = None
        self._published_sandbox: str | None = None
        self._published_generation: int | None = None
        self._host_port: int | None = None
        self._upstream_url: str | None = self._external_url
        self._status: str = "ready" if self._external_url else "idle"
        self._message: str = (
            f"Connected to external pi-web at {self._external_url}."
            if self._external_url
            else "Not connected yet."
        )
        self._error: str | None = None
        self._generation = 0
        self._closed = threading.Event()
        self._worker: threading.Thread | None = None

    @property
    def mode(self) -> str:
        return "external" if self._external_url else "sandbox"

    @property
    def sandbox(self) -> str | None:
        with self._lock:
            return self._sandbox

    @property
    def upstream_url(self) -> str | None:
        with self._lock:
            return self._upstream_url if self._status == "ready" else None

    def snapshot(self) -> BridgeSnapshot:
        with self._lock:
            return BridgeSnapshot(
                mode=self.mode,
                status=self._status,
                message=self._message,
                sandbox=self._sandbox,
                upstream_url=self._upstream_url,
                sandbox_port=self._sandbox_port,
                host_port=self._host_port,
                error=self._error,
                log_tail=tuple(self._log_tail),
            )

    def _run_sbx(
        self,
        args: list[str],
        *,
        timeout: float = 15.0,
        stdin_data: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout,
            "check": False,
        }
        if stdin_data is not None:
            kwargs["input"] = stdin_data
        return self._run_cmd(["sbx", *args], **kwargs)

    def _append_log(self, line: str) -> None:
        cleaned = line.rstrip()
        if cleaned:
            with self._lock:
                self._log_tail.append(cleaned)

    def _set_state(
        self,
        status: str,
        message: str,
        *,
        gen: int | None = None,
        error: str | None = None,
        upstream_url: str | None = None,
        host_port: int | None = None,
    ) -> bool:
        with self._lock:
            if gen is not None and (self._closed.is_set() or gen != self._generation):
                return False
            self._status = status
            self._message = message
            self._error = error
            if upstream_url is not None:
                self._upstream_url = upstream_url
            elif status != "ready":
                self._upstream_url = None
            if host_port is not None:
                self._host_port = host_port
            return True

    def note_upstream_error(self, detail: str) -> None:
        """Handle an upstream HTTP error without leaving a stuck ``ready`` state."""
        should_recover = False
        with self._lock:
            if self._external_url:
                return
            if self._status == "ready":
                self._status = "starting"
                self._message = "Pi Web upstream connection lost; reconnecting…"
                self._error = detail
                self._upstream_url = None
                should_recover = True
            else:
                self._error = detail
            generation = self._generation
        if should_recover and not self._closed.is_set():
            threading.Thread(
                target=self._recover_upstream_async,
                args=(generation,),
                name=f"pi-web-recover-{self._sandbox or 'default'}",
                daemon=True,
            ).start()

    def _recover_upstream_async(self, gen: int) -> None:
        if self._is_stale(gen):
            return
        try:
            self.restart()
        except Exception:
            logger.debug("Automatic pi-web recovery restart failed", exc_info=True)

    def start_async(self) -> None:
        """Start connecting/launching ``pi-web`` in a background daemon thread."""
        if self._external_url:
            self._set_state(
                "ready",
                f"Connected to external pi-web at {self._external_url}.",
                upstream_url=self._external_url,
            )
            return
        with self._lock:
            self._closed.clear()
            self._generation += 1
            gen = self._generation
            self._status = "starting"
            self._message = "Starting Pi Web bridge…"
            self._error = None
            self._upstream_url = None
            self._host_port = None
            self._worker = threading.Thread(
                target=self._run_bringup,
                args=(gen,),
                name=f"pi-web-bridge-{self._sandbox or 'default'}",
                daemon=True,
            )
            self._worker.start()

    def restart(self) -> BridgeSnapshot:
        """Restart ``pi-web`` in the active sandbox (or re-verify external URL)."""
        if self._external_url:
            if self._probe_fn(self._external_url):
                self._set_state(
                    "ready",
                    f"Connected to external pi-web at {self._external_url}.",
                    upstream_url=self._external_url,
                )
            else:
                self._set_state(
                    "error",
                    f"External pi-web at {self._external_url} is not responding.",
                    error=f"Could not reach {self._external_url}",
                )
            return self.snapshot()
        self._stop_running_process()
        self.start_async()
        return self.snapshot()

    def connect_sandbox(self, sandbox_name: str) -> BridgeSnapshot:
        """Switch to another Docker Sandbox and start ``pi-web`` inside it."""
        clean = validate_sandbox_name(sandbox_name)
        self._stop_running_process()
        with self._lock:
            self._external_url = None
            self._sandbox = clean
            self._docker_auth.sandbox_name = clean
            self._log_tail.clear()
        self.start_async()
        return self.snapshot()

    def list_sandboxes(self) -> list[dict[str, Any]]:
        """List available local Docker Sandboxes, annotating the active one."""
        items = list_docker_sandboxes(run_cmd=self._run_cmd)
        active = self.sandbox
        for item in items:
            item["active"] = bool(active and item["name"] == active)
        return items

    def sync_system_prompt(self, prompt_text: str) -> tuple[bool, str]:
        """Write or clear ``~/.pi/agent/APPEND_SYSTEM.md`` inside the active sandbox."""
        sandbox = self.sandbox
        if not sandbox or self._external_url:
            return True, "System prompt saved locally."
        cleaned = (prompt_text or "").strip()
        if cleaned:
            script = "mkdir -p ~/.pi/agent && cat > ~/.pi/agent/APPEND_SYSTEM.md"
            stdin_data = cleaned + "\n"
        else:
            script = "rm -f ~/.pi/agent/APPEND_SYSTEM.md"
            stdin_data = ""
        try:
            proc = self._run_sbx(
                ["exec", "--no-progress", "-i", sandbox, "bash", "-lc", script],
                stdin_data=stdin_data,
                timeout=15.0,
            )
        except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
            return False, f"Could not sync system prompt into sandbox {sandbox!r}: {exc}"
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            return False, f"Could not sync system prompt into sandbox {sandbox!r}: {detail}"
        if cleaned:
            return True, f"Synced system prompt to {sandbox}:~/.pi/agent/APPEND_SYSTEM.md."
        return True, f"Cleared {sandbox}:~/.pi/agent/APPEND_SYSTEM.md."

    def _is_stale(self, gen: int) -> bool:
        with self._lock:
            return self._closed.is_set() or gen != self._generation

    def _run_bringup(self, gen: int) -> None:
        sandbox = self.sandbox
        if not sandbox:
            self._set_state(
                "error",
                "No Docker Sandbox configured.",
                gen=gen,
                error="No sandbox selected.",
            )
            return

        # 1. Preflight Docker Sandboxes authentication.
        self._set_state(
            "checking_auth",
            f"Checking Docker Sandboxes auth for {sandbox}…",
            gen=gen,
        )
        try:
            auth_state = self._docker_auth.check_status()
        except Exception as exc:
            logger.debug("Docker auth preflight failed: %s", exc)
            auth_state = None
        if self._is_stale(gen):
            return
        if auth_state is not None and auth_state.status in ("auth_required", "expired"):
            self._set_state(
                "auth_required",
                auth_state.message,
                gen=gen,
                error=auth_state.message,
            )
            return
        if auth_state is not None and auth_state.status in ("missing", "error"):
            self._set_state("error", auth_state.message, gen=gen, error=auth_state.message)
            return

        # 2. Best-effort sync of optional system prompt into APPEND_SYSTEM.md.
        if self._system_prompt_getter is not None:
            try:
                prompt_text = self._system_prompt_getter() or ""
                ok, note = self.sync_system_prompt(prompt_text)
                self._append_log(
                    f"[pi-web-voice] {note}" if ok else f"[pi-web-voice] warning: {note}"
                )
            except Exception as exc:
                self._append_log(f"[pi-web-voice] system prompt sync skipped: {exc}")
        if self._is_stale(gen):
            return

        # 3. Ensure @agegr/pi-web is available inside the sandbox.
        self._set_state(
            "installing",
            f"Checking @agegr/pi-web inside sandbox '{sandbox}'…",
            gen=gen,
        )
        pi_web_bin = self._ensure_pi_web_installed(sandbox, gen)
        if self._is_stale(gen) or not pi_web_bin:
            return
        pdf_proxy_bin = self._detect_pdf_proxy(sandbox, gen)
        if self._is_stale(gen):
            return
        with self._lock:
            self._pi_web_bin = pi_web_bin
            self._pdf_proxy_bin = pdf_proxy_bin

        # 3b. Stop any stale pi-web instance left listening on sandbox_port.
        self._stop_sandbox_pi_web(sandbox, pi_web_bin, pdf_proxy_bin=pdf_proxy_bin)
        if self._is_stale(gen):
            return

        # 4. Launch pi-web inside the sandbox via an attached sbx exec process.
        host_port = _pick_free_loopback_port(self._preferred_host_port)
        self._set_state(
            "starting",
            f"Starting pi-web inside sandbox '{sandbox}' (port {self._sandbox_port})…",
            gen=gen,
            host_port=host_port,
        )
        launch_cmd = [
            "sbx",
            "exec",
            "--no-progress",
            sandbox,
            "env",
            "PI_WEB_HOSTNAME=0.0.0.0",
            f"PORT={self._sandbox_port}",
            "PI_WEB_NO_OPEN=1",
            "PI_WEB_SKIP_VERSION_CHECK=1",
            f"PI_WEB_ALLOWED_HOSTS={','.join(self._allowed_hosts)}",
            f"PI_WEB_APP_NAME={self._app_name}",
        ]
        if pdf_proxy_bin:
            launch_cmd.extend(
                [
                    "node",
                    pdf_proxy_bin,
                    "--pi-web-bin",
                    pi_web_bin,
                    "--port",
                    str(self._sandbox_port),
                    "--hostname",
                    "0.0.0.0",
                    "--no-open",
                ]
            )
        else:
            launch_cmd.extend(
                [
                    pi_web_bin,
                    "--port",
                    str(self._sandbox_port),
                    "--hostname",
                    "0.0.0.0",
                    "--no-open",
                ]
            )
        try:
            proc = self._popen_factory(
                launch_cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except (FileNotFoundError, OSError) as exc:
            self._set_state(
                "error",
                f"Could not start pi-web in sandbox '{sandbox}': {exc}",
                gen=gen,
                error=str(exc),
            )
            return

        with self._lock:
            if self._is_stale(gen):
                self._terminate_proc(proc)
                return
            self._proc = proc

        ready_hint = threading.Event()
        threading.Thread(
            target=self._drain_process_output,
            args=(proc, gen, ready_hint),
            name=f"pi-web-log-{sandbox}",
            daemon=True,
        ).start()

        boot_deadline = time.monotonic() + min(15.0, self._startup_timeout)
        while time.monotonic() < boot_deadline:
            if self._is_stale(gen):
                return
            if ready_hint.wait(timeout=0.2):
                break
            if proc.poll() is not None:
                self._abandon_launch(proc, sandbox, None, host_port, pi_web_bin, pdf_proxy_bin, gen)
                if not self._is_stale(gen):
                    self._report_early_exit(sandbox, proc.returncode, gen)
                return

        # 5. Publish the sandbox port to host loopback.
        self._set_state(
            "publishing_port",
            f"Publishing sandbox port {self._sandbox_port} -> 127.0.0.1:{host_port}…",
            gen=gen,
            host_port=host_port,
        )
        spec = f"{host_port}:{self._sandbox_port}/tcp4"
        if not self._publish_port(sandbox, spec, gen):
            self._abandon_launch(proc, sandbox, spec, host_port, pi_web_bin, pdf_proxy_bin, gen)
            return

        # 6. Wait for pi-web HTTP server to respond on the published host port.
        upstream = f"http://127.0.0.1:{host_port}"
        deadline = time.monotonic() + self._startup_timeout
        while time.monotonic() < deadline:
            if self._is_stale(gen):
                self._abandon_launch(proc, sandbox, spec, host_port, pi_web_bin, pdf_proxy_bin, gen)
                return
            if proc.poll() is not None:
                self._abandon_launch(proc, sandbox, spec, host_port, pi_web_bin, pdf_proxy_bin, gen)
                if not self._is_stale(gen):
                    self._report_early_exit(sandbox, proc.returncode, gen)
                return
            if self._probe_fn(upstream):
                with self._lock:
                    if self._closed.is_set() or gen != self._generation:
                        return
                    self._status = "ready"
                    self._message = f"Connected to pi-web in sandbox '{sandbox}' ({upstream})."
                    self._error = None
                    self._upstream_url = upstream
                    self._host_port = host_port
                return
            time.sleep(0.35)

        self._abandon_launch(proc, sandbox, spec, host_port, pi_web_bin, pdf_proxy_bin, gen)
        if not self._is_stale(gen):
            self._set_state(
                "error",
                f"Timed out waiting for pi-web in sandbox '{sandbox}' on {upstream}.",
                gen=gen,
                error="Timed out waiting for pi-web HTTP readiness.",
                host_port=host_port,
            )

    def _ensure_pi_web_installed(self, sandbox: str, gen: int) -> str | None:
        check_script = (
            "if command -v pi-web >/dev/null 2>&1; then command -v pi-web; "
            'elif [ -x "$HOME/.pi-web-voice-pi-web/node_modules/.bin/pi-web" ]; then '
            'echo "$HOME/.pi-web-voice-pi-web/node_modules/.bin/pi-web"; fi'
        )
        try:
            check = self._run_sbx(
                ["exec", "--no-progress", sandbox, "bash", "-lc", check_script],
                timeout=30.0,
            )
        except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
            self._set_state(
                "error",
                f"Could not inspect sandbox '{sandbox}': {exc}",
                gen=gen,
                error=str(exc),
            )
            return None
        if self._is_stale(gen):
            return None
        found = next((line.strip() for line in check.stdout.splitlines() if line.strip()), "")
        if check.returncode == 0 and found:
            self._append_log(f"[pi-web-voice] Found pi-web in sandbox: {found}")
            return found

        self._set_state(
            "installing",
            f"Installing {self._package_spec} inside sandbox '{sandbox}' (first run only)…",
            gen=gen,
        )
        quoted_pkg = shlex.quote(self._package_spec)
        install_script = (
            f'mkdir -p "{_SANDBOX_INSTALL_PREFIX}" && '
            f'npm install --no-audit --no-fund --prefix "{_SANDBOX_INSTALL_PREFIX}" '
            f"{quoted_pkg} && "
            f'echo "PI_WEB_BIN={_SANDBOX_INSTALL_PREFIX}/node_modules/.bin/pi-web"'
        )
        try:
            proc = self._popen_factory(
                ["sbx", "exec", "--no-progress", sandbox, "bash", "-lc", install_script],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except (FileNotFoundError, OSError) as exc:
            self._set_state(
                "error",
                f"Failed to launch npm install in sandbox '{sandbox}': {exc}",
                gen=gen,
                error=str(exc),
            )
            return None
        with self._lock:
            if self._closed.is_set() or gen != self._generation:
                stale_install = True
            else:
                stale_install = False
                self._install_proc = proc
        if stale_install:
            self._terminate_proc(proc)
            return None
        last_line = ""
        resolved_bin = ""
        output_lines: queue.Queue[str | None] = queue.Queue()

        def _read_install_output(stream: Any) -> None:
            try:
                for raw in stream:
                    output_lines.put(raw)
            except Exception:
                pass
            finally:
                output_lines.put(None)

        assert proc.stdout is not None
        threading.Thread(
            target=_read_install_output,
            args=(proc.stdout,),
            name=f"pi-web-install-{sandbox}",
            daemon=True,
        ).start()
        deadline = time.monotonic() + 300.0
        try:
            while True:
                if self._is_stale(gen):
                    self._terminate_proc(proc)
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._terminate_proc(proc)
                    self._set_state(
                        "error",
                        f"Installing {self._package_spec} inside sandbox '{sandbox}' timed out.",
                        gen=gen,
                        error="npm install timed out",
                    )
                    return None
                try:
                    raw = output_lines.get(timeout=min(0.2, remaining))
                except queue.Empty:
                    if proc.poll() is not None:
                        try:
                            raw = output_lines.get(timeout=0.2)
                        except queue.Empty:
                            break
                    else:
                        continue
                if raw is None:
                    break
                line = raw.strip()
                if line:
                    last_line = line
                    if line.startswith("PI_WEB_BIN="):
                        resolved_bin = line.split("=", 1)[1].strip()
                    else:
                        self._append_log(line)
            try:
                rc = proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self._terminate_proc(proc)
                rc = proc.returncode
        finally:
            with self._lock:
                if self._install_proc is proc:
                    self._install_proc = None
        if self._is_stale(gen):
            return None
        if rc != 0:
            self._set_state(
                "error",
                f"Installing {self._package_spec} inside sandbox '{sandbox}' failed (exit {rc}).",
                gen=gen,
                error=last_line or f"npm install exited with code {rc}",
            )
            return None
        if resolved_bin:
            return resolved_bin
        if last_line.endswith("/pi-web"):
            return last_line
        return "/home/agent/.pi-web-voice-pi-web/node_modules/.bin/pi-web"

    def _detect_pdf_proxy(self, sandbox: str, gen: int) -> str | None:
        check_script = f'p="{DEFAULT_PDF_PROXY_PATH}"; if [ -f "$p" ]; then echo "$p"; fi'
        try:
            proc = self._run_sbx(
                ["exec", "--no-progress", sandbox, "sh", "-lc", check_script],
                timeout=10.0,
            )
        except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
            self._append_log(f"[pi-web-voice] Could not check for PDF proxy: {exc}")
            return None
        if self._is_stale(gen):
            return None
        if proc.returncode != 0:
            return None
        return (
            next((line.strip() for line in (proc.stdout or "").splitlines() if line.strip()), "")
            or None
        )

    def _abandon_launch(
        self,
        proc: subprocess.Popen[str],
        sandbox: str,
        spec: str | None,
        host_port: int | None,
        pi_web_bin: str | None,
        pdf_proxy_bin: str | None,
        gen: int,
    ) -> None:
        with self._lock:
            owns_proc = self._proc is proc
            if owns_proc:
                self._proc = None
            owns_published = bool(spec) and self._published_generation == gen
            if owns_published:
                self._published_spec = None
                self._published_sandbox = None
                self._published_generation = None
            if owns_proc and self._host_port == host_port:
                self._host_port = None
            is_current = gen == self._generation and not self._closed.is_set()
        self._terminate_proc(proc)
        if owns_published and spec:
            try:
                self._run_sbx(["port", "unpublish", sandbox, spec], timeout=10.0)
            except Exception:
                logger.debug("Ignoring sbx port unpublish error during cleanup", exc_info=True)
        if is_current and pi_web_bin:
            self._stop_sandbox_pi_web(sandbox, pi_web_bin, pdf_proxy_bin=pdf_proxy_bin)

    def _publish_port(self, sandbox: str, spec: str, gen: int) -> bool:
        try:
            proc = self._run_sbx(["port", "publish", sandbox, spec], timeout=30.0)
        except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
            self._set_state(
                "error",
                f"Failed to publish port {spec} for sandbox '{sandbox}': {exc}",
                gen=gen,
                error=str(exc),
            )
            return False
        for line in (proc.stdout or "").splitlines() + (proc.stderr or "").splitlines():
            self._append_log(line)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            self._set_state(
                "error",
                f"Could not publish port {spec} for sandbox '{sandbox}': {detail}",
                gen=gen,
                error=detail,
            )
            return False
        with self._lock:
            if self._closed.is_set() or gen != self._generation:
                stale = True
            else:
                stale = False
                self._published_spec = spec
                self._published_sandbox = sandbox
                self._published_generation = gen
        if stale:
            try:
                self._run_sbx(["port", "unpublish", sandbox, spec], timeout=10.0)
            except Exception:
                logger.debug("Ignoring stale port unpublish error", exc_info=True)
            return False
        return True

    def _drain_process_output(
        self,
        proc: subprocess.Popen[str],
        gen: int,
        ready_hint: threading.Event,
    ) -> None:
        stdout = proc.stdout
        if stdout is None:
            return
        try:
            for raw in stdout:
                line = raw.rstrip()
                if not line:
                    continue
                self._append_log(line)
                lower = line.lower()
                if "ready" in lower and "already running" not in lower:
                    ready_hint.set()
        except OSError, ValueError:
            pass
        finally:
            rc = proc.poll()
            with self._lock:
                still_current = self._proc is proc and gen == self._generation
                was_ready = self._status == "ready"
            if still_current and was_ready and not self._closed.is_set():
                self._set_state(
                    "error",
                    f"pi-web inside sandbox '{self._sandbox}' exited unexpectedly (code {rc}).",
                    gen=gen,
                    error=f"pi-web exited (code {rc})",
                )

    def _report_early_exit(self, sandbox: str, returncode: int | None, gen: int) -> None:
        with self._lock:
            tail = self._log_tail[-1] if self._log_tail else f"exit code {returncode}"
        self._set_state(
            "error",
            f"pi-web in sandbox '{sandbox}' stopped during startup ({returncode}): {tail}",
            gen=gen,
            error=tail,
        )

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen[str]) -> None:
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=4.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=3.0)
            except OSError:
                pass
        except OSError:
            pass

    def _stop_sandbox_pi_web(
        self,
        sandbox: str,
        pi_web_bin: str | None,
        *,
        pdf_proxy_bin: str | None = None,
    ) -> None:
        if not sandbox or not pi_web_bin:
            return
        if pdf_proxy_bin:
            try:
                self._run_sbx(
                    [
                        "exec",
                        "--no-progress",
                        sandbox,
                        "node",
                        pdf_proxy_bin,
                        "stop",
                        "--pi-web-bin",
                        pi_web_bin,
                        "--port",
                        str(self._sandbox_port),
                    ],
                    timeout=15.0,
                )
            except Exception:
                logger.debug("Ignoring PDF proxy stop error inside sandbox", exc_info=True)
        try:
            self._run_sbx(
                [
                    "exec",
                    "--no-progress",
                    sandbox,
                    pi_web_bin,
                    "stop",
                    "--port",
                    str(self._sandbox_port),
                ],
                timeout=10.0,
            )
        except Exception:
            logger.debug("Ignoring pi-web stop error inside sandbox", exc_info=True)

    def _stop_running_process(self) -> None:
        with self._lock:
            self._generation += 1
            proc, self._proc = self._proc, None
            install_proc, self._install_proc = self._install_proc, None
            sandbox = self._sandbox
            pi_web_bin = self._pi_web_bin
            pdf_proxy_bin, self._pdf_proxy_bin = self._pdf_proxy_bin, None
            pub_sandbox, self._published_sandbox = self._published_sandbox, None
            pub_spec, self._published_spec = self._published_spec, None
            self._published_generation = None
            self._upstream_url = None
            self._host_port = None
        if install_proc is not None:
            self._terminate_proc(install_proc)
        if sandbox and pi_web_bin and (proc is not None or pub_spec):
            self._stop_sandbox_pi_web(sandbox, pi_web_bin, pdf_proxy_bin=pdf_proxy_bin)
        if proc is not None:
            self._terminate_proc(proc)
        if pub_sandbox and pub_spec:
            try:
                self._run_sbx(["port", "unpublish", pub_sandbox, pub_spec], timeout=10.0)
            except Exception:
                logger.debug("Ignoring sbx port unpublish error", exc_info=True)

    def close(self) -> None:
        """Stop the managed sandbox ``pi-web`` process and unpublish its port."""
        self._closed.set()
        self._stop_running_process()
        if not self._external_url:
            self._set_state("stopped", "Disconnected from sandbox pi-web.")
