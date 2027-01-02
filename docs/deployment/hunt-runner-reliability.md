<!-- Project: dfe-engine (hunt runner behaviour and its telemetry) -->
# Hunt runner reliability

How the hunt runner behaves when a fire fails, when a rule matches too much and when rows arrive late. It also covers Sigma rules, which share statements. The metrics a part pushes are listed with it. The runner's other metrics are in the [observability standard](observability-standard.md#the-hunt-runner-pushes-its-metrics).

## Failed fires

A fire that fails holds its watermark, so the same fire stays due. The runner retries `hunts.failure_backoff_initial_seconds` (default 30, env `DFE_ENGINE_HUNTS_FAILURE_BACKOFF_INITIAL_SECONDS`) after the first failure, doubling to `hunts.failure_backoff_max_seconds` (default 600, env `DFE_ENGINE_HUNTS_FAILURE_BACKOFF_MAX_SECONDS`), jittered. An operator's run-now request goes through the wait once. It stays queued until a fire succeeds, and each failed attempt lists in the hunt's executions with its error.

The `reason` on the failure's log line and on `dfe_hunt_fire_failures_total` is the ClickHouse error category (`not_found` for a missing table) or the hunt's refusal (`empty_query`, which one rejected rule gives as well, `no_customers`, `unknown_customers`). A rule rejected for naming `_org_id` is skipped and the rest run: the fire completes, and its execution's `error` names the rule and why. Its windows are gone by the time it is edited, since the hunt's watermark moved on. The failure logs one line when it starts and again when its cause changes. It logs again every `hunts.failure_reminder_seconds` (default 3600, env `DFE_ENGINE_HUNTS_FAILURE_REMINDER_SECONDS`) for as long as it lasts. One INFO line follows when the hunt runs again. A missing table logs at WARN, since the hunt runs once the table exists, and any other cause at ERROR.

`hunts.measure_fire_cost` (default off, env `DFE_ENGINE_HUNTS_MEASURE_FIRE_COST`) runs the detection guard's alert-volume preview after every fire that completes and stores it on the fire's execution row. A preview that fails leaves the estimate empty, and the counts stop once together they pass the preview's timeout. It costs one count for each rule that runs by itself, each group of Sigma rules and each table read for different orgs, inside the fire's lease, which is why it is off by default. What the fire found stands for the Sigma rules, and an org a rule is held for isn't counted. Off, a fire records no estimate.

## The detection cap

A rule compiled into a hunt writes at most `hunts.max_detections_per_run` detection rows per run (default 1000, env `DFE_ENGINE_HUNTS_MAX_DETECTIONS_PER_RUN`), cut to `hunts.max_detections_per_run_ceiling` (default 10000, env `DFE_ENGINE_HUNTS_MAX_DETECTIONS_PER_RUN_CEILING`). A rule that matches more writes the cap plus one summary row: nil `matched_uuid`, `_json` of `{"dfe_capped": true, "matched": N, "written": cap, "rule_id": ...}`, and an `_org_id` when every match shares one, else none. The run logs one WARN line with the counts. A Sigma rule in a batch has the cap for each tenant id, and a summary row for each it passes it for.

The watermark advances and the run records as `completed`, so the same flood is not re-run whole next fire. The next fire's overlap re-reads the end of it, and writes up to the cap again from the matches the cap left out there. A hunt with a direct `query` rather than `rules` runs uncapped, and says so in an INFO line each time its specs load.

The table lists the failed-fire and cap metrics.

| Metric | Labels | Counts or records |
| --- | --- | --- |
| `dfe_hunt_fire_failures_total` | `hunt_id`, `reason` | failed fires |
| `dfe_hunt_fires_held_total` | `hunt_id` | fires held after a failure |
| `dfe_hunt_detections_capped_total` | `hunt_id`, `rule_id` | runs that hit the detection cap |
| `dfe_hunt_detections_dropped_total` | `hunt_id`, `rule_id` | matches the cap left unwritten |
| `dfe_hunt_alerts_total` | `hunt_id`, `outcome` | tries at an alert, by what the run then shows: `waiting`, `sent` or `failed` |

## Sigma rules run in batches

The Sigma rules of a hunt that read one table, write one table and mean the same events by their log source share a read, up to 1 MiB of SQL. The detections it finds are copied by a second statement, up to 10,000 or 8 MiB of them at a time. The detection cap holds for each rule and tenant id, so one org's flood never hides another's detections. The runner reads each rule's `bound_condition`, which a rule feed writes beside `where_clause`. Once someone edits either, or where the runner can't read the block, the rule runs from `where_clause` by itself, as any other rule does. Beside a batch it misses and rests like the rules in one.

A Sigma rule at fault misses the window and the hunt's other rules still read it, or the window moves on where none could. The runner finds the rule by cutting up the batch, then records the miss before the watermark moves. The miss shows under `missed_rules` in the hunt's detail and as a `failed` execution of the rule, with the window and the reason. Nothing reads that window for the rule later. These are the rule's own faults:

- Its text or the data it tests fails the statement, such as a dropped column, or fails in the runner.
- It doesn't compile, has no file, or it says more of itself than a detection carries: a title over 1 KiB, an author over 4 KiB, over 100 tags, a tag or severity over 256 bytes, or text with no UTF-8 form. A rule feed's pass rejects the same rule before writing it.
- In a hunt with `org_lists`, its entry names no list or one the hunt doesn't have.
- By itself it passes the limit on one statement's time, memory or result, twice, with a read of other rules in between that ran. Each batch at fault is retried only after another has run, so a limit every read passes is never one rule's fault.

## Retries after a miss

A rule that missed is tried at the next fire. After each further miss in a row it is left out of more fires, 1, then 3, then 7, for up to a day, and misses each of them. Back from a rest it has one try rather than two. The rules back from one share a fifth of the interval, or one statement's limit where that is longer, the longest rested first. One the time doesn't reach is a miss again. When every rule of the hunt is resting, all are tried. A hunt that fires daily or less often tries every rule each time. A change to the rule ends the wait. A restart of the runner forgets it, which costs one more round of cutting up.

A rule whose matches are too many for one result is read for an eighth of its orgs at a time, down to one org. It is read whole again an hour later, or two intervals where that is longer.

When one org's events hold up the hunt, that org is read apart from the others and after them. A rule that didn't get through that org's events is a miss, and its reason says for how many of the rule's orgs. Its execution is `completed`, because the other orgs were read. The runner's log names the org and nothing else does. The org rejoins the others when the hunt's batches are next written whole, usually within an hour or two intervals, whichever is longer, and is set apart again if it still holds them up.

## Limits and held windows

One statement of a batch may take `hunts.max_memory_usage` bytes of ClickHouse memory (default 6979321856, which is 6,656 MiB, env `DFE_ENGINE_HUNTS_MAX_MEMORY_USAGE`). Lower it on a small server. Set 0 where the hunt runner's ClickHouse user has a settings profile that pins the limit.

These hold the window instead, as any failed fire does:

- ClickHouse is short of memory, disk, connections or query slots, or fails in a way that isn't the rule's. The failure never counts towards [auto-disable](../data-plane/hunt-schedule-smoothing-reference.md#auto-disable).
- The source or results table can't be read.
- The write stored fewer events than the read found, and still did when tried again.
- The results table takes no row, not even the one that says a rule's detections couldn't be stored.
- Tries that failed took longer than the hunt's interval, at least 5 minutes and at most an hour. The next fire carries on with the rules this one didn't reach.
- ClickHouse didn't record the misses.
- The runner lost the hunt's lease, so another replica may have it. It stops before its next write and records nothing.

A hunt that is behind, as after an outage, reads up to an hour or two intervals in one fire, whichever is longer. After a fire that fails, or once the runner has started, it reads one interval and doubles that with each fire that completes. It fires again at the next poll until it has caught up, and the detection cap is for a fire, however long its window. Each statement of a batch, one that was cut up included, may run for a fifth of the interval, at least a minute, times the intervals its window covers, and at most 30 minutes. Every other statement the runner sends, a hand-written rule's included, has 300 seconds.

| Metric | Labels | Records |
| --- | --- | --- |
| `dfe_hunt_rules_missed` | `hunt_id` | rules that missed the last completed fire |

## Known limits

- A crash, or a connection lost during a write, can store a detection twice.
- An event stored twice with two load times can be detected in two windows.
- Two events of one org with the same `_uuid` are one to a rule that matches both.
- An event that leaves the source between the read and the write, as a TTL takes it, fails that try. The next doesn't find it, and nothing but the first try's log line says so.
- A rule that is the only one of its hunt and passes a statement's limit holds the hunt, because no other read shows that the server was well.
- An alert that fails to send is tried again for `hunts.alert_retry_seconds` (a day by default), and a destination can get it twice. Where one doesn't answer, or answers 429 or a 5xx, its other waiting alerts are put off. A hunt's run list shows each alert as `waiting`, `sent` or `failed`, with why and when it is next tried.
- An alert ends unsent when its hunt is deleted, and for a destination that is disabled or taken off the hunt.
- A fire that runs again adds its new matches to the message still waiting. That message holds the first ten and counts the rest, and always says when the runner stopped the hunt. The day counts from the first message.
- A fire that runs again waits at most one lease (300 seconds) for a resend of its alert, then writes its row, so a destination can get that message twice.
- After a runner is killed, or a write isn't confirmed, the next try's alert counts every detection stored since that fire first wrote. Some may have been in an earlier message.
- An org added to a hunt is read from the hunt's watermark on, so its earlier events aren't.

## Late rows: the safe horizon and the overlap

A row with its `_timestamp_load` inside a fire's window, but not yet on the replica the hunt reads, is otherwise never matched. Two layers stop that, both on by default.

The safe horizon is the newest `_timestamp_load` every replica holds, and a hunt never reads past it. The runner reads it before claiming a fire. It is the server clock less the largest `absolute_delay` over the hunt's source and detection tables, less a 10 s commit allowance once any replica is behind. Each replica reports its own delay in `system.replicas`, so the runner asks every one, which takes the `READ ON REMOTE` grant. While one doesn't answer, 60 s goes on the largest delay known. Without the grant the runner asks the replica answering and logs one WARN line, so a row another replica lacks can be missed. The other single-replica case is a server that names no cluster. When the horizon is short of the fire, the fire stays due and unclaimed.

`hunts.safe_horizon_max_deferral_seconds` (default 300, cut to the hunt's interval, env `DFE_ENGINE_HUNTS_SAFE_HORIZON_MAX_DEFERRAL_SECONDS`) caps the hold, counted from the first poll it held across every fire since. Past it the fire runs anyway and logs one WARN line. It records the horizon it ran short of, and the next fire re-reads from there. A read that fails holds the fire as unknown lag, timed on the runner's clock, and if the cap lets it run, the next fire re-reads its whole window. `hunts.safe_horizon` (env `DFE_ENGINE_HUNTS_SAFE_HORIZON`) turns the layer off.

Each rule re-reads `hunts.window_overlap_seconds` before its watermark (default 120, at least 10, env `DFE_ENGINE_HUNTS_WINDOW_OVERLAP_SECONDS`) and leaves out every source row it detected before, keyed on hunt, rule and the matched row's `_uuid`. A row that becomes readable within the overlap plus the deferral cap is never missed, and a later one is. The dedupe reads the answering replica's detections. A duplicate detection and notification is possible when the cap lets a fire run as that replica's detection table lags, and in the [cases above](#known-limits). A direct `query` cannot skip what it saw, so it reads no overlap.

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
