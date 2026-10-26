# Decisions

## ADR-001: Name is "Kita" (confirmed by owner). Package placeholder not needed.
## ADR-002: Contain before distribute
The real problem is Linux CPU/RAM exhaustion during rendering. Cheapest fix first: cgroup limits + concurrency cap (docs/contain-rendering.md). Offloading is justified only if contained rendering is still too slow, or a single task exceeds the memory budget.
## ADR-003: No platform code before the Stage 1 gate
Gate: render output correct on Mac; transfer overhead acceptable vs. execution; Mac runs unattended overnight; throttling alone insufficient. Otherwise stop or simplify.
## ADR-004: Intended stack when/if Stage 2 starts
Python, FastAPI, SQLite, filesystem artifacts, pull-based workers, OpenAPI contract, single coordinator. Workers pull; the coordinator never connects out.
## Deferred (each needs the stated trigger)
| Feature | Trigger |
|---|---|
| Execution-history estimator | >=30 runs per task type and explicit hints proven poor |
| Priority aging / deadlines | observed starvation or a real deadline use |
| Idle/power/allowed-hours checks | launchd/caffeinate proves insufficient |
| Dashboard | repeated manual sqlite queries |
| iPad/iPhone/TV workers | concrete task that needs them; OS limits verified first |
