"""Local sync state: last synced reset time per target (for dedupe)."""
from __future__ import annotations

import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict

from .config import state_dir


def state_path() -> Path:
    return Path(os.environ.get("QCAL_STATE") or (state_dir() / "state.json"))


def load_state() -> Dict[str, Any]:
    p = state_path()
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state: Dict[str, Any]) -> None:
    save_json(state_path(), state)


def save_json(p: Path, data: Dict[str, Any]) -> None:
    """Atomically replace a private JSON file, including on concurrent reads."""
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=f".{p.stem}.", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, p)
    finally:
        Path(tmp).unlink(missing_ok=True)


@contextmanager
def state_lock(name: str):
    """Serialize timer and interactive changes. The OS releases locks on exit."""
    path = state_dir() / (name + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX)
        yield
