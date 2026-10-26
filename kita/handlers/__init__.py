"""Explicit handler registry. A handler is a locally installed function; the coordinator never sends code.

To add one: write a module that calls `register(Handler(...))` at import time and list the module in the
worker config (`handler_modules`). Nothing is discovered automatically.
"""
from __future__ import annotations

import importlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable


class HandlerError(Exception):
    """A structured, expected failure. `retryable` says whether another attempt could plausibly succeed."""
    def __init__(self, code: str, message: str = "", retryable: bool = False):
        super().__init__(message or code)
        self.code, self.message, self.retryable = code, message or code, retryable


@dataclass
class HandlerContext:
    params: dict
    inputs: dict[str, Path]
    out_dir: Path
    outputs: list[str]


@dataclass
class Handler:
    name: str
    schemas: tuple[int, ...]
    run: Callable[[HandlerContext], dict]            # returns measurements (name -> number); writes files into ctx.out_dir
    available: Callable[[], bool] = lambda: True     # e.g. a required binary exists on this machine
    tags: Callable[[], list[str]] = field(default=lambda: [])   # capability tags this machine can advertise for it


REGISTRY: dict[str, Handler] = {}


def register(h: Handler) -> Handler:
    REGISTRY[h.name] = h
    return h


def load(extra_modules: list[str] | tuple[str, ...] = ()) -> dict[str, Handler]:
    from . import demo, text, video  # noqa: F401  (import registers them)
    if os.environ.get("KITA_ENABLE_TEST_HANDLERS") == "1":
        from . import testing  # noqa: F401
    for m in extra_modules:
        importlib.import_module(m)
    return REGISTRY
