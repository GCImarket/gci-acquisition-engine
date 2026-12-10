"""Configuration loading.

Non-secret settings live in config/*.json (committed). Secrets come only from
environment variables. Environment variables may also override selected
non-secret settings (GCI_SENDER_NAME, GCI_POSTAL_ADDRESS, ...).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path(os.environ.get("GCI_CONFIG_DIR", ROOT / "config"))
TEMPLATE_DIR = Path(os.environ.get("GCI_TEMPLATE_DIR", ROOT / "templates"))

ENV_OVERRIDES = {
    "GCI_SENDER_NAME": "sender_name",
    "GCI_SENDER_EMAIL": "sender_email",
    "GCI_REPLY_TO": "reply_to",
    "GCI_OWNER_EMAIL": "owner_email",
    "GCI_POSTAL_ADDRESS": "postal_address",
    "GCI_PUBLIC_BASE_URL": "public_base_url",
    "GCI_DATA_REPO": "data_repo",
}


def _load_json(name: str) -> dict:
    path = CONFIG_DIR / name
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


@dataclass
class Settings:
    raw: dict
    divisions: dict
    authorization: dict
    env: dict = field(default_factory=dict)

    def __getitem__(self, key: str) -> Any:
        return self.raw[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.raw.get(key, default)

    def secret(self, name: str) -> str:
        """Secrets are read from the environment only."""
        return self.env.get(name, "")

    @property
    def live_outreach_env(self) -> bool:
        return self.env.get("LIVE_OUTREACH", "").strip().lower() == "true"

    def division(self, key: str) -> dict:
        return self.divisions[key]

    def enabled_divisions(self) -> list[str]:
        items = sorted(self.divisions.items(), key=lambda kv: kv[1].get("priority", 99))
        return [k for k, v in items if v.get("enabled")]


def load_settings(env: dict | None = None) -> Settings:
    env = dict(os.environ if env is None else env)
    raw = _load_json("settings.json")
    for env_key, setting_key in ENV_OVERRIDES.items():
        if env.get(env_key):
            raw[setting_key] = env[env_key]
    divisions = _load_json("divisions.json")["divisions"]
    for key, div in divisions.items():
        url = env.get(f"GCI_SALES_URL_{key.upper()}")
        if url:
            div["sales_url"] = url
    authorization = _load_json("authorization.json")
    return Settings(raw=raw, divisions=divisions, authorization=authorization, env=env)
