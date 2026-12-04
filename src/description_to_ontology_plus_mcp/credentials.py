"""API keys for outside sources that need one (BioPortal, NCBI, ...).

Keys are never typed into an AI chat and never stored in the repository. A person enters them with

    description-to-ontology-plus-mcp keys set <source>

which asks for the key without echoing it. Where a key is looked up, in order:

  1. the environment variable named in knowledge/sources.yaml (for servers, CI and containers)
  2. the desktop credential store (Secret Service / KWallet on Linux, macOS Keychain, Windows
     Credential Manager), through the `keyring` package
  3. a private file, ~/.description-to-ontology-plus-mcp/keys.json, mode 0600 (the usual place on
     a headless Linux server, which has no credential store)
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
from pathlib import Path

SERVICE = "description-to-ontology-plus-mcp"
KEY_FILE = Path.home() / ".description-to-ontology-plus-mcp" / "keys.json"


def _keyring():
    try:
        import keyring  # optional
        from keyring.errors import NoKeyringError

        try:
            keyring.get_keyring()
            # The "fail" backend means no usable store on this machine.
            if type(keyring.get_keyring()).__module__.startswith("keyring.backends.fail"):
                return None
        except NoKeyringError:
            return None
        return keyring
    except Exception:
        return None


def _read_file() -> dict:
    try:
        return json.loads(KEY_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError, ValueError:
        return {}


def _write_file(data: dict) -> None:
    KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = KEY_FILE.with_suffix(".tmp")
    # Created 0600 (where the OS supports it), so the keys are never readable by others, even briefly.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, indent=1))
    with contextlib.suppress(OSError):  # an existing file keeps its old mode on some systems
        tmp.chmod(stat.S_IRUSR | stat.S_IWUSR)
    tmp.replace(KEY_FILE)


def get_key(source_id: str, env_var: str | None = None) -> tuple[str | None, str | None]:
    """Return (key, where it came from) or (None, None). Never logs the key."""
    if env_var and os.environ.get(env_var):
        return os.environ[env_var], f"environment variable {env_var}"
    kr = _keyring()
    if kr is not None:
        try:
            value = kr.get_password(SERVICE, source_id)
            if value:
                return value, "system credential store"
        except Exception:
            pass
    value = _read_file().get(source_id)
    if value:
        return value, f"key file {KEY_FILE}"
    return None, None


def set_key(source_id: str, value: str) -> str:
    """Store a key; returns where it was stored."""
    value = value.strip()
    if not value:
        raise ValueError("empty key")
    kr = _keyring()
    if kr is not None:
        try:
            kr.set_password(SERVICE, source_id, value)
            return "system credential store"
        except Exception:
            pass
    data = _read_file()
    data[source_id] = value
    _write_file(data)
    return f"key file {KEY_FILE}"


def delete_key(source_id: str) -> bool:
    removed = False
    kr = _keyring()
    if kr is not None:
        try:
            kr.delete_password(SERVICE, source_id)
            removed = True
        except Exception:
            pass
    data = _read_file()
    if source_id in data:
        del data[source_id]
        _write_file(data)
        removed = True
    return removed
