# Capture modes and column directives

How a derived schema tells dfe-loader what to write, and the column directives the loader reads. Stage 3 of [data evolution](data-evolution.md) uses them to stop populating `_json` and `_raw`.

dfe-loader's `metadata.capture_mode`
(`full`, `json_only`, `raw_only`, `extracted_only`) decides what it writes, with
`metadata.table_capture_modes` for per-table control, and a
`@capture_mode: <mode>` tag in the table's DDL comment overrides both. The column directive
framework's `@skip` on `_json` omits that one column from the insert. The control plane says it
through a derived schema's `capture_json` and `capture_raw`, which the engine
compiles into the loader's per-table `table_capture_modes`.

A column's `expr` is a loader instruction. dfe-loader reads directives out of ClickHouse column
COMMENTs, and every one has an exact config-cascade equivalent. Config wins over
the DDL comment.

| Annotation | Meaning |
|---|---|
| `@skip` | Omit the column from the insert entirely |
| `@default:value` | Substitute when the column is null or absent |
| `@source:path` | Source field path, with an optional `\| fallback` |
| `@computed:expr` | A CEL expression producing this column's value |
| `@coerce:category` | Override the type category for coercion |

`@source` is the vocabulary dfe-schemas emits -- so a meta schema's
`expr: "@source: host.name"` becomes a column comment, which is what tells the
loader where to read that field from. So a derived schema keeps its
base's `expr` unchanged and only overrides the index.

CEL also appears at `@computed` on a column. Routing CEL is held to the Fast
profile because it runs against every record.
