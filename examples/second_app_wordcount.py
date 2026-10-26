"""A second, unrelated application: counts words in text files via Kita.

It uses exactly the same submission, artifact, status and result interface as the video example.
Usage:  KITA_URL=... KITA_TOKEN=... python examples/second_app_wordcount.py a.txt b.txt
"""
import json
import os
import sys
import tempfile
from pathlib import Path

from kita.client import KitaClient

c = KitaClient(os.environ["KITA_URL"], os.environ["KITA_TOKEN"])
jobs = []
for path in sys.argv[1:]:
    art = c.upload(path)["artifact_id"]
    # idempotency key = file content hash: re-running the script never duplicates work
    jobs.append((path, c.submit("text.wordcount", inputs={"text": art}, params={"top": 5}, outputs=["result.json"],
                                idempotency_key=f"wc-{art}")))
for path, j in jobs:
    done = c.wait(j["id"], timeout=600)
    if done["state"] != "succeeded":
        print(f"{path}: {done['state']} {done.get('error')}")
        continue
    with tempfile.TemporaryDirectory() as d:
        out = c.fetch_outputs(done, d)["result.json"]
        r = json.loads(Path(out).read_text())
    print(f"{path}: {r['words']} words, {r['unique']} unique, top={r['top']}  (ran on {done['attempts'][-1]['worker_id']})")
