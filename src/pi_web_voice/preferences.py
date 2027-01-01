"""Voice & speech preferences holder backed by ``SettingsStore`` and browser cookie fallback."""

from __future__ import annotations

import json
import logging
import threading
import urllib.request
from typing import Any
from urllib.parse import quote, unquote

from local_speech_server.options import (
    spoken_language_options,
    tts_engine_options,
    voice_dropdown_spec,
    whisper_model_options,
)
from local_speech_server.tts import (
    engine_info,
    engine_languages,
    normalize_engine_id,
)
from local_speech_server.voices import voice_language
from starlette.requests import Request
from starlette.responses import Response

from pi_web_voice.state import speaker_missing_engine_modules

logger = logging.getLogger(__name__)

SETTINGS_COOKIE_NAME = "wilhelm_kuenstlich_settings"

LANGUAGE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Auto-detect (en/de/ru)", "auto"),
    ("English", "en"),
    ("Deutsch", "de"),
    ("Русский", "ru"),
)

BARGE_IN_MODE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Steer gracefully (finish current tool, stop speaking)", "steer"),
    ("Queue follow-up (after reply finishes, stop speaking)", "followup"),
    ("Interrupt & stop current command", "abort"),
)
_VALID_BARGE_IN_MODES = frozenset(val for _lbl, val in BARGE_IN_MODE_OPTIONS)

VOICE_TEST_SAMPLES: dict[str, str] = {
    "en": "Hello! Your local English voice is ready.",
    "de": "Hallo! Deine lokale deutsche Stimme ist bereit.",
    "ru": "Привет! Твой локальный русский голос готов.",
}


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off", ""):
            return False
    return bool(value)


def decode_settings_cookie(raw: Any) -> dict[str, Any]:
    """Decode a URL-encoded or plain JSON settings cookie value into a dict."""
    if not isinstance(raw, str) or not raw.strip():
        return {}
    candidates = [raw]
    unquoted = unquote(raw)
    if unquoted != raw:
        candidates.append(unquoted)
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except TypeError, ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


def set_settings_cookie(response: Response, values: dict[str, Any]) -> None:
    """Persist compact voice settings in a Lax cookie for standalone runs."""
    response.set_cookie(
        SETTINGS_COOKIE_NAME,
        quote(json.dumps(values, separators=(",", ":"))),
        max_age=31_536_000,
        path="/",
        samesite="lax",
    )


def _fetch_remote_tts_metadata(speaker: Any) -> tuple[list[str], set[str] | None]:
    """Query remote speech server ``/readyz`` (reusing HttpSpeaker's TTL cache when present)."""
    fetcher = getattr(speaker, "_fetch_readyz_tts", None)
    if callable(fetcher):
        tts = fetcher()
    else:
        endpoint = getattr(speaker, "endpoint", None)
        if not isinstance(endpoint, str) or not endpoint.strip():
            return [], None
        try:
            with urllib.request.urlopen(f"{endpoint.rstrip('/')}/readyz", timeout=2.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            tts = data.get("tts") if isinstance(data, dict) else None
        except Exception:
            return [], None
    if not isinstance(tts, dict):
        return [], None
    piper_voices = [str(v) for v in (tts.get("piper_voices") or []) if isinstance(v, str) and v]
    raw_dl = tts.get("downloaded_voices")
    downloaded = (
        {str(v).lower() for v in raw_dl if isinstance(v, str) and v}
        if isinstance(raw_dl, list)
        else None
    )
    return piper_voices, downloaded


def _merge_remote_piper_spec(
    spec: dict[str, Any],
    lang: str,
    remote_voices: list[str],
    remote_downloaded: set[str] | None,
) -> dict[str, Any]:
    """Overlay remote speech-server Piper voices and downloaded status onto a dropdown spec."""
    if not remote_voices and remote_downloaded is None:
        return spec
    stems = list(
        dict.fromkeys(
            [val for _lbl, val in spec["choices"] if val]
            + [v for v in remote_voices if voice_language(v) == lang]
        )
    )
    if remote_downloaded is None:
        existing = {v.lower(): lbl for lbl, v in spec["choices"]}
        return {
            **spec,
            "choices": [
                (existing.get(s.lower(), f"{s} (downloads on first use)"), s) for s in stems
            ],
        }
    ordered = sorted(stems, key=lambda s: s.lower() not in remote_downloaded)
    return {
        **spec,
        "choices": [
            (
                f"{s} ({'downloaded' if s.lower() in remote_downloaded else 'downloads on first use'})",
                s,
            )
            for s in ordered
        ],
    }


class VoicePreferences:
    """Thread-safe holder for voice/language preferences backed by ``SettingsStore``."""

    def __init__(self, state: Any) -> None:
        self._state = state
        self._lock = threading.Lock()
        self._update_lock = threading.RLock()
        self._cookie_restored = False
        self.language: str = "en"
        self.voice: str = "en"
        self.speak: bool = True
        self.concise_voice: bool = False
        self.barge_in_mode: str = "steer"
        self._load_persisted()

    def _load_persisted(self) -> None:
        store = getattr(self._state, "settings_store", None)
        saved = store.load() if store is not None and store.enabled else {}
        if not isinstance(saved, dict):
            return
        if saved.get("language") in {"auto", "en", "de", "ru"}:
            self.language = str(saved["language"])
        if isinstance(saved.get("speak"), bool):
            self.speak = saved["speak"]
            self._state.set_speak_enabled(self.speak)
        if isinstance(saved.get("concise_voice"), bool):
            self.concise_voice = saved["concise_voice"]
        if saved.get("barge_in_mode") in _VALID_BARGE_IN_MODES:
            self.barge_in_mode = str(saved["barge_in_mode"])
        raw_engine = saved.get("tts_engine")
        if isinstance(raw_engine, str):
            try:
                self._state.set_tts_engine(normalize_engine_id(raw_engine), preload=False)
            except Exception:
                logger.debug("Could not restore TTS engine %r", raw_engine, exc_info=True)
        engine = normalize_engine_id(getattr(self._state.speaker, "engine", "piper"))
        valid_voice_langs = {"auto", *engine_languages(engine)}
        if saved.get("voice") in valid_voice_langs:
            self.voice = str(saved["voice"])
        if self.voice != "auto" and self.voice not in engine_languages(engine):
            self.voice = "auto"
        raw_whisper = saved.get("whisper_model")
        if isinstance(raw_whisper, str) and raw_whisper.strip():
            try:
                self._state.set_whisper_model(raw_whisper, preload=False)
            except Exception:
                logger.debug("Could not restore STT model %r", raw_whisper, exc_info=True)
        en_v = saved.get("en_voice") if isinstance(saved.get("en_voice"), str) else None
        de_v = saved.get("de_voice") if isinstance(saved.get("de_voice"), str) else None
        ru_v = saved.get("ru_voice") if isinstance(saved.get("ru_voice"), str) else None
        if en_v or de_v or ru_v:
            try:
                self._state.apply_voice_selection(en_v, de_v, ru_v)
            except Exception:
                logger.debug("Could not restore voice selections", exc_info=True)

    def snapshot(self) -> dict[str, Any]:
        engine = normalize_engine_id(getattr(self._state.speaker, "engine", "piper"))
        en_spec = voice_dropdown_spec(self._state.speaker, "en")
        de_spec = voice_dropdown_spec(self._state.speaker, "de")
        ru_spec = voice_dropdown_spec(self._state.speaker, "ru")
        if engine == "piper" and hasattr(self._state.speaker, "endpoint"):
            remote_voices, remote_dl = _fetch_remote_tts_metadata(self._state.speaker)
            en_spec = _merge_remote_piper_spec(en_spec, "en", remote_voices, remote_dl)
            de_spec = _merge_remote_piper_spec(de_spec, "de", remote_voices, remote_dl)
            ru_spec = _merge_remote_piper_spec(ru_spec, "ru", remote_voices, remote_dl)
        with self._lock:
            lang = self.language
            voice = self.voice
            speak = self.speak and self._state.speak_enabled
            concise_voice = self.concise_voice
            barge_in_mode = self.barge_in_mode
        if voice != "auto" and voice not in engine_languages(engine):
            voice = "auto"

        def _choices(pairs: Any) -> list[dict[str, str]]:
            return [{"label": lbl, "value": val} for lbl, val in pairs]

        def _voice_option(spec: dict[str, Any]) -> dict[str, Any]:
            return {
                "label": spec["label"],
                "interactive": spec["interactive"],
                "choices": _choices(spec["choices"]),
            }

        whisper_model = getattr(self._state.transcriber, "model_name", "tinyasr")
        store = getattr(self._state, "settings_store", None)
        return {
            "values": {
                "language": lang,
                "voice": voice,
                "speak": speak,
                "concise_voice": concise_voice,
                "barge_in_mode": barge_in_mode,
                "whisper_model": whisper_model,
                "tts_engine": engine,
                "en_voice": en_spec["value"],
                "de_voice": de_spec["value"],
                "ru_voice": ru_spec["value"],
            },
            "options": {
                "language": _choices(LANGUAGE_OPTIONS),
                "voice": _choices(spoken_language_options(engine)),
                "barge_in_mode": _choices(BARGE_IN_MODE_OPTIONS),
                "whisper_model": _choices(whisper_model_options(whisper_model)),
                "tts_engine": _choices(tts_engine_options()),
                "en_voice": _voice_option(en_spec),
                "de_voice": _voice_option(de_spec),
                "ru_voice": _voice_option(ru_spec),
            },
            "engine_languages": list(engine_languages(engine)),
            "voices_dir": str(self._state.speaker.voices_dir),
            "server_persisted": bool(store is not None and store.enabled),
            "remote_speech_server": hasattr(self._state.speaker, "endpoint"),
            "missing_engine_modules": speaker_missing_engine_modules(self._state.speaker, engine),
            "engine_extra": engine_info(engine).extra_name,
        }

    def restore_from_cookie_if_needed(self, request: Request) -> None:
        """Apply browser settings cookie on standalone runs without a server SettingsStore."""
        self.restore_from_cookie_value(request.cookies.get(SETTINGS_COOKIE_NAME))

    def restore_from_cookie_value(self, raw_cookie: str | None) -> None:
        store = getattr(self._state, "settings_store", None)
        if store is not None and store.enabled:
            return
        with self._update_lock:
            with self._lock:
                if self._cookie_restored:
                    return
            saved = decode_settings_cookie(raw_cookie)
            if not saved:
                return
            with self._lock:
                self._cookie_restored = True
            self._update_locked(saved, preload=False)

    def update(
        self, payload: dict[str, Any], *, preload: bool = True
    ) -> tuple[dict[str, Any], list[str]]:
        """Serialize the full read-modify-snapshot-save cycle."""
        with self._update_lock:
            return self._update_locked(payload, preload=preload)

    def _update_locked(
        self, payload: dict[str, Any], *, preload: bool = True
    ) -> tuple[dict[str, Any], list[str]]:
        notes: list[str] = []
        with self._lock:
            self._cookie_restored = True
            if "language" in payload:
                raw_lang = str(payload["language"] or "en").strip().lower()
                if raw_lang in {"auto", "en", "de", "ru"}:
                    self.language = raw_lang
            if "speak" in payload:
                self.speak = _as_bool(payload["speak"])
                self._state.set_speak_enabled(self.speak)
            if "concise_voice" in payload:
                self.concise_voice = _as_bool(payload["concise_voice"])
            if "barge_in_mode" in payload:
                raw_mode = str(payload["barge_in_mode"] or "steer").strip().lower()
                if raw_mode in _VALID_BARGE_IN_MODES:
                    self.barge_in_mode = raw_mode

        if "whisper_model" in payload and isinstance(payload["whisper_model"], str):
            notes.append(self._state.set_whisper_model(payload["whisper_model"], preload=preload))

        if "tts_engine" in payload and isinstance(payload["tts_engine"], str):
            try:
                notes.append(self._state.set_tts_engine(payload["tts_engine"], preload=preload))
            except ValueError as exc:
                notes.append(str(exc))

        engine = normalize_engine_id(getattr(self._state.speaker, "engine", "piper"))
        with self._lock:
            if "voice" in payload:
                raw_voice = str(payload["voice"] or "en").strip().lower()
                if raw_voice == "auto" or raw_voice in engine_languages(engine):
                    self.voice = raw_voice
            elif self.voice != "auto" and self.voice not in engine_languages(engine):
                self.voice = "auto"

        notes.extend(
            self._state.apply_voice_selection(
                payload.get("en_voice") if isinstance(payload.get("en_voice"), str) else None,
                payload.get("de_voice") if isinstance(payload.get("de_voice"), str) else None,
                payload.get("ru_voice") if isinstance(payload.get("ru_voice"), str) else None,
            )
        )

        snap = self.snapshot()
        store = getattr(self._state, "settings_store", None)
        if store is not None and store.enabled:
            store.save(dict(snap["values"]))
        return snap, [n for n in notes if n]
