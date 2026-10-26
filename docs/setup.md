# Setup: Linux coordinator + Mac worker over Tailscale

Status: written from the design and tested only in a Linux container. **Nothing below has been run on your server or MacBook yet**; the first run is the verification. Items marked (verify) rely on OS behaviour I could not test.

## Easy setup (recommended)
```bash
# Linux server
git clone https://github.com/amitauti/kita && cd kita && python3 -m venv .venv && . .venv/bin/activate && pip install -e .
kita serve                      # prints: kita join kita-join:...
# MacBook (same install steps, then paste the line above)
kita join kita-join:...         # add --install to keep it running; --hours 22:00-07:00 --tz Europe/London to limit when it accepts work
```
Run `kita doctor` on the server afterwards: it checks the connection, the machines and the files and says how to fix anything. To start at boot instead of in a terminal: `kita serve --install` (server, Linux; add `--memory-max 6G` to cap memory for the whole service) and `kita join ... --install` (Mac). First-run checklist: `docs/TOMORROW.md`. Tailscale must be running on both machines first (`tailscale status`). Then read section 3 below for keeping the Mac awake overnight. Everything after this line is the **manual setup**, only needed if you want explicit control over config files or services.

---

## 0. What you need
Python 3.11+ on both machines (tested 3.13), git, Tailscale running on both (`tailscale status` shows both online). For the video handler: `ffmpeg` on the worker.

## 1. Linux (coordinator, optional local worker)
```bash
git clone https://github.com/amitauti/kita && cd kita
python3 -m venv .venv && . .venv/bin/activate && pip install -e .
TS_IP=$(tailscale ip -4 | head -1)
kita init --dir ~/kita-config --host "$TS_IP" --url "http://$TS_IP:8765" --remote-url "http://$(tailscale status --self --json | python3 -c 'import sys,json;print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))'):8765"
```
- The coordinator binds to the Tailscale address only (not 0.0.0.0, not a public IP). The local worker and CLI on this box must therefore use the same Tailscale URL (that is what `--url` does here).
- `~/kita-config` now holds `coordinator.toml`, `worker-linux-local.toml`, `worker-mac.toml`, `client.env`, all mode 0600 with fresh tokens. Do not commit or paste them.
- Run in the foreground first: `kita coordinator --config ~/kita-config/coordinator.toml`, then `kita worker --config ~/kita-config/worker-linux-local.toml` in another shell.
- Permanent: copy `deploy/kita-coordinator.service` and `deploy/kita-worker-local.service` to `~/.config/systemd/user/`, adjust paths, `systemctl --user daemon-reload && systemctl --user enable --now kita-coordinator kita-worker-local` (and `loginctl enable-linger $USER` so they survive logout). The local worker unit sets `MemoryMax`, `CPUWeight` and `Nice` so even work that falls back to Linux cannot starve other services (values are placeholders: derive them from `tools/measure-render.sh`; see docs/contain-rendering.md). (verify the cgroup controllers are delegated for user units on your distro.)
- Optional but recommended: a Tailscale ACL that lets only the Mac reach port 8765 on this machine.

## 2. MacBook (remote worker)
```bash
brew install python@3.13 ffmpeg            # or any Python >= 3.11; ffmpeg only needed for video.transcode
git clone https://github.com/amitauti/kita && cd kita
python3 -m venv .venv && . .venv/bin/activate && pip install -e .
scp linux-host:kita-config/worker-mac.toml ~/kita-worker.toml && chmod 600 ~/kita-worker.toml   # over Tailscale
```
Edit `~/kita-worker.toml`: `coordinator_url` must be the Linux machine's Tailscale name or IP. Optional schedule:
```toml
[schedule]
timezone = "Europe/London"
windows = ["22:00-07:00"]        # accept new work only in this window; running work always finishes
```
Foreground test: `kita worker --config ~/kita-worker.toml`. On the Linux box, `kita workers` must show `mac remote darwin/arm64 enabled online` with its handlers and encoder tags (`enc:h264_videotoolbox` appears only if a real one-frame test encode succeeds).

Permanent: `deploy/com.kita.worker.plist` (edit paths, `launchctl load -w ~/Library/LaunchAgents/com.kita.worker.plist`). It runs the worker under `caffeinate -i -s`, which holds off idle system sleep for as long as the worker runs and the Mac is on AC power. (verify)

## 3. Keeping the Mac awake overnight (verify all of this on your Mac)
- Use AC power. Check settings with `pmset -g`; check what happened overnight with `pmset -g log | grep -E "Sleep|Wake"`.
- `caffeinate -i -s` (in the plist) prevents idle sleep on AC. It does **not** reliably prevent sleep when the lid is closed; closed-lid operation normally needs an external display and power (clamshell mode). Leave the lid open, or test it.
- To wake the Mac before the window opens: `sudo pmset repeat wakeorpoweron MTWRFSU 21:55:00`.
- Tailscale must be running at login (Tailscale app setting) so the worker can reach the coordinator after a wake/reboot; the worker retries registration until the coordinator is reachable.
- If the Mac sleeps mid-task the lease expires, the coordinator requeues the job (another attempt, possibly on Linux), and the Mac's late result is rejected if superseded. That is safe but wasteful; fix power settings first.

## 4. Smoke test
```bash
. ~/kita-config/client.env
kita workers
echo "hello kita hello" > t.txt
kita submit text.wordcount --input text=t.txt --output result.json --wait --out out
python examples/burn_bench.py --jobs 4 --seconds 10            # expect the Mac to take them, Linux idle
```
Then `docs/runbook.md` for the overnight trial.
