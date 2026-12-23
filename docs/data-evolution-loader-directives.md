# Capture modes and column directives

How a derived schema tells dfe-loader what to write and which column directives the loader reads. Stage 3 of [data evolution](data-evolution.md) uses them to stop populating `_json` and `_raw`.

dfe-loader's `metadata.capture_mode` (`full`, `json_only`, `raw_only`, `extracted_only`) decides what it writes. `metadata.table_capture_modes` sets it per table. A `@capture_mode: <mode>` tag in the table's DDL comment beats both, so a hand-set tag overrides a derived schema's `capture_json` and `capture_raw`. The control plane says it through those two settings, which the engine compiles into the loader's per-table `table_capture_modes`. The column directive `@skip` on `_json` omits that one column from the insert.

A column's `expr` is a loader instruction. dfe-loader reads directives out of ClickHouse column COMMENTs and every one has an exact config-cascade equivalent. For column directives the order is the reverse of capture mode: config wins over the DDL comment.

| Annotation | Meaning |
|---|---|
| `@skip` | Omit the column from the insert entirely |
| `@default:value` | Substitute when the column is null or absent |
| `@source:path` | Source field path, with an optional `\| fallback` |
| `@computed:expr` | A [CEL](https://cel.dev/) expression producing this column's value |
| `@coerce:category` | Override the type category for coercion |

`@source` is the vocabulary dfe-schemas emits -- so a meta schema's `expr: "@source: host.name"` becomes a column comment, which is what tells the loader where to read that field from. So a derived schema keeps its base's `expr` unchanged and only overrides the index.

`@computed` takes a CEL expression.
