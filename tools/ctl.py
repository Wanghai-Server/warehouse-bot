#!/usr/bin/env python3
"""后台发指令：python tools/ctl.py status
   或：python tools/ctl.py scan
   python tools/ctl.py --port 8765 "confirm all"
"""
from __future__ import annotations

import argparse
import socket
import sys


def send(cmd: str, host: str = "127.0.0.1", port: int = 8765, timeout: float = 30.0) -> str:
    with socket.create_connection((host, port), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall((cmd.rstrip("\n") + "\n").encode("utf-8"))
        buf = b""
        while b"<<END>>" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    return buf.decode("utf-8", "replace").split("\n<<END>>")[0]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    args = ap.parse_args()
    cmd = " ".join(args.cmd) if args.cmd else "status"
    try:
        print(send(cmd, args.host, args.port))
    except ConnectionRefusedError:
        print("连不上后台端口，机器人程序启动了吗？", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
