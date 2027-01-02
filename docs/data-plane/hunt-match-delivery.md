<!--
  Project:   dfe-engine
  File:      docs/data-plane/hunt-match-delivery.md
  Purpose:   How a hunt or rule match is delivered, to what, and how to configure it
  License:   BUSL-1.1
  Copyright: (c) 2026 HYPERI PTY LIMITED
-->

# How a hunt match reaches a person

A match is a row in a ClickHouse table. When the hunt names an alert destination, the runner sends one message as well for each fire that matched.

The hunt runner runs each rule of a hunt on the hunt's schedule. Each row the rule matches is written, in full, to the hunt's target table, up to a cap. The default is `detection` in the data database (`<data database>.detection`). A hunt or one of its rules can name another table.

Each run is capped at `hunts.max_detections_per_run` rows per rule (`DFE_ENGINE_HUNTS_MAX_DETECTIONS_PER_RUN`), or per rule and tenant id where the rules [run in batches](../deployment/hunt-runner-reliability.md#sigma-rules-run-in-batches). A rule hitting its cap is logged and counted in the `detections_capped` metric. The runner is described in [hunt-runner-scaling.md](hunt-runner-scaling.md) and the rules in [source-detections.md](source-detections.md).

A person finds a match by searching the detection table in Observe, embedded in the console, or through the [query API](query-api.md). Observe's alerting is switched off for DFE rules, so its webhooks and alert history stay empty.

## Alert destinations

A destination is a name and an [Apprise](https://github.com/caronc/apprise) URL, which covers Slack, email, PagerDuty, Teams and about 90 other services. The URL holds its credential, so the API masks it on every read.

The hunt runner sends from its own pod, so a create or a URL change refuses a scheme Apprise has no service for (422 `unsupported_url_scheme`) and a host on a loopback, link-local or cloud metadata address (422 `host_blocked`). The webhook schemes (`json`, `form`, `xml` and `apprise`, each with its `s` form) have their host resolved for that check. Any other scheme's host is checked as written, because for most services it is part of the credential. A private network host is allowed.

Create destinations through `POST /api/v1/alerts/destinations`, then `PUT` and `DELETE` on `/api/v1/alerts/destinations/{name}`. A name starts with a letter or digit and holds letters, digits, `.`, `_` and `-`, at most 128 characters. Deleting a hunt also deletes the destinations only it uses. When that delete goes to review they stay, so delete them once it merges. Deleting a destination takes it out of every hunt that names it, in one commit. When that commit goes to review the destination is removed at once. A caller held to some orgs can't change or delete a destination that another org's hunt uses.

The engine keeps a destination in two places:

- The URL and the enabled flag, as JSON `{"url": ..., "enabled": ...}`, in the secrets backend (`settings.secrets`) at `alert-destinations/<name>`. With the `file` provider that is `<secrets.path>/alert-destinations/<name>`, with `aws` it is `<name_prefix>/alert-destinations/<name>`, and with `openbao` it is `alert-destinations/<name>` in the KV mount.
- The description and owning hunt, one YAML file per destination in `hunts.alert_destinations_dir` (`DFE_ENGINE_HUNTS_ALERT_DESTINATIONS_DIR`). The API lists destinations from this directory, and an empty value turns the API off.

A hunt lists the destinations it wants under `alerts.destinations`, with [CEL](https://cel.dev/) ([spec](https://github.com/cel-expr/cel-spec/blob/master/doc/langdef.md)) triggers over `result_count`, the rows the fire wrote:

```yaml
alerts:
  destinations:
    - slack-dfe-alerts
  triggers:
    - when: "result_count >= 10"
```

With no trigger the default is `result_count > 0`. Creating a destination with a `hunt_name` adds it to that hunt's list. `PUT` and `DELETE` on `/api/v1/hunts/{name}/alert-destinations/{destination}` add a stored destination to a hunt and take it off again, without changing the destination. They need the right to edit the hunt and go to review where a hunt edit does. `GET /api/v1/alerts/destinations?hunt={name}` marks a change that waits with `pending_change`, its branch and its pull request. Apprise URLs in `hunts.alert_channels` (`DFE_ENGINE_HUNTS_ALERT_CHANNELS`) go to every hunt.

## What the runner sends

After a fire commits its rows, the runner checks the hunt's `alerts` block. If a trigger holds, it writes the alert on the fire's run row, moves the watermark and sends one message through Apprise. The message has the hunt, the customers and `result_count`, the rows the fire wrote. Under them each rule that matched has a line with its severity, its name and how many records it matched, the most severe first. After 10 rules the rest are counted.

A hunt can set its own `alerts.title_template` and `alerts.body_template`. They take `{hunt_name}`, `{customer}`, `{result_count}`, `{rule_name}`, `{severity}` (the highest that matched) and `{matches}` (the lines above).

- One message per fire, however many rows it wrote. 10,000 matches in a window is one message.
- Triggers see `result_count` and nothing else. The runner does not read the matched rows back, so a trigger over a row field such as `severity` never fires.
- Destinations are read from the secrets backend on every fire, so a change through the API reaches the next fire with no restart.
- A destination that is down, or a secrets backend that cannot be read, is tried again for `hunts.alert_retry_seconds` (a day by default) and the fire stands. [Known limits](../deployment/hunt-runner-reliability.md#known-limits) says when an alert ends unsent.
- The runner reads each destination by name from the secrets backend its `settings.secrets` names, which has to be the engine's. On `openbao` and `aws` it needs read access to `alert-destinations/*` and nothing of the engine's volume.
- The `file` directory sits on the engine's volume. On docker the runner mounts `<secrets.path>/alert-destinations` read-only at the same path, and the engine creates that directory at startup so the mount finds it. On Kubernetes no runner pod can mount the engine's volume, so `hunts.alert_destinations_secret` (`DFE_ENGINE_HUNTS_ALERT_DESTINATIONS_SECRET`) names a Secret the engine writes each destination into as well, one key per name. The engine needs `get` and `update` on that one Secret, and the runner mounts it read-only at `<secrets.path>/alert-destinations` with the `file` provider. Every engine startup brings the Secret back into step, so one recreated empty is refilled.

There is no cooldown: a hunt that matches on every fire sends a message on every fire.
