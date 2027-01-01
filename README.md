# pi-web-voice

Local **EN / DE / RU Voice Dock** browser extension and zero-buffer HTTP/SSE reverse-proxy gateway for [`@agegr/pi-web`](https://github.com/agegr/pi-web).

All microphone audio, speech recognition, and speech synthesis stay strictly on your host machine; only recognized text is sent to `@agegr/pi-web` (whether running locally or inside a Docker Sandbox such as `ghcr.io/zubtsov/my-pi`).

## Features

- **Voice Dock overlay** injected automatically into `@agegr/pi-web` HTML responses (no fork of `pi-web` needed):
  - Push-to-talk / Cancel, Continuous VAD hands-free mode, keyboard shortcuts
  - Streams dictated speech live into the Pi Web chat composer before sending so already-written draft text, concurrent edits, and attachments are preserved
  - Streaming sentence-by-sentence local TTS playback with prefetched audio queue
  - Instant speech mute & graceful steering by default while Pi is busy (stops speaking immediately without aborting the running command; configurable to Follow-up or Interrupt in Host settings)
  - Replay last assistant reply
  - Voice command for new sessions (`"new session"`, `"neue Session"` / `"neue Sitzung"`, `"новая сессия"` / `"новую сессию"`)
- **Zero-buffer SSE reverse proxy** preserving upstream cookies and client `Origin`/`Host`/`Referer` values for upstream CSRF checks, validating gateway hosts/mutations, and rewriting redirects.
- **Flexible speech backend** powered by [`zubtsov/local-speech-server`](https://github.com/zubtsov/local-speech-server) either in-process or over loopback HTTP (`--speech-server-url`).
- **Pluggable host hooks** for embedding inside a sandbox orchestrator (sandbox switcher, Docker login, host browser MCP controls, editable `APPEND_SYSTEM.md` prompt, health/metrics).

## Quick start

### With a Docker Sandbox (`ghcr.io/zubtsov/my-pi:latest`)

```bash
# 1. Create a sandbox with pre-baked @agegr/pi-web
sbx create --name my-pi ghcr.io/zubtsov/my-pi:latest .

# 2. Run pi-web-voice connected to the sandbox (manages pi-web, port publishing, sandbox switching & sbx login)
uvx --from "pi-web-voice[local-speech] @ git+https://github.com/zubtsov/pi-web-voice" pi-web-voice --sandbox my-pi
```

When the sandbox includes `/home/agent/.local/bin/pi-web-pdf-proxy.mjs` (as the `my-pi` kit does), the bridge automatically launches it so chat-attached PDFs are staged outside the workspace instead of being written into the project directory.

Gateway requests must use a loopback/IP `Host` header; when accessing it through a custom hostname, add it to the comma-separated `PI_WEB_VOICE_ALLOWED_HOSTS` environment variable (or bind `--host` to that hostname).

### With an external `@agegr/pi-web` URL

```bash
# 1. Start @agegr/pi-web directly
npx @agegr/pi-web@latest --port 30141 --no-open

# 2. Run pi-web-voice in front of it
uvx --from "pi-web-voice[local-speech] @ git+https://github.com/zubtsov/pi-web-voice" pi-web-voice --pi-web-url http://127.0.0.1:30141

# Or share a running local-speech-server instance:
pi-web-voice --sandbox my-pi --speech-server-url http://127.0.0.1:7900
```

### With Docker containers (no host Python/`uv` required)

```bash
docker network create pi-voice
# Thin CPU speech server (<500 MB, linux/amd64 & linux/arm64) sharing a named volume for lazy first-run model downloads
docker run -d --name local-speech-server --network pi-voice \
  -p 127.0.0.1:7900:7900 -v local-speech-data:/data \
  ghcr.io/zubtsov/local-speech-server:latest --stt-model tinyasr --tts-engine piper

# Thin pure-Python Alpine gateway (~80-90 MB, linux/amd64 & linux/arm64)
docker run --rm --name pi-web-voice --network pi-voice \
  --add-host=host.docker.internal:host-gateway \
  -p 127.0.0.1:7860:7860 -v pi-web-voice-data:/data \
  ghcr.io/zubtsov/pi-web-voice:latest \
  --pi-web-url http://host.docker.internal:30141 \
  --speech-server-url http://local-speech-server:7900
```

Open `http://127.0.0.1:7860` in Chrome/Edge and allow microphone access.

## Development

```bash
uv sync
uv run pytest
uv run ruff check src tests
uv run ruff format --check src tests
```

## License

MIT — see [LICENSE](LICENSE).
