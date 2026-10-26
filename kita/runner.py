"""Child process that runs one handler: `python -m kita.runner <spec.json>`.

The worker agent supervises this process (timeout, cancel, process-group kill). Splitting it out means a
crashing or hanging handler can never take the agent down, and the agent contains no handler-specific code.
Contract: reads spec.json; writes result.json ({"measurements": {...}} or {"error": {...}}); exit 0 on success.
"""
from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path

from pydantic import ValidationError

from .handlers import HandlerContext, HandlerError, load


def _write(path: Path, doc: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc))
    os.replace(tmp, path)


def main(argv: list[str]) -> int:
    spec_path = Path(argv[1])
    spec = json.loads(spec_path.read_text())
    result_path = spec_path.with_name("result.json")
    out_dir = Path(spec["out_dir"])
    try:
        registry = load(spec.get("handler_modules", []))
        h = registry.get(spec["task_type"])
        if h is None or spec["task_schema"] not in h.schemas:
            raise HandlerError("unsupported", f"no handler {spec['task_type']} schema {spec['task_schema']}")
        ctx = HandlerContext(params=spec["params"], inputs={k: Path(v) for k, v in spec["inputs"].items()},
                             out_dir=out_dir, outputs=spec["outputs"])
        measurements = h.run(ctx) or {}
        missing = [n for n in spec["outputs"] if not (out_dir / n).is_file()]
        if missing:
            raise HandlerError("output_missing", f"handler did not produce {missing}")
        _write(result_path, {"measurements": measurements})
        return 0
    except HandlerError as e:
        _write(result_path, {"error": {"code": e.code, "message": e.message[:500], "retryable": e.retryable}})
    except ValidationError as e:
        _write(result_path, {"error": {"code": "invalid_params", "message": str(e)[:500], "retryable": False}})
    except Exception as e:                      # unexpected bug in a handler: retryable, with the traceback on stderr
        traceback.print_exc()
        _write(result_path, {"error": {"code": "handler_exception", "message": f"{type(e).__name__}: {e}"[:500], "retryable": True}})
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
