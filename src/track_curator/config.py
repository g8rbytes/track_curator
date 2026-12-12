"""Settings the tool remembers between runs, in ~/.track-curator/config.json (whose SoundCloud
likes --sc-likes reads, so it only has to be given once)."""
from __future__ import annotations

import json
from typing import Any

from .http import DEFAULT_HOME

PATH = DEFAULT_HOME / "config.json"


def _load() -> dict:
    try:
        data = json.loads(PATH.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def get(key: str, default: Any = None) -> Any:
    return _load().get(key, default)


def put(key: str, value: Any) -> None:
    data = _load()
    data[key] = value
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(PATH)
