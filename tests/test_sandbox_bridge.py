"""Tests for Docker Sandbox pi-web bridge and DockerSandboxAuthManager."""

from __future__ import annotations

import io
import json
import subprocess
import time
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from pi_web_voice import (
    DockerAuthState,
    DockerSandboxAuthManager,
    SandboxPiWebBridge,
    VoiceGatewayState,
    create_pi_web_gateway,
    extract_device_login_info,
    list_docker_sandboxes,
    validate_sandbox_name,
)


def test_validate_sandbox_name_rejects_flag_injection():
    assert validate_sandbox_name("pi-work") == "pi-work"
    for bad in ("", "  ", "-exec", "bad\nname", "bad\x00name"):
        with pytest.raises(ValueError):
            validate_sandbox_name(bad)


def test_list_docker_sandboxes_parses_sbx_json():
    payload = [
        {
            "name": "pi-alpha",
            "agent": "pi",
            "status": "running",
            "workspaces": ["C:\\Projects\\alpha"],
            "effective_working_dir": "/c/Projects/alpha",
        },
        {
            "name": "pi-beta",
            "agent": "pi",
            "status": "stopped",
            "workspaces": [],
            "effective_working_dir": "/workspace",
        },
    ]

    def fake_run(cmd, **kwargs):
        assert cmd == ["sbx", "ls", "--json"]
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    items = list_docker_sandboxes(run_cmd=fake_run)
    assert len(items) == 2
    assert items[0]["name"] == "pi-alpha"
    assert items[0]["workspace"] == "C:\\Projects\\alpha"
    assert items[1]["workspace"] == "/workspace"


def test_sandbox_bridge_brings_up_pi_web_and_publishes_port():
    commands: list[list[str]] = []

    class FakeAuth:
        def check_status(self):
            return DockerAuthState(status="authenticated", message="Signed in.")

    class FakeProc:
        def __init__(self):
            self.stdout = iter(["Ready on http://0.0.0.0:30141\n"])
            self._rc = None

        def poll(self):
            return self._rc

        def terminate(self):
            self._rc = 0

        def wait(self, timeout=None):
            self._rc = 0
            return 0

    def fake_run(cmd, **kwargs):
        commands.append(cmd)
        if cmd[:3] == ["sbx", "exec", "--no-progress"] and "command -v pi-web" in cmd[-1]:
            return subprocess.CompletedProcess(cmd, 0, stdout="/usr/local/bin/pi-web\n", stderr="")
        if cmd[:3] == ["sbx", "port", "publish"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="published\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def fake_popen(cmd, **kwargs):
        commands.append(cmd)
        return FakeProc()

    bridge = SandboxPiWebBridge(
        sandbox="pi-demo",
        docker_auth=FakeAuth(),  # type: ignore[arg-type]
        system_prompt_getter=lambda: "Always be concise.",
        run_cmd=fake_run,
        popen_factory=fake_popen,
        probe_fn=lambda url: True,
        startup_timeout=5.0,
    )
    bridge.start_async()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and bridge.snapshot().status != "ready":
        time.sleep(0.02)

    snap = bridge.snapshot()
    assert snap.status == "ready"
    assert snap.upstream_url is not None and snap.upstream_url.startswith("http://127.0.0.1:")
    assert any(cmd[:3] == ["sbx", "port", "publish"] for cmd in commands)
    assert any("APPEND_SYSTEM.md" in cmd[-1] for cmd in commands if cmd[:2] == ["sbx", "exec"])
    assert any("/usr/local/bin/pi-web" in cmd for cmd in commands)

    bridge.close()
    assert bridge.snapshot().status == "stopped"
    assert any(cmd[:3] == ["sbx", "port", "unpublish"] for cmd in commands)
    assert any("stop" in cmd and "--port" in cmd for cmd in commands)


def test_sandbox_bridge_uses_pdf_proxy_when_present():
    commands: list[list[str]] = []

    class FakeAuth:
        def check_status(self):
            return DockerAuthState(status="authenticated", message="Signed in.")

    class FakeProc:
        def __init__(self):
            self.stdout = iter(["Ready on http://0.0.0.0:30141\n"])
            self._rc = None

        def poll(self):
            return self._rc

        def terminate(self):
            self._rc = 0

        def wait(self, timeout=None):
            self._rc = 0
            return 0

    def fake_run(cmd, **kwargs):
        commands.append(cmd)
        if cmd[:3] == ["sbx", "exec", "--no-progress"] and "command -v pi-web" in cmd[-1]:
            return subprocess.CompletedProcess(cmd, 0, stdout="/usr/local/bin/pi-web\n", stderr="")
        if (
            cmd[:3] == ["sbx", "exec", "--no-progress"]
            and "pi-web-pdf-proxy.mjs" in cmd[-1]
            and cmd[-2] == "-lc"
        ):
            return subprocess.CompletedProcess(
                cmd, 0, stdout="/home/agent/.local/bin/pi-web-pdf-proxy.mjs\n", stderr=""
            )
        if cmd[:3] == ["sbx", "port", "publish"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="published\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def fake_popen(cmd, **kwargs):
        commands.append(cmd)
        return FakeProc()

    bridge = SandboxPiWebBridge(
        sandbox="pi-demo",
        docker_auth=FakeAuth(),  # type: ignore[arg-type]
        run_cmd=fake_run,
        popen_factory=fake_popen,
        probe_fn=lambda url: True,
        startup_timeout=5.0,
    )
    bridge.start_async()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and bridge.snapshot().status != "ready":
        time.sleep(0.02)
    assert bridge.snapshot().status == "ready"
    node_execs = [
        cmd for cmd in commands if cmd[:3] == ["sbx", "exec", "--no-progress"] and "node" in cmd
    ]
    launch = next(cmd for cmd in node_execs if "stop" not in cmd)
    assert "/home/agent/.local/bin/pi-web-pdf-proxy.mjs" in launch
    assert "--pi-web-bin" in launch and "/usr/local/bin/pi-web" in launch
    bridge.close()
    assert any(
        any("pi-web-pdf-proxy.mjs" in arg for arg in cmd) and "stop" in cmd for cmd in node_execs
    )


def test_sandbox_bridge_cleans_up_after_readiness_timeout():
    commands: list[list[str]] = []

    class FakeAuth:
        def check_status(self):
            return DockerAuthState(status="authenticated", message="Signed in.")

    class FakeProc:
        def __init__(self):
            self.stdout = iter([])
            self._rc = None
            self.terminated = False

        def poll(self):
            return self._rc

        def terminate(self):
            self.terminated = True
            self._rc = 0

        def wait(self, timeout=None):
            self._rc = 0
            return 0

    procs: list[FakeProc] = []

    def fake_run(cmd, **kwargs):
        commands.append(cmd)
        if cmd[:3] == ["sbx", "exec", "--no-progress"] and "command -v pi-web" in cmd[-1]:
            return subprocess.CompletedProcess(cmd, 0, stdout="/usr/local/bin/pi-web\n", stderr="")
        if cmd[:3] == ["sbx", "port", "publish"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="published\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def fake_popen(cmd, **kwargs):
        commands.append(cmd)
        proc = FakeProc()
        procs.append(proc)
        return proc

    bridge = SandboxPiWebBridge(
        sandbox="pi-demo",
        docker_auth=FakeAuth(),  # type: ignore[arg-type]
        run_cmd=fake_run,
        popen_factory=fake_popen,
        probe_fn=lambda url: False,
        startup_timeout=5.0,
    )
    bridge._startup_timeout = 0.05
    bridge.start_async()
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and bridge.snapshot().status != "error":
        time.sleep(0.02)
    snap = bridge.snapshot()
    assert snap.status == "error"
    assert "timed out" in snap.message.lower()
    assert procs and procs[0].terminated
    assert any(cmd[:3] == ["sbx", "port", "unpublish"] for cmd in commands)
    assert bridge._proc is None


def test_sandbox_bridge_reports_auth_required_without_launching():
    class ExpiredAuth:
        def check_status(self):
            return DockerAuthState(status="auth_required", message="Docker login expired.")

    bridge = SandboxPiWebBridge(
        sandbox="pi-demo",
        docker_auth=ExpiredAuth(),  # type: ignore[arg-type]
    )
    bridge.start_async()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and bridge.snapshot().status != "auth_required":
        time.sleep(0.02)

    snap = bridge.snapshot()
    assert snap.status == "auth_required"
    assert snap.upstream_url is None
    assert "expired" in snap.message.lower()


def test_docker_sandbox_auth_manager_expired_and_confirmation_code():
    url, code = extract_device_login_info(
        "Visit https://login.docker.com/activate and enter confirmation code: WXYZ-9876"
    )
    assert url == "https://login.docker.com/activate"
    assert code == "WXYZ-9876"

    def fake_run_expired(_cmd, **_kwargs):
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="Error: session expired. Please run `sbx login` to authenticate.",
        )

    mgr = DockerSandboxAuthManager(sandbox_name="pi-demo", run_cmd=fake_run_expired)
    st = mgr.check_status()
    assert st.status == "auth_required"
    assert "expired" in st.message.lower()

    class FakeLoginProc:
        def __init__(self):
            self.stdout = io.StringIO(
                "Open https://login.docker.com/activate in your browser\n"
                "Your confirmation code is: ABCD-1234\n"
            )
            self._rc = 0

        def poll(self):
            return self._rc

        def wait(self, timeout=None):
            return self._rc

        def terminate(self):
            pass

    mgr_login = DockerSandboxAuthManager(
        sandbox_name="pi-demo",
        run_cmd=fake_run_expired,
        popen_factory=lambda *_a, **_kw: FakeLoginProc(),
    )
    login_state = mgr_login.start_login(wait_for_code_seconds=1.0)
    assert login_state.verification_url == "https://login.docker.com/activate"
    assert login_state.status in ("pending_login", "authenticated")
    card = mgr_login.format_status_html(login_state)
    assert "Docker Sandboxes" in card


def test_docker_auth_check_detects_expired_token_when_sbx_ls_succeeds():
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        if cmd[:2] == ["sbx", "ls"]:
            return SimpleNamespace(returncode=0, stdout="pi-demo  pi  stopped\n", stderr="")
        if cmd[:3] == ["sbx", "policy", "refresh"]:
            return SimpleNamespace(
                returncode=1,
                stdout="",
                stderr="Error: token has expired: not signed in to Docker",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    mgr = DockerSandboxAuthManager(sandbox_name="pi-demo", run_cmd=fake_run)
    status = mgr.check_status()
    assert calls[1][:3] == ["sbx", "policy", "refresh"]
    assert status.status == "auth_required"
    assert "expired" in status.message.lower()


def test_bridge_stale_generation_cannot_overwrite_state_or_leak_port():
    commands: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        commands.append(cmd)
        if cmd[:3] == ["sbx", "port", "publish"]:
            bridge._generation += 1  # simulate restart during publish subprocess
            return subprocess.CompletedProcess(cmd, 0, stdout="published\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    bridge = SandboxPiWebBridge(sandbox="pi-demo", run_cmd=fake_run)
    bridge._generation = 4
    assert bridge._set_state("ready", "old state", gen=3) is False
    assert bridge.snapshot().status == "idle"
    assert bridge._publish_port("pi-demo", "40000:30141/tcp4", 4) is False
    assert any(cmd[:3] == ["sbx", "port", "unpublish"] for cmd in commands)
    assert bridge._published_spec is None


def test_docker_auth_cancel_waits_for_start_registration_and_terminates_proc():
    import threading

    factory_entered = threading.Event()
    allow_spawn = threading.Event()
    procs = []

    class FakeProc:
        def __init__(self):
            self.stdout = io.StringIO("")
            self._rc = None
            self.terminated = False
            self._done = threading.Event()

        def poll(self):
            return self._rc

        def wait(self, timeout=None):
            self._done.wait(timeout)
            return self._rc

        def terminate(self):
            self.terminated = True
            self._rc = 0
            self._done.set()

    def fake_popen(*_args, **_kwargs):
        factory_entered.set()
        allow_spawn.wait(1.0)
        proc = FakeProc()
        procs.append(proc)
        return proc

    mgr = DockerSandboxAuthManager(
        sandbox_name="pi-demo",
        run_cmd=lambda _cmd, **_kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
        popen_factory=fake_popen,
    )
    result_holder = []
    start_thread = threading.Thread(
        target=lambda: result_holder.append(mgr.start_login(wait_for_code_seconds=0.2))
    )
    start_thread.start()
    assert factory_entered.wait(2.0)
    cancel_thread = threading.Thread(target=mgr.cancel_login)
    cancel_thread.start()
    allow_spawn.set()
    start_thread.join(2.0)
    cancel_thread.join(2.0)
    assert procs and procs[0].terminated is True
    assert mgr.current_login_state() is None
    assert result_holder


def test_docker_auth_check_refreshes_policy_before_reporting_authenticated():
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="Refreshed policies\n", stderr="")

    mgr = DockerSandboxAuthManager(sandbox_name="pi-demo", run_cmd=fake_run)
    status = mgr.check_status()
    assert calls[0][:2] == ["sbx", "ls"]
    assert calls[1][:3] == ["sbx", "policy", "refresh"]
    assert status.status == "authenticated"


def test_gateway_bootstrap_page_when_sandbox_bridge_not_ready(tmp_path):
    state = VoiceGatewayState(
        voices_dir=tmp_path,
        tts_dir=tmp_path / "tts",
        sandbox="pi-demo",
        docker_auth=DockerSandboxAuthManager(
            sandbox_name="pi-demo",
            run_cmd=lambda _cmd, **_kw: SimpleNamespace(
                returncode=0, stdout="pi-demo\n", stderr=""
            ),
        ),
    )
    bridge = SandboxPiWebBridge(sandbox="pi-demo")
    app = create_pi_web_gateway(state, bridge)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        r = client.get("/", headers={"Accept": "text/html"})
        assert r.status_code == 200
        assert "/wk/api/status" in r.text
        st = client.get("/wk/api/status").json()
        assert st["bridge"]["sandbox"] == "pi-demo"
        assert st["bridge"]["status"] == "idle"
    state.close()


def test_cli_parser_sandbox_flags():
    from pi_web_voice.cli import build_parser

    args = build_parser().parse_args(["--sandbox", "my-pi", "--sandbox-port", "31000"])
    assert args.sandbox == "my-pi"
    assert args.sandbox_port == 31000
    assert args.pi_web_url is None
