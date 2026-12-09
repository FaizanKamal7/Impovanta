"""Configuration: config/settings.yaml, with dashboard overrides from the database on top."""

from __future__ import annotations

import copy
import os
from pathlib import Path

import yaml

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "config" / "settings.yaml"


def config_path() -> Path:
    return Path(os.environ.get("IR_CONFIG", DEFAULT_PATH))


def load_file_config(path: Path | None = None) -> dict:
    with open(path or config_path(), encoding="utf-8") as f:
        return yaml.safe_load(f)


def deep_merge(base: dict, override: dict | None) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def load_config(conn=None) -> dict:
    """File defaults merged with the overrides saved from the Settings page."""
    cfg = load_file_config()
    if conn is not None:
        from importresearch import db

        cfg = deep_merge(cfg, db.get_overrides(conn))
    return cfg
