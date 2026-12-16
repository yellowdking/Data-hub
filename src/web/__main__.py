"""Web/Docker CLI entrypoint (`python -m src.web`)."""

from __future__ import annotations

import argparse
import os
from typing import Optional, Sequence

import uvicorn

from src.web.app import create_app


def _default_port() -> int:
    raw = (os.environ.get("DATA_HUB_PORT") or os.environ.get("DEDUP_PORT", "8080")).strip()
    try:
        port = int(raw)
        if 1 <= port <= 65535:
            return port
    except ValueError:
        pass
    return 8080


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="data-hub")
    parser.add_argument(
        "--host",
        default=(os.environ.get("DATA_HUB_HOST") or os.environ.get("DEDUP_HOST", "0.0.0.0")).strip()
        or "0.0.0.0",
        help="Web 服务监听地址",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=_default_port(),
        help="Web 服务端口",
    )
    parser.add_argument(
        "--data-dir",
        default=(os.environ.get("DATA_HUB_DATA_DIR") or os.environ.get("DEDUP_DATA_DIR", "")).strip(),
        help="数据与配置持久化目录",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    app = create_app(data_dir=args.data_dir or None)
    uvicorn.run(app, host=args.host, port=int(args.port), log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
