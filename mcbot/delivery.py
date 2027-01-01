"""送货：从箱子取货（纯指令）→ 直接放入玩家背包 → 副账号假人到场露个面 → 写台账。"""
from __future__ import annotations

import asyncio
import time

from .bridge import NotSupported
from .util import today


class Delivery:
    def __init__(self, app):
        self.app = app
        self.store = app.store
        self.cfg = app.cfg
        self.queue: asyncio.Queue[int] = asyncio.Queue()
        self.subs: list[str] = list(self.cfg.get("bot.subs") or [])
        self.sub_locks = {name: asyncio.Lock() for name in self.subs}
        max_subs = int(self.cfg.get("bot.max_subs") or 1)
        self.sem = asyncio.Semaphore(max(1, min(max_subs, len(self.subs) or 1)))
        self.task: asyncio.Task | None = None
        self.fake_seconds = float(self.cfg.get("delivery.fake_seconds", 5))

    def start(self):
        if self.task is None:
            self.task = asyncio.create_task(self._loop())

    async def stop(self):
        if self.task:
            self.task.cancel()
            self.task = None

    async def submit(self, order_id: int):
        await self.queue.put(order_id)

    async def drain(self, timeout: float | None = None):
        """等当前队列都处理完（测试和后台命令用）。"""
        loop = asyncio.get_running_loop()
        end = None if timeout is None else loop.time() + timeout
        while True:
            if self.queue.empty():
                await asyncio.sleep(0.01)
                if self.queue.empty():
                    return True
            if end and loop.time() > end:
                return False
            await asyncio.sleep(0.01)

    async def _loop(self):
        while True:
            oid = await self.queue.get()
            asyncio.create_task(self._run_one(oid))

    async def _run_one(self, oid: int):
        async with self.sem:
            sub = None
            for name in self.subs:
                lk = self.sub_locks[name]
                if not lk.locked():
                    await lk.acquire()
                    sub = name
                    break
            if sub is None:
                await self._reply(oid, "现在没有空闲的送货假人，请稍后再试。")
                self.store.xr("UPDATE orders SET status='queued', updated_at=? WHERE id=?", time.time(), oid)
                return
            try:
                await self.deliver(oid, sub)
            except Exception as e:
                self.app.log(f"订单 #{oid} 送货失败: {e}")
                self.store.x("UPDATE orders SET status='failed', note=?, updated_at=? WHERE id=?",
                             str(e)[:200], time.time(), oid)
                await self._reply(oid, "送货出错了，已取消，请联系管理员。")
            finally:
                self.sub_locks[sub].release()

    async def _reply(self, oid: int, text: str):
        o = self.store.q1("SELECT player FROM orders WHERE id=?", oid)
        if o:
            await self.app.orders.reply(o["player"], f"订单 #{oid}：{text}")

    def _set_status(self, oid: int, status: str, note: str = ""):
        self.store.xr("UPDATE orders SET status=?, note=?, updated_at=? WHERE id=?",
                      status, note, time.time(), oid)

    # --- 主流程 ---------------------------------------------------------
    async def deliver(self, oid: int, sub: str):
        store = self.store
        order = store.q1("SELECT * FROM orders WHERE id=?", oid)
        if not order or order["status"] not in ("queued",):
            return
        self._set_status(oid, "delivering")
        player, item_id, qty = order["player"], order["item_id"], int(order["qty"])
        zh = self.app.catalog.zh(item_id)
        bridge = self.app.bridge

        if not await bridge.is_online(player):
            self._set_status(oid, "cancelled", "玩家不在线")
            return
        if not bridge.supports_pick:
            self._set_status(oid, "failed", "取货通道未接入")
            await self._reply(oid, "现在只能查货和记录库存，取货通道还没接好，订单已取消。")
            return

        plan = self.app.wh.pick_plan(item_id, qty)
        if not plan:
            self._set_status(oid, "cancelled", "没有库存")
            await self.app.orders.notice_shortage(item_id, qty)
            await self._reply(oid, f"{zh} 没货了，已发缺货提醒。")
            return

        taken = 0
        used: list[dict] = []
        for p in plan:
            if taken >= qty:
                break
            async with self.app.wh.lock(p["cid"]):
                try:
                    n = await bridge.withdraw(p["x"], p["y"], p["z"], item_id, p["count"])
                except NotSupported:
                    n = 0
                except Exception:
                    n = 0
                if n > 0:
                    self.app.wh.deduct(p["cid"], item_id, n)
                    taken += n
                    used.append({"cid": p["cid"], "x": p["x"], "y": p["y"], "z": p["z"]})
        if taken <= 0:
            self._set_status(oid, "failed", "取货失败")
            await self._reply(oid, "从箱子里取货失败，订单已取消。")
            return

        # 直接放进玩家背包；失败则把取出来的货退回原箱
        try:
            await bridge.give_player(player, item_id, taken)
        except Exception as e:
            left = taken
            for c in used:
                if left <= 0:
                    break
                async with self.app.wh.lock(c["cid"]):
                    try:
                        back = await bridge.deposit(c["x"], c["y"], c["z"], item_id, left)
                    except Exception:
                        back = 0
                    if back > 0:
                        self.app.wh.credit(c["cid"], item_id, back)
                        left -= back
            if left > 0:
                store.x("INSERT INTO pending_items(ts, item_id, qty, reason) VALUES(?,?,?,?)",
                        time.time(), item_id, left, f"订单#{oid} 发货失败且退不回原箱")
            self._set_status(oid, "failed", f"发货失败: {e}")
            await self._reply(oid, "货没能放进你的背包，订单已取消，东西已退回仓库。")
            return

        store.x("INSERT INTO usage_log(ts, day, player, item_id, qty, action, order_id) VALUES(?,?,?,?,?,'take',?)",
                time.time(), today(), player, item_id, taken, oid)
        store.x("UPDATE orders SET filled=?, status='done', note=?, updated_at=? WHERE id=?",
                taken, f"送达{taken}", time.time(), oid)
        await self.app.say(f"订单 #{oid}：{player} 的 {zh} ×{taken} 已送达，请查收背包。")
        # 副账号到场露个面（不影响发货），几秒后收回
        asyncio.create_task(self._show_fake(sub, player))
        try:
            self.app.reports.generate_daily()
        except Exception:
            pass

    async def _show_fake(self, sub: str, player: str):
        bridge = self.app.bridge
        try:
            pos = await bridge.player_pos(player)
            if pos:
                await bridge.spawn_fake(sub, int(pos[0]), int(pos[1]), int(pos[2]))
            else:
                await bridge.spawn_fake(sub, 0, 80, 0)
            await bridge.teleport_fake(sub, player)
            await asyncio.sleep(self.fake_seconds)
        except Exception:
            pass
        finally:
            try:
                await bridge.kill_fake(sub)
            except Exception:
                pass
