"""Settings kept on the Mac, never on the drives.

The config remembers which volume is the primary (by volume UUID).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


def default_config_path() -> Path:
    override = os.environ.get("DRIVESYNC_CONFIG")
    if override:
        return Path(override)
    return Path.home() / "Library" / "Application Support" / "drivesync" / "config.json"


@dataclass
class Config:
    primary_uuid: Optional[str] = None
    primary_name: Optional[str] = None

    @classmethod
    def load(cls, path: Path) -> "Config":
        if not path.exists():
            return cls()
        data = json.loads(path.read_text(encoding="utf-8"))
        primary = data.get("primary") or {}
        return cls(primary_uuid=primary.get("uuid"), primary_name=primary.get("name"))

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {"primary": {"uuid": self.primary_uuid, "name": self.primary_name}}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
