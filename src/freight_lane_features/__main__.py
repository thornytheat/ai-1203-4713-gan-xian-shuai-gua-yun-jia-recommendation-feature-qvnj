from __future__ import annotations

import json
import sys

from freight_lane_features.cli import run_cli


def execute_entrypoint(argv: list[str] | None = None) -> int:
    effective_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        return run_cli(effective_argv)
    except FileNotFoundError as exc:
        error_body = {
            "error": "INPUT_FILE_NOT_FOUND",
            "detail": str(exc),
        }
        print(json.dumps(error_body, ensure_ascii=False), file=sys.stderr)
        return 2
    except ValueError as exc:
        error_body = {
            "error": "INVALID_INPUT",
            "detail": str(exc),
        }
        print(json.dumps(error_body, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(execute_entrypoint())
