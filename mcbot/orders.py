"""玩家会话与下单流程。"""
from __future__ import annotations

import asyncio
import json
import re
import time

from . import nlu
from .nlu import clean_phrase, extract_qty, is_cancel, is_menu, is_query, parse_option
from .util import today


class Sessions:
    def __init__(self, store):
        self.store = store

    def get(self, player: str):
        r = self.store.q1("SELECT state, data FROM sessions WHERE player=?", player)
        if not r:
            return None, {}
        try:
            return r["state"], json.loads(r["data"])
        except Exception:
            return r["state"], {}

    def set(self, player: str, state: str, data: dict):
        self.store.x(
            "INSERT INTO sessions(player, state, data, updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(player) DO UPDATE SET state=excluded.state, data=excluded.data, "
            "updated_at=excluded.updated_at",
            player, state, json.dumps(data, ensure_ascii=False), time.time())

    def clear(self, player: str):
        self.store.xr("DELETE FROM sessions WHERE player=?", player)


class OrderService:
    def __init__(self, app):
        self.app = app
        self.store = app.store
        self.cfg = app.cfg
        self.sess = Sessions(app.store)

    # --- 输出 -----------------------------------------------------------
    async def reply(self, player: str, text: str):
        await self.app.say(f"@{player} {text}")

    async def broadcast(self, text: str):
        await self.app.say(text)

    # --- 入口 -----------------------------------------------------------
    def strip_mention(self, text: str) -> tuple[bool, str]:
        names = [self.cfg.get("bot.name") or ""] + list(self.cfg.get("bot.aliases") or [])
        hit = False
        t = text
        for n in sorted({x for x in names if x}, key=len, reverse=True):
            if n.lower() in t.lower():
                hit = True
                t = re.sub(re.escape(n), "", t, flags=re.IGNORECASE)
        t = t.strip().lstrip("@＠ ").strip()
        return hit, t

    async def on_chat(self, player: str, raw: str):
        try:
            await self.handle(player, raw)
        except Exception as e:
            self.app.log(f"处理聊天出错 {player}: {raw!r} -> {e}")

    async def handle(self, player: str, raw: str):
        hit, text = self.strip_mention(raw)
        state, data = self.sess.get(player)
        if not hit:
            # 没 @ 机器人时，只接受会话里的一句话回复（数字/序号）
            if not state or not text or len(text) > 8:
                return
            if not re.fullmatch(r"(选|第)?[0-9零一二两三四五六七八九十]+(号|个)?", text.strip()):
                return

        norm = text.strip()
        if not norm:
            return

        if is_menu(norm):
            return await self.reply(player, self.menu_text())

        if hit and await self.app.cmds.try_chat_admin(player, norm):
            return

        # --- 状态机 ------------------------------------------------------
        if state == "choose":
            n = parse_option(norm, len(data.get("options", [])))
            if n:
                opt = data["options"][n - 1]
                self.sess.clear(player)
                return await self.after_item(player, opt["item_id"], data.get("qty"), data.get("text", ""))
            if is_cancel(norm):
                self.sess.clear(player)
                return await self.reply(player, "已取消。")
            if not hit:
                return

        if state == "qty":
            if is_cancel(norm):
                self.sess.clear(player)
                return await self.reply(player, "已取消。")
            q, _ = extract_qty(norm, 64)
            if q:
                item_id = data["item_id"]
                self.sess.clear(player)
                return await self.after_item(player, item_id, q, norm)
            if not hit:
                return await self.reply(player, "请回一个纯数字，比如 32。")

        if state == "short":
            n = parse_option(norm, 2)
            if n == 1:
                self.sess.clear(player)
                return await self.create_order(player, data["item_id"], int(data["remain"]))
            if n == 2 or is_cancel(norm):
                self.sess.clear(player)
                return await self.reply(player, "已取消。")
            if not hit:
                return await self.reply(player, "请回复 1（拿现有库存）或 2（取消）。")

        if is_cancel(norm):
            self.sess.clear(player)
            return await self.reply(player, "已取消。")

        # --- 新请求 ------------------------------------------------------
        query = is_query(norm) or bool(nlu.QUERY_PREFIX.match(norm))
        qty, rest = extract_qty(norm, 64)
        phrase_src = rest
        if query:
            for w in nlu.QUERY_WORDS:
                phrase_src = phrase_src.replace(w, "")
            phrase_src = nlu.QUERY_PREFIX.sub("", phrase_src.strip())
        phrase = clean_phrase(phrase_src)
        if not phrase:
            return await self.reply(player, "要什么物品？直接说名字和数量，例如“铁锭 32”。")

        avail = self.app.wh.available()
        matches = self.app.catalog.resolve(phrase, avail)
        best = self.app.catalog.best(matches)

        if query:
            if best:
                return await self.reply(player, self.stock_text(best.item_id))
            if not matches:
                return await self.reply(player, f"没找到「{phrase}」。")
            return await self.choose(player, phrase, matches, None)

        if best:
            return await self.after_item(player, best.item_id, qty, phrase)
        if not matches:
            return await self.reply(player, f"没找到「{phrase}」，换个说法试试（比如“铁锭”）。")
        return await self.choose(player, phrase, matches, qty)

    async def choose(self, player: str, phrase: str, matches, qty):
        opts = matches[:8]
        self.sess.set(player, "choose", {
            "options": [{"item_id": m.item_id, "zh": m.zh} for m in opts],
            "qty": qty, "text": phrase})
        lines = [f"「{phrase}」可能是下面这些，@我 回序号："]
        for i, m in enumerate(opts, 1):
            lines.append(f"{i}. {m.zh}（库存 {m.stock}）")
        return await self.reply(player, "\n".join(lines))

    def stock_text(self, item_id: str) -> str:
        zh = self.app.catalog.zh(item_id)
        qty = self.app.wh.stock().get(item_id, 0)
        n = self.store.scalar(
            "SELECT COUNT(DISTINCT ci.container_id) FROM container_items ci JOIN containers c "
            "ON c.id=ci.container_id WHERE c.status='confirmed' AND ci.item_id=? AND ci.is_misc=0", item_id) or 0
        return f"{zh}：库存 {qty} 个，放在 {n} 个箱子里。"

    async def after_item(self, player: str, item_id: str, qty, phrase: str = ""):
        zh = self.app.catalog.zh(item_id)
        if qty is None:
            self.sess.set(player, "qty", {"item_id": item_id})
            return await self.reply(player, f"要多少 {zh}？@我 回一个数字就行。")
        return await self.create_order(player, item_id, int(qty))

    # --- 下单 -----------------------------------------------------------
    def _limit_left(self, player: str, item_id: str) -> int | None:
        if not self.cfg.get("limits.enabled", False):
            return None
        rows = self.store.q("SELECT item_id, max_qty FROM limits WHERE player=? AND item_id IN (?, '*')",
                            player, item_id)
        if not rows:
            return None
        limit = min(int(r["max_qty"]) for r in rows)
        used = self.store.scalar(
            "SELECT COALESCE(SUM(qty),0) FROM usage_log WHERE player=? AND item_id=? AND day=? AND action='take'",
            player, item_id, today()) or 0
        reserved = self.store.scalar(
            "SELECT COALESCE(SUM(qty-filled),0) FROM orders WHERE player=? AND item_id=? "
            "AND status IN ('queued','delivering')", player, item_id) or 0
        return max(0, limit - int(used) - int(reserved))

    async def create_order(self, player: str, item_id: str, qty: int):
        zh = self.app.catalog.zh(item_id)
        if qty <= 0:
            return await self.reply(player, "数量要大于 0。")
        left = self._limit_left(player, item_id)
        if left is not None and qty > left:
            return await self.reply(player, f"今天 {zh} 的额度只剩 {left} 个，改小一点再来。")
        avail = self.app.wh.available().get(item_id, 0)
        if avail <= 0:
            await self.notice_shortage(item_id, qty)
            return await self.reply(player, f"{zh} 现在没货，已记下缺货提醒。")
        if avail < qty:
            self.sess.set(player, "short", {"item_id": item_id, "remain": avail, "want": qty})
            lines = [f"当前 {zh} 库存不足，仅有 {avail} 个。请选择：",
                     "1. 拿走现有库存", "2. 取消订单", "@我 回序号。"]
            return await self.reply(player, "\n".join(lines))
        now = time.time()
        oid = self.store.x(
            "INSERT INTO orders(player, item_id, qty, status, created_at, updated_at) VALUES(?,?,?,?,?,?)",
            player, item_id, qty, "queued", now, now)
        await self.reply(player, f"订单 #{oid}：{zh} ×{qty} 已受理，正在安排送货。")
        await self.app.delivery.submit(oid)

    async def notice_shortage(self, item_id: str, missing: int):
        day = today()
        zh = self.app.catalog.zh(item_id)
        row = self.store.q1("SELECT missing FROM notices WHERE day=? AND item_id=?", day, item_id)
        if row is None:
            self.store.x("INSERT INTO notices(day, item_id, missing) VALUES(?,?,?)", day, item_id, missing)
            await self.broadcast(f"{zh}：缺少 {missing} 个，请玩家补货。")
        elif missing > int(row["missing"]):
            self.store.x("UPDATE notices SET missing=? WHERE day=? AND item_id=?", missing, day, item_id)

    def menu_text(self) -> str:
        return ("下单：@我 说“铁锭 32”，没写数量我会问；物品名说不清我会列序号。\n"
                "查询：@我 说“查铁锭”或“还有多少铁锭”。\n"
                "其他：说“取消”可取消当前操作。")
