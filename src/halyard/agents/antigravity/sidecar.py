"""Installing, removing, and checking the official Antigravity sidecar.

Antigravity discovers global sidecars under
`~/.gemini/config/sidecars/<id>/sidecar.json`, and keeps every sidecar disabled
until the person explicitly enables it in `~/.gemini/config/config.json`:

    {
      "sidecars": {
        "halyard": {
          "enabled": true
        }
      }
    }

Halyard writes only its own `sidecar.json` and removes only a `sidecar.json`
pointing at this checkout. It never edits `~/.gemini/config/config.json` on the
user's behalf; `wire` and `doctor` read that file to report whether the sidecar
has been enabled and print the exact snippet if it has not.
"""

from __future__ import annotations

import contextlib
import json
import shutil
from datetime import datetime
from pathlib import Path

SIDECAR_ID = "halyard"
SCRIPT_NAME = "sidecar.py"


def _config_home() -> Path:
    """Where Antigravity keeps global user configuration (`~/.gemini/config`)."""
    return Path.home() / ".gemini" / "config"


def sidecar_path(config_home: Path | None = None) -> Path:
    return (config_home or _config_home()) / "sidecars" / SIDECAR_ID / "sidecar.json"


def user_config_path(config_home: Path | None = None) -> Path:
    return (config_home or _config_home()) / "config.json"


def sidecar_definition(bridge_dir: Path) -> dict[str, object]:
    """The `sidecar.json` document Antigravity expects for a command sidecar."""
    script = (bridge_dir / SCRIPT_NAME).resolve()
    return {
        "display_name": "Halyard",
        "description": (
            "Delivers operator-initiated messages from Halyard Fleet "
            "to open Antigravity conversations."
        ),
        "command": "python3",
        "args": [str(script)],
        "restart_policy": "always",
    }


def is_ours(document: object, bridge_dir: Path) -> bool:
    """Whether `document` describes a sidecar pointing at this checkout."""
    if not isinstance(document, dict):
        return False
    root = str(bridge_dir.resolve())
    command = document.get("command")
    if isinstance(command, str) and root in command:
        return True
    args = document.get("args")
    if isinstance(args, list):
        return any(isinstance(arg, str) and root in arg for arg in args)
    return False


def script_path_from(document: object) -> Path | None:
    """Best-effort script path referenced by a `sidecar.json` document."""
    if not isinstance(document, dict):
        return None
    args = document.get("args")
    if isinstance(args, list):
        for arg in args:
            if isinstance(arg, str) and arg.endswith(".py"):
                return Path(arg)
    command = document.get("command")
    if isinstance(command, str) and command.strip():
        candidate = Path(command)
        if candidate.is_absolute():
            return candidate
    return None


def _read_json(path: Path) -> tuple[dict | None, str | None]:
    """Read a JSON object from `path`, returning `(data, error)`."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, str(exc)
    try:
        loaded = json.loads(raw)
    except ValueError as exc:
        return None, f"not valid JSON ({exc})"
    if not isinstance(loaded, dict):
        return None, "does not contain a JSON object"
    return loaded, None


def _back_up(path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup = path.with_name(f"{path.name}.{stamp}.bak")
    shutil.copy2(path, backup)
    return backup


def is_enabled(config_home: Path | None = None) -> bool:
    """Whether `~/.gemini/config/config.json` enables the Halyard sidecar."""
    loaded, _ = _read_json(user_config_path(config_home))
    if not isinstance(loaded, dict):
        return False
    sidecars = loaded.get("sidecars")
    if not isinstance(sidecars, dict):
        return False
    entry = sidecars.get(SIDECAR_ID)
    return isinstance(entry, dict) and entry.get("enabled") is True


def install(bridge_dir: Path, *, config_home: Path | None = None) -> list[tuple[str, str]]:
    """Create or update `~/.gemini/config/sidecars/halyard/sidecar.json`."""
    script = bridge_dir / SCRIPT_NAME
    if not script.exists():
        return [("fail", f"{script} is missing from this install")]

    target = sidecar_path(config_home)
    wanted = sidecar_definition(bridge_dir)
    if target.exists():
        existing, error = _read_json(target)
        if error is not None:
            return [("fail", f"{target} is {error} — not touching it")]
        if existing == wanted:
            return [("info", f"sidecar already installed ({target})")]
        backup = _back_up(target)
        target.write_text(json.dumps(wanted, indent=2) + "\n", encoding="utf-8")
        return [
            ("ok", f"updated sidecar {target}"),
            ("", f"previous version kept at {backup}"),
        ]

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(wanted, indent=2) + "\n", encoding="utf-8")
    return [("ok", f"installed sidecar {target}")]


def uninstall(bridge_dir: Path, *, config_home: Path | None = None) -> list[tuple[str, str]]:
    """Remove `~/.gemini/config/sidecars/halyard/sidecar.json` only if it is ours."""
    target = sidecar_path(config_home)
    if not target.exists():
        return []
    existing, error = _read_json(target)
    if error is not None or not is_ours(existing, bridge_dir):
        return []
    with contextlib.suppress(OSError):
        target.unlink()
    with contextlib.suppress(OSError):
        target.parent.rmdir()
    return [("ok", f"removed sidecar {target}")]


def check_wired(
    hooks_file: Path,
    project_dir: Path,
    *,
    config_home: Path | None = None,
) -> list[tuple[str, str]]:
    """Check the global sidecar definition and whether the user enabled it."""
    del hooks_file, project_dir
    target = sidecar_path(config_home)
    config = user_config_path(config_home)

    if not target.exists():
        return [
            ("warn", f"no sidecar at {target} — messages cannot be sent to Antigravity"),
            ("", "run `halyard wire` to install it"),
        ]

    document, error = _read_json(target)
    if error is not None:
        return [("warn", f"sidecar {target} is {error}")]

    script = script_path_from(document)
    if script is not None and not script.exists():
        return [
            ("warn", f"sidecar {target} points to a missing script ({script})"),
            ("", "run `halyard wire` to update it"),
        ]

    if not is_enabled(config_home):
        return [
            ("warn", f'sidecar "{SIDECAR_ID}" is not enabled in {config}'),
            (
                "",
                f'add {{"sidecars": {{"{SIDECAR_ID}": {{"enabled": true}}}}}} '
                "to that file and restart Antigravity",
            ),
        ]

    return [("ok", f"sidecar installed and enabled ({target})")]
