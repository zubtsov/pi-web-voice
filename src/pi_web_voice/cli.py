"""CLI entrypoint for ``pi-web-voice``."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from local_speech_server.tts.engines import parse_engine_id, tts_engine_ids

from pi_web_voice.bridge import StaticUpstreamBridge
from pi_web_voice.docker_auth import DockerSandboxAuthManager
from pi_web_voice.gateway import create_pi_web_gateway
from pi_web_voice.sandbox_bridge import DEFAULT_PI_WEB_SANDBOX_PORT, SandboxPiWebBridge
from pi_web_voice.security import validate_bind_security
from pi_web_voice.state import VoiceGatewayState


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pi-web-voice",
        description="Reverse-proxy @agegr/pi-web with local EN/DE/RU Voice Dock controls.",
    )
    parser.add_argument(
        "--sandbox",
        default=os.environ.get("PI_WEB_SANDBOX") or None,
        help="Docker Sandbox name running @agegr/pi-web (managed via `sbx exec` + `sbx port publish`)",
    )
    parser.add_argument(
        "--sandbox-port",
        type=int,
        default=int(os.environ.get("PI_WEB_SANDBOX_PORT", str(DEFAULT_PI_WEB_SANDBOX_PORT))),
        help=f"Port for @agegr/pi-web inside the sandbox (default: {DEFAULT_PI_WEB_SANDBOX_PORT})",
    )
    parser.add_argument(
        "--pi-web-url",
        default=os.environ.get("PI_WEB_URL") or None,
        help="External @agegr/pi-web base URL (overrides --sandbox; default: http://127.0.0.1:30141)",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("PI_WEB_VOICE_HOST", "127.0.0.1"),
        help="Gateway bind host (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PI_WEB_VOICE_PORT", "7860")),
        help="Gateway bind port (default: 7860)",
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        default=os.environ.get("PI_WEB_VOICE_ALLOW_REMOTE", "").strip().lower()
        in ("1", "true", "yes", "on"),
        help="Explicitly allow binding --host outside loopback",
    )
    parser.add_argument(
        "--auth-token",
        default=os.environ.get("PI_WEB_VOICE_AUTH_TOKEN") or None,
        help="Optional Bearer / ?token= authentication token",
    )
    parser.add_argument(
        "--speech-server-url",
        default=os.environ.get("LOCAL_SPEECH_SERVER_URL") or None,
        help="Optional shared local-speech-server URL (e.g. http://127.0.0.1:7900)",
    )
    parser.add_argument(
        "--stt-model",
        default=os.environ.get("LOCAL_SPEECH_STT_MODEL", "tinyasr"),
        help="STT model name (default: tinyasr; forwarded to --speech-server-url when set)",
    )
    parser.add_argument(
        "--stt-device",
        default=os.environ.get("LOCAL_SPEECH_STT_DEVICE", "auto"),
        choices=("auto", "cuda", "cpu"),
    )
    parser.add_argument(
        "--tts-engine",
        type=parse_engine_id,
        choices=tts_engine_ids(),
        default=parse_engine_id(os.environ.get("LOCAL_SPEECH_TTS_ENGINE", "piper")),
    )
    parser.add_argument("--voices-dir", type=Path, default=None)
    parser.add_argument(
        "--settings-file",
        type=Path,
        default=Path(env_settings)
        if (env_settings := os.environ.get("PI_WEB_VOICE_SETTINGS_FILE", "").strip())
        else None,
    )
    parser.add_argument(
        "--system-prompt-file",
        type=Path,
        default=Path(env_prompt)
        if (env_prompt := os.environ.get("PI_WEB_VOICE_SYSTEM_PROMPT_FILE", "").strip())
        else None,
        help="Optional text file synced into ~/.pi/agent/APPEND_SYSTEM.md in --sandbox mode",
    )
    parser.add_argument(
        "--sandbox-label",
        default=os.environ.get("PI_WEB_SANDBOX_LABEL") or None,
        help="Optional sandbox name displayed in the UI when using --pi-web-url",
    )
    parser.add_argument("--title", default=os.environ.get("PI_WEB_VOICE_TITLE", "Pi Web Voice"))
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        warning = validate_bind_security(
            args.host,
            allow_remote=args.allow_remote,
            auth_token=args.auth_token,
        )
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    if warning:
        print(warning, file=sys.stderr, flush=True)

    use_sandbox = bool(args.sandbox and not args.pi_web_url)
    docker_auth = DockerSandboxAuthManager(sandbox_name=args.sandbox) if use_sandbox else None
    state = VoiceGatewayState(
        stt_model=args.stt_model,
        stt_device=args.stt_device,
        tts_engine=args.tts_engine,
        voices_dir=args.voices_dir,
        speech_server_url=args.speech_server_url,
        settings_path=args.settings_file,
        system_prompt_file=args.system_prompt_file,
        display_name=args.title,
        sandbox=args.sandbox or "",
        docker_auth=docker_auth,
    )

    extra_hosts = tuple(
        h.strip() for h in os.environ.get("PI_WEB_VOICE_ALLOWED_HOSTS", "").split(",") if h.strip()
    )
    bridge: SandboxPiWebBridge | StaticUpstreamBridge
    if use_sandbox:
        allowed_hosts = tuple(dict.fromkeys(("127.0.0.1", "localhost", args.host, *extra_hosts)))
        bridge = SandboxPiWebBridge(
            sandbox=args.sandbox,
            sandbox_port=args.sandbox_port,
            app_name=args.title,
            allowed_hosts=allowed_hosts,
            docker_auth=docker_auth,
            system_prompt_getter=state.get_system_prompt,
        )
        bridge.start_async()
    else:
        upstream_url = args.pi_web_url or "http://127.0.0.1:30141"
        bridge = StaticUpstreamBridge(
            upstream_url,
            sandbox_label=args.sandbox_label or args.sandbox,
        )

    bind_host = args.host.strip() if not args.host.strip().startswith("-") else ""
    gateway_hosts = tuple(
        dict.fromkeys(
            [
                *extra_hosts,
                *((bind_host,) if bind_host and bind_host not in {"0.0.0.0", "::", "[::]"} else ()),
            ]
        )
    )
    app = create_pi_web_gateway(
        state,
        bridge,
        auth_token=args.auth_token,
        allowed_hosts=gateway_hosts,
    )

    print(f"pi-web-voice gateway: http://{args.host}:{args.port}")
    if use_sandbox:
        print(f"  Upstream pi-web : Docker Sandbox '{args.sandbox}' (port {args.sandbox_port})")
    else:
        print(f"  Upstream pi-web : {args.pi_web_url or 'http://127.0.0.1:30141'}")
    if args.speech_server_url:
        print(f"  Speech server   : {args.speech_server_url}")
    else:
        print(
            f"  Speech (local)  : STT={args.stt_model} ({args.stt_device}), TTS={args.tts_engine}"
        )

    import uvicorn

    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    finally:
        bridge.close()
        state.close()


if __name__ == "__main__":
    main()
