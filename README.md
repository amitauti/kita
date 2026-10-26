# Kita

A small task runner for offloading independent jobs from a busy Linux server to other trusted machines.

**Status: Stage 0.** No platform code exists yet. Current work:
1. `docs/contain-rendering.md` - limit renderer CPU/RAM on Linux (likely solves most of the problem).
2. `tools/` - measurement scripts (`pressure-snapshot.sh`, `oom-history.sh`, `measure-render.sh`).
3. Stage 1 experiment (one real render on the Mac) only if step 1 is insufficient.

See `docs/decisions.md` for decisions and deferred features.
