"""配置加载：默认值 + config.toml 深合并。"""
from __future__ import annotations

import copy
import tomllib
from pathlib import Path

DEFAULTS: dict = {
    "general": {"timezone": "Asia/Shanghai"},
    "db": {"path": "data/warehouse.db"},
    "server": {
        "host": "127.0.0.1",
        "rcon_port": 25575,
        "rcon_password": "",
        "log_path": "",
        "chat_source": "log",  # log | agent | none
    },
    "bot": {
        "name": "仓库机器人",
        "aliases": [],
        "main": "WHBot",
        "subs": ["WHBot2", "WHBot3"],
        "max_subs": 2,
    },
    "scan": {"times": ["07:00", "09:30", "12:00"], "stock_mode": "main", "keep_distance": 2},
    "report": {"dir": "reports", "daily_keep_days": 31, "low_threshold": 64},
    "delivery": {"timeout_seconds": 60, "poll_seconds": 5, "fake_seconds": 5},
    "control": {"host": "127.0.0.1", "port": 8775, "enabled": True},
    "bootstrap": {"super_admin": "", "chief": ""},
    "limits": {"enabled": False},
    "region": [],
    "commands": {
        "spawn": "player {name} spawn",
        "teleport": "tp {name} {player}",
        "give": "item replace entity {name} container.{slot} with {item} {count}",
        "clear": "clear {name} {item} {count}",
        "inspect": "data get entity {name} Inventory",
        "kill": "kill {name}",
        "give_player": "give {player} {item} {count}",
    },
}


def _merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


class Config:
    def __init__(self, data: dict, path: Path | None = None):
        self.data = data
        self.path = path
        self.root = path.resolve().parent if path else Path.cwd()

    @classmethod
    def load(cls, path: str | Path) -> "Config":
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"找不到配置文件 {p}，请把 config.example.toml 复制成 config.toml 再改")
        with p.open("rb") as f:
            raw = tomllib.load(f)
        return cls(_merge(DEFAULTS, raw), p)

    @classmethod
    def from_dict(cls, data: dict) -> "Config":
        return cls(_merge(DEFAULTS, data))

    def get(self, dotted: str, default=None):
        cur = self.data
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def set(self, dotted: str, value):
        parts = dotted.split(".")
        cur = self.data
        for part in parts[:-1]:
            cur = cur.setdefault(part, {})
        cur[parts[-1]] = value

    def abspath(self, rel: str | Path) -> Path:
        p = Path(rel)
        return p if p.is_absolute() else (self.root / p)

    @property
    def regions(self) -> list[dict]:
        return list(self.get("region") or [])
