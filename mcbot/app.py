"""把各个模块拼起来，并跑定时扫描、控制端口、后台终端。"""
from __future__ import annotations

import asyncio
import os
import sys
import time

from .bridge import build_bridge
from .commands import Commands
from .config import Config
from .delivery import Delivery
from .items import Catalog
from .orders import OrderService
from .reports import Reports
from .store import Store
from .util import now_hhmm, today
from .warehouse import Warehouse


class App:
    def __init__(self, cfg_path: str | None = None, cfg: Config | None = None):
        self.cfg = cfg or Config.load(cfg_path or "config.toml")
        self._apply_timezone()
        self.store = Store(self.cfg.abspath(self.cfg.get("db.path", "data/warehouse.db")))
        self.catalog = Catalog(self.store)
        self.catalog.seed()
        self.bridge = build_bridge(self.cfg)
        self.reports = Reports(self)
        self.wh = Warehouse(self)
        self.cmds = Commands(self)
        self.orders = OrderService(self)
        self.delivery = Delivery(self)
        self.bridge.chat_callback = self.orders.on_chat
        self.stop_event = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        self._server = None

    def _apply_timezone(self):
        """定时扫描 / 日报日期都按配置时区算（默认北京时间），不跟服务器系统时区走。"""
        tz = (self.cfg.get("general.timezone") or "").strip()
        if tz and hasattr(time, "tzset"):
            os.environ["TZ"] = tz
            time.tzset()

    # --- 输出 -----------------------------------------------------------
    def log(self, msg: str) -> None:
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

    async def say(self, text: str) -> None:
        self.log(f"发送：{text}")
        try:
            await self.bridge.say(text)
        except Exception as e:
            self.log(f"发消息失败：{e}")

    # --- 生命周期 -------------------------------------------------------
    async def start(self, scheduler: bool = True, control: bool = False, console: bool = False):
        self.cmds.ensure_bootstrap()
        await self.bridge.start()
        self.delivery.start()
        if scheduler:
            self._tasks.append(asyncio.create_task(self._scheduler_loop()))
        if control and self.cfg.get("control.enabled", True):
            await self._start_control()
        if console:
            self._tasks.append(asyncio.create_task(self._console_loop()))

    async def wait_stop(self):
        await self.stop_event.wait()

    def request_stop(self):
        self.stop_event.set()

    async def stop(self):
        await self.delivery.stop()
        for t in self._tasks:
            t.cancel()
        if self._server:
            self._server.close()
        try:
            await self.bridge.stop()
        except Exception:
            pass
        self.store.close()

    # --- 定时任务 -------------------------------------------------------
    def scan_times(self) -> list[str]:
        override = self.store.kv_get("scan.times")
        if override:
            return override.split()
        return list(self.cfg.get("scan.times") or [])

    async def _scheduler_loop(self):
        while not self.stop_event.is_set():
            try:
                now = time.time()
                hhmm, day = now_hhmm(now), today(now)
                for t in self.scan_times():
                    key = f"{day} {t}"
                    if hhmm == t and self.store.kv_get("scan.last_slot") != key:
                        self.store.kv_set("scan.last_slot", key)
                        res = await self.wh.scan(f"定时 {t}")
                        self.log(f"定时扫描 {t}：{res['note']}")
                if hhmm == "00:05" and self.store.kv_get("rollup.day") != day:
                    self.store.kv_set("rollup.day", day)
                    made = self.reports.rollup(now)
                    if made:
                        self.log("归档：" + ", ".join(p.name for p in made))
            except Exception as e:
                self.log(f"定时任务出错：{e}")
            await asyncio.sleep(10)

    # --- 控制端口 -------------------------------------------------------
    async def _start_control(self):
        host = self.cfg.get("control.host", "127.0.0.1")
        port = int(self.cfg.get("control.port", 8775))

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            try:
                while True:
                    line = await reader.readline()
                    if not line:
                        break
                    out = await self.cmds.handle_console(line.decode("utf-8", "replace"))
                    writer.write((out + "\n<<END>>\n").encode("utf-8"))
                    await writer.drain()
            except Exception:
                pass
            finally:
                try:
                    writer.close()
                except Exception:
                    pass

        self._server = await asyncio.start_server(handle, host, port)
        self.log(f"控制端口已开：{host}:{port}")

    # --- 后台终端 -------------------------------------------------------
    async def _console_loop(self):
        loop = asyncio.get_running_loop()
        self.log("后台终端已就绪，敲 help 看指令。")
        while not self.stop_event.is_set():
            try:
                line = await loop.run_in_executor(None, sys.stdin.readline)
            except Exception:
                break
            if not line:
                break
            out = await self.cmds.handle_console(line)
            if out:
                print(out, flush=True)
            if self.stop_event.is_set():
                break

    def run_forever(self):
        asyncio.run(self._main())

    async def _main(self):
        await self.start(scheduler=True, control=True, console=True)
        await self.wait_stop()
        await self.stop()
