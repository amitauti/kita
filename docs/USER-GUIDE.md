# Kita user guide (plain language)

## What is Kita?
Think of a **busy kitchen with a helper next door**. Your Linux server is the kitchen: it takes orders (jobs) and does heavy cooking (rendering) but gets overloaded. Your MacBook is the helper. Kita is the **order window** between them: your application drops a job at the window, Kita decides whether the kitchen or the helper should cook it (or whether to wait a little for the helper), the helper cooks it, and the finished dish comes back to the application.

Kita does **not** understand video, and it does not split your work into pieces. Your application does that and hands Kita ready-made, independent jobs. Kita only moves them, tracks them, retries them if a machine disappears, and returns the results. It uses no AI.

It is an **add-on**. It does not change video-factory or any other project. Nothing uses it until an application deliberately submits jobs to it.

## The three commands
**1. On the Linux server** (once; leave it running):
```
kita serve
```
First run creates `~/.kita/` (settings and secret passwords), starts the coordinator and a worker on this machine, and prints something like:
```
To add a worker machine, run this command on it:
  kita join kita-join:eyJ1Ijoi...
```
It listens on this machine's Tailscale address if Tailscale is running (otherwise only on this machine, and it tells you so).

**2. On the MacBook** (paste the line from step 1):
```
kita join kita-join:eyJ1Ijoi...
```
That saves the Mac's own settings and starts its worker. To keep it running after you close the terminal, add `--install` and run the one command it prints. To accept work only at night: `--hours 22:00-07:00 --tz Europe/London`.

**3. Submit work** (on the server, nothing to set up):
```
kita submit text.wordcount --input text=notes.txt --output result.json --wait --out results
```
Look around any time: `kita workers` (who is online and busy), `kita jobs` (recent jobs), `kita status JOB_ID` (what is happening and why).

Need another machine later? `kita invite ipad` prints its join command (restart `kita serve` once so it is accepted).
Using Kita from a machine other than the server? Copy `~/.kita/client.json` from the server to the same place there.

## How Kita decides where a job runs
By default it **protects the Linux server**: if a suitable helper is online it waits for the helper, even if the helper is busy, for up to 15 minutes (`--max-deferral`). If the wait runs out, the job runs on Linux anyway (add `--no-local-fallback` if you would rather it failed). If no helper is online at all, it runs on Linux straight away.

`kita status` shows the reason in plain words, for example `[wait: protecting local capacity: 1 compatible remote worker(s) available, 840s of wait budget left]`.

Rules you can set per job: `--placement remote_only` (never on Linux), `--placement local_only` (never on the Mac), `--objective fastest` (move work only if it should finish at least 30 seconds sooner; with no history it behaves cautiously and says so).

**Overnight gotcha:** if the Mac only accepts work at night, then in the daytime Kita sees no helper and runs jobs on Linux immediately. To make a job wait for tonight instead: `--placement remote_only --max-deferral 43200` (12 hours; the maximum is 7 days).

## What happens when things go wrong
| Situation | What Kita does |
|---|---|
| The Mac falls asleep or loses Tailscale mid-job | After about a minute with no sign of life the job is given to another worker (retried up to 3 times by default). If the Mac wakes and reports late, it is accepted only if nobody else took over |
| `kita serve` is stopped or the server reboots | Jobs are saved on disk. Start it again; workers reconnect by themselves |
| A job fails | `kita status JOB_ID` lists every attempt and its error. Some errors retry, some (bad parameters) fail at once |
| You want to stop a job | `kita cancel JOB_ID` |
| You want the Mac to stop receiving work | Ctrl-C once on the Mac (it finishes what it is doing, then exits), or `kita worker-disable mac` from the server |

## Safety, in short
- Only machines with a **join string** can become workers; only holders of the **client password** can submit. Both live in `~/.kita/` with owner-only permissions. Do not paste or commit them.
- A worker sees only the job it is working on, not your whole project, and only runs handlers **installed on that machine**. Kita can never run an arbitrary command remotely.
- The Mac's owner can read anything sent to it. Do not send secrets as job parameters. If that Mac holds private data (for example WealthOS), run the worker under a separate low-privilege macOS user.
- Traffic relies on Tailscale's encryption. Do not expose Kita on the public internet.

## Words you will see
**Job** one unit of work. **Worker** a machine that does jobs. **Local / remote** the server's own worker / other machines' workers. **Lease** a short "this job is mine" claim a worker must keep renewing. **Attempt** one try at a job. **Artifact** a file sent in or out. **Handler** the installed code that knows how to do one kind of job. **Wait budget** how long a job may wait for its preferred machine.

## What is proven and what is not
Proven (in a cloud test machine): the three commands, job handling, retries, cancellation, restarts, file integrity and access control: 78 automated tests, plus a run with separate real processes. **Not yet proven on your real machines:** the Mac, Tailscale, overnight sleep behaviour, your server's limits, speeds, and the real video render. Your first run is that proof; `docs/runbook.md` has the overnight trial.

## Where to go next
Setup details: `docs/setup.md`. Operating and troubleshooting: `docs/runbook.md`. How it works inside: `docs/architecture.md`. What is planned for video-factory and why: `docs/integration-video-factory.md`. Decisions and what is deliberately not built: `docs/decisions.md`.
