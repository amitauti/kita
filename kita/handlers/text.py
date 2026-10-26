"""text.wordcount: the deliberately unrelated second task type (architecture test for reuse)."""
from __future__ import annotations

import collections
import json
import re

from pydantic import BaseModel, Field

from . import Handler, HandlerContext, HandlerError, register


class Params(BaseModel):
    top: int = Field(10, ge=1, le=1000)
    lowercase: bool = True


def run(ctx: HandlerContext) -> dict:
    p = Params(**ctx.params)
    if "text" not in ctx.inputs:
        raise HandlerError("missing_input", "input 'text' is required")
    raw = ctx.inputs["text"].read_text(encoding="utf-8", errors="replace")
    words = re.findall(r"[\w']+", raw.lower() if p.lowercase else raw)
    counts = collections.Counter(words)
    result = {"words": len(words), "unique": len(counts), "top": counts.most_common(p.top)}
    (ctx.out_dir / "result.json").write_text(json.dumps(result, sort_keys=True))
    return {"words": float(len(words))}


register(Handler("text.wordcount", (1,), run))
