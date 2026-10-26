# Integration plan: video-factory, and the other repos

Read-only survey of `amitauti/video-factory` (commit 4e72469, shallow clone) and the READMEs of your other recently active repos. I changed nothing in them. Findings are from reading code and docs, not from running anything.

## What video-factory actually is
Remotion (TypeScript/React) rendering through headless Chrome, frames piped into x264. Per its own docs: 1440p60 master, x264 `slow` CRF 14 capped at 24 Mbps, **CPU-saturated at about 6.5 fps** (about 73 minutes for a 7:26 video), memory footprint 2.2 GB (1 worker) to 9.1 GB (4 workers x 3 tabs), a kernel OOM kill when it ran inside a 4 GiB scope, and a documented fix (Chrome shared memory on `/dev/shm`, workers x tabs chosen from the cgroup's real `memory.max`). So the containment work I proposed in my first message **already exists in the app**. The remaining pain is that rendering saturates the CPU for over an hour, which is exactly what offloading addresses.

## The natural Kita task: one segment
`tools/stage_lib/segments.js` already cuts the render into independent, whole-GOP segments (600 frames = 10 s, closed GOP, IDR at each segment start), renders them in parallel, and joins them by stream copy with the narration muxed separately. A segment is an independent unit with a resume key (`resume_key.js` hashes props, transcript, `src/`, Remotion version, encode profile, ffmpeg args, segment plan).

Sizes (measured from the repo checkout, not from a run): `src/` 364 KB, `assets/` 52 KB, `public/` 264 KB, plus the stage props JSON and `words.json`. Output at most about 30 MB per 10 s segment (24 Mbps cap x 10 s). Transfer over Tailscale should be seconds against roughly 90 s of render per segment at 6.5 fps. **Transfer is not the bottleneck for this workload; compute is.** (Estimate, to be measured.)

## Proposed task (not built: it touches the video-factory repo, which I was only asked to read)
```
task_type  = videofactory.render_segment   task_schema = 1
inputs     = stage_props (stage.props.json), words (words.json)
params     = { profile: "youtube", start, end, index, repo_commit, segment_key, tabs }
outputs    = segment.mp4, report.json   (report: fps, chrome/ffmpeg/x264/node versions, peak memory)
requires   = tags like "repo:video-factory@<commit>" (advertised by the worker only when its checkout matches)
```
Pieces to build, in this order:
1. **In video-factory:** a small CLI `tools/render-segment` that renders exactly one frame range to one mp4 using the existing `renderStageFrames` + `createEncoder` (the same code `renderSegmented` calls per segment). It must stay the single authority for pixels; Kita must not reimplement rendering.
2. **In Kita (or the video-factory repo):** a Python handler module registering `videofactory.render_segment`: validate params, check the local checkout is at `repo_commit`, recompute the segment key and refuse (`retryable=false`, code `engine_mismatch`) if it differs, then run the CLI with an argv list.
3. **In the application:** a variant of `make-video`'s render step that plans segments (`planSegments`), submits one Kita job per segment (idempotency key = segment key + index), waits, downloads, then does its existing join and mux. Resume still works because segment files and keys are unchanged.
4. Worker machines need Node, `npm ci` at the same commit, Chrome via Remotion, and ffmpeg. The Mac needs all of that installed; **nothing here has been tried on macOS**.

## Risks specific to this workload
- **Seams between machines.** The key does not include the Chrome, ffmpeg or x264 *binary versions*, so a Mac segment and a Linux segment could differ slightly at the pixel/rate-control level while still joining cleanly (closed GOP). Whether that is visible is unknown; test with `tools/qa` and a frame diff at boundaries before trusting mixed-machine renders. The report.json versions let you detect drift.
- **"GPU makes it very fast" is a hypothesis, not a finding.** The encoder is software x264 (CPU), and Chrome's frame capture on a Mac GPU is unexplored. Apple-silicon CPU cores may still beat the Linux box. Measure segment fps on the Mac before planning around GPUs. Kita can already route by capability tags if a GPU path proves worthwhile.
- **iPad/iPhone:** not applicable to Remotion/Chrome/x264 as built. Mobile workers stay deferred.
- **Pace guard and render lock** in video-factory assume one local render per video; a distributed render needs its own guard semantics (exit codes, stop/status). Decide what `make-video --stop` should mean before wiring this.

## Stage 1 gate for video (what to measure first, by hand, before any integration code)
On the Mac: clone video-factory at the same commit, `npm ci`, and render one 600-frame segment with the existing tooling (`render-stage --frames 0-599` per its usage text, if its "refuses by hand" guard permits; otherwise a throwaway script calling `renderStageFrames`). Record fps, peak RSS, wall time. Compare to the same segment on Linux when idle, and when the box is busy. If Mac fps x segments clearly beats what you can spare on Linux, build steps 1-3. If not, stop: Kita still stands as a generic runner, but this workload does not justify it.

## Other repos (README-level only)
| Repo | Fit |
|---|---|
| strategy-radar | **Best second real client.** Backtests are CPU-bound, pure and parameter-sweepable; its tests enforce that `strategies/` has no I/O, clock or randomness imports, which is exactly the "pure computation task" Kita prefers. Not examined beyond its README. |
| common-capabilities | Your standard for products (Docker image, `version`/`health`/`facts` contract, conformance check, wrapper). Kita has `/v1/health` and a version but is **not** conformant; run `conformance/check.sh` against it before treating it as a product. Not verified. |
| wealthos | Local, private, runs on your MacBook with financial data. Keep it away from Kita; a Mac worker should run as a separate low-privilege user so handlers cannot read it (see docs/setup.md note below). |
| trading-platform | Latency-critical, no strategy code yet. Not a candidate. |
| opportunity-radar, content-factory | Light weekly/check jobs; no load problem. |
| lingobridge | Root README not found; not assessed. |

Security note for a shared MacBook: the worker runs approved handlers as the worker's OS user with that user's file access and network. If the Mac holds WealthOS data, create a dedicated macOS user for the Kita worker. A subprocess is not a sandbox.
