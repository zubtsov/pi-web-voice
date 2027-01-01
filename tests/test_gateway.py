"""Tests for pi_web_voice gateway, HTML/SSE proxy, voice endpoints, and token auth."""

from __future__ import annotations

import base64
from pathlib import Path

import httpx
import pytest
from local_speech_server.speech.whisper import Transcription
from starlette.testclient import TestClient

from pi_web_voice import (
    StaticUpstreamBridge,
    VoiceGatewayState,
    create_pi_web_gateway,
    inject_extension_assets,
    should_inject_html,
    validate_bind_security,
)


class _StubTranscriber:
    model_name = "small"
    is_loaded = True
    is_loading = False
    effective_device = "cpu"
    load_warning = None

    def set_model(self, name: str) -> bool:
        self.model_name = name
        return True

    def transcribe(self, path: str, language: str | None = None) -> Transcription:
        assert Path(path).is_file()
        return Transcription(text="new session check status", language="en", probability=0.99)


class _StubSpeaker:
    def __init__(self, voices_dir: Path, engine: str = "piper") -> None:
        self.voices_dir = voices_dir
        self.engine = engine

    def set_engine(self, engine: str) -> None:
        self.engine = engine

    def set_voice(self, lang: str, voice: str) -> None:
        pass

    def selected_filename(self, lang: str) -> str:
        return f"{lang}_default.onnx"

    def synthesize(self, text: str, lang: str, out_path: Path, engine: str | None = None) -> float:
        out_path.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
        return 0.5


def _mock_upstream_client() -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                content=b"<html><body><div id='root'>Pi Web</div></body></html>",
            )
        if request.url.path == "/api/agent/1/events":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b'data: {"type":"text_delta","delta":"Hello"}\n\n',
            )
        if request.url.path == "/redirect":
            return httpx.Response(
                302,
                headers={"location": "http://127.0.0.1:30141/sessions"},
            )
        if request.url.path == "/with-length":
            return httpx.Response(
                200,
                headers={"content-type": "text/plain", "content-length": "5"},
                content=b"hello",
            )
        return httpx.Response(200, json={"path": request.url.path})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_html_injection_is_idempotent():
    raw = b'<html><head><script src="/_next/static/app.js" async=""></script></head><body><p>Hi</p></body></html>'
    once = inject_extension_assets(raw)
    assert b"/wk/assets/wilhelm-extension.js" in once
    assert b"/wk/assets/wilhelm-extension.css" in once
    # Do not mutate <head>, which triggers React hydration mismatch (#418) in Next.js App Router.
    assert once.index(b"</head>") < once.index(b"/wk/assets/wilhelm-extension.js")
    assert once.index(b"/wk/assets/wilhelm-extension.css") < once.index(b"</body>")
    assert inject_extension_assets(once) == once
    assert should_inject_html("/", "text/html; charset=utf-8") is True
    assert should_inject_html("/api/test", "text/html") is False
    assert should_inject_html("/html-preview/1", "text/html") is False


def test_bind_security_policy():
    assert validate_bind_security("127.0.0.1") is None
    assert validate_bind_security("127.0.0.2") is None
    assert validate_bind_security("::1") is None
    with pytest.raises(ValueError, match="Refusing to bind"):
        validate_bind_security("0.0.0.0", allow_remote=False)
    with pytest.raises(ValueError, match="Refusing to bind"):
        validate_bind_security("127.0.0.1.example.com", allow_remote=False)
    with pytest.raises(ValueError, match="Refusing to bind"):
        validate_bind_security("127.evil.example", allow_remote=False)
    warn = validate_bind_security("0.0.0.0", allow_remote=True, auth_token=None)
    assert warn and "WARNING" in warn
    assert validate_bind_security("0.0.0.0", allow_remote=True, auth_token="secret") is None


def test_gateway_proxy_and_voice_endpoints(tmp_path):
    state = VoiceGatewayState(
        voices_dir=tmp_path,
        tts_dir=tmp_path / "tts",
        settings_path=tmp_path / "settings.json",
        system_prompt_file=tmp_path / "system_prompt.txt",
        transcriber=_StubTranscriber(),
        speaker=_StubSpeaker(tmp_path),
    )
    bridge = StaticUpstreamBridge("http://127.0.0.1:30141", probe_fn=lambda _u: True)
    app = create_pi_web_gateway(state, bridge, http_client=_mock_upstream_client())

    with TestClient(app, base_url="http://127.0.0.1") as client:
        # Proxied HTML gets Voice Dock CSS/JS injected
        home = client.get("/")
        assert home.status_code == 200
        assert "/wk/assets/wilhelm-extension.js" in home.text
        assert "/wk/assets/wilhelm-extension.css" in home.text

        # Static extension assets
        assert client.get("/wk/assets/wilhelm-extension.js").status_code == 200
        assert client.get("/wk/assets/wilhelm-extension.css").status_code == 200
        assert client.get("/wk/assets/nope.js").status_code == 404

        # SSE stream passes through cleanly
        sse = client.get("/api/agent/1/events")
        assert sse.status_code == 200
        assert "text/event-stream" in sse.headers["content-type"]
        assert "text_delta" in sse.text

        # Uncompressed streamed responses keep their upstream Content-Length
        sized = client.get("/with-length")
        assert sized.status_code == 200
        assert sized.text == "hello"
        assert sized.headers["content-length"] == "5"

        # Upstream redirects stay on gateway origin
        redir = client.get("/redirect", follow_redirects=False)
        assert redir.status_code == 302
        assert redir.headers["location"] == "/sessions"

        # Status & settings persistence
        status = client.get("/wk/api/status").json()
        assert status["bridge"]["status"] == "ready"
        assert status["settings"]["values"]["language"] == "en"
        assert status["settings"]["values"]["voice"] == "en"
        assert status["settings"]["values"]["concise_voice"] is False
        assert status["settings"]["values"]["barge_in_mode"] == "steer"
        barge_opts = [o["value"] for o in status["settings"]["options"]["barge_in_mode"]]
        assert barge_opts == ["steer", "followup", "abort"]
        upd = client.post(
            "/wk/api/settings",
            json={
                "language": "de",
                "speak": True,
                "concise_voice": True,
                "barge_in_mode": "followup",
            },
        )
        assert upd.status_code == 200
        assert upd.json()["settings"]["values"]["language"] == "de"
        assert upd.json()["settings"]["values"]["concise_voice"] is True
        assert upd.json()["settings"]["values"]["barge_in_mode"] == "followup"
        # Invalid barge_in_mode is ignored without clobbering current value.
        bad = client.post("/wk/api/settings", json={"barge_in_mode": "invalid"})
        assert bad.status_code == 200
        assert bad.json()["settings"]["values"]["barge_in_mode"] == "followup"

        # STT parses "new session" voice command
        stt = client.post(
            "/wk/api/stt/transcribe",
            json={"audio_b64": base64.b64encode(b"audio").decode("ascii")},
        )
        assert stt.status_code == 200
        body = stt.json()
        assert body["new_session"] is True
        assert body["prompt_text"] == "check status"
        assert body["partial"] is False

        weird_name = client.post(
            "/wk/api/stt/transcribe",
            json={
                "audio_b64": base64.b64encode(b"audio").decode("ascii"),
                "filename": "..",
            },
        )
        assert weird_name.status_code == 200

        # Partial streaming STT does not trigger new_session command and marks partial=True
        partial = client.post(
            "/wk/api/stt/transcribe",
            json={"audio_b64": base64.b64encode(b"audio").decode("ascii"), "partial": True},
        )
        assert partial.status_code == 200
        pbody = partial.json()
        assert pbody["partial"] is True
        assert pbody["new_session"] is False
        assert pbody["text"] == "new session check status"

        # Partial streaming STT returns empty 200 on short/undecodable chunks instead of 500
        orig_transcribe = state.transcriber.transcribe

        def _failing_transcribe(_path: str, language: str | None = None) -> Transcription:
            raise ValueError("could not decode any audio")

        state.transcriber.transcribe = _failing_transcribe
        try:
            partial_err = client.post(
                "/wk/api/stt/transcribe",
                json={"audio_b64": base64.b64encode(b"partial").decode("ascii"), "partial": True},
            )
            assert partial_err.status_code == 200
            assert partial_err.json()["text"] == ""
            assert partial_err.json()["partial"] is True

            final_err = client.post(
                "/wk/api/stt/transcribe",
                json={"audio_b64": base64.b64encode(b"bad").decode("ascii")},
            )
            assert final_err.status_code == 500
        finally:
            state.transcriber.transcribe = orig_transcribe

        # Static extension assets disable stale browser caching
        asset_resp = client.get("/wk/assets/wilhelm-extension.js")
        assert asset_resp.headers.get("cache-control") == "no-store"

        # TTS synthesize & test
        wav = client.post("/wk/api/tts/synthesize", json={"text": "Hello **world**!"})
        assert wav.status_code == 200
        assert wav.headers["content-type"] == "audio/wav"
        assert client.post("/wk/api/tts/test", json={"language": "en"}).status_code == 200
        assert (
            client.post(
                "/wk/api/tts/test",
                content=b"not-json",
                headers={"content-type": "application/json"},
            ).status_code
            == 400
        )
        assert client.post("/wk/api/tts/test", json=["bad"]).status_code == 400
        assert (
            client.post(
                "/wk/api/tts/test",
                content=b"{}",
                headers={"content-type": "text/plain"},
            ).status_code
            == 415
        )

        # System prompt round-trip
        sp = client.put("/wk/api/host/system-prompt", json={"text": "Be concise."})
        assert sp.status_code == 200
        assert client.get("/wk/api/host/system-prompt").json()["text"] == "Be concise."

        # Health endpoints
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 200

    state.close()


def test_gateway_token_auth(tmp_path):
    state = VoiceGatewayState(
        voices_dir=tmp_path,
        tts_dir=tmp_path / "tts",
        transcriber=_StubTranscriber(),
        speaker=_StubSpeaker(tmp_path),
    )
    bridge = StaticUpstreamBridge("http://127.0.0.1:30141", probe_fn=lambda _u: True)
    app = create_pi_web_gateway(
        state,
        bridge,
        auth_token="s3cr3t",
        http_client=_mock_upstream_client(),
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 401
        assert client.get("/readyz", headers={"Authorization": "Bearer s3cr3t"}).status_code == 200
        assert client.get("/wk/api/status").status_code == 401
        assert (
            client.get("/wk/api/status", headers={"Authorization": "Bearer s3cr3t"}).status_code
            == 200
        )
        res = client.get("/wk/api/status?token=s3cr3t")
        assert res.status_code == 200
        assert "wk_auth_token=s3cr3t" in res.headers.get("set-cookie", "")
    state.close()


def test_gateway_streams_request_bodies_to_upstream(tmp_path):
    received: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        received["body"] = body
        received["content_length"] = request.headers.get("content-length")
        return httpx.Response(200, json={"bytes": len(body)})

    state = VoiceGatewayState(
        voices_dir=tmp_path,
        tts_dir=tmp_path / "tts",
        transcriber=_StubTranscriber(),
        speaker=_StubSpeaker(tmp_path),
    )
    bridge = StaticUpstreamBridge("http://127.0.0.1:30141", probe_fn=lambda _u: True)
    app = create_pi_web_gateway(
        state,
        bridge,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    payload = b"x" * (256 * 1024)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.post("/api/files/upload", content=payload)
        assert response.status_code == 200
        assert response.json() == {"bytes": len(payload)}
    assert received["body"] == payload
    assert received["content_length"] == str(len(payload))
    state.close()


def test_gateway_rejects_oversized_audio_and_quotes_special_auth_tokens(tmp_path, monkeypatch):
    import pi_web_voice.gateway as gateway_mod

    monkeypatch.setattr(gateway_mod, "_MAX_AUDIO_UPLOAD_BYTES", 8)
    state = VoiceGatewayState(
        voices_dir=tmp_path,
        tts_dir=tmp_path / "tts",
        transcriber=_StubTranscriber(),
        speaker=_StubSpeaker(tmp_path),
    )
    bridge = StaticUpstreamBridge("http://127.0.0.1:30141", probe_fn=lambda _u: True)
    app = create_pi_web_gateway(
        state,
        bridge,
        auth_token="a b;c=d",
        http_client=_mock_upstream_client(),
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        payload = {"audio_b64": base64.b64encode(b"123456789").decode("ascii")}
        assert (
            client.post(
                "/wk/api/stt/transcribe",
                json=payload,
                headers={"Authorization": "Bearer a b;c=d"},
            ).status_code
            == 413
        )
        multipart = client.post(
            "/wk/api/stt/transcribe",
            files={"audio": ("clip.webm", b"123456789", "audio/webm")},
            headers={"Authorization": "Bearer a b;c=d"},
        )
        assert multipart.status_code == 413

        login = client.get("/wk/api/status?token=a%20b%3Bc%3Dd")
        assert login.status_code == 200
        assert client.get("/wk/api/status").status_code == 200
    state.close()


def test_cli_parser_defaults(tmp_path):
    from pi_web_voice.cli import build_parser

    args = build_parser().parse_args([])
    assert args.port == 7860
    assert args.stt_model == "tinyasr"
    assert args.tts_engine == "piper"
    assert args.sandbox_label is None

    state = VoiceGatewayState(voices_dir=tmp_path, tts_dir=tmp_path / "tts")
    try:
        assert state.transcriber.model_name == "tinyasr"
    finally:
        state.close()


def test_static_upstream_bridge_recovers_after_upstream_error():
    ready = False
    bridge = StaticUpstreamBridge(
        "http://host.docker.internal:30141",
        sandbox_label="my-pi",
        probe_fn=lambda _u: ready,
    )
    assert bridge.snapshot().status == "ready"
    assert bridge.snapshot().sandbox == "my-pi"

    bridge.note_upstream_error("connection refused")
    assert bridge.snapshot().status == "starting"
    assert bridge.upstream_url is None

    ready = True
    assert bridge.snapshot().status == "ready"
    assert bridge.upstream_url == "http://host.docker.internal:30141"


def test_remote_piper_voices_discovered_from_speech_server(tmp_path, monkeypatch):
    import io
    import json
    import urllib.request

    payload = {
        "tts": {
            "engine": "piper",
            "piper_voices": ["en_GB-jarvis-high", "en_US-lessac-medium"],
            "downloaded_voices": ["en_GB-jarvis-high"],
        }
    }
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda url, timeout=0: io.BytesIO(json.dumps(payload).encode("utf-8")),
    )
    state = VoiceGatewayState(
        voices_dir=tmp_path,
        tts_dir=tmp_path / "tts",
        speech_server_url="http://speech:7900",
    )
    bridge = StaticUpstreamBridge("http://127.0.0.1:30141", probe_fn=lambda _u: True)
    app = create_pi_web_gateway(state, bridge, http_client=_mock_upstream_client())
    with TestClient(app, base_url="http://127.0.0.1") as client:
        settings = client.get("/wk/api/settings").json()
        assert settings["values"]["whisper_model"] == "tinyasr"
        assert settings["values"]["language"] == "en"
        assert settings["values"]["voice"] == "en"
        assert settings["values"]["en_voice"] == "en_GB-jarvis-high"
        en_choices = settings["options"]["en_voice"]["choices"]
        by_val = {c["value"]: c["label"] for c in en_choices}
        assert by_val["en_GB-jarvis-high"] == "en_GB-jarvis-high (downloaded)"
        assert en_choices[0]["value"] == "en_GB-jarvis-high"
    state.close()


def test_remote_speaker_missing_engine_modules(tmp_path):
    class _RemoteStubSpeaker(_StubSpeaker):
        endpoint = "http://127.0.0.1:7900"

        def __init__(self, voices_dir: Path, missing: dict[str, list[str]]) -> None:
            super().__init__(voices_dir, engine="kartoffel-nano")
            self._missing = missing

        def missing_engine_modules(self, engine: str | None = None) -> list[str]:
            return list(self._missing.get(engine or self.engine, []))

    ready_speaker = _RemoteStubSpeaker(tmp_path, {"kartoffel-nano": []})
    state = VoiceGatewayState(
        voices_dir=tmp_path,
        tts_dir=tmp_path / "tts",
        transcriber=_StubTranscriber(),
        speaker=ready_speaker,
    )
    bridge = StaticUpstreamBridge("http://127.0.0.1:30141", probe_fn=lambda _u: True)
    app = create_pi_web_gateway(state, bridge, http_client=_mock_upstream_client())
    with TestClient(app, base_url="http://127.0.0.1") as client:
        status = client.get("/wk/api/status").json()
        assert status["tts"]["engine"] == "kartoffel-nano"
        assert status["tts"]["missing_modules"] == []
        assert status["settings"]["missing_engine_modules"] == []
        assert status["settings"]["remote_speech_server"] is True
    state.close()

    missing_speaker = _RemoteStubSpeaker(tmp_path, {"kartoffel-nano": ["onnxruntime"]})
    state2 = VoiceGatewayState(
        voices_dir=tmp_path,
        tts_dir=tmp_path / "tts2",
        transcriber=_StubTranscriber(),
        speaker=missing_speaker,
    )
    app2 = create_pi_web_gateway(state2, bridge, http_client=_mock_upstream_client())
    with TestClient(app2, base_url="http://127.0.0.1") as client:
        status2 = client.get("/wk/api/status").json()
        assert status2["tts"]["missing_modules"] == ["onnxruntime"]
        assert status2["settings"]["missing_engine_modules"] == ["onnxruntime"]
        note = state2.set_tts_engine("kartoffel-nano", preload=False)
        assert "local-speech-server[kartoffel-tts]" in note
        assert "uv sync --extra" not in note
    state2.close()


def test_tts_compress_short_circuit_pi_web_and_fallback(tmp_path):
    deleted_ids: list[str] = []
    created_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/agent/sess-1":
            return httpx.Response(
                200,
                json={
                    "running": True,
                    "state": {
                        "cwd": "/workspace",
                        "model": {"provider": "meta", "id": "muse-ember-1.1"},
                    },
                },
            )
        if request.url.path == "/api/agent/new":
            import json as _json

            created_bodies.append(_json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"success": True, "sessionId": "tmp-compress-1"})
        if request.url.path == "/api/agent/tmp-compress-1/events":
            sse = (
                b'data: {"type":"message_update","assistantMessageEvent":'
                b'{"type":"text_delta","delta":"Summary: Your build passed and all eighteen tests are green."}}\n\n'
                b'data: {"type":"agent_end"}\n\n'
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse,
            )
        if request.url.path == "/api/agent/tmp-compress-1":
            return httpx.Response(200, json={"success": True})
        if request.url.path == "/api/sessions/delete":
            import json as _json

            deleted_ids.extend(_json.loads(request.content.decode("utf-8")).get("ids") or [])
            return httpx.Response(200, json={"deleted": True})
        return httpx.Response(404)

    state = VoiceGatewayState(
        voices_dir=tmp_path,
        tts_dir=tmp_path / "tts",
        settings_path=tmp_path / "settings.json",
        transcriber=_StubTranscriber(),
        speaker=_StubSpeaker(tmp_path),
    )
    bridge = StaticUpstreamBridge("http://127.0.0.1:30141", probe_fn=lambda _u: True)
    app = create_pi_web_gateway(
        state, bridge, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        # Already short message short-circuits without creating an LLM session
        short_resp = client.post("/wk/api/tts/compress", json={"text": "All tests passed."})
        assert short_resp.status_code == 200
        assert short_resp.json()["source"] == "short_circuit"
        assert short_resp.json()["text"] == "All tests passed."
        assert created_bodies == []

        # Long message invokes ephemeral tool-less pi-web LLM call and cleans up temp session
        long_text = (
            "I checked the entire repository, updated the configuration files, rebuilt the Docker "
            "containers, verified all eighteen unit tests across gateway and extension suites, "
            "and confirmed there are zero lint or formatting issues remaining in the project."
        )
        comp = client.post(
            "/wk/api/tts/compress",
            json={"text": long_text, "session_id": "sess-1", "voice": "en"},
        )
        assert comp.status_code == 200
        body = comp.json()
        assert body["source"] == "pi_web_llm"
        assert body["compressed"] is True
        assert body["text"] == "Your build passed and all eighteen tests are green."
        assert len(created_bodies) == 1
        assert created_bodies[0]["toolNames"] == []
        assert created_bodies[0]["thinkingLevel"] == "off"
        assert created_bodies[0]["provider"] == "meta"
        assert created_bodies[0]["modelId"] == "muse-ember-1.1"
        assert deleted_ids == ["tmp-compress-1"]
    state.close()

    # Fallback trims cleanly when upstream is unavailable
    state_fb = VoiceGatewayState(
        voices_dir=tmp_path,
        tts_dir=tmp_path / "tts-fb",
        transcriber=_StubTranscriber(),
        speaker=_StubSpeaker(tmp_path),
    )
    bridge_down = StaticUpstreamBridge("http://127.0.0.1:30141", probe_fn=lambda _u: False)
    app_fb = create_pi_web_gateway(state_fb, bridge_down, http_client=_mock_upstream_client())
    with TestClient(app_fb, base_url="http://127.0.0.1") as client:
        fb = client.post(
            "/wk/api/tts/compress",
            json={
                "text": (
                    "First sentence is concise and clear. "
                    + " ".join(["extra"] * 40)
                    + " final words."
                )
            },
        )
        assert fb.status_code == 200
        assert fb.json()["source"] == "fallback"
        assert fb.json()["text"] == "First sentence is concise and clear."
    state_fb.close()


def test_tts_compress_verbalizes_short_text_with_special_chars(tmp_path):
    from pi_web_voice.voice_compress import build_compression_prompt, needs_speech_normalization

    # Plain prose stays on the fast short-circuit path.
    assert needs_speech_normalization("All tests passed.") is False
    assert needs_speech_normalization("Everything is up-to-date now.") is False
    assert needs_speech_normalization("Updated 3 files and restarted the app.") is False

    # Special symbols, parentheses, ranges, decimals, slashes, and units trigger LLM rewriting.
    wind_sample = "Gusts (34–35 km/h): ≈ 9.4–9.7 m/s\nSustained wind (27 km/h): 7.5 m/s"
    assert needs_speech_normalization(wind_sample) is True
    assert needs_speech_normalization("x ≈ 10") is True
    assert needs_speech_normalization("1/2 cup") is True
    assert needs_speech_normalization("a / b") is True
    assert needs_speech_normalization("Temp: -5°C") is True
    assert needs_speech_normalization("34-35") is True
    assert needs_speech_normalization("Latency is 120 ms") is True
    assert needs_speech_normalization("Size is 5GB") is True
    assert needs_speech_normalization("Value is 7.5") is True

    sys_prompt, user_prompt = build_compression_prompt(wind_sample, language="en")
    assert "parentheses ()" in sys_prompt
    assert "between thirty four and thirty five" in sys_prompt
    assert "approximately" in sys_prompt
    assert "divided by" in sys_prompt
    assert "meters per second" in sys_prompt
    assert "seven and a half" in sys_prompt
    assert "English" in user_prompt

    created_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/agent/sess-w":
            return httpx.Response(
                200,
                json={"running": False, "state": {"cwd": "/workspace"}},
            )
        if request.url.path == "/api/agent/new":
            import json as _json

            created_bodies.append(_json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"success": True, "sessionId": "tmp-wind-1"})
        if request.url.path == "/api/agent/tmp-wind-1/events":
            sse = (
                b'data: {"type":"message_update","assistantMessageEvent":'
                b'{"type":"text_delta","delta":"Gusts between thirty four and thirty five '
                b"kilometers per hour are approximately nine point four to nine point seven "
                b"meters per second. Sustained wind of twenty seven kilometers per hour is "
                b'seven and a half meters per second."}}\n\n'
                b'data: {"type":"agent_end"}\n\n'
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse,
            )
        if request.url.path in ("/api/agent/tmp-wind-1", "/api/sessions/delete"):
            return httpx.Response(200, json={"success": True})
        return httpx.Response(404)

    state = VoiceGatewayState(
        voices_dir=tmp_path,
        tts_dir=tmp_path / "tts-wind",
        transcriber=_StubTranscriber(),
        speaker=_StubSpeaker(tmp_path),
    )
    bridge = StaticUpstreamBridge("http://127.0.0.1:30141", probe_fn=lambda _u: True)
    app = create_pi_web_gateway(
        state, bridge, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        res = client.post(
            "/wk/api/tts/compress",
            json={"text": wind_sample, "session_id": "sess-w", "voice": "en"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["source"] == "pi_web_llm"
        assert body["compressed"] is True
        assert "between thirty four and thirty five" in body["text"]
        assert "approximately" in body["text"]
        assert "seven and a half meters per second" in body["text"]
        assert len(created_bodies) == 1
        assert "parentheses ()" in created_bodies[0]["message"]
    state.close()


class _StreamingStubSpeaker(_StubSpeaker):
    def __init__(self, voices_dir: Path, engine: str = "piper") -> None:
        super().__init__(voices_dir, engine=engine)
        self.calls: list[str] = []

    def synthesize_stream(
        self, text: str, lang: str, voice: str | None = None, engine: str | None = None
    ):
        self.calls.append(text)
        yield b"\x01\x00" * 32, 22050, 1, 2
        yield b"\x02\x00" * 32, 22050, 1, 2


def test_gateway_tts_stream_and_lru_cache(tmp_path):
    speaker = _StreamingStubSpeaker(tmp_path)
    state = VoiceGatewayState(
        voices_dir=tmp_path,
        tts_dir=tmp_path / "tts",
        transcriber=_StubTranscriber(),
        speaker=speaker,
    )
    bridge = StaticUpstreamBridge("http://127.0.0.1:30141", probe_fn=lambda _u: True)
    app = create_pi_web_gateway(state, bridge, http_client=_mock_upstream_client())

    with TestClient(app, base_url="http://127.0.0.1") as client:
        status = client.get("/wk/api/status").json()
        assert status["tts"]["supports_streaming"] is True

        res = client.post(
            "/wk/api/tts/stream",
            json={"text": "First line. Second line.", "voice": "en"},
        )
        assert res.status_code == 200
        assert res.headers["content-type"] == "audio/pcm"
        assert res.headers["x-audio-streaming"] == "true"
        assert res.headers["x-audio-cache"] == "miss"
        assert res.headers["x-audio-sample-rate"] == "22050"
        assert len(res.content) == 2 * 2 * 32 * 2
        assert speaker.calls == ["First line.", "Second line."]

        # Cache hit serves full WAV with zero new synthesis.
        speaker.calls.clear()
        hit = client.post(
            "/wk/api/tts/stream",
            json={"text": "First line. Second line.", "voice": "en"},
        )
        assert hit.status_code == 200
        assert hit.headers["content-type"] == "audio/wav"
        assert hit.headers["x-audio-cache"] == "hit"
        assert hit.content.startswith(b"RIFF")
        assert speaker.calls == []

        # Populate 10 entries and verify LRU eviction of the oldest.
        for i in range(1, 11):
            r = client.post("/wk/api/tts/stream", json={"text": f"Clip {i}.", "voice": "en"})
            assert r.headers["x-audio-cache"] == "miss"
        # Touch Clip 1 to promote it to MRU, then add Clip 11 (evicts Clip 2).
        assert (
            client.post("/wk/api/tts/stream", json={"text": "Clip 1.", "voice": "en"}).headers[
                "x-audio-cache"
            ]
            == "hit"
        )
        assert (
            client.post("/wk/api/tts/stream", json={"text": "Clip 11.", "voice": "en"}).headers[
                "x-audio-cache"
            ]
            == "miss"
        )
        assert (
            client.post("/wk/api/tts/stream", json={"text": "Clip 1.", "voice": "en"}).headers[
                "x-audio-cache"
            ]
            == "hit"
        )
        assert (
            client.post("/wk/api/tts/stream", json={"text": "Clip 2.", "voice": "en"}).headers[
                "x-audio-cache"
            ]
            == "miss"
        )
    state.close()


def test_gateway_tts_stream_proxies_remote_speech_server(tmp_path):
    class _RemoteSpeaker(_StubSpeaker):
        endpoint = "http://speech:7900"

        def supports_streaming(self, engine: str | None = None) -> bool:
            return True

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url == httpx.URL("http://speech:7900/v1/tts/stream"):
            return httpx.Response(
                200,
                headers={
                    "content-type": "audio/pcm",
                    "x-audio-sample-rate": "22050",
                    "x-audio-channels": "1",
                    "x-audio-sample-width": "2",
                    "x-audio-streaming": "true",
                    "x-audio-cache": "miss",
                    "x-detected-language": "en",
                    "x-tts-engine": "piper",
                },
                content=b"\x04\x00" * 16 + b"\x05\x00" * 16,
            )
        return httpx.Response(404)

    state = VoiceGatewayState(
        voices_dir=tmp_path,
        tts_dir=tmp_path / "tts",
        transcriber=_StubTranscriber(),
        speaker=_RemoteSpeaker(tmp_path),
    )
    bridge = StaticUpstreamBridge("http://127.0.0.1:30141", probe_fn=lambda _u: True)
    app = create_pi_web_gateway(
        state, bridge, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        status = client.get("/wk/api/status").json()
        assert status["tts"]["supports_streaming"] is True

        res = client.post(
            "/wk/api/tts/stream",
            json={"text": "Stream from speech server.", "voice": "en"},
        )
        assert res.status_code == 200
        assert res.headers["content-type"] == "audio/pcm"
        assert res.headers["x-audio-streaming"] == "true"
        assert res.headers["x-audio-cache"] == "miss"
        assert res.headers["x-audio-sample-rate"] == "22050"
        assert len(res.content) == 64
    state.close()


def test_gateway_maps_remote_speech_errors(tmp_path):
    class _FailingRemoteSpeaker(_StubSpeaker):
        endpoint = "http://127.0.0.1:7900"

        def synthesize(self, text, lang, out_path, engine=None):
            raise RuntimeError(
                "Speech server HTTP 422 at http://127.0.0.1:7900/v1/tts/synthesize: "
                "No EN voice (voice_unavailable)"
            )

    state = VoiceGatewayState(
        voices_dir=tmp_path,
        tts_dir=tmp_path / "tts",
        transcriber=_StubTranscriber(),
        speaker=_FailingRemoteSpeaker(tmp_path),
    )
    bridge = StaticUpstreamBridge("http://127.0.0.1:30141", probe_fn=lambda _u: True)
    app = create_pi_web_gateway(state, bridge, http_client=_mock_upstream_client())
    with TestClient(app, base_url="http://127.0.0.1") as client:
        res = client.post("/wk/api/tts/synthesize", json={"text": "Hello"})
        assert res.status_code == 422
        body = res.json()
        assert body["code"] == "voice_unavailable"
        assert "No EN voice" in body["error"]
    state.close()


def test_gateway_rejects_foreign_hosts_and_cross_site_mutations(tmp_path):
    state = VoiceGatewayState(
        voices_dir=tmp_path,
        tts_dir=tmp_path / "tts",
        transcriber=_StubTranscriber(),
        speaker=_StubSpeaker(tmp_path),
    )
    bridge = StaticUpstreamBridge("http://127.0.0.1:30141", probe_fn=lambda _u: True)
    app = create_pi_web_gateway(
        state,
        bridge,
        allowed_hosts=("my-pi.local",),
        http_client=_mock_upstream_client(),
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/wk/api/status", headers={"Host": "evil.example"}).status_code == 403
        assert client.get("/wk/api/status", headers={"Host": "my-pi.local:7860"}).status_code == 200
        assert (
            client.post(
                "/wk/api/settings",
                json={"language": "de"},
                headers={"Origin": "http://evil.example"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/wk/api/settings",
                json={"language": "de"},
                headers={"Sec-Fetch-Site": "cross-site"},
            ).status_code
            == 403
        )
        same_origin = client.post(
            "/wk/api/settings",
            json={"language": "de"},
            headers={"Origin": "http://127.0.0.1", "Sec-Fetch-Site": "same-origin"},
        )
        assert same_origin.status_code == 200
        assert (
            client.get("/wk/api/status", headers={"Sec-Fetch-Site": "cross-site"}).status_code
            == 403
        )
        assert (
            client.get(
                "/wk/api/host/sandboxes", headers={"Sec-Fetch-Site": "cross-site"}
            ).status_code
            == 403
        )
    state.close()


def test_origin_matching_requires_scheme_and_effective_port():
    from pi_web_voice.security import origin_matches_host

    assert origin_matches_host("https://127.0.0.1", "127.0.0.1:80", request_scheme="https") is False
    assert origin_matches_host("http://127.0.0.1", "127.0.0.1:443", request_scheme="http") is False
    assert origin_matches_host("http://127.0.0.1", "127.0.0.1", request_scheme="http") is True
    assert origin_matches_host("https://127.0.0.1", "127.0.0.1:443", request_scheme="https") is True
    assert origin_matches_host("http://127.0.0.1:7860", "127.0.0.1:7860") is True


def test_gateway_chunked_oversized_requests_return_413(tmp_path, monkeypatch):
    import pi_web_voice.gateway as gateway_mod

    received: list[bytes] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        received.append(body)
        return httpx.Response(200, json={"bytes": len(body)})

    state = VoiceGatewayState(
        voices_dir=tmp_path,
        tts_dir=tmp_path / "tts",
        transcriber=_StubTranscriber(),
        speaker=_StubSpeaker(tmp_path),
    )
    bridge = StaticUpstreamBridge("http://127.0.0.1:30141", probe_fn=lambda _u: True)
    app = create_pi_web_gateway(
        state,
        bridge,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    monkeypatch.setattr(gateway_mod, "_MAX_AUDIO_UPLOAD_BYTES", 8)
    monkeypatch.setattr(gateway_mod, "_MAX_PROXY_BODY_BYTES", 64)

    def oversized_multipart():
        yield b'--b\r\nContent-Disposition: form-data; name="audio"; filename="a.webm"\r\n\r\n'
        for _ in range(17):
            yield b"x" * 65536
        yield b"\r\n--b--\r\n"

    def oversized_proxy():
        for _ in range(4):
            yield b"x" * 32

    with TestClient(app, base_url="http://127.0.0.1") as client:
        stt = client.post(
            "/wk/api/stt/transcribe",
            content=oversized_multipart(),
            headers={"content-type": "multipart/form-data; boundary=b"},
        )
        assert stt.status_code == 413
        proxied = client.post(
            "/api/files/upload",
            content=oversized_proxy(),
            headers={"content-type": "application/octet-stream"},
        )
        assert proxied.status_code == 413
    assert received == []
    state.close()


def test_preferences_cookie_restore_waits_for_actual_cookie(tmp_path):
    import json

    from pi_web_voice.preferences import VoicePreferences

    state = VoiceGatewayState(
        voices_dir=tmp_path,
        tts_dir=tmp_path / "tts",
        transcriber=_StubTranscriber(),
        speaker=_StubSpeaker(tmp_path),
    )
    prefs = VoicePreferences(state)
    prefs.restore_from_cookie_value(None)
    assert prefs.language == "en"
    prefs.restore_from_cookie_value(json.dumps({"language": "de"}))
    assert prefs.language == "de"
    prefs.update({"language": "ru"}, preload=False)
    prefs.restore_from_cookie_value(json.dumps({"language": "en"}))
    assert prefs.language == "ru"
    state.close()


def test_preferences_concurrent_updates_are_serialized(tmp_path):
    import threading
    import time

    from pi_web_voice.preferences import VoicePreferences

    state = VoiceGatewayState(
        voices_dir=tmp_path,
        tts_dir=tmp_path / "tts",
        settings_path=tmp_path / "settings.json",
        transcriber=_StubTranscriber(),
        speaker=_StubSpeaker(tmp_path),
    )
    prefs = VoicePreferences(state)
    original_snapshot = prefs.snapshot
    a_snapshot_entered = threading.Event()
    b_snapshot_entered = threading.Event()
    release_a = threading.Event()

    def slow_snapshot():
        if threading.current_thread().name == "update-a":
            a_snapshot_entered.set()
            release_a.wait(2.0)
        elif threading.current_thread().name == "update-b":
            b_snapshot_entered.set()
        return original_snapshot()

    prefs.snapshot = slow_snapshot  # type: ignore[method-assign]
    a_done = threading.Event()

    def run_a():
        prefs.update({"language": "de"}, preload=False)
        a_done.set()

    thread_a = threading.Thread(target=run_a, name="update-a")
    thread_a.start()
    assert a_snapshot_entered.wait(2.0)
    thread_b = threading.Thread(
        target=lambda: prefs.update({"voice": "ru"}, preload=False),
        name="update-b",
    )
    thread_b.start()
    time.sleep(0.1)
    assert not b_snapshot_entered.is_set()
    release_a.set()
    thread_a.join(2.0)
    thread_b.join(2.0)
    assert a_done.is_set()
    final = original_snapshot()
    assert final["values"]["language"] == "de"
    assert final["values"]["voice"] == "ru"
    saved = state.settings_store.load()
    assert saved["language"] == "de"
    assert saved["voice"] == "ru"
    state.close()


def test_proxy_preserves_host_origin_and_strips_gateway_token(tmp_path):
    seen: list[dict[str, object]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            {
                "host": request.headers.get("host"),
                "origin": request.headers.get("origin"),
                "referer": request.headers.get("referer"),
                "url": str(request.url),
                "raw_path": request.url.raw_path,
            }
        )
        return httpx.Response(200, json={"ok": True})

    state = VoiceGatewayState(
        voices_dir=tmp_path,
        tts_dir=tmp_path / "tts",
        transcriber=_StubTranscriber(),
        speaker=_StubSpeaker(tmp_path),
    )
    bridge = StaticUpstreamBridge("http://127.0.0.1:30141", probe_fn=lambda _u: True)
    app = create_pi_web_gateway(
        state,
        bridge,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    with TestClient(app, base_url="http://127.0.0.1:7860") as client:
        res = client.get(
            "/api/ping?token=gateway-secret&x=1",
            headers={
                "Origin": "http://127.0.0.1:7860",
                "Referer": "http://127.0.0.1:7860/?token=gateway-secret&foo=bar",
            },
        )
        assert res.status_code == 200
        encoded = client.get("/api/sessions/a%2Fb")
        assert encoded.status_code == 200
    assert seen[0]["host"] == "127.0.0.1:7860"
    assert seen[0]["origin"] == "http://127.0.0.1:7860"
    assert seen[0]["referer"] == "http://127.0.0.1:7860/?foo=bar"
    assert seen[0]["url"] == "http://127.0.0.1:30141/api/ping?x=1"
    assert seen[1]["raw_path"] == b"/api/sessions/a%2Fb"
    state.close()
