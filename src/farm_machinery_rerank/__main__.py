from __future__ import annotations

import os
import sys
from typing import Sequence

from farm_machinery_rerank.cli import main as run_cli


def build_default_argv(raw_argv: Sequence[str] | None = None) -> list[str]:
    args = list(sys.argv[1:] if raw_argv is None else raw_argv)
    if args:
        return args
    default_host = os.environ.get("FARM_RERANK_HOST", "0.0.0.0")
    default_port = os.environ.get("FARM_RERANK_PORT", "8000")
    return ["serve", "--host", default_host, "--port", default_port]


def entrypoint(raw_argv: Sequence[str] | None = None) -> int:
    effective_argv = build_default_argv(raw_argv)
    try:
        return run_cli(effective_argv)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        sys.stderr.write(f"farm_machinery_rerank error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(entrypoint())
