# Kita user guide (plain language)

## What is Kita?
Think of a **busy kitchen with a helper next door**. Your Linux server is the kitchen: it takes orders (jobs) and does heavy cooking (rendering) but gets overloaded. Your MacBook is the helper. Kita is the **order window** between them: your application drops a job at the window, Kita decides whether the kitchen or the helper should cook it (or whether to wait a little for the helper), the helper cooks it, and the finished dish comes back.

Kita does **not** understand video, and it does not split your work into pieces: your application does that and hands Kita ready-made, independent jobs. Kita moves them, tracks them, retries them if a machine disappears, and returns the results. It uses no AI. It is an **add-on**: it changes nothing in video-factory or any other project, and nothing uses it until an application deliberately submits jobs.

## Setting up: three commands
**1. On the Linux server** (once): `kita serve`. First run creates `~/.kita/` (settings and secret passwords), starts everything on this machine and prints a line like `kita join kita-join:eyJ1…`. To make it start at boot instead of living in a terminal: `kita serve --install` and run the one command it prints.

**2. On the MacBook:** paste that line: `kita join kita-join:eyJ1…`. To keep it running after you close the terminal: add `--install`. To accept work only at night: add `--hours 22:00-07:00 --tz Europe/London`.

**3. Check it:** on the server, `kita doctor`. It checks everything and tells you what to fix, in words.

Both machines need Tailscale running. More machines later: `kita invite ipad`. Using Kita from another machine than the server: copy `~/.kita/client.json` there.

## Everyday use: three things to remember
| You want to know | Run | You get |
|---|---|---|
| What is going on | `kita status` | which machines are ready, busy or away, how many jobs are running, waiting or done, and anything that needs attention |
| Whether something is wrong | `kita doctor` | a checklist with ✓ / ! / ✗ and, for each problem, the fix |
| About one job | `kita status JOB_ID` | one plain sentence, e.g. `job_9f2…  running on mac for 12 min` or `FAILED: it ran longer than its time limit. Next: submit again with a longer limit (--timeout).` |

To hand over a job (applications normally do this through the SDK, see below):
```
kita submit text.wordcount --input text=notes.txt --output result.json --wait --out results
```
Submit the identical job twice and Kita tells you it is the same job and starts nothing new (add `--again` to run it again). An unchanged file is never uploaded twice.

## How patient should Kita be?
This is the only decision you ever make per job. By default Kita **protects the Linux server**: if a helper machine is available it waits for the helper (up to 15 minutes), then runs the job on Linux. If no helper is available at all, it runs on Linux straight away.

| You say | It means |
|---|---|
| (nothing) | prefer the helper, wait up to 15 minutes, then run here |
| `--patience 2h` | wait up to 2 hours for the helper before running here |
| `--overnight` | same as `--patience 12h`: prefer the helper tonight |
| `--only-here` | never leave this server |
| `--only-elsewhere` | never run on this server; wait up to 12 hours for a helper (or give `--patience`), then fail rather than run here |

If the Mac is set to accept work only at night, Kita knows it is "away", not gone: jobs wait for it within their patience instead of rushing onto Linux. `kita status` says so in words, e.g. `waiting for mac to be back in its allowed hours (up to 11.5 h more, then it runs here)`.

## For applications (Python)
```python
from kita.client import KitaClient, KitaJobFailed
kita = KitaClient(url, token)                       # or read ~/.kita/client.json
try:
    r = kita.run("videofactory.render_segment", files={"stage_props": "props.json", "words": "words.json"},
                 params={"start": 0, "end": 599}, outputs=["segment.mp4"], out_dir="out", patience="6h")
    print(r.files["segment.mp4"], "(reused earlier result)" if r.reused else "")
except KitaJobFailed as e:
    print(e)                                         # a plain-English explanation and next step
```
`run` uploads the files, submits, waits, downloads, and returns. Calling it again with the same inputs returns the earlier result instead of doing the work again. For many jobs at once use `kita.submit_ex(...)` and `kita.wait(...)` (see `examples/video_segments.py`).

## What happens when things go wrong
| Situation | What Kita does |
|---|---|
| The Mac falls asleep or loses Tailscale mid-job | After about a minute with no sign of life the job is given to another worker (up to 3 tries). If the Mac wakes and reports late, that is accepted only if nobody else took over |
| `kita serve` stops or the server reboots | Jobs are saved on disk. Start it again (or let the service do it); workers reconnect by themselves |
| A job fails | `kita status JOB_ID` says why in a sentence and what to do. `--json` shows every attempt |
| You want to stop a job | `kita cancel JOB_ID` |
| You want the Mac to stop receiving work | Ctrl-C once on the Mac (it finishes what it is doing, then exits), or `kita worker-disable mac` from the server |

When in doubt, run `kita doctor`.

## Safety, in short
- Only machines with a **join string** can become workers; only holders of the **client password** can submit. Both live in `~/.kita/` with owner-only permissions. Do not paste or commit them.
- A worker sees only the job it is working on, and only runs handlers **installed on that machine**. Kita can never run an arbitrary command remotely.
- The Mac's owner can read anything sent to it. Never send secrets as job settings. If that Mac holds private data (for example WealthOS), run the worker under a separate low-privilege macOS user.
- Traffic relies on Tailscale's encryption. Never expose Kita on the public internet.

## Words you will see
**Job** one unit of work. **Worker / helper machine** a machine that does jobs. **Here / elsewhere** the server's own worker / other machines. **Away** a helper outside its allowed hours, expected back. **Patience** how long a job may wait for its preferred machine. **Attempt** one try at a job. **Handler** the installed code that knows how to do one kind of job.

## What is proven and what is not
Proven in a cloud test machine: the three commands, job handling, retries, cancellation, restarts, file integrity, access control, the plain-English layer and `doctor` (see `docs/decisions.md` for the exact test counts). **Not yet proven on your real machines:** the Mac, Tailscale, overnight sleep behaviour, the launchd service file, your server's limits, speeds, and the real video render. `docs/TOMORROW.md` is the checklist for proving them.

## Where to go next
`docs/TOMORROW.md` your first-run checklist. `docs/setup.md` detailed setup. `docs/runbook.md` operating and the overnight trial. `docs/architecture.md` how it works inside. `docs/integration-video-factory.md` the video plan. `docs/decisions.md` decisions and what is deliberately not built.
