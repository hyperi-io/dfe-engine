<!-- Project: dfe-engine (hunt runner behaviour and its telemetry) -->
# Hunt runner reliability

How the hunt runner behaves when a fire fails, when a rule matches too much and when rows arrive late. Each section lists the metrics it pushes. The runner's other metrics are in the [observability standard](observability-standard.md#the-hunt-runner-pushes-its-metrics).

## Failed fires and the detection cap

A fire that fails holds its watermark, so the same fire stays due. The runner retries `hunts.failure_backoff_initial_seconds` (default 30, env `DFE_ENGINE_HUNTS_FAILURE_BACKOFF_INITIAL_SECONDS`) after the first failure, doubling to `hunts.failure_backoff_max_seconds` (default 600, env `DFE_ENGINE_HUNTS_FAILURE_BACKOFF_MAX_SECONDS`), jittered. An operator's run-now request goes through the wait once. It stays queued until a fire succeeds, and each failed attempt lists in the hunt's executions with its error.

The `reason` on the failure's log line and on `dfe_hunt_fire_failures_total` is the ClickHouse error category (`not_found` for a missing table) or the hunt's refusal (`empty_query`, which one refused rule gives as well, `no_customers`, `unknown_customers`). A rule refused for naming `_org_id` is skipped and the rest run: the fire completes, and its execution's `error` names the rule and why. Its windows are gone by the time it is edited, since the hunt's watermark moved on. The failure logs one line when it starts and again when its cause changes. It logs again every `hunts.failure_reminder_seconds` (default 3600, env `DFE_ENGINE_HUNTS_FAILURE_REMINDER_SECONDS`) for as long as it lasts. One INFO line follows when the hunt runs again. A missing table logs at WARN, since the hunt runs once the table exists, and any other cause at ERROR.

`hunts.measure_fire_cost` (default off, env `DFE_ENGINE_HUNTS_MEASURE_FIRE_COST`) runs the detection guard's alert-volume preview after every fire that completes and stores it on the fire's execution row. A preview that fails leaves the estimate empty. It costs one count per compiled rule inside the fire's lease, which is why it is off by default. Off, a fire records no estimate.

A rule compiled into a hunt writes at most `hunts.max_detections_per_run` detection rows per run (default 1000, env `DFE_ENGINE_HUNTS_MAX_DETECTIONS_PER_RUN`), cut to `hunts.max_detections_per_run_ceiling` (default 10000, env `DFE_ENGINE_HUNTS_MAX_DETECTIONS_PER_RUN_CEILING`). A rule that matches more writes the cap plus one summary row: nil `matched_uuid`, `_json` of `{"dfe_capped": true, "matched": N, "written": cap, "rule_id": ...}`, and an `_org_id` when every match shares one, else none. The run logs one WARN line with the counts.

The watermark advances and the run records as `completed`, so the same flood is not re-run whole next fire. The next fire's overlap re-reads the end of it, and writes up to the cap again from the matches the cap left out there. A hunt with a direct `query` rather than `rules` runs uncapped, and says so in an INFO line each time its specs load.

The table lists the failed-fire and cap metrics.

| Metric | Labels | Counts or records |
| --- | --- | --- |
| `dfe_hunt_fire_failures_total` | `hunt_id`, `reason` | failed fires |
| `dfe_hunt_fires_held_total` | `hunt_id` | fires held after a failure |
| `dfe_hunt_detections_capped_total` | `hunt_id`, `rule_id` | runs that hit the detection cap |
| `dfe_hunt_detections_dropped_total` | `hunt_id`, `rule_id` | matches the cap left unwritten |

## Late rows: the safe horizon and the overlap

A row with its `_timestamp_load` inside a fire's window, but not yet on the replica the hunt reads, is otherwise never matched. Two layers stop that, both on by default.

The safe horizon is the newest `_timestamp_load` every replica holds, and a hunt never reads past it. The runner reads it before claiming a fire. It is the server clock less the largest `absolute_delay` in `system.replicas` over the hunt's source and detection tables, less a 10 s commit allowance once any replica is behind. When the horizon is short of the fire, the fire stays due and unclaimed.

`hunts.safe_horizon_max_deferral_seconds` (default 300, cut to the hunt's interval, env `DFE_ENGINE_HUNTS_SAFE_HORIZON_MAX_DEFERRAL_SECONDS`) caps the hold, counted from the first poll it held across every fire since. Past it the fire runs anyway and logs one WARN line. It records the horizon it ran short of, and the next fire re-reads from there. A read that fails holds the fire as unknown lag, timed on the runner's clock, and if the cap lets it run, the next fire re-reads its whole window. `hunts.safe_horizon` (env `DFE_ENGINE_HUNTS_SAFE_HORIZON`) turns the layer off.

Each rule re-reads `hunts.window_overlap_seconds` before its watermark (default 120, at least 10, env `DFE_ENGINE_HUNTS_WINDOW_OVERLAP_SECONDS`) and leaves out every source row it detected before, keyed on hunt, rule and the matched row's `_uuid`. A row that becomes readable within the overlap plus the deferral cap is never missed, and a later one is. The dedupe reads the answering replica's detections. A duplicate detection and notification is possible when the cap lets a fire run as that replica's detection table lags, and at no other time. A direct `query` cannot skip what it saw, so it reads no overlap.

| Metric | Counts or records |
|---|---|
| `dfe_hunt_safe_horizon_deferrals_total` | polls that held a fire |
| `dfe_hunt_safe_horizon_deferrals_per_fire` | polls a fire waited before it ran |
| `dfe_hunt_safe_horizon_cap_reached_total` | fires the deferral cap let run short of the horizon |
| `dfe_hunt_safe_horizon_seconds_behind` | lag at each read |
| `dfe_hunt_safe_horizon_query_duration_seconds` | time of each read |
| `dfe_hunt_safe_horizon_unreadable_total` | reads that failed |
| `dfe_hunt_safe_horizon_cap_ran_with_target_lag_total` | capped fires run as the detection table lagged |
| `dfe_hunt_overlap_rows_reread_total` | source rows re-read in the overlap |
| `dfe_hunt_duplicates_skipped_total` | detections found in the read window |
| `dfe_hunt_detection_latency_seconds` | a matched row's `_timestamp_load` to its detection's insert |
