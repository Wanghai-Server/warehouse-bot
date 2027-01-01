"""报表：日报 / 月报 / 年报，以及按月归档、按年清理。"""
from __future__ import annotations

import csv
import datetime
import time
from pathlib import Path

from .util import today


def _write_csv(path: Path, header: list[str], rows: list[list]):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    return path


class Reports:
    def __init__(self, app):
        self.app = app
        self.store = app.store
        self.cfg = app.cfg
        base = app.cfg.abspath(app.cfg.get("report.dir", "reports"))
        self.base = Path(base)
        self.daily_dir = self.base / "daily"
        self.monthly_dir = self.base / "monthly"
        self.yearly_dir = self.base / "yearly"
        self.low = int(app.cfg.get("report.low_threshold", 64))

    # --- 日报 -----------------------------------------------------------
    def generate_daily(self, day: str | None = None) -> tuple[Path, Path]:
        day = day or today()
        self.warehouse_csv(day)
        self.usage_csv(day)
        return (self.daily_dir / f"warehouse-{day}.csv", self.daily_dir / f"usage-{day}.csv")

    def warehouse_csv(self, day: str) -> Path:
        rows = self.store.q(
            "SELECT ds.item_id, ds.qty, ds.containers, ds.full_containers FROM daily_stats ds "
            "WHERE ds.day=? ORDER BY ds.qty DESC", day)
        out = []
        for r in rows:
            qty = int(r["qty"])
            state = "缺货" if qty <= 0 else ("偏少" if qty < self.low else "正常")
            out.append([r["item_id"], self.app.catalog.zh(r["item_id"]), qty,
                        int(r["containers"]), int(r["full_containers"]), state])
        return _write_csv(self.daily_dir / f"warehouse-{day}.csv",
                          ["物品ID", "物品名称", "库存总数", "存放箱数", "满箱数", "状态"], out)

    def usage_csv(self, day: str) -> Path:
        rows = self.store.q(
            "SELECT ts, player, item_id, qty, action, order_id FROM usage_log WHERE day=? ORDER BY ts", day)
        out = []
        for r in rows:
            out.append([time.strftime("%H:%M:%S", time.localtime(r["ts"])), r["player"],
                        r["item_id"], self.app.catalog.zh(r["item_id"]), int(r["qty"]),
                        "取走" if r["action"] == "take" else "退回", int(r["order_id"])])
        return _write_csv(self.daily_dir / f"usage-{day}.csv",
                          ["时间", "玩家", "物品ID", "物品名称", "数量", "类型", "订单号"], out)

    # --- 月报 -----------------------------------------------------------
    def monthly(self, year: int, month: int) -> list[Path]:
        ym = f"{year:04d}-{month:02d}"
        first = self.store.q(
            "SELECT item_id, qty FROM daily_stats ds WHERE day=(SELECT MIN(day) FROM daily_stats "
            "WHERE substr(day,1,7)=?) AND substr(day,1,7)=?", ym, ym)
        last = self.store.q(
            "SELECT item_id, qty FROM daily_stats ds WHERE day=(SELECT MAX(day) FROM daily_stats "
            "WHERE substr(day,1,7)=?) AND substr(day,1,7)=?", ym, ym)
        first_map = {r["item_id"]: int(r["qty"]) for r in first}
        last_map = {r["item_id"]: int(r["qty"]) for r in last}
        taken = {r["item_id"]: int(r["q"]) for r in self.store.q(
            "SELECT item_id, SUM(qty) AS q FROM usage_log WHERE substr(day,1,7)=? AND action='take' "
            "GROUP BY item_id", ym)}
        back = {r["item_id"]: int(r["q"]) for r in self.store.q(
            "SELECT item_id, SUM(qty) AS q FROM usage_log WHERE substr(day,1,7)=? AND action='return' "
            "GROUP BY item_id", ym)}
        ids = sorted(set(first_map) | set(last_map) | set(taken) | set(back))
        rows = []
        for iid in ids:
            a, b = first_map.get(iid, 0), last_map.get(iid, 0)
            rows.append([iid, self.app.catalog.zh(iid), a, b, b - a, taken.get(iid, 0), back.get(iid, 0)])
        p1 = _write_csv(self.monthly_dir / f"warehouse-{ym}.csv",
                        ["物品ID", "物品名称", "月初库存", "月末库存", "库存变化", "当月取用", "当月退回"], rows)
        prow = []
        for r in self.store.q(
                "SELECT player, item_id, SUM(qty) AS q FROM usage_log WHERE substr(day,1,7)=? AND action='take' "
                "GROUP BY player, item_id ORDER BY q DESC", ym):
            prow.append([r["player"], r["item_id"], self.app.catalog.zh(r["item_id"]), int(r["q"])])
        p2 = _write_csv(self.monthly_dir / f"usage-{ym}.csv",
                        ["玩家", "物品ID", "物品名称", "取用数量"], prow)
        return [p1, p2]

    # --- 年报 -----------------------------------------------------------
    def yearly(self, year: int) -> list[Path]:
        y = str(year)
        months = [r["m"] for r in self.store.q(
            "SELECT DISTINCT substr(day,1,7) AS m FROM daily_stats WHERE substr(day,1,4)=? ORDER BY m", y)]
        months += [r["m"] for r in self.store.q(
            "SELECT DISTINCT substr(day,1,7) AS m FROM usage_log WHERE substr(day,1,4)=? ORDER BY m", y)]
        months = sorted(set(months))
        summary = []
        for m in months:
            stock_end = self.store.scalar(
                "SELECT COALESCE(SUM(qty),0) FROM daily_stats WHERE day=(SELECT MAX(day) FROM daily_stats "
                "WHERE substr(day,1,7)=?) AND substr(day,1,7)=?", m, m) or 0
            taken = self.store.scalar(
                "SELECT COALESCE(SUM(qty),0) FROM usage_log WHERE substr(day,1,7)=? AND action='take'", m) or 0
            players = self.store.scalar(
                "SELECT COUNT(DISTINCT player) FROM usage_log WHERE substr(day,1,7)=? AND action='take'", m) or 0
            summary.append([m, stock_end, taken, players])
        p1 = _write_csv(self.yearly_dir / f"summary-{year}.csv",
                        ["月份", "月末库存合计", "当月取用合计", "取用玩家数"], summary)
        rows = []
        for r in self.store.q(
                "SELECT substr(day,1,7) AS m, item_id, SUM(qty) AS q FROM usage_log "
                "WHERE substr(day,1,4)=? AND action='take' GROUP BY m, item_id ORDER BY m, q DESC", y):
            rows.append([r["m"], r["item_id"], self.app.catalog.zh(r["item_id"]), int(r["q"])])
        p2 = _write_csv(self.yearly_dir / f"usage-{year}.csv",
                        ["月份", "物品ID", "物品名称", "取用数量"], rows)
        return [p1, p2]

    # --- 归档与清理 -----------------------------------------------------
    def rollup(self, now: float | None = None) -> list[Path]:
        """删掉超过保留期的日报（对应月报先生成好）；1 月时生成上一年年报并清掉该年月报。"""
        now = now or time.time()
        d = datetime.date.fromtimestamp(now)
        keep = int(self.cfg.get("report.daily_keep_days", 31))
        cutoff = d - datetime.timedelta(days=keep)
        made: list[Path] = []

        if self.daily_dir.exists():
            for f in sorted(self.daily_dir.glob("*.csv")):
                day = f.stem.split("-", 1)[-1]  # warehouse-2027-01-01
                try:
                    fd = datetime.date.fromisoformat(day)
                except Exception:
                    continue
                if fd < cutoff:
                    ym = day[:7]
                    target = self.monthly_dir / f"warehouse-{ym}.csv"
                    if not target.exists():
                        made += self.monthly(int(ym[:4]), int(ym[5:7]))
                    f.unlink(missing_ok=True)

        # 补生成所有过去月份的月报
        for r in self.store.q("SELECT DISTINCT substr(day,1,7) AS m FROM daily_stats"):
            ym = r["m"]
            if ym and ym < d.strftime("%Y-%m") and not (self.monthly_dir / f"warehouse-{ym}.csv").exists():
                made += self.monthly(int(ym[:4]), int(ym[5:7]))

        # 年初整理上一年
        if d.month == 1:
            ly = d.year - 1
            if not (self.yearly_dir / f"summary-{ly}.csv").exists():
                made += self.yearly(ly)
            if self.monthly_dir.exists():
                for f in self.monthly_dir.glob(f"*-{ly}-*.csv"):
                    f.unlink(missing_ok=True)
        return made
