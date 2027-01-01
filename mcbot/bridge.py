"""游戏桥接层：统一接口 + 三种实现（模拟 / RCON+日志 / RCON+Node Agent）。"""
from __future__ import annotations

import asyncio
import json
import re
import socket
import struct
import threading
import time
from dataclasses import dataclass
from pathlib import Path


class BridgeError(Exception):
    pass


class NotSupported(BridgeError):
    pass


@dataclass
class SlotItem:
    slot: int
    item_id: str
    count: int


@dataclass
class Located:
    x: int
    y: int
    z: int
    kind: str = "chest"


class Bridge:
    name = "base"
    supports_discovery = False
    supports_pick = False

    def __init__(self):
        self.chat_callback = None  # async def cb(player, text)

    async def start(self):
        pass

    async def stop(self):
        pass

    async def say(self, text: str):
        raise NotImplementedError

    async def command(self, cmd: str) -> str:
        raise NotImplementedError

    async def online_players(self) -> list[str]:
        raise NotImplementedError

    async def is_online(self, player: str) -> bool:
        try:
            return player in await self.online_players()
        except Exception:
            return False

    async def read_container(self, x: int, y: int, z: int) -> list[SlotItem]:
        raise NotSupported("读箱子")

    async def locate_containers(self, mn, mx) -> list[Located]:
        raise NotSupported("找箱子")

    async def withdraw(self, x, y, z, item_id: str, count: int) -> int:
        raise NotSupported("从箱子取货")

    async def deposit(self, x, y, z, item_id: str, count: int) -> int:
        raise NotSupported("把货放回箱子")

    async def spawn_fake(self, name: str, x: int, y: int, z: int):
        raise NotSupported("召唤假人")

    async def teleport_fake(self, name: str, player: str):
        raise NotSupported("传送假人")

    async def give_fake(self, name: str, slot: int, item_id: str, count: int):
        raise NotSupported("给假人物品")

    async def inspect_fake(self, name: str) -> dict[str, int]:
        raise NotSupported("查看假人背包")

    async def clear_fake(self, name: str, item_id: str, count: int) -> int:
        raise NotSupported("收回假人物品")

    async def kill_fake(self, name: str):
        raise NotSupported("移除假人")

    async def give_to_bot(self, item_id: str, count: int):
        """把东西塞进主账号背包（回收剩余时用）。"""
        raise NotSupported("给主账号物品")

    async def give_player(self, player: str, item_id: str, count: int) -> int:
        """把物品直接放进玩家背包（发货）。"""
        raise NotSupported("给玩家发货")

    async def player_pos(self, player: str):
        """返回玩家坐标 (x, y, z)，查不到返回 None。"""
        return None

    # 供子类调用
    async def _emit_chat(self, player: str, text: str):
        if self.chat_callback:
            await self.chat_callback(player, text)


# ---------------------------------------------------------------------------
# NBT 文本解析（data get 的输出）
# ---------------------------------------------------------------------------
def parse_items_nbt(text: str) -> list[SlotItem]:
    """解析 data get block/entity 输出（1.21 的 NBT 文本，字段可能是 Count 或 count）。"""
    if not text:
        return []
    start = -1
    for k in ("Items: [", "Inventory: ["):
        if k in text:
            start = text.index(k) + len(k) - 1
            break
    if start < 0:
        m = re.search(r"(?:entity data|block data): \[", text)
        if not m:
            return []
        start = text.index("[", m.start())
    depth = 0
    end = -1
    for i in range(start, len(text)):
        ch = text[i]
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                end = i
                break
    if end < 0:
        return []
    body = text[start + 1:end]
    entries = []
    depth = 0
    cur = []
    for ch in body:
        if ch == "{":
            depth += 1
            if depth == 1:
                cur = []
                continue
        elif ch == "}":
            depth -= 1
            if depth == 0:
                entries.append("".join(cur))
                continue
        if depth >= 1:
            cur.append(ch)
    out: list[SlotItem] = []
    for e in entries:
        m_slot = re.search(r"Slot:\s*(-?\d+)b?", e)
        m_count = re.search(r"(?:Count|count):\s*(\d+)b?", e)
        m_id = re.search(r'id:\s*"([^"]+)"', e)
        if not (m_count and m_id):
            continue
        out.append(SlotItem(int(m_slot.group(1)) if m_slot else len(out),
                            m_id.group(1), int(m_count.group(1))))
    return out


def parse_players_list(text: str) -> list[str]:
    if not text:
        return []
    if "online:" in text:
        tail = text.split("online:", 1)[1].strip()
        if not tail:
            return []
        return [p.strip() for p in tail.split(",") if p.strip()]
    return []


# ---------------------------------------------------------------------------
# RCON
# ---------------------------------------------------------------------------
class RconClient:
    def __init__(self, host: str, port: int, password: str, timeout: float = 8.0):
        self.host = host
        self.port = port
        self.password = password
        self.timeout = timeout
        self.sock: socket.socket | None = None
        self.rid = 1
        self.lock = threading.Lock()

    def _recv(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise BridgeError("RCON 连接断开")
            buf += chunk
        return buf

    def _send(self, rid: int, ptype: int, body: str) -> tuple[int, str]:
        data = body.encode("utf-8") + b"\x00\x00"
        payload = struct.pack("<ii", rid, ptype) + data
        self.sock.sendall(struct.pack("<i", len(payload)) + payload)
        raw_len = self._recv(4)
        (length,) = struct.unpack("<i", raw_len)
        if length <= 0 or length > 1 << 22:
            raise BridgeError("RCON 返回长度异常")
        payload = self._recv(length)
        rid2 = struct.unpack("<i", payload[:4])[0]
        body2 = payload[8:-2].decode("utf-8", "replace")
        return rid2, body2

    def connect(self):
        self.close()
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.settimeout(self.timeout)
        self.sock = sock
        _, resp = self._send(1, 3, self.password)  # auth
        if _ == -1 or resp == "":
            # 密码错误时服务端返回 -1
            if _ == -1:
                raise BridgeError("RCON 密码错误")
        return self

    def command(self, cmd: str) -> str:
        with self.lock:
            if not self.sock:
                self.connect()
            try:
                _, resp = self._send(self.rid, 2, cmd)
                self.rid += 1
                return re.sub(r"§.", "", resp).strip()
            except Exception:
                self.close()
                raise

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None


class LogTail(threading.Thread):
    """跟踪 latest.log，把 <玩家> 消息 回调给主循环。"""

    LINE = re.compile(r"\[[^\]]+\] \[[^\]]*\]: (?:\[[^\]]+\] )?<([^>]+)> (.*)$")

    def __init__(self, path: str, loop: asyncio.AbstractEventLoop, bridge: "RconBridge"):
        super().__init__(daemon=True, name="log-tail")
        self.path = Path(path)
        self.loop = loop
        self.bridge = bridge
        self.pos = 0
        self.stop_flag = False

    def run(self):
        try:
            if self.path.exists():
                self.pos = self.path.stat().st_size - 4096
                if self.pos < 0:
                    self.pos = 0
        except Exception:
            self.pos = 0
        while not self.stop_flag:
            try:
                if self.path.exists():
                    size = self.path.stat().st_size
                    if size < self.pos:  # 日志被轮转
                        self.pos = 0
                    if size > self.pos:
                        with self.path.open("rb") as f:
                            f.seek(self.pos)
                            chunk = f.read(size - self.pos)
                            self.pos = size
                        for line in chunk.decode("utf-8", "replace").splitlines():
                            m = self.LINE.match(line)
                            if m:
                                player, text = m.group(1), m.group(2).strip()
                                asyncio.run_coroutine_threadsafe(
                                    self.bridge._emit_chat(player, text), self.loop)
            except Exception:
                pass
            time.sleep(0.5)


class RconBridge(Bridge):
    name = "rcon"
    supports_discovery = False
    supports_pick = True      # 取货/放回走 /item replace 指令，不需要开箱界面

    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg
        s = cfg.data["server"]
        self.rcon = RconClient(s["host"], int(s["rcon_port"]), s["rcon_password"])
        self.tpl = dict(cfg.data["commands"])
        self.log_path = s.get("log_path") or ""
        self._tail: LogTail | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    async def start(self):
        self._loop = asyncio.get_running_loop()
        await asyncio.to_thread(self.rcon.connect)
        if self.log_path and self.cfg.get("server.chat_source", "log") == "log":
            if Path(self.log_path).exists():
                self._tail = LogTail(self.log_path, self._loop, self)
                self._tail.start()

    async def stop(self):
        if self._tail:
            self._tail.stop_flag = True
        self.rcon.close()

    async def say(self, text: str):
        await asyncio.to_thread(self.rcon.command, "tellraw @a " + json.dumps(text, ensure_ascii=False))

    async def command(self, cmd: str) -> str:
        return await asyncio.to_thread(self.rcon.command, cmd)

    async def online_players(self) -> list[str]:
        # 用 data get 不行，改成 list 命令
        return parse_players_list(await self.command("list"))

    async def read_container(self, x: int, y: int, z: int) -> list[SlotItem]:
        out = await self.command(f"data get block {x} {y} {z}")
        return parse_items_nbt(out)

    # --- 取货 / 放回（纯指令，不走开箱界面） ----------------------------
    async def withdraw(self, x, y, z, item_id, count):
        items = await self.read_container(x, y, z)
        taken = 0
        for it in items:
            if taken >= count:
                break
            if it.item_id != item_id or it.count <= 0:
                continue
            take = min(it.count, count - taken)
            left = it.count - take
            if left > 0:
                cmd = f"item replace block {x} {y} {z} container.{it.slot} with {item_id} {left}"
            else:
                cmd = f"item replace block {x} {y} {z} container.{it.slot} with air"
            out = await self.command(cmd)
            if "replaced" in out.lower() or "已替换" in out:
                taken += take
        return taken

    async def deposit(self, x, y, z, item_id, count):
        left = int(count)
        if left <= 0:
            return 0
        used = {it.slot for it in await self.read_container(x, y, z)}
        placed = 0
        for slot in range(54):
            if left <= 0:
                break
            if slot in used:
                continue
            n = min(64, left)
            out = await self.command(
                f"item replace block {x} {y} {z} container.{slot} with {item_id} {n}")
            if "replaced" in out.lower() or "已替换" in out:
                placed += n
                left -= n
            else:
                break
        return placed

    async def give_player(self, player, item_id, count):
        out = await self.command(
            self.tpl["give_player"].format(player=player, item=item_id, count=count))
        low = out.lower()
        if "gave" not in low and "已给予" not in out and "已给" not in out:
            raise BridgeError(f"给 {player} 发货失败：{out}")
        return count

    async def player_pos(self, player):
        out = await self.command(f"data get entity {player} Pos")
        m = re.search(r"\[([-\d.]+)d?, ([-\d.]+)d?, ([-\d.]+)d?\]", out)
        if not m:
            return None
        return float(m.group(1)), float(m.group(2)), float(m.group(3))

    # --- 假人 ----------------------------------------------------------
    def _fmt(self, key: str, **kw) -> str:
        return self.tpl[key].format(**kw)

    async def spawn_fake(self, name, x, y, z):
        await self.command(self._fmt("spawn", name=name, x=x, y=y, z=z))

    async def teleport_fake(self, name, player):
        await self.command(self._fmt("teleport", name=name, player=player))

    async def give_fake(self, name, slot, item_id, count):
        await self.command(self._fmt("give", name=name, slot=slot, item=item_id, count=count))

    async def inspect_fake(self, name):
        out = await self.command(self._fmt("inspect", name=name))
        inv: dict[str, int] = {}
        for it in parse_items_nbt(out):
            inv[it.item_id] = inv.get(it.item_id, 0) + it.count
        return inv

    async def clear_fake(self, name, item_id, count):
        await self.command(self._fmt("clear", name=name, item=item_id, count=count))
        return count

    async def kill_fake(self, name):
        await self.command(self._fmt("kill", name=name))

    async def give_to_bot(self, item_id, count):
        main = self.cfg.get("bot.main", "WHBot")
        out = await self.command(self.tpl["give_player"].format(player=main, item=item_id, count=count))
        if "No player was found" in out or "未找到" in out or "没有找到" in out or "不存在" in out:
            raise BridgeError(f"主账号 {main} 不在线，给不了物品")
        return count


# ---------------------------------------------------------------------------
# 模拟桥（离线测试 / 演示，不需要服务器）
# ---------------------------------------------------------------------------
class SimBridge(Bridge):
    name = "sim"
    supports_discovery = True
    supports_pick = True

    def __init__(self, cfg=None):
        super().__init__()
        self.world: dict[tuple, dict] = {}      # (x,y,z) -> {"kind":..,"items":{item:count}}
        self.players: set[str] = set()
        self.outbox: list[str] = []
        self.commands: list[str] = []
        self.fakes: dict[str, dict] = {}
        self.teleports: list[tuple] = []
        self.auto_loot = True
        self.loot_policy = None                  # f(player, items)->{item:taken}
        self.loot_takers: dict[str, callable] = {}

    # 测试辅助
    def put_container(self, x, y, z, items: dict, kind="chest"):
        self.world[(x, y, z)] = {"kind": kind, "items": dict(items)}

    def emit_chat(self, player, text):
        self.players.add(player)
        return self._emit_chat(player, text)

    # --- 接口实现 -------------------------------------------------------
    async def say(self, text):
        self.outbox.append(text)

    async def command(self, cmd):
        self.commands.append(cmd)
        return ""

    async def online_players(self):
        return sorted(self.players)

    async def locate_containers(self, mn, mx):
        x0, y0, z0 = mn
        x1, y1, z1 = mx
        out = []
        for (x, y, z), c in self.world.items():
            if x0 <= x <= x1 and y0 <= y <= y1 and z0 <= z <= z1:
                out.append(Located(x, y, z, c.get("kind", "chest")))
        return out

    async def read_container(self, x, y, z):
        c = self.world.get((x, y, z))
        if not c:
            return []
        out = []
        for i, (iid, cnt) in enumerate(sorted(c["items"].items())):
            if cnt > 0:
                out.append(SlotItem(i, iid, cnt))
        return out

    async def withdraw(self, x, y, z, item_id, count):
        c = self.world.get((x, y, z))
        if not c:
            return 0
        have = c["items"].get(item_id, 0)
        n = min(have, count)
        if n:
            c["items"][item_id] = have - n
            if c["items"][item_id] <= 0:
                del c["items"][item_id]
        return n

    async def deposit(self, x, y, z, item_id, count):
        c = self.world.get((x, y, z))
        if not c:
            return 0
        c["items"][item_id] = c["items"].get(item_id, 0) + count
        return count

    async def spawn_fake(self, name, x, y, z):
        self.commands.append(f"SPAWN {name} @ {x},{y},{z}")
        self.fakes[name] = {"items": {}, "pos": (x, y, z)}

    async def teleport_fake(self, name, player):
        self.commands.append(f"TP {name} -> {player}")
        self.teleports.append((name, player))
        f = self.fakes.get(name)
        if not f:
            return
        if self.auto_loot:
            policy = self.loot_takers.get(player) or self.loot_policy
            taken = dict(f["items"]) if policy is None else policy(player, dict(f["items"]))
            for iid, n in list(taken.items()):
                left = f["items"].get(iid, 0) - n
                if left > 0:
                    f["items"][iid] = left
                else:
                    f["items"].pop(iid, None)

    async def give_fake(self, name, slot, item_id, count):
        self.commands.append(f"GIVE {name} slot{slot} {item_id} x{count}")
        f = self.fakes.setdefault(name, {"items": {}})
        f["items"][item_id] = f["items"].get(item_id, 0) + count

    async def inspect_fake(self, name):
        return dict(self.fakes.get(name, {}).get("items", {}))

    async def clear_fake(self, name, item_id, count):
        f = self.fakes.get(name)
        if not f:
            return 0
        have = f["items"].get(item_id, 0)
        n = min(have, count)
        if n:
            left = have - n
            if left > 0:
                f["items"][item_id] = left
            else:
                f["items"].pop(item_id, None)
        return n

    async def kill_fake(self, name):
        self.commands.append(f"KILL {name}")
        self.fakes.pop(name, None)

    async def give_to_bot(self, item_id, count):
        self.commands.append(f"GIVE_BOT {item_id} x{count}")
        return count

    async def give_player(self, player, item_id, count):
        if getattr(self, "fail_give", False):
            raise BridgeError("模拟发货失败")
        self.commands.append(f"GIVE_PLAYER {player} {item_id} x{count}")
        self.gave = getattr(self, "gave", [])
        self.gave.append((player, item_id, int(count)))
        return count

    async def player_pos(self, player):
        return 0.0, 80.0, 0.0


# ---------------------------------------------------------------------------
# Node Agent 客户端（mineflayer 那边负责走路、找箱子、开箱子）
# ---------------------------------------------------------------------------
class AgentBridge(RconBridge):
    name = "rcon+agent"
    supports_discovery = True
    supports_pick = True

    def __init__(self, cfg):
        super().__init__(cfg)
        a = cfg.data.get("agent", {})
        self.agent_host = a.get("host", "127.0.0.1")
        self.agent_port = int(a.get("port", 8766))
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._seq = 0
        self._reader_task = None

    async def start(self):
        await super().start()
        self.reader, self.writer = await asyncio.open_connection(self.agent_host, self.agent_port)
        self._reader_task = asyncio.create_task(self._read_loop())

    async def stop(self):
        if self._reader_task:
            self._reader_task.cancel()
        if self.writer:
            self.writer.close()
        await super().stop()

    async def _read_loop(self):
        try:
            while True:
                line = await self.reader.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line.decode("utf-8"))
                except Exception:
                    continue
                if "event" in msg:
                    if msg["event"] == "chat":
                        await self._emit_chat(msg.get("player", ""), msg.get("text", ""))
                    continue
                fut = self._pending.pop(msg.get("id"), None)
                if fut and not fut.done():
                    fut.set_result(msg)
        except Exception:
            pass

    async def _call(self, cmd: str, **kw):
        if not self.writer:
            raise BridgeError("mc-agent 未连接")
        self._seq += 1
        req = {"id": self._seq, "cmd": cmd, **kw}
        fut = asyncio.get_running_loop().create_future()
        self._pending[self._seq] = fut
        self.writer.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
        await self.writer.drain()
        resp = await asyncio.wait_for(fut, timeout=30)
        if not resp.get("ok", True):
            raise BridgeError(resp.get("error", "agent 调用失败"))
        return resp.get("result")

    async def locate_containers(self, mn, mx):
        res = await self._call("locate", min=list(mn), max=list(mx))
        return [Located(int(p[0]), int(p[1]), int(p[2]), p[3] if len(p) > 3 else "chest") for p in (res or [])]


def build_bridge(cfg):
    mode = cfg.get("bridge.mode", "rcon")
    if mode == "sim":
        return SimBridge(cfg)
    if cfg.get("bridge.agent", False):
        return AgentBridge(cfg)
    return RconBridge(cfg)
