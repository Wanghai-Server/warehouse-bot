"""仓库：扫描、候选确认、库存、取货计划。"""
from __future__ import annotations

import asyncio
import hashlib
import time

from .bridge import NotSupported
from .util import today

STATUS_TEXT = {
    "candidate": "候选",
    "boundary": "边界候选",
    "pending": "待确认",
    "confirmed": "正式仓库",
    "lost_found": "失物招领",
    "ignored": "已忽略",
    "unusable": "不可用",
}
ALLOWED_STATUS = set(STATUS_TEXT)


class Warehouse:
    def __init__(self, app):
        self.app = app
        self.store = app.store
        self.cfg = app.cfg
        self._locks: dict[int, asyncio.Lock] = {}

    def lock(self, cid: int) -> asyncio.Lock:
        if cid not in self._locks:
            self._locks[cid] = asyncio.Lock()
        return self._locks[cid]

    # --- 扫描 -----------------------------------------------------------
    async def scan(self, trigger: str = "manual", region_name: str | None = None) -> dict:
        store, cfg, bridge = self.store, self.cfg, self.app.bridge
        started = time.time()
        run_id = store.x("INSERT INTO scan_runs(started, trigger) VALUES(?,?)", started, trigger)
        discovered = 0

        regions = cfg.regions
        if region_name:
            regions = [r for r in regions if r.get("name") == region_name]

        if bridge.supports_discovery and regions:
            for r in regions:
                mn, mx = r["min"], r["max"]
                pad_h = int(r.get("pad_h", 0))
                pad_v = int(r.get("pad_v", 0))
                lo = (min(mn[0], mx[0]) - pad_h, min(mn[1], mx[1]) - pad_v, min(mn[2], mx[2]) - pad_h)
                hi = (max(mn[0], mx[0]) + pad_h, max(mn[1], mx[1]) + pad_v, max(mn[2], mx[2]) + pad_h)
                in_lo = (min(mn[0], mx[0]), min(mn[1], mx[1]), min(mn[2], mx[2]))
                in_hi = (max(mn[0], mx[0]), max(mn[1], mx[1]), max(mn[2], mx[2]))
                try:
                    found = await bridge.locate_containers(lo, hi)
                except NotSupported:
                    found = []
                except Exception:
                    found = []
                now = time.time()
                for loc in found:
                    inside = all(in_lo[i] <= v <= in_hi[i] for i, v in enumerate((loc.x, loc.y, loc.z)))
                    status = "candidate" if inside else "boundary"
                    row = store.q1(
                        "SELECT id, status FROM containers WHERE x=? AND y=? AND z=? AND dim='overworld'",
                        loc.x, loc.y, loc.z)
                    if row is None:
                        store.x(
                            "INSERT INTO containers(x,y,z,kind,status,source,region,created_at,updated_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?)",
                            loc.x, loc.y, loc.z, loc.kind, status, "auto", r.get("name", ""), now, now)
                        discovered += 1
                    elif row["status"] in ("candidate", "boundary") and status == "candidate":
                        store.x("UPDATE containers SET status='candidate', updated_at=? WHERE id=?", now, row["id"])

        rows = store.q("SELECT * FROM containers WHERE status != 'ignored' ORDER BY id")
        scanned = changed = failed = 0
        for c in rows:
            try:
                slots = await bridge.read_container(c["x"], c["y"], c["z"])
            except NotSupported:
                failed = len(rows)
                break
            except Exception:
                failed += 1
                continue
            try:
                if self.apply_content(c, slots):
                    changed += 1
                scanned += 1
            except Exception:
                failed += 1

        self.refresh_daily_stats()
        try:
            self.app.reports.generate_daily()
        except Exception:
            pass
        finished = time.time()
        note = f"新发现 {discovered} 个，读取 {scanned} 个，变化 {changed} 个，失败 {failed} 个"
        store.x("UPDATE scan_runs SET finished=?, scanned=?, changed=?, note=? WHERE id=?",
                finished, scanned, changed, note, run_id)
        return {"discovered": discovered, "scanned": scanned, "changed": changed,
                "failed": failed, "total": len(rows), "note": note}

    def apply_content(self, c, slots) -> bool:
        """把一个容器的内容写进库，返回内容是否变化。"""
        store = self.store
        mode = self.cfg.get("scan.stock_mode", "main")
        totals: dict[str, int] = {}
        for s in slots:
            totals[s.item_id] = totals.get(s.item_id, 0) + s.count
        top = max(totals.items(), key=lambda kv: kv[1])[0] if totals else ""
        src = ";".join(f"{s.slot}:{s.item_id}:{s.count}" for s in sorted(slots, key=lambda s: s.slot))
        sig = hashlib.md5(src.encode("utf-8")).hexdigest()[:12]
        misc = 0
        if mode == "main":
            misc = sum(v for k, v in totals.items() if k != top)
        rows = []
        for s in slots:
            is_misc = 1 if (mode == "main" and s.item_id != top) else 0
            rows.append((c["id"], s.slot, s.item_id, s.count, is_misc))
        store.x("DELETE FROM container_items WHERE container_id=?", c["id"])
        if rows:
            store.many("INSERT OR REPLACE INTO container_items(container_id, slot, item_id, count, is_misc) "
                       "VALUES(?,?,?,?,?)", rows)
        now = time.time()
        store.x("UPDATE containers SET signature=?, top_item=?, misc_count=?, scanned_at=?, updated_at=? WHERE id=?",
                sig, top, misc, now, now, c["id"])
        return sig != c["signature"]

    def content_text(self, cid: int) -> str:
        rows = self.store.q(
            "SELECT ci.item_id, SUM(ci.count) AS qty, MAX(ci.is_misc) AS misc_all "
            "FROM container_items ci WHERE ci.container_id=? GROUP BY ci.item_id ORDER BY qty DESC", cid)
        if not rows:
            return "空"
        parts = []
        for r in rows[:4]:
            tag = "" if not r["misc_all"] else "(杂物)"
            parts.append(f"{self.app.catalog.zh(r['item_id'])}{tag}×{int(r['qty'])}")
        if len(rows) > 4:
            parts.append(f"…共{len(rows)}种")
        return "、".join(parts)

    # --- 状态管理 -------------------------------------------------------
    def confirm(self, ids: list[int] | None = None) -> int:
        now = time.time()
        if not ids:
            # “confirm all” 只确认主范围内的候选；边界候选要按编号逐个确认
            return self.store.xr(
                "UPDATE containers SET status='confirmed', updated_at=? WHERE status IN ('candidate','pending')", now)
        n = 0
        for cid in ids:
            n += self.store.xr("UPDATE containers SET status='confirmed', updated_at=? WHERE id=?", now, cid)
        return n

    def mark(self, cid: int, status: str) -> bool:
        if status not in ALLOWED_STATUS:
            return False
        return self.store.xr("UPDATE containers SET status=?, updated_at=? WHERE id=?",
                             status, time.time(), cid) > 0

    def add_manual(self, x: int, y: int, z: int, kind: str = "chest", region: str = "",
                   status: str = "confirmed") -> int:
        now = time.time()
        row = self.store.q1("SELECT id FROM containers WHERE x=? AND y=? AND z=? AND dim='overworld'", x, y, z)
        if row:
            self.store.x("UPDATE containers SET status=?, source='manual', updated_at=? WHERE id=?",
                         status, now, row["id"])
            return int(row["id"])
        return self.store.x(
            "INSERT INTO containers(x,y,z,kind,status,source,region,created_at,updated_at) "
            "VALUES(?,?,?,?,?,'manual',?,?,?)", x, y, z, kind, status, region, now, now)

    def listing(self, statuses=("candidate", "boundary", "pending", "lost_found")) -> str:
        ph = ",".join("?" for _ in statuses)
        rows = self.store.q(
            f"SELECT * FROM containers WHERE status IN ({ph}) ORDER BY id", *statuses)
        if not rows:
            return "没有待确认的容器。"
        lines = [f"待处理容器 {len(rows)} 个："]
        for c in rows:
            lines.append(f"#{c['id']} ({c['x']},{c['y']},{c['z']}) {c['kind']} [{STATUS_TEXT.get(c['status'], c['status'])}] "
                         f"{self.content_text(c['id'])}")
        return "\n".join(lines)

    def all_listing(self, limit: int = 40) -> str:
        rows = self.store.q("SELECT * FROM containers ORDER BY id LIMIT ?", limit)
        total = self.store.scalar("SELECT COUNT(*) FROM containers") or 0
        if not rows:
            return "还没有任何容器，先跑一次 scan。"
        lines = [f"共 {total} 个容器（显示前 {len(rows)} 个）："]
        for c in rows:
            lines.append(f"#{c['id']} ({c['x']},{c['y']},{c['z']}) {c['kind']} "
                         f"[{STATUS_TEXT.get(c['status'], c['status'])}] {self.content_text(c['id'])}")
        return "\n".join(lines)

    # --- 库存 -----------------------------------------------------------
    def stock(self) -> dict[str, int]:
        mode = self.cfg.get("scan.stock_mode", "main")
        rows = self.store.q(
            "SELECT ci.item_id AS id, SUM(ci.count) AS qty FROM container_items ci "
            "JOIN containers c ON c.id = ci.container_id "
            "WHERE c.status='confirmed' AND (ci.is_misc=0 OR ?='all') GROUP BY ci.item_id", mode)
        return {r["id"]: int(r["qty"]) for r in rows}

    def reserved(self) -> dict[str, int]:
        rows = self.store.q(
            "SELECT item_id, SUM(qty - filled) AS q FROM orders WHERE status IN ('queued','delivering') "
            "GROUP BY item_id")
        return {r["item_id"]: int(r["q"]) for r in rows}

    def available(self) -> dict[str, int]:
        stock = self.stock()
        res = self.reserved()
        out = {}
        for k, v in stock.items():
            out[k] = max(0, v - res.get(k, 0))
        for k, v in res.items():
            if k not in out:
                out[k] = 0
        return out

    # --- 取货 -----------------------------------------------------------
    def pick_plan(self, item_id: str, qty: int) -> list[dict]:
        mode = self.cfg.get("scan.stock_mode", "main")
        rows = self.store.q(
            "SELECT c.id AS cid, c.x, c.y, c.z, ci.slot, ci.count FROM container_items ci "
            "JOIN containers c ON c.id = ci.container_id "
            "WHERE c.status='confirmed' AND ci.item_id=? AND (ci.is_misc=0 OR ?='all') "
            "ORDER BY c.id, ci.slot", item_id, mode)
        plan, need = [], qty
        for r in rows:
            if need <= 0:
                break
            take = min(int(r["count"]), need)
            if take <= 0:
                continue
            plan.append({"cid": int(r["cid"]), "x": r["x"], "y": r["y"], "z": r["z"],
                         "slot": int(r["slot"]), "count": take})
            need -= take
        return plan

    def deduct(self, cid: int, item_id: str, n: int) -> int:
        rows = self.store.q(
            "SELECT slot, count FROM container_items WHERE container_id=? AND item_id=? ORDER BY slot", cid, item_id)
        done = 0
        for r in rows:
            if n <= 0:
                break
            take = min(int(r["count"]), n)
            left = int(r["count"]) - take
            if left <= 0:
                self.store.x("DELETE FROM container_items WHERE container_id=? AND slot=?", cid, r["slot"])
            else:
                self.store.xr("UPDATE container_items SET count=? WHERE container_id=? AND slot=?",
                              left, cid, r["slot"])
            n -= take
            done += take
        return done

    def credit(self, cid: int, item_id: str, n: int) -> int:
        """往箱子里塞回 n 个，返回没塞进去的数量。"""
        stack = self.app.catalog.stack(item_id)
        rows = self.store.q(
            "SELECT slot, count FROM container_items WHERE container_id=? AND item_id=? ORDER BY slot", cid, item_id)
        used = {int(r["slot"]) for r in rows}
        for r in rows:
            if n <= 0:
                break
            space = stack - int(r["count"])
            if space <= 0:
                continue
            add = min(space, n)
            self.store.xr("UPDATE container_items SET count=count+? WHERE container_id=? AND slot=?",
                          add, cid, r["slot"])
            n -= add
        if n > 0:
            for slot in range(54):
                if slot in used or n <= 0:
                    continue
                add = min(stack, n)
                self.store.x(
                    "INSERT OR REPLACE INTO container_items(container_id, slot, item_id, count, is_misc) "
                    "VALUES(?,?,?,?,0)", cid, slot, item_id, add)
                n -= add
        return max(0, n)

    def container(self, cid: int):
        return self.store.q1("SELECT * FROM containers WHERE id=?", cid)

    # --- 每日统计 -------------------------------------------------------
    def refresh_daily_stats(self, day: str | None = None) -> None:
        day = day or today()
        mode = self.cfg.get("scan.stock_mode", "main")
        stock = self.stock()
        rows = self.store.q(
            "SELECT ci.item_id AS item_id, c.id AS cid, "
            "SUM(CASE WHEN ci.count >= COALESCE(i.stack, 64) THEN 1 ELSE 0 END) AS full_stacks "
            "FROM container_items ci JOIN containers c ON c.id = ci.container_id "
            "LEFT JOIN items i ON i.id = ci.item_id "
            "WHERE c.status='confirmed' AND (ci.is_misc=0 OR ?='all') GROUP BY ci.item_id, c.id", mode)
        containers: dict[str, int] = {}
        fulls: dict[str, int] = {}
        for r in rows:
            iid = r["item_id"]
            containers[iid] = containers.get(iid, 0) + 1
            if int(r["full_stacks"] or 0) >= 27:
                fulls[iid] = fulls.get(iid, 0) + 1
        self.store.x("DELETE FROM daily_stats WHERE day=?", day)
        ids = set(stock) | set(containers)
        self.store.many(
            "INSERT INTO daily_stats(day, item_id, qty, containers, full_containers) VALUES(?,?,?,?,?)",
            [(day, iid, stock.get(iid, 0), containers.get(iid, 0), fulls.get(iid, 0)) for iid in ids])
