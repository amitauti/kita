# First run on your real machines: checklist

Three things are unproven until they run on your hardware. Do them in this order; each has a pass test and what to send back. Stop at the first failure and send me the output: do not fix around it.

## 1. Network and the Mac (about 30 minutes)
1. Both machines: `tailscale status` shows the other one online.
2. Server: `git clone https://github.com/amitauti/kita && cd kita && python3 -m venv .venv && . .venv/bin/activate && pip install -e .` then `kita serve`. It prints a `kita join ...` line.
3. Mac: same install, then paste the `kita join ...` line (foreground for now).
4. Server, second terminal: `kita doctor`. **Pass:** `mac` shows "online and ready" and there is no ✗.
5. `python examples/burn_bench.py --jobs 4 --seconds 10`. **Pass:** the jobs ran on `mac`, and the table's `xfer_s` is small next to `exec_s`.

Send back: the `kita doctor` output, the benchmark table, and the Mac's model/chip/macOS version (`sw_vers`, `sysctl -n machdep.cpu.brand_string`).

## 2. Service files (about 20 minutes)
- Mac: Ctrl-C the foreground worker, then `kita join <same line> --install`, run the command it prints, and check `kita doctor` on the server shows `mac` online. Close the terminal; it must stay online. Reboot or log out and in; it must come back by itself.
- Server: Ctrl-C `kita serve`, then `kita serve --install --memory-max 6G` (pick a number you can spare) and run the command it prints. Reboot test as above.
- Sleep test: let the Mac sit idle with the lid open on power for 30 minutes, then `kita doctor`. **Pass:** still online. If it went offline: `pmset -g log | grep -E "Sleep|Wake"` on the Mac and send me the lines.

Already checked here: the Linux unit passes `systemd-analyze verify` (syntax only, never started) and the macOS plist parses. Neither has run on your machines.

## 3. The video measurement (the decision gate; about 1 hour)
Nothing for Kita to do yet: this decides whether the video integration is worth building. On the Mac: clone video-factory at the same commit as the server, `npm ci`, and render **one 600-frame segment** the way the repo's own tooling does (I will write a small throwaway script around `renderStageFrames` + `createEncoder` with you, because `render-stage` refuses to run by hand). Record fps, peak memory and wall time; do the same on Linux when idle. Send back the three numbers per machine.
- Mac clearly faster (or Linux relief is worth it) -> I build the `render-segment` tool and the Kita handler (needs your OK, it touches video-factory).
- Otherwise -> we stop the video integration and use Kita for something else first (strategy-radar backtests).

## Overnight trial afterwards
`docs/runbook.md`, section "Overnight trial".
