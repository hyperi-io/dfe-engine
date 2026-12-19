# Schema system - engine class reference

The engine classes that turn schema YAML (from the dfe-schemas repo) into
ClickHouse DDL. The YAML FORMAT itself (version tree, column fields, types,
attributes, use cases, @directives) is documented in the dfe-schemas repo
(<https://github.com/hyperi-io/dfe-schemas/blob/main/docs/meta-schema.md>). This page is the code-side lookup. Concept
overview: [schema.md](schema.md).

## File map

The table lists each source file that holds a schema class and what the file defines. Paths are under `src/dfe_engine/` unless the row names dfe-schemas.

| File | What it contains |
| --- | --- |
| `source/models.py` | `SchemaColumn`, `SourceSchema`, `Source` and more |
| `source/type_registry.py` | `TypeRegistry`, `ResolvedType` |
| dfe-schemas `registries/types.yaml` | Primitives and the constraints on them |
| `source/engine_registry.py` | `EngineRegistry` |
| `schema/schema_loader.py` | `SchemaLoader` |
| `schema/schema_ddl.py` | `DDLGenerator`, `DDLConfig` |
| `schema/schema_builder_v2.py` | `SchemaBuilderV2`, `SchemaBuildResult` |
| `schema/schema_manager.py` | In-memory version edits |
| `schema/applier.py` | `SchemaApplier`, `ManifestApplier`, `plan_source_table` |
| dfe-schemas `dfe_schemas/clickhouse.py` | `PlatformProbe`, `engine_clause` and more |
| `fieldmap/view_generator.py` | `ViewGenerator` |

What each file does:

- `models.py` holds the Pydantic models `SchemaColumn`, `SourceSchema`, `SourceHeader` and `Source`.
- `type_registry.py` holds `TypeRegistry` and the `ResolvedType` dataclass.
- `types.yaml` lists the primitives, the use_case constraints, the attribute constraints and the `ch_override` catalogue.
- `engine_registry.py` holds the permitted table engines and their argument rules, read from dfe-schemas `registries/engines.yaml`.
- `schema_loader.py` does the YAML loading, composition and validation.
- `schema_ddl.py` generates the column, index and view DDL.
- `schema_builder_v2.py` orchestrates Source to DDL.
- `schema_manager.py` adds, deletes, sets current and forks versions.
- `applier.py` brings a live table to its CREATE TABLE, for a source deploy and the manifest alike. It also holds `read_table`.
- `clickhouse.py` holds `PlatformProbe` (Cloud or self-hosted, probed once per connection), `engine_clause` (the one `Replicated*` form), `create_database` and the settings realign.
- `view_generator.py` turns a standard field map into view DDL.

## Build pipeline

`SchemaBuilderV2.build` composes and validates the columns, then writes the CREATE TABLE and the standard views for one source version.

```mermaid
---
config:
  theme: base
  look: neo
  fontFamily: Inter, -apple-system, Segoe UI, Roboto, Helvetica, Arial, sans-serif
  flowchart:
    curve: linear
    nodeSpacing: 40
    rankSpacing: 64
    padding: 18
    wrappingWidth: 280
    htmlLabels: true
  elk:
    preset: modelOrder
    nodePlacementStrategy: BRANDES_KOEPF
    nodePlacementAlignment: BALANCED
  themeVariables:
    fontSize: 15px
    lineColor: "#64748B"
    primaryTextColor: "#0F172A"
    nodeBorder: "#334155"
    clusterBorder: "#0072B2"
    edgeLabelBackground: "#FFFFFF"
  themeCSS: >-
    p{margin:0}
    .node[data-look] rect,.node[data-look] path,.node[data-look] polygon,.node[data-look] .outer-path{filter:drop-shadow(0 1px 2px rgba(15,23,42,.10)) drop-shadow(0 6px 14px rgba(15,23,42,.10))}
    .node rect{rx:10px;ry:10px}
    .cluster rect{rx:16px;ry:16px}
    .node .label div{min-width:150px}
    .node.decision .label div{min-width:0}
    .cluster[data-look] rect{filter:none}
    .nodeLabel{line-height:1.35}
    .nodeLabel b{font-weight:600;font-size:15px;letter-spacing:-0.01em}
    .nodeLabel span{font-size:12.5px;font-weight:400;color:#334155}
    .cluster-label span.nodeLabel{display:inline-block;background:#FFFFFF;color:#0B2A3F;border:1.5px solid #0072B2;border-radius:999px;padding:2px 12px;font-size:11.5px;font-weight:700;letter-spacing:.09em;text-transform:uppercase}
    .flowchart-link{stroke-width:1.75px}
    .labelBkg{background:transparent!important}
    span.edgeLabel{display:inline-block;background:#FFFFFF!important;color:#1E293B;border:1px solid #94A3B8;border-radius:999px;padding:2px 10px;font-size:12px;font-weight:500}
    span.edgeLabel p{background:transparent!important}
    span.edgeLabel:empty{display:none}
    .label-icon{width:20px;height:20px;vertical-align:-4px;margin-right:6px}
    .icon-shape path[stroke-width="0"][fill="none"]{fill:#FFFFFF;stroke:#FFFFFF;stroke-width:12px;stroke-linejoin:round}
    .icon-shape p{background:transparent!important;color:#0F172A}
    .ingest .label-icon{color:#0E8A7D}
    .xform .label-icon{color:#7B4FB0}
    .load .label-icon{color:#0072B2}
    .bus .label-icon{color:#A8517F}
    .store .label-icon{color:#00785A}
    .ui .label-icon{color:#D9480F}
    .ext .label-icon{color:#64748B}
---
flowchart TB
  accTitle: L4 Detail -- Schema build
  accDescr: SchemaBuilderV2 loads the header profile's columns and the source's schema columns, composes them, and validates them against the TypeRegistry. DDLGenerator writes the CREATE TABLE and ViewGenerator the standard views, and both go into the SchemaBuildResult.

  subgraph LOAD["Load and validate"]
    direction LR
    profile["<b>Header profile</b>"]
    schema["<b>Source schema</b><br/><span>meta, derived, additional</span>"]
    compose["<b>SchemaLoader</b><br/><span>compose</span>"]
    validate["<b>Validate</b><br/><span>against TypeRegistry</span>"]
    profile --> compose
    schema --> compose
    compose --> validate
  end
  subgraph GEN["Generate"]
    direction LR
    ddl["<b>DDLGenerator</b><br/><span>CREATE TABLE</span>"]
    views["<b>ViewGenerator</b><br/><span>standard views</span>"]
    result["<b>SchemaBuildResult</b>"]
    ddl --> result
    views --> result
  end
  LOAD --> GEN
  class profile,schema,compose,validate,ddl,views,result part
  classDef ext fill:#F4F6F8,stroke:#94A3B8,stroke-width:1.5px,stroke-dasharray:5 4,color:#0F172A
  classDef ingest fill:#FFFFFF,stroke:#0E8A7D,stroke-width:3px,color:#0F172A
  classDef xform fill:#FFFFFF,stroke:#7B4FB0,stroke-width:3px,color:#0F172A
  classDef load fill:#FFFFFF,stroke:#0072B2,stroke-width:3px,color:#0F172A
  classDef bus fill:#FFFFFF,stroke:#A8517F,stroke-width:3px,color:#0F172A
  classDef store fill:#FFFFFF,stroke:#00785A,stroke-width:3px,color:#0F172A
  classDef ui fill:#FFFFFF,stroke:#D9480F,stroke-width:3px,color:#0F172A
  classDef decision fill:#FFFFFF,stroke:#9A6700,stroke-width:3px,color:#0F172A
  classDef error fill:#FFFFFF,stroke:#C2410C,stroke-width:3px,color:#0F172A
  classDef control fill:#FFFFFF,stroke:#334155,stroke-width:3px,color:#0F172A
  classDef part fill:#FFFFFF,stroke:#94A3B8,stroke-width:1.5px,color:#0F172A
  style LOAD fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  style GEN fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
```

*Figure 1. L4 Detail -- Schema build. Validation errors go into the result and do not stop the build.* Up: [Data plane](README.md).

## Key classes

### SchemaColumn (`src/dfe_engine/source/models.py`)

```python
from dfe_engine.source.models import SchemaColumn

col = SchemaColumn(
    name="user_name",
    type="string",
    cardinality="low",
    use_case="dimension",
    expr="@source: first(user_id/uid/id)",
    comment="User identifier",
)
errors = col.validate_against_registry(TypeRegistry.default())
```

### TypeRegistry (`src/dfe_engine/source/type_registry.py`)

```python
from dfe_engine.source.type_registry import TypeRegistry

registry = TypeRegistry.default()  # loads dfe-schemas registries/types.yaml
resolved = registry.resolve("string", cardinality="low")
# ResolvedType(ch_type='LowCardinality(Nullable(String))', codec='ZSTD(1)')
registry.validate_use_case("integer", "dimension")  # OK
registry.validate_use_case("integer", "word_search")  # raises ValueError
registry.validate_cardinality("medium")  # raises InvalidCardinalityError
```

### SchemaLoader (`src/dfe_engine/schema/schema_loader.py`)

```python
from dfe_engine.schema.schema_loader import SchemaLoader

columns = SchemaLoader.load_columns("meta/syslog.yaml", version="1.0.0")
profile = SchemaLoader.load_profile("timeseries", version="1.0.0")
columns = SchemaLoader.apply_derived_schema(columns, "derived/beats/filebeat_auth.yaml")
columns = SchemaLoader.apply_additional_fields(columns, "additional.yaml")
full = SchemaLoader.compose(profile, columns)
errors = SchemaLoader.validate_columns(full, TypeRegistry.default())
order_cols = SchemaLoader.get_order_by_columns(full)
meta = SchemaLoader.load_version_metadata("meta/syslog.yaml")
```

### SchemaBuilderV2 (`src/dfe_engine/schema/schema_builder_v2.py`)

```python
from dfe_engine.schema.schema_builder_v2 import SchemaBuilderV2
from dfe_engine.source.models import Source

builder = SchemaBuilderV2(
    registry=TypeRegistry.default(),
    schemas_base_dir=Path("schemas/"),
)
result = builder.build(source)
result.create_table_ddl  # CREATE TABLE statement
result.columns  # list[SchemaColumn]
result.validation_errors  # list[str]
result.view_ddls  # {"sigma": "CREATE VIEW ...", ...}
```

### DDLGenerator (`src/dfe_engine/schema/schema_ddl.py`)

```python
from dfe_engine.schema.schema_ddl import DDLGenerator, DDLConfig

gen = DDLGenerator(TypeRegistry.default())
ddl = gen.generate_create_table("my_table", columns, DDLConfig(ttl_days=90))
add_ddl = gen.generate_alter_add_column("my_table", column)
view_ddl = gen.generate_view("my_table", {"SourceIP": "source_ip"}, "sigma")
```

### Schema version edits (`src/dfe_engine/schema/schema_manager.py`)

Version WRITE operations - published versions are immutable, so all changes
create new version entries. Each edit works on a schema document in memory, and
`SchemaRegistry.edit_schema` writes the result:

```python
from dfe_engine.schema.schema_manager import add_version_in, fork_document

add_version_in(
    document,
    "1.1.0",
    columns=[...],  # complete column snapshot
    origin="meta/syslog",
    type="addition",
    summary="Added geo_country column",
)
fork = fork_document(document, source_version="1.1.0", summary="Forked", origin="meta/syslog")
```

### The applier (`src/dfe_engine/schema/applier.py`)

One applier brings every live table to its CREATE TABLE. It reads the statement
with sqlglot's ClickHouse tokens, and an added column or index is cut from the
CREATE's own text.

```python
from dfe_engine.schema.applier import plan_source_table

plan = plan_source_table(
    client, result.create_table_ddl, database="dfe", table=source.table_name, ttl_days=90
)
plan.statements  # CREATE, or ADD COLUMN / index / TTL / settings moves
```

## Validation rules

1. Primitive must exist in TypeRegistry (`registries/types.yaml` `primitives`).
2. Use case must be valid for the primitive (e.g. `word_search` is not valid
   for `integer`).
3. Attributes must be valid for the primitive (e.g. `lowcardinality` is not
   valid for `json`).
4. `ch_override` must match the supported ClickHouse types catalogue.
5. `cardinality` must be `low`, `high` or `unknown`, and cannot contradict the
   retired `lowcardinality` attribute.
6. Duplicate column names are rejected (normalised: dots and hyphens become
   underscores).
7. Published versions are immutable - SchemaManager refuses to modify them.

## Gotchas

- `expr` vs `comment`: both end up in the ClickHouse COMMENT clause,
  separated by ` - ` (dfe-schemas `render.py`). That separator is part of the
  wire format the loader parses. `expr` carries the `@directive`. `comment` is
  the human description. Never put directives in `comment`.
- `default` does triple duty: `DEFAULT expr` normally,
  `MATERIALIZED expr` with the `materialized` attribute, `ALIAS expr` with
  `alias`.
- Profile columns win: `SchemaLoader.compose()` drops source columns
  that duplicate profile names.
- `timestamp` vs `datetime`: both map to `DateTime64(3,'UTC')`, but
  `timestamp` is NOT nullable and uses `Delta, LZ4`. Use `timestamp` for
  ORDER BY time columns.
- Nullable ORDER BY: ORDER BY columns should carry `not_null`. The
  engine warns but does not reject.
- Shipped schemas are read-only: `is_shipped_schema()` detects paths
  inside the resolved schemas root (the `dfe-schemas` package, or the image
  seed) - custom schemas live outside those directories (`DFE_ENGINE_SCHEMAS_DIR`).
- Profile name matches the FILENAME: use `timeseries` / `minimal` /
  `passthrough` in `header.type`, matching the YAML filenames.
- Schema YAML is YAML 1.2: `registries/types.yaml` and the meta schemas
  load through ruamel (`yaml_utils.yaml_load`, dfe-schemas `loader.py`), so
  `off`/`yes`/`no` stay strings there.
