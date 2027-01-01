"""LLM-backed compression for concise (~10 second) spoken voice replies."""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from local_speech_server.languages import normalize_language
from local_speech_server.speech import detect_text_language, strip_markdown_for_speech

logger = logging.getLogger(__name__)

# Normal TTS cadence is ~150–170 WPM (~2.5–2.8 words/sec), so <= 26 words takes < ~10s.
SHORT_SPOKEN_MAX_WORDS = 26
SHORT_SPOKEN_MAX_CHARS = 160
TARGET_MAX_WORDS = 25
COMPRESS_TIMEOUT_SECONDS = 15.0
_MAX_INPUT_CHARS = 12_000

_LANGUAGE_NAMES: dict[str, str] = {
    "en": "English",
    "de": "German",
    "ru": "Russian",
}

_SENTENCE_END_RE = re.compile(r"[.!?…]+(?:\s+|$)")
_PREFIX_NOISE_RE = re.compile(
    r"^(?:summary|spoken\s+summary|tl;dr|voice\s+reply|zusammenfassung|кратко)\s*[:\-–—]\s*",
    re.IGNORECASE,
)
_SPECIAL_SPEECH_CHARS_RE = re.compile(
    r"[()\[\]{}/\\+=<>×÷±≈≅≃≠≤≥~°%‰∞√∑∏∆∫πΩ→←↔⇒⇔↑↓$€£¥₽¢&@#^|_*·⋅µμ−²³⁰¹⁴⁵⁶⁷⁸⁹½⅓⅔¼¾⅕⅖⅗⅘⅙⅚⅛⅜⅝⅞]"
)
_NUMERIC_RANGE_RE = re.compile(r"\d\s*[-–—−]\s*\d")
_SIGNED_NUMBER_RE = re.compile(r"(?<!\w)[-–—−]\d")
_DECIMAL_NUMBER_RE = re.compile(r"\d+[.,]\d+")
_NUMBER_WITH_UNIT_RE = re.compile(
    r"\b\d+\s*(?:[kmcµμn]?m|kg|mg|ms|ns|min|hr|hrs|sec|secs|hz|khz|mhz|ghz|"
    r"kb|mb|gb|tb|kib|mib|gib|tib|bps|kbps|mbps|gbps|mph|kph|fps|px|rem|db|"
    r"mv|kv|ma|mw|kw|wh|kwh|mol|kpa|hpa|pa|bar|psi|lb|lbs|oz|ft|yd|mi|ml|cl|dl|ha)\b"
    r"|\b\d+(?:ms|ns|s|m|g|h|l|v|w|a|n|j|k|c|f)\b",
    re.IGNORECASE,
)


def resolve_target_language(text: str, *, voice_choice: str, fallback_language: str) -> str:
    """Choose the spoken output language consistent with TTS synthesis rules."""
    requested = (voice_choice or "en").strip().lower()
    if requested != "auto":
        try:
            return normalize_language(requested)
        except ValueError:
            pass
    detected = detect_text_language(text)
    if detected is not None:
        return detected
    try:
        return normalize_language((fallback_language or "en").strip().lower())
    except ValueError:
        return "en"


def needs_speech_normalization(text: str) -> bool:
    """Return True when text contains symbols, ranges, decimals, or units needing verbalization."""
    return bool(
        _SPECIAL_SPEECH_CHARS_RE.search(text)
        or _NUMERIC_RANGE_RE.search(text)
        or _SIGNED_NUMBER_RE.search(text)
        or _DECIMAL_NUMBER_RE.search(text)
        or _NUMBER_WITH_UNIT_RE.search(text)
    )


def is_already_concise(clean_text: str) -> bool:
    """Return True when cleaned spoken text already fits comfortably within ~10 seconds."""
    words = clean_text.split()
    return len(words) <= SHORT_SPOKEN_MAX_WORDS and len(clean_text) <= SHORT_SPOKEN_MAX_CHARS


def fallback_trim_for_voice(clean_text: str, *, max_words: int = SHORT_SPOKEN_MAX_WORDS) -> str:
    """Deterministic ~10s sentence/word fallback when LLM compression is unavailable."""
    text = " ".join(clean_text.split()).strip()
    if not text:
        return ""
    words = text.split()
    if len(words) <= max_words:
        return text

    # Prefer keeping complete leading sentences that fit within the word budget.
    chosen: list[str] = []
    word_count = 0
    pos = 0
    for match in _SENTENCE_END_RE.finditer(text):
        sentence = text[pos : match.end()].strip()
        pos = match.end()
        if not sentence:
            continue
        s_words = len(sentence.split())
        if word_count + s_words <= max_words:
            chosen.append(sentence)
            word_count += s_words
        else:
            break
    if chosen:
        return " ".join(chosen)

    clipped = " ".join(words[:max_words]).rstrip(",;:-–—")
    if clipped and clipped[-1] not in ".!?…":
        clipped += "."
    return clipped


def _sanitize_compressed_output(raw: str) -> str:
    text = strip_markdown_for_speech(raw or "")
    text = _PREFIX_NOISE_RE.sub("", text).strip()
    if len(text) >= 2 and text[0] in "\"'“«" and text[-1] in "\"'”»":
        text = text[1:-1].strip()
    return " ".join(text.split())


def build_compression_prompt(text: str, *, language: str) -> tuple[str, str]:
    """Build system and user prompts instructing the LLM to compress for <10s speech."""
    lang_label = _LANGUAGE_NAMES.get(language, language or "the same language as the input")
    clipped = text[:_MAX_INPUT_CHARS]
    system_prompt = (
        "You rewrite assistant replies into brief, natural spoken voice responses ready to be "
        f"read aloud verbatim by a text-to-speech engine. Reply strictly in {lang_label}. "
        f"Aim for at most {TARGET_MAX_WORDS} words (1 to 2 short natural sentences, under 10 "
        "seconds aloud); when key values, ranges, or units must be spelled out as words, "
        "allow slightly more words rather than dropping essential figures or keeping raw symbols. "
        "Keep only the core answer, outcome, or next step. "
        "Follow these verbalization rules so no special characters remain:\n"
        "- Never output or pronounce parentheses (), brackets [], or braces {}; weave important "
        "parenthetical details smoothly into the sentence or omit redundant ones.\n"
        "- Express numeric ranges joined by dashes (e.g. 34–35) naturally as spoken ranges "
        "(e.g. 'between thirty four and thirty five', or 'from X to Y' where more natural).\n"
        "- Replace mathematical, comparison, and typographic symbols with spoken words "
        "(e.g. ≈ or ~ -> 'approximately', ≠ -> 'not equal to', ≤/≥ -> 'less/greater than or "
        "equal to', </> -> 'less/greater than', = -> 'equals', ± -> 'plus or minus', "
        "× -> 'times', ÷ -> 'divided by', + -> 'plus', leading -/–/— before a number -> "
        "'minus', % -> 'percent', ° -> 'degrees', currency symbols -> spoken currency names, "
        "arrows -> 'to' or 'leads to', & -> 'and').\n"
        "- Interpret slashes (/) by context instead of saying 'slash': read rates and compound "
        "units as 'per' (e.g. m/s -> 'meters per second', km/h -> 'kilometers per hour'), "
        "arithmetic or formulas as 'divided by', simple fractions naturally (e.g. 1/2 -> 'one "
        "half'), and alternatives as 'or' (e.g. and/or -> 'and or').\n"
        "- Write numbers, decimals, and unit abbreviations as natural spoken words in "
        f"{lang_label} (e.g. 7.5 -> 'seven and a half', 9.4 -> 'nine point four', "
        "km/h -> 'kilometers per hour', m/s -> 'meters per second', ms -> 'milliseconds', "
        "MB -> 'megabytes', kg -> 'kilograms').\n"
        "- Turn label-value lines (e.g. 'Label: value') into fluent sentences without colons.\n"
        "Plain spoken prose only: no markdown, no lists, no code, no URLs, no symbols, no raw "
        "abbreviations, no parentheses, no slashes, and no intro label."
    )
    user_prompt = (
        "Rewrite the following assistant message as a concise, natural spoken reply ready to be "
        f"read aloud verbatim in {lang_label} (spell out symbols, ranges, decimals, and units; "
        "no parentheses, brackets, slashes, or markdown):\n\n"
        f"{clipped}"
    )
    return system_prompt, user_prompt


def _upstream_json_headers(upstream_url: str) -> dict[str, str]:
    authority = urlsplit(upstream_url).netloc
    return {
        "Host": authority,
        "Content-Type": "application/json",
        "Accept-Encoding": "identity",
    }


async def _compress_via_direct_llm(
    client: httpx.AsyncClient,
    *,
    system_prompt: str,
    user_prompt: str,
    timeout: float,
) -> str | None:
    """Optionally call a directly configured OpenAI-compatible LLM endpoint."""
    base_url = (os.environ.get("PI_WEB_VOICE_LLM_URL") or "").strip().rstrip("/")
    api_key = (os.environ.get("PI_WEB_VOICE_LLM_API_KEY") or "").strip()
    model = (os.environ.get("PI_WEB_VOICE_LLM_MODEL") or "").strip()
    if not base_url or not api_key or not model:
        return None

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    if base_url.endswith("/responses") or "api.meta.ai" in base_url:
        url = base_url if base_url.endswith("/responses") else f"{base_url}/responses"
        resp = await client.post(
            url,
            headers=headers,
            json={
                "model": model,
                "instructions": system_prompt,
                "input": user_prompt,
                "max_output_tokens": 160,
            },
            timeout=timeout,
        )
        if not resp.is_success:
            return None
        data = resp.json()
        if isinstance(data.get("output_text"), str) and data["output_text"].strip():
            return data["output_text"]
        parts: list[str] = []
        for item in data.get("output") or []:
            for block in item.get("content") or []:
                if isinstance(block.get("text"), str):
                    parts.append(block["text"])
        return " ".join(parts).strip() or None

    url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    resp = await client.post(
        url,
        headers=headers,
        json={
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "max_tokens": 160,
        },
        timeout=timeout,
    )
    if not resp.is_success:
        return None
    data = resp.json()
    choices = data.get("choices") or []
    if choices and isinstance(choices[0], dict):
        msg = choices[0].get("message") or {}
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            return content
    return None


async def _resolve_session_context(
    client: httpx.AsyncClient,
    upstream_url: str,
    *,
    session_id: str | None,
    cwd: str | None,
    timeout: float,
) -> tuple[str | None, str | None, str | None]:
    """Fetch cwd and active (provider, modelId) from upstream pi-web."""
    headers = _upstream_json_headers(upstream_url)
    resolved_cwd = (cwd or "").strip() or None
    provider: str | None = None
    model_id: str | None = None

    if session_id:
        try:
            encoded_session = quote(session_id, safe="")
            st = await client.get(
                f"{upstream_url}/api/agent/{encoded_session}?systemPrompt=0",
                headers={"Host": headers["Host"], "Accept-Encoding": "identity"},
                timeout=min(timeout, 3.0),
            )
            if st.is_success:
                data = st.json()
                state_obj = data.get("state") if isinstance(data, dict) else None
                if isinstance(state_obj, dict):
                    if not resolved_cwd and isinstance(state_obj.get("cwd"), str):
                        resolved_cwd = state_obj["cwd"].strip() or None
                    model_obj = state_obj.get("model")
                    if isinstance(model_obj, dict):
                        p = model_obj.get("provider")
                        m = model_obj.get("id")
                        if isinstance(p, str) and isinstance(m, str) and p and m:
                            provider, model_id = p, m
        except Exception:
            logger.debug("Could not inspect active session state for compression", exc_info=True)

    if not resolved_cwd:
        try:
            dc = await client.post(
                f"{upstream_url}/api/default-cwd",
                headers=headers,
                json={},
                timeout=min(timeout, 3.0),
            )
            if dc.is_success:
                data = dc.json()
                if isinstance(data, dict) and isinstance(data.get("cwd"), str):
                    resolved_cwd = data["cwd"].strip() or None
        except Exception:
            logger.debug("Could not resolve default cwd from pi-web", exc_info=True)

    return resolved_cwd, provider, model_id


def _extract_assistant_text_from_message(msg: Any) -> str:
    if not isinstance(msg, dict) or msg.get("role") != "assistant":
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return " ".join(
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ).strip()
    return ""


async def _compress_via_pi_web(
    client: httpx.AsyncClient,
    upstream_url: str,
    *,
    system_prompt: str,
    user_prompt: str,
    session_id: str | None,
    cwd: str | None,
    timeout: float,
) -> str | None:
    """Run a tool-less, thinking-off ephemeral Pi prompt on upstream pi-web and delete it."""
    base = upstream_url.rstrip("/")
    resolved_cwd, provider, model_id = await _resolve_session_context(
        client, base, session_id=session_id, cwd=cwd, timeout=timeout
    )
    if not resolved_cwd:
        return None

    headers = _upstream_json_headers(base)
    body: dict[str, Any] = {
        "cwd": resolved_cwd,
        "toolNames": [],
        "thinkingLevel": "off",
        "type": "prompt",
        "message": f"{system_prompt}\n\n{user_prompt}",
    }
    if provider and model_id:
        body["provider"] = provider
        body["modelId"] = model_id

    tmp_session_id: str | None = None
    try:
        res = await client.post(
            f"{base}/api/agent/new",
            headers=headers,
            json=body,
            timeout=timeout,
        )
        if not res.is_success:
            return None
        payload = res.json()
        tmp_session_id = payload.get("sessionId") if isinstance(payload, dict) else None
        if not isinstance(tmp_session_id, str) or not tmp_session_id:
            return None

        collected: list[str] = []
        final_text = ""
        encoded_tmp_session = quote(tmp_session_id, safe="")
        async with client.stream(
            "GET",
            f"{base}/api/agent/{encoded_tmp_session}/events",
            headers={"Host": headers["Host"], "Accept": "text/event-stream"},
            timeout=timeout,
        ) as sse:
            if not sse.is_success:
                return None
            async for line in sse.aiter_lines():
                if not line.startswith("data:"):
                    continue
                raw_evt = line[5:].strip()
                if not raw_evt:
                    continue
                try:
                    evt = json.loads(raw_evt)
                except ValueError:
                    continue
                if not isinstance(evt, dict):
                    continue
                ev_type = evt.get("type")
                if ev_type == "message_update":
                    ame = evt.get("assistantMessageEvent")
                    if isinstance(ame, dict) and ame.get("type") == "text_delta":
                        delta = ame.get("delta")
                        if isinstance(delta, str):
                            collected.append(delta)
                elif ev_type == "message_end":
                    extracted = _extract_assistant_text_from_message(evt.get("message"))
                    if extracted:
                        final_text = extracted
                elif ev_type in ("agent_end", "prompt_done", "agent_settled"):
                    break
        result = (final_text or "".join(collected)).strip()
        return result or None
    finally:
        if tmp_session_id:
            try:
                await client.post(
                    f"{base}/api/agent/{quote(tmp_session_id, safe='')}",
                    headers=headers,
                    json={"type": "abort"},
                    timeout=3.0,
                )
            except Exception:
                pass
            try:
                await client.post(
                    f"{base}/api/sessions/delete",
                    headers=headers,
                    json={"ids": [tmp_session_id]},
                    timeout=3.0,
                )
            except Exception:
                logger.debug("Could not delete ephemeral voice compression session", exc_info=True)


async def compress_for_voice(
    text: str,
    *,
    voice_choice: str = "en",
    fallback_language: str = "en",
    upstream_url: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    session_id: str | None = None,
    cwd: str | None = None,
    timeout: float = COMPRESS_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Compress an assistant reply to a <10s spoken summary using the LLM API."""
    clean = strip_markdown_for_speech(text or "")
    if not clean:
        return {"text": "", "compressed": False, "language": fallback_language, "source": "empty"}

    target_lang = resolve_target_language(
        clean, voice_choice=voice_choice, fallback_language=fallback_language
    )
    if is_already_concise(clean) and not needs_speech_normalization(clean):
        return {
            "text": clean,
            "compressed": False,
            "language": target_lang,
            "source": "short_circuit",
        }

    system_prompt, user_prompt = build_compression_prompt(clean, language=target_lang)
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=timeout)
    try:
        raw_out: str | None = None
        source = "fallback"

        try:
            raw_out = await _compress_via_direct_llm(
                client,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                timeout=timeout,
            )
            if raw_out:
                source = "direct_llm"
        except Exception:
            logger.debug("Direct LLM voice compression failed", exc_info=True)

        if not raw_out and upstream_url:
            try:
                raw_out = await _compress_via_pi_web(
                    client,
                    upstream_url,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    session_id=session_id,
                    cwd=cwd,
                    timeout=timeout,
                )
                if raw_out:
                    source = "pi_web_llm"
            except Exception:
                logger.debug("Upstream pi-web voice compression failed", exc_info=True)

        if raw_out:
            sanitized = _sanitize_compressed_output(raw_out)
            if sanitized:
                return {
                    "text": sanitized,
                    "compressed": True,
                    "language": target_lang,
                    "source": source,
                }
    finally:
        if owns_client:
            await client.aclose()

    return {
        "text": fallback_trim_for_voice(clean),
        "compressed": True,
        "language": target_lang,
        "source": "fallback",
    }
