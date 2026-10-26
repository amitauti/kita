# Step 1: Contain rendering on Linux

> **Update:** the survey of `video-factory` shows it already plans workers x tabs from the cgroup memory limit and keeps Chrome shared memory in `/dev/shm` (see docs/integration-video-factory.md). This runbook now matters for the Kita *local worker* (it applies `MemoryHigh/MemoryMax/CPUWeight` to everything that falls back to Linux) and for any other CPU/RAM-heavy handler. Its measurement scripts remain useful for choosing the numbers.


Goal: stop the renderer from exhausting CPU/RAM so other services stay up.
Status: **recipe, not yet run on the target server.** Values below are placeholders; derive them from your measurements.

## 1. Measure first (30 minutes)
```
tools/oom-history.sh "30 days ago"                    # has the kernel already killed things?
tools/pressure-snapshot.sh 5 baseline.log &           # sample while rendering normally
tools/measure-render.sh seg01 -- <your render command for ONE segment>
```
Record per segment: peak RSS, user+sys CPU seconds, wall time, input/output bytes.
Read `baseline.log`: sustained `memory some avg10` or `cpu some avg10` above ~10-20 means services are stalling.

## 2. Pick limits
- `MemoryMax` = RAM you can give renders in total (hard cap; exceeding it OOM-kills **inside the render's cgroup only**).
- `MemoryHigh` = about 85-90% of MemoryMax (soft throttle before the kill).
- `MemoryMax` >= (concurrent renders) x (peak RSS per segment) + headroom. If one segment's peak RSS alone exceeds what you can spare, containment cannot help: that task must go to another machine (that is Kita's case).
- `CPUWeight=20` (default 100): renders yield to other services under contention but still use idle CPU. Prefer this to `CPUQuota`, which wastes idle CPU. Add `CPUQuota=NNN%` only if you need a hard ceiling.
- Cap concurrency in the application (one render at a time first); ffmpeg-style tools also accept a thread limit.

## 3. Try it without changing any service
```
systemd-run --user --scope --slice=render.slice \
  -p MemoryHigh=6G -p MemoryMax=7G -p CPUWeight=20 -p IOWeight=20 \
  nice -n 15 <your render command>
```
(Use `sudo systemd-run --scope ...` if user cgroup delegation of memory/cpu controllers is unavailable; check with `systemctl --user show -p DelegateControllers`.)

## 4. Make it permanent
Put the same properties on the render service unit or a `render.slice` drop-in, then `systemctl daemon-reload`.

## 5. Re-measure and compare
Repeat step 1 with limits on. Success: other services' latency/PSI stay healthy and no OOM kills of non-render processes. Cost: renders may take longer. If that cost is acceptable, **stop here; Kita is not needed for this problem.**

## Not covered / unverified
- Whether your host uses cgroup v2 with memory and cpu controllers enabled (check `stat -fc %T /sys/fs/cgroup` returns `cgroup2fs`).
- GPU-encoder behavior, swap configuration, other services' memory needs.
