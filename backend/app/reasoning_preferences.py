"""Per-account reasoning choices shared by clients connected to this server."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import TypedDict

from .config import get_data_dir


class ReasoningPreferences(TypedDict):
    models: dict[str, str | bool]
    revision: int


def _file(owner: str) -> Path:
    return get_data_dir() / "reasoning-preferences" / (hashlib.sha256(owner.encode()).hexdigest() + ".json")


def get_reasoning_preferences(owner: str) -> ReasoningPreferences:
    try:
        return json.loads(_file(owner).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"models": {}, "revision": 0}


def save_reasoning_preference(owner: str, model: str, value: str | bool, only_if_missing: bool) -> ReasoningPreferences:
    preferences = get_reasoning_preferences(owner)
    if only_if_missing and model in preferences["models"]:
        return preferences
    if preferences["models"].get(model) == value:
        return preferences
    preferences["models"][model] = value
    preferences["revision"] += 1
    path = _file(owner)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            json.dump(preferences, file)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return preferences
