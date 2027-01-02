# Field mapping layer

Naming-standard views let a query written in Sigma, Elastic ECS, Splunk CIM, OCSF or your own field names run against DFE tables. A source opts in, and its deploy creates a ClickHouse VIEW named `{table}_{standard}` (for example `windows-audit_ecs`).

A standard is data: any name matching `[a-z][a-z0-9_]*` that has a field map. A source naming a standard with no map is rejected with the list of known ones.

## Which standard a view uses

A source lists its views:

```yaml
views:
  - {}                 # the deployment's default standard
  - standard: cim      # a named one
```

The default is the setting `fieldmap.default_standard` (`DFE_ENGINE_FIELDMAPS_DEFAULT_STANDARD`), shipped as `ecs`. A view that follows the default takes no `field_map` or `custom_mappings`, because both are written in one standard's field names.

## Where the maps come from

Maps are YAML files at `{standard}/_default.yaml` or `{standard}/{source}.yaml`, in two layers:

- the maps the installed dfe-schemas ships, read in place
- the operator's `fieldmaps/` directory, whose file for a standard and source replaces the shipped one

The API writes to the operator's directory, so a map posted for a shipped standard replaces the shipped one. With no directory configured the shipped maps are read-only. A map file changed on disk, in either place, takes effect within 30 seconds.

A file with a key or a value a map can't hold is answered 422, naming the file and the key.

`fieldmap.default_standard` must have a map, or the engine refuses to start and lists the standards that do.

## How a field is chosen

The mapping for a field is the first layer that names it, highest priority first.

| Priority | Layer | Description |
| --- | --- | --- |
| 1 (highest) | inline `custom_mappings` | Per-source overrides, win per field |
| 2 | registry override map | The view's `field_map` pin, else the source name |
| 3 | default map | The standard's `_default` map |

A `field_map` pin (`"{standard}/{name}"` or a bare name) replaces the source-name convention, so several sources can share one map.

A mapping value is a column name, or a target naming a column, a path inside `_json`, or both:

```yaml
mappings:
  Image: process_executable
  CommandLine: {column: process_command_line, json_path: CommandLine}
  EventID: {json_path: EventID, type: UInt32}
```

The view reads the column when the table has it, else the `_json` path, else it leaves the field out. A `_json` path is also left out when its field name is a column on the table, because the alias would hide that column, unless the view sets `include_source_columns: false`. A view with no readable field is not created.

In a `json_path`, `process.args[1]` reads one item of a list, counted from 0. The number has up to four digits. A list inside `_json` has to hold text alone.

A standard's `_default` map may also have a `sigma` key, which says how a Sigma rule's fields are renamed to that standard ([sigma-rules.md](sigma-rules.md#which-field-a-rule-reads)). An operator's `_default` file without one keeps the shipped renaming.

A `_json` value without a `type` reads as `Nullable(String)`. With one, a row whose value doesn't convert reads NULL.

```sql
CREATE OR REPLACE VIEW {db}.`windows-audit_sigma` AS
SELECT
    CAST(_json.`CommandLine` AS Nullable(String)) AS `CommandLine`,
    `process_executable` AS `Image`,
    *
FROM {db}.`windows-audit`;
```

A view is never created over a table that holds its name. The deploy lists it in `views_skipped`.

## When views are rebuilt

A source deploy builds its views. The engine also rebuilds the views of deployed sources at start and when the loaded field maps change, whether through the API or a file. It applies the views whose SQL changed, so a new dfe-schemas release, an edited map or a new default needs no redeploy. A changed schema file takes effect at the next deploy.

The same pass drops a view the engine created once it has no readable field or its source stops declaring it, such as the old default's view. It never drops a table. It drops and replaces views by name, so give a view of your own a name that isn't `<table>_<standard>`. Where a changed default puts two views of one source on one standard, or one fails to render, it drops none of that source's views.

The pass runs in the background. It works one source at a time, in the turn a deploy takes and under the schema lease. A view that fails is logged, retried with back-off and doesn't stop the others.

The builder is `src/dfe_engine/fieldmap/remap_view.py` and the pass `src/dfe_engine/source/view_converge.py`.

Views store nothing and are computed at query time. Consumers: query views and [direct SQL](query-api.md#direct-sql) of the query API, and the Observe explore UI. Detection rules read the source's table, not a view.
