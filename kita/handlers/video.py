"""video.transcode: a representative media task built on ffmpeg with a fixed, allow-listed argument set.

This is a stand-in for real video work (and the place hardware encoders show up as capability tags).
It is NOT the video-factory Remotion segment render; see docs/integration-video-factory.md.
Arguments are built as an argv list; no shell is involved and params only select from allow-lists.
"""
from __future__ import annotations

import functools
import json
import shutil
import subprocess
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from . import Handler, HandlerContext, HandlerError, register

SOFTWARE = ("libx264", "libx265")
HARDWARE = ("h264_videotoolbox", "hevc_videotoolbox", "h264_nvenc", "hevc_nvenc")
AUTO_ORDER = ("h264_videotoolbox", "h264_nvenc", "libx264")


class Params(BaseModel):
    encoder: Literal["auto", "libx264", "libx265", "h264_videotoolbox", "hevc_videotoolbox", "h264_nvenc", "hevc_nvenc"] = "auto"
    crf: int = Field(23, ge=0, le=51)                       # software encoders only
    preset: Literal["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow"] = "veryfast"
    bitrate_k: int | None = Field(None, ge=100, le=200_000)  # required-ish for hardware encoders (default 6000)
    scale_height: int | None = Field(None, ge=64, le=4320)
    audio: Literal["copy", "aac", "none"] = "copy"


def ffmpeg_path() -> str | None:
    return shutil.which("ffmpeg")


@functools.lru_cache(maxsize=None)
def encoder_works(name: str) -> bool:
    """A real one-frame encode, because `ffmpeg -encoders` only lists what was compiled in, not what the hardware can do."""
    ff = ffmpeg_path()
    if not ff:
        return False
    r = subprocess.run(
        [ff, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=black:s=640x360:d=0.2",
         "-frames:v", "1", "-c:v", name, "-f", "null", "-"],
        capture_output=True, timeout=30,
    )
    return r.returncode == 0


def build_args(p: Params, src: Path, dst: Path, encoder: str) -> list[str]:
    args = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-i", str(src), "-c:v", encoder]
    if encoder in SOFTWARE:
        args += ["-crf", str(p.crf), "-preset", p.preset]
        if p.bitrate_k:
            args += ["-b:v", f"{p.bitrate_k}k"]
    else:
        args += ["-b:v", f"{p.bitrate_k or 6000}k"]
    if encoder.startswith("h264") or encoder == "libx264":
        args += ["-pix_fmt", "yuv420p"]
    if p.scale_height:
        args += ["-vf", f"scale=-2:{p.scale_height}"]
    args += {"copy": ["-c:a", "copy"], "aac": ["-c:a", "aac", "-b:a", "192k"], "none": ["-an"]}[p.audio]
    return args + ["-movflags", "+faststart", str(dst)]


def run(ctx: HandlerContext) -> dict:
    p = Params(**ctx.params)
    if "video" not in ctx.inputs:
        raise HandlerError("missing_input", "input 'video' is required")
    ff = ffmpeg_path()
    if not ff:
        raise HandlerError("ffmpeg_missing", "ffmpeg is not installed on this worker", retryable=True)
    encoder = p.encoder
    if encoder == "auto":
        encoder = next((e for e in AUTO_ORDER if encoder_works(e)), "libx264")
    elif not encoder_works(encoder):
        raise HandlerError("encoder_unavailable", f"{encoder} does not work on this worker", retryable=True)
    dst = ctx.out_dir / "out.mp4"
    args = build_args(p, ctx.inputs["video"], dst, encoder)
    args[0] = ff
    r = subprocess.run(args, capture_output=True, text=True)
    if r.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:
        raise HandlerError("ffmpeg_failed", (r.stderr or "")[-400:], retryable=True)
    (ctx.out_dir / "info.json").write_text(json.dumps({"encoder": encoder}))
    return {"output_bytes": float(dst.stat().st_size)}


def tags() -> list[str]:
    return [f"enc:{e}" for e in (*SOFTWARE, *HARDWARE) if encoder_works(e)]


register(Handler("video.transcode", (1,), run, available=lambda: ffmpeg_path() is not None, tags=tags))
