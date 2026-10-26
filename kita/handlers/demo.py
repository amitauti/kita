"""demo.cpu_burn: deterministic CPU load for trying the system and measuring placement before real work."""
from __future__ import annotations

import hashlib
import json
import time

from pydantic import BaseModel, Field

from . import Handler, HandlerContext, register


class Params(BaseModel):
    seconds: float = Field(5.0, gt=0, le=3600)


def run(ctx: HandlerContext) -> dict:
    p = Params(**ctx.params)
    end = time.monotonic() + p.seconds
    h, rounds = b"kita", 0
    while time.monotonic() < end:
        for _ in range(2000):
            h = hashlib.sha256(h).digest()
        rounds += 1
    (ctx.out_dir / "result.json").write_text(json.dumps({"rounds": rounds, "digest": h.hex()}))
    return {"rounds": float(rounds)}


register(Handler("demo.cpu_burn", (1,), run))
