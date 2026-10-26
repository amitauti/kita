"""A second, unrelated application: counts words in text files via Kita, using the one-call SDK path.

It uses exactly the same submission, artifact, status and result interface as the video example.
Usage (on the server, or anywhere with ~/.kita/client.json):  python examples/second_app_wordcount.py a.txt b.txt
"""
import json
import sys
import tempfile
from pathlib import Path

from kita import easy
from kita.client import KitaClient, KitaJobFailed

d = easy.client_defaults()
if not d:
    sys.exit("No Kita coordinator is known on this machine. On the server run `kita serve`; elsewhere copy ~/.kita/client.json from the server.")
kita = KitaClient(d["url"], d["token"])
for path in sys.argv[1:]:
    try:
        with tempfile.TemporaryDirectory() as out:
            r = kita.run("text.wordcount", files={"text": path}, params={"top": 5}, outputs=["result.json"], out_dir=out)
            res = json.loads(Path(r.files["result.json"]).read_text())
        print(f"{path}: {res['words']} words, {res['unique']} unique, top={res['top']}" + ("  (reused earlier result)" if r.reused else ""))
    except KitaJobFailed as e:
        print(f"{path}: {e}")
