"""Gateway state holding speech engines (in-process or HTTP), stores, and optional host hooks."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from local_speech_server.core.atomic_io import atomic_write_text
from local_speech_server.core.audio_store import AudioStore
from local_speech_server.paths import default_voices_dir
from local_speech_server.speech import Speaker, Transcriber
from local_speech_server.speech.http_client import HttpSpeaker, HttpTranscriber
from local_speech_server.tts import (
    engine_info,
    engine_languages,
    missing_engine_modules,
    normalize_engine_id,
)

from pi_web_voice.settings_store import SettingsStore

logger = logging.getLogger(__name__)


def speaker_missing_engine_modules(speaker: Any, engine: str) -> list[str]:
    """Check missing TTS modules via remote speech server when available, else locally."""
    checker = getattr(speaker, "missing_engine_modules", None)
    if callable(checker):
        return [str(m) for m in checker(engine)]
    return list(missing_engine_modules(engine))


@dataclass
class GatewayIdentity:
    instance_id: str = "default"
    display_name: str = "Pi Web Voice"
    workspace: Path | None = None
    sandbox: str = ""


class _NoopDockerAuth:
    def current_login_state(self) -> Any:
        return None

    def check_status(self) -> Any:
        return type(
            "AuthState",
            (),
            {
                "status": "unknown",
                "message": "Docker Sandbox auth is not attached in standalone mode.",
                "confirmation_code": None,
                "verification_url": None,
            },
        )()

    def start_login(self) -> Any:
        return self.check_status()

    def format_status_html(self, auth_state: Any) -> str:
        return f'<div class="wk-auth-card">{auth_state.message}</div>'

    def cancel_login(self) -> None:
        pass


class VoiceGatewayState:
    """Default state container for ``create_pi_web_gateway``."""

    def __init__(
        self,
        *,
        stt_model: str = "tinyasr",
        stt_device: str = "auto",
        stt_compute_type: str | None = None,
        tts_engine: str = "piper",
        voices_dir: Path | None = None,
        speech_server_url: str | None = None,
        settings_path: Path | None = None,
        system_prompt_file: Path | None = None,
        tts_dir: Path | None = None,
        display_name: str = "Pi Web Voice",
        instance_id: str = "default",
        sandbox: str = "",
        transcriber: Any | None = None,
        speaker: Any | None = None,
        docker_auth: Any | None = None,
    ) -> None:
        self.settings = GatewayIdentity(
            instance_id=instance_id,
            display_name=display_name,
            sandbox=sandbox,
        )
        resolved_voices = Path(voices_dir) if voices_dir is not None else default_voices_dir()
        if transcriber is not None:
            self.transcriber = transcriber
        elif speech_server_url:
            self.transcriber = HttpTranscriber(speech_server_url, model_name=stt_model)
        else:
            self.transcriber = Transcriber(
                model_name=stt_model,
                device=stt_device,
                compute_type=stt_compute_type,
            )

        if speaker is not None:
            self.speaker = speaker
        elif speech_server_url:
            self.speaker = HttpSpeaker(
                speech_server_url,
                resolved_voices,
                engine=normalize_engine_id(tts_engine),
            )
        else:
            self.speaker = Speaker(
                resolved_voices,
                engine=normalize_engine_id(tts_engine),
                transcriber=self.transcriber,
                auto_download=True,
            )

        self.audio_store = AudioStore(tts_dir, owns_dir=tts_dir is None)
        self.settings_store = SettingsStore(settings_path)
        self.docker_auth = docker_auth or _NoopDockerAuth()
        self._system_prompt_file = system_prompt_file
        self._system_prompt = ""
        self._speak_disabled = threading.Event()
        self._preload_lock = threading.Lock()
        self._browser_server: Any | None = None

    def close(self) -> None:
        self.docker_auth.cancel_login()
        self.settings_store.flush()
        self.audio_store.close()

    def next_sentence_path(self) -> Path:
        return self.audio_store.next_sentence_path()

    def update_sandbox(self, sandbox: str) -> None:
        self.settings.sandbox = sandbox
        if hasattr(self.docker_auth, "sandbox_name"):
            self.docker_auth.sandbox_name = sandbox

    @property
    def speak_enabled(self) -> bool:
        return not self._speak_disabled.is_set()

    def set_speak_enabled(self, enabled: bool) -> bool:
        want = bool(enabled)
        was = not self._speak_disabled.is_set()
        if want == was:
            return False
        if want:
            self._speak_disabled.clear()
        else:
            self._speak_disabled.set()
        return True

    def browser_status(self) -> dict[str, Any]:
        return {
            "mode": "external" if self._browser_server is None else "dedicated",
            "server_running": bool(
                self._browser_server is not None
                and getattr(self._browser_server, "is_running", lambda: False)()
            ),
            "chrome_open": False,
        }

    def close_browser(self) -> str:
        if self._browser_server is None:
            return "Host browser is not attached to this gateway."
        return str(self._browser_server.browser.close())

    def clear_browser_cookies(self) -> str:
        if self._browser_server is None:
            return "Host browser is not attached to this gateway."
        return str(self._browser_server.browser.cookies(action="clear"))

    def reset_browser_profile(self) -> str:
        if self._browser_server is None:
            return "Host browser is not attached to this gateway."
        return str(self._browser_server.browser.reset_profile())

    def system_prompt_path(self) -> Path | None:
        return self._system_prompt_file

    def get_system_prompt(self) -> str:
        if self._system_prompt_file is not None and self._system_prompt_file.is_file():
            try:
                return self._system_prompt_file.read_text(encoding="utf-8").strip()
            except OSError:
                return self._system_prompt
        return self._system_prompt

    def set_system_prompt(self, text: str | None) -> str:
        cleaned = (text or "").strip()
        self._system_prompt = cleaned
        if self._system_prompt_file is not None:
            atomic_write_text(self._system_prompt_file, cleaned + ("\n" if cleaned else ""))
        return "System prompt cleared." if not cleaned else "System prompt saved."

    def set_whisper_model(self, model_name: str, *, preload: bool = True) -> str:
        name = (model_name or "").strip()
        if not name:
            return ""
        setter = getattr(self.transcriber, "set_model", None)
        changed = bool(setter(name)) if setter is not None else False
        if changed and preload and hasattr(self.transcriber, "preload"):
            threading.Thread(target=self.transcriber.preload, daemon=True).start()
        return f"STT model set to {name}." if changed else ""

    def schedule_tts_preload(self, engine: str) -> None:
        loader = getattr(self.speaker, "preload", None)
        if loader is not None:
            threading.Thread(target=loader, kwargs={"engine": engine}, daemon=True).start()

    def set_tts_engine(self, engine_name: str, *, preload: bool = True) -> str:
        engine = normalize_engine_id(engine_name)
        setter = getattr(self.speaker, "set_engine", None)
        if setter is not None:
            setter(engine)
        else:
            self.speaker.engine = engine
        info = engine_info(engine)
        missing = speaker_missing_engine_modules(self.speaker, engine)
        if missing:
            if info.extra_name:
                if hasattr(self.speaker, "endpoint"):
                    extra_hint = (
                        f' (restart local-speech-server with "local-speech-server[{info.extra_name}] '
                        '@ git+https://github.com/zubtsov/local-speech-server.git")'
                    )
                else:
                    extra_hint = f" (uv sync --extra {info.extra_name})"
            else:
                extra_hint = ""
            return f"Switched to {info.short_name}, but missing modules: {', '.join(missing)}{extra_hint}."
        if preload:
            self.schedule_tts_preload(engine)
        return info.switch_note or f"TTS engine set to {info.short_name}."

    def apply_voice_selection(
        self,
        en_voice: str | None = None,
        de_voice: str | None = None,
        ru_voice: str | None = None,
    ) -> list[str]:
        notes: list[str] = []
        engine = normalize_engine_id(getattr(self.speaker, "engine", "piper"))
        supported = set(engine_languages(engine))
        for lang, choice in (("en", en_voice), ("de", de_voice), ("ru", ru_voice)):
            if not choice or (supported and lang not in supported):
                continue
            setter = getattr(self.speaker, "set_voice", None)
            if setter is None:
                continue
            try:
                setter(lang, choice)
            except ValueError as exc:
                notes.append(str(exc))
        return notes
