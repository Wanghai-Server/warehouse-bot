"""后台指令（控制台 / 控制端口 / 管理员聊天）。"""
from __future__ import annotations

import asyncio
import time

from . import nlu
from .util import fmt_ts, now_hhmm

ROLES = {"super": "最高管理员", "chief": "总管", "admin": "管理员", "player": "玩家"}
ADMIN_ROLES = ("super", "chief", "admin")

STATUS_WORDS = {
    "候选": "candidate", "边界候选": "boundary", "待确认": "pending", "确认": "confirmed",
    "正式": "confirmed", "失物招领": "lost_found", "忽略": "ignored", "不可用": "unusable",
}

HELP = """后台指令：
  status                     看整体状态
  scan [区域名]              立刻扫描一次
  report                     重新生成今天的日报
  rollup                     归档：删过期日报、补月报、年初出年报
  containers [状态]          列出容器（状态：confirmed/candidate/boundary/lost_found…）
  confirm all | confirm 1 2  把候选容器批量确认为正式仓库
  mark 3 lost_found          改容器状态（confirmed/pending/lost_found/ignored）
  add 100 64 120 [kind]      手动登记一个箱子（直接算正式仓库）
  stock [物品名]             看库存
  admin add 名字 [super|chief|admin]
  admin del 名字
  users                      看管理员名单
  limit 玩家 物品|* 数量      设置每日限额；limits 看全部
  reconnect                  立刻重连
  stop                       停止程序（网页/终端退出）"""


class Commands:
    def __init__(self, app):
        self.app = app
        self.store = app.store
        self.cfg = app.cfg

    # --- 权限 -----------------------------------------------------------
    def role(self, name: str) -> str:
        r = self.store.q1("SELECT role FROM users WHERE name=?", name)
        return r["role"] if r else "player"

    def is_admin(self, name: str) -> bool:
        return self.role(name) in ADMIN_ROLES

    def is_super(self, name: str) -> bool:
        return self.role(name) == "super"

    def add_user(self, name: str, role: str, by: str = "") -> None:
        self.store.x(
            "INSERT INTO users(name, role, added_by, added_at) VALUES(?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET role=excluded.role", name, role, by, time.time())

    def del_user(self, name: str) -> int:
        return self.store.xr("DELETE FROM users WHERE name=?", name)

    def has_super(self) -> bool:
        return (self.store.scalar("SELECT COUNT(*) FROM users WHERE role='super'") or 0) > 0

    def ensure_bootstrap(self):
        """首次启动：强制要求一个最高管理员（配置里写或后台加）。"""
        su = (self.cfg.get("bootstrap.super_admin") or "").strip()
        chief = (self.cfg.get("bootstrap.chief") or "").strip()
        if su and not self.has_super():
            self.add_user(su, "super", "config")
        if chief:
            self.add_user(chief, "chief", "config")
        if not self.has_super():
            self.app.log("!! 还没有最高管理员：请在后台执行  admin add 你的游戏名 super")
            return False
        return True

    # --- 后台指令 -------------------------------------------------------
    async def handle_console(self, line: str) -> str:
        line = line.strip()
        if not line:
            return ""
        parts = line.split()
        cmd, args = parts[0].lower(), parts[1:]
        try:
            if cmd in ("help", "?", "菜单"):
                return HELP
            if cmd == "status":
                return self.status_text()
            if cmd == "scan":
                region = args[0] if args else None
                res = await self.app.wh.scan("manual", region)
                return f"扫描完成：{res['note']}"
            if cmd == "report":
                p1, p2 = self.app.reports.generate_daily()
                return f"日报已生成：{p1.name}、{p2.name}"
            if cmd == "rollup":
                made = self.app.reports.rollup()
                return "归档完成，新生成：" + (", ".join(p.name for p in made) if made else "无")
            if cmd == "containers":
                st = args[0] if args else None
                return self.app.wh.all_listing() if not st else self.app.wh.listing((st,))
            if cmd == "confirm":
                if not args or args[0] in ("all", "全部"):
                    n = self.app.wh.confirm(None)
                else:
                    ids = [int(a.lstrip("#")) for a in args if a.lstrip("#").isdigit()]
                    n = self.app.wh.confirm(ids)
                await self._after_warehouse_change()
                return f"已确认 {n} 个容器为正式仓库。"
            if cmd == "mark":
                if len(args) < 2:
                    return "用法：mark <id> <状态>"
                ok = self.app.wh.mark(int(args[0].lstrip("#")), args[1])
                await self._after_warehouse_change()
                return "已修改。" if ok else "状态不对或 id 不存在。"
            if cmd == "add":
                if len(args) < 3:
                    return "用法：add <x> <y> <z> [kind]"
                kind = args[3] if len(args) > 3 else "chest"
                cid = self.app.wh.add_manual(int(args[0]), int(args[1]), int(args[2]), kind)
                await self._after_warehouse_change()
                return f"已登记容器 #{cid}（正式仓库），下次扫描会读内容。"
            if cmd == "stock":
                return self.stock_text(" ".join(args))
            if cmd == "admin":
                return self.admin_cmd(args, "console")
            if cmd == "users":
                rows = self.store.q("SELECT name, role FROM users ORDER BY role, name")
                if not rows:
                    return "还没有管理员。"
                return "\n".join(f"{r['name']}：{ROLES.get(r['role'], r['role'])}" for r in rows)
            if cmd == "limit":
                if len(args) < 3:
                    return "用法：limit <玩家> <物品|*> <数量>"
                iid = args[1]
                if iid != "*":
                    m = self.app.catalog.resolve(iid)
                    iid = m[0].item_id if m else iid
                self.store.x("INSERT INTO limits(player,item_id,max_qty) VALUES(?,?,?) "
                             "ON CONFLICT(player,item_id) DO UPDATE SET max_qty=excluded.max_qty",
                             args[0], iid, int(args[2]))
                return f"已设置：{args[0]} 的 {iid} 每天最多 {args[2]} 个。"
            if cmd == "limits":
                rows = self.store.q("SELECT * FROM limits ORDER BY player")
                return "\n".join(f"{r['player']} {r['item_id']} {r['max_qty']}" for r in rows) or "没有限额。"
            if cmd == "reconnect":
                b = self.app.bridge
                if hasattr(b, "rcon"):
                    await asyncio.to_thread(b.rcon.connect)
                    return "已重连。"
                return "当前是模拟桥，不需要重连。"
            if cmd == "stop":
                self.app.request_stop()
                return "正在停止…"
            return f"不认识的指令：{cmd}，敲 help 看列表。"
        except Exception as e:
            return f"执行失败：{e}"

    async def _after_warehouse_change(self):
        self.app.wh.refresh_daily_stats()
        try:
            self.app.reports.generate_daily()
        except Exception:
            pass

    def admin_cmd(self, args, by: str) -> str:
        if not args:
            return "用法：admin add 名字 [super|chief|admin] / admin del 名字"
        if args[0] == "add" and len(args) >= 2:
            role = args[2] if len(args) > 2 and args[2] in ROLES else "admin"
            if role == "super" and by != "console" and not self.is_super(by):
                return "只有最高管理员能再加最高管理员。"
            self.add_user(args[1], role, by)
            return f"已添加 {args[1]}：{ROLES[role]}"
        if args[0] == "del" and len(args) >= 2:
            if by != "console" and not self.is_super(by):
                return "只有最高管理员能删除管理员。"
            n = self.del_user(args[1])
            return "已删除。" if n else "没这个人。"
        return "用法：admin add 名字 [角色] / admin del 名字"

    # --- 管理员聊天 -----------------------------------------------------
    async def try_chat_admin(self, player: str, text: str) -> bool:
        """返回 True 表示这句已经被当成管理指令处理掉了。"""
        if not self.is_admin(player):
            return False
        t = text.strip()
        if t.startswith("让我") or t in ("菜单", "帮助"):
            return False
        # 中文指令
        if t in ("状态", "status"):
            await self.app.orders.reply(player, self.status_text())
            return True
        if t in ("名单", "管理员名单"):
            await self.app.orders.reply(player, await self.handle_console("users"))
            return True
        if t.startswith("扫描"):
            region = t[2:].strip() or None
            res = await self.app.wh.scan("manual", region)
            await self.app.orders.reply(player, f"扫描完成：{res['note']}")
            return True
        if t.startswith("确认"):
            arg = t[2:].strip()
            if not arg or arg in ("全部", "all"):
                n = self.app.wh.confirm(None)
            else:
                ids = [int(x) for x in arg.replace("，", " ").replace(",", " ").split() if x.lstrip("#").isdigit()]
                n = self.app.wh.confirm(ids)
            await self._after_warehouse_change()
            await self.app.orders.reply(player, f"已确认 {n} 个容器为正式仓库。")
            return True
        if t.startswith("忽略") or t.startswith("标记"):
            if t.startswith("忽略"):
                args = [t[2:].strip(), "ignored"]
            else:
                args = t[2:].split()
            cid = args[0].lstrip("#") if args and args[0] else ""
            if not cid.isdigit():
                await self.app.orders.reply(player, "用法：标记 <id> 正式|待确认|失物招领|忽略")
                return True
            word = args[1] if len(args) > 1 else "ignored"
            st = STATUS_WORDS.get(word, word if word in STATUS_WORDS.values() else "ignored")
            ok = self.app.wh.mark(int(cid), st)
            await self._after_warehouse_change()
            await self.app.orders.reply(player, "已标记。" if ok else "id 不存在。")
            return True
        if t.startswith("时间"):
            times = t[2:].strip().replace("，", " ").replace(",", " ").split()
            times = [x for x in times if ":" in x]
            if not times:
                await self.app.orders.reply(player, "用法：时间 07:00 09:30 12:00")
                return True
            self.cfg.set("scan.times", times)
            self.store.kv_set("scan.times", " ".join(times))
            await self.app.orders.reply(player, "扫描时间已改为：" + "、".join(times))
            return True
        if t.startswith("管理员"):
            args = t[3:].split()
            if len(args) >= 2 and args[0] in ("加", "添加"):
                role = args[2] if len(args) > 2 and args[2] in ("super", "chief", "admin") else "admin"
                await self.app.orders.reply(player, self.admin_cmd(["add", args[1], role], player))
                return True
            if len(args) >= 2 and args[0] in ("删", "删除"):
                await self.app.orders.reply(player, self.admin_cmd(["del", args[1]], player))
                return True
            await self.app.orders.reply(player, "用法：管理员 加/删 名字 [super|chief|admin]")
            return True
        return False

    # --- 文本输出 -------------------------------------------------------
    def status_text(self) -> str:
        total = self.store.scalar("SELECT COUNT(*) FROM containers") or 0
        confirmed = self.store.scalar("SELECT COUNT(*) FROM containers WHERE status='confirmed'") or 0
        cand = self.store.scalar(
            "SELECT COUNT(*) FROM containers WHERE status IN ('candidate','boundary','pending')") or 0
        last = self.store.q1("SELECT * FROM scan_runs ORDER BY id DESC LIMIT 1")
        stock = self.app.wh.stock()
        queued = self.store.scalar("SELECT COUNT(*) FROM orders WHERE status IN ('queued','delivering')") or 0
        lines = [
            f"容器：共 {total} 个，正式 {confirmed}，待确认 {cand}",
            f"库存物品种类：{len(stock)}，总数 {sum(stock.values())}",
            f"进行中订单：{queued}",
            f"每天扫描时间：{'、'.join(self.app.scan_times())}",
        ]
        if last:
            lines.append(f"上次扫描：{fmt_ts(last['finished'] or last['started'])}（{last['trigger']}）{last['note']}")
        lines.append(f"桥接：{self.app.bridge.name}，支持找箱：{self.app.bridge.supports_discovery}，"
                     f"支持取货：{self.app.bridge.supports_pick}")
        return "\n".join(lines)

    def stock_text(self, phrase: str = "") -> str:
        stock = self.app.wh.stock()
        if not phrase.strip():
            if not stock:
                return "库存是空的（还没确认任何正式容器？先 confirm all 再 scan）。"
            rows = sorted(stock.items(), key=lambda kv: -kv[1])
            return "\n".join(f"{self.app.catalog.zh(k)}：{v}" for k, v in rows[:40])
        m = self.app.catalog.resolve(phrase, stock)
        if not m:
            return f"没找到「{phrase}」。"
        best = self.app.catalog.best(m) or m[0]
        return self.app.orders.stock_text(best.item_id)
