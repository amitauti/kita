"""The application's role for video: split, submit independent segment jobs, then assemble.

Kita never sees a timeline. It runs one `video.transcode` task per segment; this script owns the splitting,
the validation and the final join. (video.transcode is a stand-in for your real segment task; see
docs/integration-video-factory.md for the Remotion segment mapping.)

  KITA_URL=... KITA_TOKEN=... python examples/video_segments.py input.mp4 out.mp4 --segment-s 10 --encoder auto
"""
import argparse
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from kita.client import KitaClient

p = argparse.ArgumentParser()
p.add_argument("src"); p.add_argument("dst")
p.add_argument("--segment-s", type=float, default=10.0)
p.add_argument("--encoder", default="auto")
p.add_argument("--scale-height", type=int)
p.add_argument("--placement", default="any", choices=["any", "local_only", "remote_only"])
p.add_argument("--max-deferral", type=int, default=600)
a = p.parse_args()

c = KitaClient(os.environ["KITA_URL"], os.environ["KITA_TOKEN"])
work = Path(tempfile.mkdtemp(prefix="kita-video-"))
t0 = time.time()
subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", a.src, "-c", "copy", "-f", "segment", "-reset_timestamps", "1",
                "-segment_time", str(a.segment_s), str(work / "seg%04d.mp4")], check=True)
segs = sorted(work.glob("seg*.mp4"))
print(f"split into {len(segs)} segments in {time.time() - t0:.1f}s")
key = f"{Path(a.src).name}-{Path(a.src).stat().st_size}-{a.segment_s}-{a.encoder}-{a.scale_height}"
params = {"encoder": a.encoder, "audio": "aac", **({"scale_height": a.scale_height} if a.scale_height else {})}
jobs = []
for i, s in enumerate(segs):
    art = c.upload(s)["artifact_id"]
    jobs.append(c.submit("video.transcode", inputs={"video": art}, params=params, outputs=["out.mp4", "info.json"],
                         idempotency_key=f"{key}-{i}", requirements={"placement": a.placement},
                         scheduling={"max_deferral_s": a.max_deferral}))
outs = []
for i, j in enumerate(jobs):
    d = c.wait(j["id"], timeout=7200, poll_s=1)
    if d["state"] != "succeeded":
        sys.exit(f"segment {i} {d['state']}: {d.get('error')}")
    outs.append(c.fetch_outputs(d, work / f"o{i}")["out.mp4"])
    print(f"segment {i}: {d['attempts'][-1]['worker_id']}  exec {d['attempts'][-1]['measurements'].get('exec_s', 0):.1f}s")
lst = work / "list.txt"
lst.write_text("".join(f"file '{o}'\n" for o in outs))
subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", a.dst], check=True)
print(f"assembled {a.dst} in {time.time() - t0:.1f}s total")
