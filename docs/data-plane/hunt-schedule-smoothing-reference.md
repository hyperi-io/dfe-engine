<!--
  Project:   dfe-engine
  File:      docs/data-plane/hunt-schedule-smoothing-reference.md
  Purpose:   The settings and metrics of hunt schedule smoothing
  License:   BUSL-1.1
  Copyright: (c) 2026 HYPERI PTY LIMITED
-->

# Hunt schedule smoothing - cost, settings and metrics

What a hunt costs, the settings, auto-disable and the metrics the loop emits. How the loop works is in [hunt schedule smoothing](hunt-schedule-smoothing.md).

## What a hunt costs

Per hunt, per fire, over a trailing window (`hunts.smoothing.window_days`), at the quantile `hunts.smoothing.cost_quantile` (0.95):

$$
m_i = \operatorname{p95}_{\text{fires}}\bigl(\max \texttt{memory\_usage}\bigr), \qquad
d_i = \operatorname{p95}_{\text{fires}}\Bigl(\sum \texttt{query\_duration\_ms}\Bigr), \qquad
c_i = \operatorname{p95}_{\text{fires}}\Bigl(\sum \texttt{cpu\_us}\Bigr)
$$

```text
for each hunt i, over its fires in the trailing window:
    m_i = p95 of each fire's max(memory_usage)        the fire's peak memory
    d_i = p95 of each fire's sum(query_duration_ms)   the fire's duration, in buckets
    c_i = p95 of each fire's sum(cpu_us)              the fire's CPU time
```

`query_log_archive` carries `cpu_us` in its current schema (`tables/internal/query_log_archive.yaml` in dfe-schemas), and the applier swaps the new SELECT into an older view in place. On an archive still without the column, duration stands in for CPU and the runner logs that once. A hunt with no rows in the window stays on its current offset. A missing archive leaves every hunt where it is and logs once.

On ClickHouse Cloud `system.query_log` is per node, and a server upgrade can rename it under the view (ClickHouse issue 124177, fixed in 124217). A view that has stopped filling shows as every hunt's cost going stale, and the loop stops moving anything rather than move on old numbers.

## Settings

The table gives each setting, its default and what it does. The list under it gives the detail.

| Setting | Default | Meaning |
| --- | --- | --- |
| `hunts.smoothing.enabled` | false | The master switch |
| `hunts.smoothing.cycle_seconds` | 300 | How often the leader runs a cycle |
| `hunts.smoothing.bucket_seconds` | 30 | Delta, the load curve's resolution |
| `hunts.smoothing.window_days` | 7 | The trailing window the costs come from |
| `hunts.smoothing.cost_quantile` | 0.95 | The quantile that stands for a hunt's cost |
| `hunts.smoothing.max_step_fraction` | 0.1 | The most an offset moves per cycle |
| `hunts.smoothing.hysteresis` | 0.01 | The least relative drop that keeps a move |
| `hunts.smoothing.cooldown_cycles` | 2 | Cycles a moved hunt sits out |
| `hunts.smoothing.weight_memory` | 0.5 | w_m, with w_c = 1 - w_m |
| `hunts.smoothing.memory_cap_bytes` | 0 | M_cap for the hard constraint |
| `hunts.smoothing.horizon_max_seconds` | 86400 | Cap on the hyperperiod H |
| `hunts.autodisable.enabled` | true | Stop a hunt that keeps tripping a resource limit |
| `hunts.autodisable.failures` | 3 | Resource-limit failures that stop a hunt |
| `hunts.autodisable.window_seconds` | 3600 | The window those failures are counted over |
| `smoothing.settling_period` | - | Design only, see the top of the main page |

- `cost_quantile`: the quantile over a hunt's fires in the window that stands for its cost.
- `max_step_fraction`: the share of its interval an offset moves at most.
- `hysteresis`: the least relative drop in the objective that keeps a move.
- `memory_cap_bytes`: 0 reads `max_server_memory_usage`.
- `horizon_max_seconds`: the cap on H, the least common multiple of the intervals.
- `hunts.autodisable.enabled`: the runner stops a hunt that keeps tripping a resource limit, outside the smoothing flag.
- `hunts.autodisable.failures`: resource-limit failures inside the window that stop it.
- `smoothing.settling_period`: design only, not in the 2.2.3 beta.

Environment form: `DFE_ENGINE_HUNTS_SMOOTHING_<SETTING>`. Fixed in code, not settings: the tie-break blurs the curve 3, 7 and 15 buckets wide, and the two observed gauges look back one hour.

## Auto-disable

Rescheduling fixes contention and nothing else. A query that busts the memory limit on its own busts it at 3am too, and moving it changes nothing. So the runner stops that hunt itself, smoothing flag or not: `hunts.autodisable.failures` resource-limit failures (codes 241, 158, 201) inside `hunts.autodisable.window_seconds` stop it, 3 in an hour by default. When and why land in `hunt_state` and on the hunt list, `hunt_autodisabled_total{hunt_id,reason}` counts it, and the hunt's alert destinations get the reason. Only a human brings it back, with `PUT /api/v1/hunts/{id}` naming `enabled: true` or Re-enable in the console, and an edit that leaves `enabled` alone leaves the stop alone. Backing off the interval of a hunt that runs into itself is still design only.

## Metrics

The leading runner emits these each cycle, through scalo's OTel exporter ([observability-standard.md](../deployment/observability-standard.md)):

- `dfe_hunt_smoothing_enabled` (every runner, 1 when the flag is on), `dfe_hunt_smoothing_flatness` (peak/mean of P), `dfe_hunt_smoothing_objective` (J).
- `dfe_hunt_cost_mem_bytes{hunt}`, `dfe_hunt_cost_duration_ms{hunt}`.
- `dfe_hunt_phase_offset{hunt}`, `dfe_hunt_phase_shift_total{hunt}`.
- `dfe_hunt_observed_overlap_peak`, `dfe_hunt_observed_mem_peak_bytes` and `dfe_hunt_observed_cpu_wait_seconds`: what the archive saw over the trailing hour, the most hunt queries finishing in one bucket, the largest summed peak memory, and the CPU wait those queries summed, 0 on an archive without `cpu_wait_us`. These are the server's own numbers, not the model's, so the two can be checked against each other.

J trending down is the loop working. J low and flat is settled. Peak over mean is not monotone, the variance is. The runner's own `dfe_hunt_backlog`, `dfe_hunt_runs_total` and `dfe_hunt_overruns_total` ship already.
