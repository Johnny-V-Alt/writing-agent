"""启动入口：python run.py [--port 8765] [--data <目录>] [--open]"""
from __future__ import annotations

import argparse
import sys

from app.server import run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="本地长篇网文写作 Agent")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--data", default=None, help="数据目录（默认用户本地应用数据目录）")
    parser.add_argument("--open", action="store_true", help="启动后打开浏览器")
    args = parser.parse_args(argv)
    run(host=args.host, port=args.port, data_root=args.data, open_browser=args.open)
    return 0


if __name__ == "__main__":
    sys.exit(main())
