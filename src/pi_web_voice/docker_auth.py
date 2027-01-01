"""Docker Sandboxes (``sbx``) authentication and device-code login helper."""

from __future__ import annotations

import html
import logging
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "DockerAuthState",
    "DockerSandboxAuthManager",
    "extract_device_login_info",
]

logger = logging.getLogger(__name__)

_URL_RE = re.compile(r"https?://[^\s<>'\"`)\]]+")
_DEVICE_CODE_RE = re.compile(r"\b([A-Z0-9]{4}-[A-Z0-9]{4})\b")
_EXPLICIT_CODE_RE = re.compile(
    r"(?:confirmation|verification|device|one[- ]time|user)\s+code\s*[:=]\s*([A-Za-z0-9-]{4,20})",
    re.IGNORECASE,
)
_AUTH_ERROR_MARKERS = (
    "not logged in",
    "not signed in",
    "login required",
    "sign in required",
    "unauthorized",
    "unauthenticated",
    "authentication required",
    "authentication_required",
    "token expired",
    "token has expired",
    "session expired",
    "expired",
    "sbx login",
    "confirmation code",
    "please sign in",
    "please log in",
    "401",
)


@dataclass
class DockerAuthState:
    """Snapshot of Docker Sandboxes (``sbx``) authentication & login progress."""

    status: (
        str  # "authenticated" | "auth_required" | "pending_login" | "missing" | "expired" | "error"
    )
    message: str
    verification_url: str | None = None
    confirmation_code: str | None = None
    sandbox_name: str | None = None
    sandbox_found: bool | None = None
    started_at: float | None = None
    output_tail: list[str] = field(default_factory=list)


def extract_device_login_info(text: str) -> tuple[str | None, str | None]:
    """Extract ``(verification_url, confirmation_code)`` from ``sbx login`` output."""
    url_match = _URL_RE.search(text)
    url = url_match.group(0).rstrip(".,;:") if url_match else None
    explicit = _EXPLICIT_CODE_RE.search(text)
    if explicit:
        return url, explicit.group(1).strip()
    code_match = _DEVICE_CODE_RE.search(text)
    code = code_match.group(1) if code_match else None
    return url, code


def _looks_like_auth_error(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _AUTH_ERROR_MARKERS)


class DockerSandboxAuthManager:
    """Detects expired Docker Sandboxes (``sbx``) auth and drives device-code login."""

    def __init__(
        self,
        *,
        sandbox_name: str | None = None,
        sbx_executable: str = "sbx",
        run_cmd: Callable[..., Any] | None = None,
        popen_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.sandbox_name = sandbox_name
        self._sbx = sbx_executable
        self._run_cmd = run_cmd or subprocess.run
        self._popen_factory = popen_factory or subprocess.Popen
        self._lock = threading.Lock()
        self._login_op_lock = threading.RLock()
        self._login_proc: Any | None = None
        self._login_state: DockerAuthState | None = None

    def _sbx_available(self) -> bool:
        if self._run_cmd is not subprocess.run:
            return True
        return shutil.which(self._sbx) is not None

    @staticmethod
    def _auth_required_state(combined: str, sandbox_name: str | None) -> DockerAuthState:
        return DockerAuthState(
            status="auth_required",
            message=(
                "Your Docker Sandboxes login session appears to have expired or is not "
                "signed in. Click 'Sign in to Docker (sbx login)' to generate a fresh "
                "confirmation code and complete sign-in in your browser."
            ),
            sandbox_name=sandbox_name,
            output_tail=combined.splitlines()[-8:],
        )

    def _probe_live_auth(self, sandbox_name: str | None) -> DockerAuthState | None:
        """Verify live Docker auth, refreshing an expired access token if possible."""
        try:
            proc = self._run_cmd(
                [self._sbx, "policy", "refresh"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8.0,
            )
        except Exception:
            return None
        if getattr(proc, "returncode", 1) == 0:
            return None
        combined = "\n".join(
            part for part in (proc.stdout or "", proc.stderr or "") if part
        ).strip()
        if _looks_like_auth_error(combined):
            return self._auth_required_state(combined, sandbox_name)
        return None

    def check_status(self, *, sandbox_name: str | None = None) -> DockerAuthState:
        """Check whether ``sbx`` is installed, signed in, and can see the sandbox."""
        with self._lock:
            if (
                self._login_proc is not None
                and self._login_proc.poll() is None
                and self._login_state is not None
            ):
                return self._login_state
        target_sandbox = sandbox_name or self.sandbox_name
        if not self._sbx_available():
            return DockerAuthState(
                status="missing",
                message=(
                    "Docker Sandboxes CLI (`sbx`) was not found on PATH. "
                    "Install it with `winget install -h Docker.sbx` and restart your terminal."
                ),
                sandbox_name=target_sandbox,
            )
        try:
            proc = self._run_cmd(
                [self._sbx, "ls"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8.0,
            )
        except FileNotFoundError:
            return DockerAuthState(
                status="missing",
                message="Docker Sandboxes CLI (`sbx`) was not found on PATH.",
                sandbox_name=target_sandbox,
            )
        except subprocess.TimeoutExpired:
            return DockerAuthState(
                status="error",
                message="`sbx ls` timed out. Make sure Docker Desktop is running and try again.",
                sandbox_name=target_sandbox,
            )
        except Exception as exc:
            return DockerAuthState(
                status="error",
                message=f"Could not query Docker Sandboxes (`sbx ls`): {exc}",
                sandbox_name=target_sandbox,
            )

        combined = "\n".join(
            part for part in (proc.stdout or "", proc.stderr or "") if part
        ).strip()
        if proc.returncode == 0:
            live_auth = self._probe_live_auth(target_sandbox)
            if live_auth is not None:
                return live_auth
            found: bool | None = None
            if target_sandbox:
                found = target_sandbox in (proc.stdout or "")
            msg = "Docker Sandboxes (`sbx`) is signed in and ready."
            if target_sandbox and found is False:
                msg += (
                    f" Sandbox `{target_sandbox}` was not listed yet — create it via "
                    f"`sbx create --name {target_sandbox} ghcr.io/zubtsov/my-pi:latest .`."
                )
            return DockerAuthState(
                status="authenticated",
                message=msg,
                sandbox_name=target_sandbox,
                sandbox_found=found,
            )

        url, code = extract_device_login_info(combined)
        if _looks_like_auth_error(combined) or code is not None:
            state = self._auth_required_state(combined, target_sandbox)
            state.verification_url = url
            state.confirmation_code = code
            return state

        return DockerAuthState(
            status="error",
            message=(
                f"`sbx ls` exited with code {proc.returncode}. "
                f"{combined.splitlines()[-1] if combined else 'Check that Docker Desktop is running.'}"
            ),
            sandbox_name=target_sandbox,
            output_tail=combined.splitlines()[-8:],
        )

    def start_login(self, *, wait_for_code_seconds: float = 4.0) -> DockerAuthState:
        """Start ``sbx login`` in the background and capture its URL + confirmation code."""
        with self._login_op_lock:
            return self._start_login_locked(wait_for_code_seconds=wait_for_code_seconds)

    def _start_login_locked(self, *, wait_for_code_seconds: float = 4.0) -> DockerAuthState:
        self._cancel_login_locked()
        if not self._sbx_available():
            return DockerAuthState(
                status="missing",
                message="Docker Sandboxes CLI (`sbx`) is not installed.",
                sandbox_name=self.sandbox_name,
            )
        try:
            proc = self._popen_factory(
                [self._sbx, "login"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except Exception as exc:
            return DockerAuthState(
                status="error",
                message=f"Could not start `sbx login`: {exc}",
                sandbox_name=self.sandbox_name,
            )

        state = DockerAuthState(
            status="pending_login",
            message=(
                "Starting Docker sign-in (`sbx login`). A one-time confirmation code is used "
                "by Docker to link this computer — it expires after a few minutes."
            ),
            sandbox_name=self.sandbox_name,
            started_at=time.monotonic(),
        )
        code_event = threading.Event()
        with self._lock:
            self._login_proc = proc
            self._login_state = state

        def _reader() -> None:
            collected: list[str] = []
            try:
                stdout = proc.stdout
                if stdout is not None:
                    for raw_line in stdout:
                        line = raw_line.strip()
                        if not line:
                            continue
                        collected.append(line)
                        url, code = extract_device_login_info("\n".join(collected))
                        with self._lock:
                            if self._login_state is state:
                                state.output_tail = collected[-10:]
                                if url:
                                    state.verification_url = url
                                if code:
                                    state.confirmation_code = code
                                if url or code:
                                    state.message = (
                                        "Open the Docker verification link below and enter this "
                                        "confirmation code. If the code expires before you finish, "
                                        "click 'Sign in to Docker' again for a fresh code."
                                    )
                                    code_event.set()
                rc = proc.wait()
                full_text = "\n".join(collected)
                with self._lock:
                    if self._login_state is state:
                        state.output_tail = collected[-10:]
                        if rc == 0:
                            state.status = "authenticated"
                            state.message = "Docker Sandboxes sign-in succeeded!"
                            state.confirmation_code = None
                        elif "expired" in full_text.lower() or "timed out" in full_text.lower():
                            state.status = "expired"
                            state.message = (
                                "That Docker confirmation code expired before sign-in finished. "
                                "Click 'Sign in to Docker' again to generate a fresh code."
                            )
                        else:
                            state.status = "error"
                            tail = collected[-1] if collected else f"exit code {rc}"
                            state.message = f"`sbx login` did not complete ({tail})."
            finally:
                code_event.set()

        threading.Thread(target=_reader, name="sbx-login-reader", daemon=True).start()
        code_event.wait(timeout=max(0.1, wait_for_code_seconds))
        with self._lock:
            return self._login_state or state

    def current_login_state(self) -> DockerAuthState | None:
        with self._lock:
            if self._login_state is None:
                return None
            if self._login_proc is not None and self._login_proc.poll() is not None:
                self._login_proc = None
                self._login_state = None
                return None
            return self._login_state

    def cancel_login(self) -> None:
        with self._login_op_lock:
            self._cancel_login_locked()

    def _cancel_login_locked(self) -> None:
        with self._lock:
            proc, self._login_proc = self._login_proc, None
            self._login_state = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def format_status_html(self, state: DockerAuthState | None = None) -> str:
        """Render an HTML card explaining Docker status & any confirmation code."""
        current = state if state is not None else self.current_login_state()
        if current is None:
            current = self.check_status()
        badge_cls, badge_label = {
            "authenticated": ("wk-badge-ok", "Signed in"),
            "pending_login": ("wk-badge-warn", "Waiting for confirmation"),
            "auth_required": ("wk-badge-warn", "Sign-in expired / required"),
            "expired": ("wk-badge-warn", "Code expired"),
            "missing": ("wk-badge-err", "sbx not installed"),
            "error": ("wk-badge-err", "Unavailable"),
        }.get(current.status, ("wk-badge-warn", current.status))

        parts = [
            '<div class="wk-auth-card">',
            '<div class="wk-auth-row-head"><strong>Docker Sandboxes (<code>sbx</code>)</strong> '
            f'<span class="wk-badge {badge_cls}">{html.escape(badge_label)}</span></div>',
            f'<div class="wk-auth-msg">{html.escape(current.message)}</div>',
        ]
        if current.confirmation_code or current.verification_url:
            parts.append('<div class="wk-docker-code-box">')
            if current.confirmation_code:
                parts.append(
                    "<div>Confirmation code (expires in a few minutes): "
                    f'<code class="wk-code-big">{html.escape(current.confirmation_code)}</code></div>'
                )
            if current.verification_url:
                safe_url = html.escape(current.verification_url, quote=True)
                parts.append(
                    f'<div><a href="{safe_url}" target="_blank" rel="noopener noreferrer">'
                    f"Open Docker sign-in page ({html.escape(current.verification_url)})</a></div>"
                )
            parts.append("</div>")
        parts.append("</div>")
        return "".join(parts)
