"""物品表与模糊匹配。"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .nlu import normalize

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
BUNDLED = DATA_DIR / "items_zh.json"
EXTRA = DATA_DIR / "items_extra.json"


MATERIAL_SUFFIX = ("锭", "块", "粒", "矿石", "原木", "木板", "粉")


def _rank(zh: str) -> int:
    return 0 if zh.endswith(MATERIAL_SUFFIX) else 1


@dataclass
class Match:
    item_id: str
    zh: str
    stack: int
    score: int
    stock: int


class Catalog:
    def __init__(self, store):
        self.store = store

    # --- 载入 -----------------------------------------------------------
    def seed(self) -> int:
        rows = []
        for path in (BUNDLED, EXTRA):
            if not path.exists():
                continue
            try:
                data = json.loads(path.read_text("utf-8"))
            except Exception:
                continue
            for entry in data:
                if len(entry) < 2:
                    continue
                iid = str(entry[0])
                if not iid.startswith("minecraft:"):
                    iid = "minecraft:" + iid
                zh = str(entry[1])
                stack = int(entry[2]) if len(entry) > 2 else 64
                rows.append((iid, zh, stack))
        if rows:
            self.store.many(
                "INSERT INTO items(id, zh, stack) VALUES(?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET zh=excluded.zh, stack=excluded.stack",
                rows,
            )
        return len(rows)

    def upsert(self, item_id: str, zh: str, stack: int = 64) -> None:
        if not item_id.startswith("minecraft:"):
            item_id = "minecraft:" + item_id
        self.store.x(
            "INSERT INTO items(id, zh, stack) VALUES(?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET zh=excluded.zh, stack=excluded.stack",
            item_id, zh, stack,
        )

    def all(self) -> list[dict]:
        return [dict(r) for r in self.store.q("SELECT id, zh, stack FROM items ORDER BY id")]

    def zh(self, item_id: str) -> str:
        r = self.store.q1("SELECT zh FROM items WHERE id=?", item_id)
        return r["zh"] if r else item_id.split(":")[-1]

    def stack(self, item_id: str) -> int:
        r = self.store.q1("SELECT stack FROM items WHERE id=?", item_id)
        return int(r["stack"]) if r else 64

    # --- 匹配 -----------------------------------------------------------
    def resolve(self, phrase: str, stock: dict | None = None, limit: int = 8) -> list[Match]:
        q = normalize(phrase)
        if not q:
            return []
        stock = stock or {}
        out: list[Match] = []
        for it in self.all():
            name = normalize(it["zh"])
            iid = it["id"].split(":")[-1]
            score = 0
            if q == name:
                score = 100
            elif q == iid:
                score = 96
            elif name.startswith(q):
                score = 70 + min(len(q), 20)
            elif q in name:
                score = 60 + min(len(q), 20)
            elif name in q:
                score = 55 + min(len(name), 20)
            elif len(q) >= 3 and q in iid:
                score = 50
            if score:
                out.append(Match(it["id"], it["zh"], int(it["stack"]), score, int(stock.get(it["id"], 0))))
        out.sort(key=lambda m: (-m.score, -m.stock, _rank(m.zh), len(m.zh), m.zh))
        return out[:limit]

    def best(self, matches: list[Match]) -> Match | None:
        """唯一的强匹配才自动选中，否则让玩家挑。"""
        if not matches:
            return None
        top = matches[0]
        second = matches[1].score if len(matches) > 1 else 0
        if top.score >= 95:
            return top
        if top.score >= 60 and len(matches) == 1:
            return top
        if top.score > second and top.score >= 72:
            return top
        return None
