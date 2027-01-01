#!/usr/bin/env python3
"""启动入口：python run.py --config config.toml"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcbot.app import App  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description="Minecraft 仓库机器人")
    ap.add_argument("--config", default="config.toml", help="配置文件路径")
    args = ap.parse_args()
    try:
        App(args.config).run_forever()
    except KeyboardInterrupt:
        print("\n已退出。")


if __name__ == "__main__":
    main()
