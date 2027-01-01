"""离线自测：用 SimBridge 跑完整流程（扫描→确认→下单→送货→回收→报表）。"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mcbot.app import App            # noqa: E402
from mcbot.config import Config      # noqa: E402
from mcbot.nlu import extract_qty    # noqa: E402


def make_cfg(tmp: Path) -> Config:
    return Config.from_dict({
        "db": {"path": str(tmp / "warehouse.db")},
        "bot": {"name": "仓库机器人", "subs": ["WHBot2", "WHBot3"], "max_subs": 2},
        "scan": {"times": ["07:00", "09:30", "12:00"], "stock_mode": "main"},
        "report": {"dir": str(tmp / "reports"), "daily_keep_days": 31, "low_threshold": 64},
        "delivery": {"fake_seconds": 0.05},
        "region": [{"name": "主仓库", "min": [0, 60, 0], "max": [10, 70, 10], "pad_h": 2, "pad_v": 1}],
        "bridge": {"mode": "sim"},
        "bootstrap": {"super_admin": "Admin"},
    })


async def wait_order(app: App, oid: int, timeout: float = 5.0):
    end = time.time() + timeout
    while time.time() < end:
        r = app.store.q1("SELECT status FROM orders WHERE id=?", oid)
        if r and r["status"] in ("done", "failed", "cancelled"):
            return r["status"]
        await asyncio.sleep(0.02)
    return None


def ok(name):
    print(f"  ✓ {name}")


async def main():
    tmp = Path(tempfile.mkdtemp(prefix="whbot-"))
    app = App(cfg=make_cfg(tmp))
    sim = app.bridge

    # ---------- 0. 中文数量解析 ----------
    assert extract_qty("一组铁锭")[0] == 64
    assert extract_qty("半组铁锭")[0] == 32
    assert extract_qty("铁锭 32")[0] == 32
    assert extract_qty("32个铁锭")[0] == 32
    assert extract_qty("十二个铁锭")[0] == 12
    assert extract_qty("三叉戟")[0] is None
    assert extract_qty("铁锭")[0] is None
    ok("数量解析")

    # ---------- 1. 世界准备 + 扫描 ----------
    sim.put_container(2, 64, 2, {"minecraft:iron_ingot": 160, "minecraft:gold_ingot": 10})
    sim.put_container(3, 64, 2, {"minecraft:diamond": 5})
    sim.put_container(11, 64, 5, {"minecraft:stone": 64})    # 在边界外扩范围内
    sim.put_container(30, 64, 30, {"minecraft:stone": 64})   # 完全在范围外
    sim.players.update({"Steve", "Alex"})
    await app.start(scheduler=False)

    res = await app.wh.scan("test")
    assert res["discovered"] == 3, res
    st = app.store.q1("SELECT status FROM containers WHERE x=11")["status"]
    assert st == "boundary", st
    assert app.store.scalar("SELECT COUNT(*) FROM containers WHERE x=30") == 0
    ok("扫描发现候选（边界标记正确，范围外不碰）")

    # ---------- 2. 确认候选 → 正式仓库 ----------
    out = await app.cmds.handle_console("confirm all")
    assert "已确认 2 个" in out, out
    stock = app.wh.stock()
    assert stock.get("minecraft:iron_ingot") == 160, stock
    assert stock.get("minecraft:diamond") == 5, stock
    assert "minecraft:gold_ingot" not in stock  # 少量杂物不算库存（stock_mode=main）
    ok("确认候选 + 杂物不算库存")

    # ---------- 3. 直接下单（带数量） ----------
    sim.outbox.clear()
    await sim.emit_chat("Steve", "@仓库机器人 铁锭 32")
    oid = app.store.scalar("SELECT MAX(id) FROM orders")
    assert await wait_order(app, oid) == "done"
    assert app.wh.stock()["minecraft:iron_ingot"] == 128
    assert sim.world[(2, 64, 2)]["items"]["minecraft:iron_ingot"] == 128
    assert any("已受理" in m for m in sim.outbox)
    assert ("Steve", "minecraft:iron_ingot", 32) in sim.gave
    ok("下单 → 取货 → 放进玩家背包 → 完成")

    # ---------- 4. 没写数量 → 询问 → 回纯数字 ----------
    sim.outbox.clear()
    await sim.emit_chat("Alex", "@仓库机器人 钻石")
    assert any("要多少" in m for m in sim.outbox), sim.outbox
    await sim.emit_chat("Alex", "3")
    oid2 = app.store.scalar("SELECT MAX(id) FROM orders")
    assert await wait_order(app, oid2) == "done"
    assert app.wh.stock().get("minecraft:diamond") == 2
    ok("没写数量 → 询问 → 回复数字")

    # ---------- 5. 库存不足 → 给选项 ----------
    sim.outbox.clear()
    await sim.emit_chat("Alex", "@仓库机器人 钻石 10")
    assert any("库存不足" in m and "2. 取消订单" in m for m in sim.outbox), sim.outbox
    await sim.emit_chat("Alex", "1")
    oid3 = app.store.scalar("SELECT MAX(id) FROM orders")
    assert await wait_order(app, oid3) == "done"
    assert app.wh.stock().get("minecraft:diamond", 0) == 0
    ok("库存不足 → 选项 1 拿现有库存")

    # ---------- 6. 缺货提醒只发一次 ----------
    sim.outbox.clear()
    await sim.emit_chat("Steve", "@仓库机器人 钻石 5")
    assert any("请玩家补货" in m for m in sim.outbox), sim.outbox
    sim.outbox.clear()
    await sim.emit_chat("Steve", "@仓库机器人 钻石 5")
    assert not any("请玩家补货" in m for m in sim.outbox), sim.outbox
    ok("缺货提醒（内容含缺失数量+请玩家补货，同一天不重复）")

    # ---------- 7. 模糊物品名 → 列序号 ----------
    sim.outbox.clear()
    await sim.emit_chat("Steve", "@仓库机器人 铁")
    assert any("回序号" in m for m in sim.outbox), sim.outbox
    assert any("铁锭" in m and "铁块" in m for m in sim.outbox)
    await sim.emit_chat("Steve", "1")
    assert any("要多少" in m for m in sim.outbox), sim.outbox
    await sim.emit_chat("Steve", "8")
    oid4 = app.store.scalar("SELECT MAX(id) FROM orders")
    assert await wait_order(app, oid4) == "done"
    assert app.wh.stock()["minecraft:iron_ingot"] == 120
    ok("模糊名 → 列序号 → 选完再问数量")

    # ---------- 8. 发货失败 → 自动退回原箱 ----------
    sim.outbox.clear()
    sim.fail_give = True
    await sim.emit_chat("Steve", "@仓库机器人 铁锭 4")
    oid5 = app.store.scalar("SELECT MAX(id) FROM orders")
    assert await wait_order(app, oid5) == "failed"
    sim.fail_give = False
    assert app.wh.stock()["minecraft:iron_ingot"] == 120          # 取出的 4 个退回
    assert sim.world[(2, 64, 2)]["items"]["minecraft:iron_ingot"] == 120
    ok("发货失败 → 自动退回原箱并标记失败")

    # ---------- 9. 两个玩家同时下单不串货 ----------
    sim.outbox.clear()
    await asyncio.gather(
        sim.emit_chat("Steve", "@仓库机器人 铁锭 2"),
        sim.emit_chat("Alex", "@仓库机器人 铁锭 3"),
    )
    ids = [r["id"] for r in app.store.q("SELECT id FROM orders ORDER BY id DESC LIMIT 2")]
    for i in ids:
        assert await wait_order(app, i) == "done"
    assert app.wh.stock()["minecraft:iron_ingot"] == 115
    rows = app.store.q("SELECT player, item_id, qty, status FROM orders WHERE id IN (?,?)", *ids)
    assert {r["player"] for r in rows} == {"Steve", "Alex"}
    ok("两个玩家同时下单，各自订单独立完成")

    # ---------- 10. 日报 ----------
    rep = app.reports.generate_daily()
    wh_csv, use_csv = rep[0].read_text("utf-8-sig"), rep[1].read_text("utf-8-sig")
    assert "铁锭" in wh_csv and "库存总数" in wh_csv
    assert "Steve" in use_csv and "取走" in use_csv
    ok("日报 CSV 生成")

    # ---------- 11. 归档：过期日报删除、补月报、年初出年报 ----------
    old = app.reports.daily_dir / "warehouse-2026-11-01.csv"
    old.write_text("物品ID,物品名称\n", encoding="utf-8")
    made = app.reports.rollup(now=time.mktime((2027, 1, 2, 1, 0, 0, 0, 0, -1)))
    assert not old.exists()
    assert any(p.name == "warehouse-2026-11.csv" for p in made), made
    assert (app.reports.yearly_dir / "summary-2026.csv").exists()
    ok("归档：删过期日报 + 月报 + 年报")

    # ---------- 12. 后台指令 ----------
    txt = await app.cmds.handle_console("status")
    assert "正式" in txt and "扫描时间" in txt
    txt = await app.cmds.handle_console("stock 铁锭")
    assert "铁锭" in txt
    ok("后台指令可用")

    await app.stop()
    print("\n全部通过 ✅")


if __name__ == "__main__":
    asyncio.run(main())
