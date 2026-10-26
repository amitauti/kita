"""Handlers for the test suite only; registered when KITA_ENABLE_TEST_HANDLERS=1."""
from __future__ import annotations

import json
import os
import subprocess
import time

from . import Handler, HandlerContext, HandlerError, register


def sleep(ctx: HandlerContext) -> dict:
    time.sleep(float(ctx.params.get("seconds", 1)))
    (ctx.out_dir / "result.json").write_text(json.dumps({"slept": ctx.params.get("seconds", 1)}))
    return {}


def fail(ctx: HandlerContext) -> dict:
    raise HandlerError("test_failure", "deliberate", retryable=bool(ctx.params.get("retryable", False)))


def crash(ctx: HandlerContext) -> dict:
    os._exit(3)


def spawn_child(ctx: HandlerContext) -> dict:
    """Starts a long-lived grandchild and records its pid, to prove the worker kills the whole process group."""
    child = subprocess.Popen(["sleep", "300"])
    with open(ctx.params["pid_file"], "w") as f:
        f.write(str(child.pid))
    time.sleep(300)
    return {}


def echo(ctx: HandlerContext) -> dict:
    (ctx.out_dir / "result.json").write_text(json.dumps({"params": ctx.params, "inputs": sorted(ctx.inputs)}))
    return {"echoed": 1.0}


for name, fn in [("test.sleep", sleep), ("test.fail", fail), ("test.crash", crash), ("test.spawn_child", spawn_child), ("test.echo", echo)]:
    register(Handler(name, (1,), fn))
