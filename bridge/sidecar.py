#!/usr/bin/env python3
"""Official Antigravity sidecar bridge for Halyard Fleet.

Launched and lifecycle-managed by Antigravity from
`~/.gemini/config/sidecars/halyard/sidecar.json`, with `agentapi` placed on
`PATH` by Antigravity itself.

This script listens on no TCP port, reads no token or secret from the
environment or process table, and retries no failed delivery. It long-polls the
local Halyard control plane (`/v1/outbox/take`) for a single operator-initiated
message, hands it to `agentapi send-message --as-user -- <conversation_id>
<content>` once without a shell, and reports the result to `/v1/outbox/done`.

Standard library only: a sidecar runs in Antigravity's own process tree with no
virtualenv on the path.
"""

from __future__ import annotations

import json
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

#: Allow importing `_settings` regardless of the working directory Antigravity
#: launches this sidecar from.
_BRIDGE_DIR = str(Path(__file__).resolve().parent)
if _BRIDGE_DIR not in sys.path:
    sys.path.insert(0, _BRIDGE_DIR)

from _settings import control_plane_url, note  # noqa: E402
from _settings import timeout as lookup_timeout  # noqa: E402

AGENT_ID = "antigravity"
DEFAULT_WAIT_SECONDS = 20.0
DEFAULT_DELIVERY_TIMEOUT_SECONDS = 45.0
INITIAL_BACKOFF_SECONDS = 2.0
MAX_BACKOFF_SECONDS = 30.0
MAX_ERROR_CHARS = 1000


def _parse_agentapi_error(stdout: str) -> str | None:
    """Return the JSON `error` field from `agentapi` output, if present."""
    raw = stdout.strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        # Some argument errors print usage lines before the JSON object.
        brace = raw.find("{")
        if brace < 0:
            return None
        try:
            parsed = json.loads(raw[brace:])
        except ValueError:
            return None
    if isinstance(parsed, dict):
        error = parsed.get("error")
        if isinstance(error, str) and error.strip():
            return error.strip()
    return None


def _clip(text: str) -> str:
    text = text.strip()
    if len(text) <= MAX_ERROR_CHARS:
        return text
    return text[: MAX_ERROR_CHARS - 1] + "…"


def deliver_message(
    session_id: str,
    text: str,
    *,
    model: str | None = None,
    timeout: float = DEFAULT_DELIVERY_TIMEOUT_SECONDS,
    binary: str = "agentapi",
) -> tuple[bool, str | None]:
    """Deliver one message via `agentapi send-message --as-user`, once.

    `model` is the one chosen on the phone; without it the conversation's own
    answers. No shell is used, and `--` terminates flag parsing so multi-line Markdown
    beginning with `-` or `--` is always passed verbatim as `<content>`.
    """
    try:
        result = subprocess.run(
            [
                binary,
                "send-message",
                "--as-user",
                *([f"--model={model}"] if model else []),
                "--",
                session_id,
                text,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return (
            False,
            "agentapi was not found on PATH — Antigravity must launch this sidecar itself.",
        )
    except subprocess.TimeoutExpired:
        return False, f"agentapi send-message timed out after {timeout:.0f}s."
    except OSError as exc:
        return False, f"Failed to run agentapi: {type(exc).__name__}."

    api_error = _parse_agentapi_error(result.stdout or "")
    if api_error:
        return False, _clip(api_error)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        if detail:
            return False, _clip(detail)
        return False, f"agentapi send-message exited with status {result.returncode}."
    return True, None


def _post_json(url: str, body: dict, *, timeout: float) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = response.read().decode("utf-8", errors="replace")
    loaded = json.loads(payload or "{}")
    if not isinstance(loaded, dict):
        raise ValueError("expected a JSON object")
    return loaded


def _safe_http_error(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTPError status={exc.code}"
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        detail = type(reason).__name__ if isinstance(reason, BaseException) else "network"
        return f"URLError ({detail})"
    return type(exc).__name__


def poll_once(
    base_url: str,
    *,
    wait_seconds: float = DEFAULT_WAIT_SECONDS,
    delivery_timeout: float = DEFAULT_DELIVERY_TIMEOUT_SECONDS,
    binary: str = "agentapi",
) -> bool:
    """Run one take -> deliver -> done cycle.

    Returns True when a delivery was processed, False when the outbox was empty.
    Raises on transport errors so the caller can back off calmly.
    """
    base = base_url.rstrip("/")
    taken = _post_json(
        f"{base}/v1/outbox/take",
        {"agent_id": AGENT_ID, "wait_seconds": wait_seconds},
        timeout=max(5.0, wait_seconds + 10.0),
    )
    delivery_id = taken.get("delivery_id")
    session_id = taken.get("session_id")
    text = taken.get("text")
    if not (
        isinstance(delivery_id, str)
        and delivery_id
        and isinstance(session_id, str)
        and session_id
        and isinstance(text, str)
    ):
        return False

    model = taken.get("model")
    ok, error = deliver_message(
        session_id,
        text,
        model=model if isinstance(model, str) else None,
        timeout=delivery_timeout,
        binary=binary,
    )
    try:
        _post_json(
            f"{base}/v1/outbox/done",
            {
                "agent_id": AGENT_ID,
                "delivery_id": delivery_id,
                "ok": ok,
                "error": error,
            },
            timeout=10.0,
        )
    except Exception as exc:
        note(f"antigravity sidecar failed to report delivery result: {_safe_http_error(exc)}")
    return True


def run_forever(
    *,
    wait_seconds: float | None = None,
    delivery_timeout: float | None = None,
    binary: str = "agentapi",
) -> int:
    """Poll the local Halyard outbox until stopped by SIGTERM or SIGINT."""
    stop = False

    def _handle_stop(_signum: int, _frame: object) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    wait = (
        wait_seconds
        if wait_seconds is not None
        else lookup_timeout("HALYARD_OUTBOX_WAIT_SECONDS", DEFAULT_WAIT_SECONDS)
    )
    deliver_limit = (
        delivery_timeout
        if delivery_timeout is not None
        else lookup_timeout(
            "HALYARD_SIDECAR_DELIVERY_TIMEOUT_SECONDS", DEFAULT_DELIVERY_TIMEOUT_SECONDS
        )
    )

    backoff = INITIAL_BACKOFF_SECONDS
    unreachable = False
    while not stop:
        url = control_plane_url()
        try:
            poll_once(
                url,
                wait_seconds=wait,
                delivery_timeout=deliver_limit,
                binary=binary,
            )
            if unreachable:
                note("antigravity sidecar reconnected to control plane")
                unreachable = False
            backoff = INITIAL_BACKOFF_SECONDS
        except Exception as exc:
            if stop:
                break
            if not unreachable:
                note(f"antigravity sidecar control plane unreachable: {_safe_http_error(exc)}")
                unreachable = True
            # Sleep in short slices so SIGTERM ends the process promptly.
            deadline = time.monotonic() + backoff
            while not stop and time.monotonic() < deadline:
                time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
            backoff = min(MAX_BACKOFF_SECONDS, backoff * 2.0)
    return 0


def main() -> int:
    return run_forever()


if __name__ == "__main__":
    sys.exit(main())
