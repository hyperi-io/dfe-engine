<!--
  Project:      dfe-engine
  File:         docs/data-plane/sigma-rules.md
  Purpose:      How a Sigma rule reads a source: the sources that take it, its log source and its fields
  Language:     Markdown
  License:      BUSL-1.1
  Copyright:    (c) 2026 HYPERI PTY LIMITED
-->

# How a Sigma rule reads a source

Which sources take a Sigma rule, which events its log source means and which column each of its fields reads. [Rule feeds and rule groups](sigma.md) says how rules arrive and run. Up: [Data plane](README.md).

## Sigma: which sources take a rule

A rule goes to the sources whose `sigma` view names its product. A rule with no product goes to the sources that declare its category or service, or have their own entry for it. A declared `category` or `service` narrows what a source takes.

pySigma parses the rule, and the condition is written for ClickHouse with each test true or false on every event, never NULL.

- A test for an empty value (`field: ''`) also matches an event without the field, because ingest may drop an empty value. Where the source has no such field at all, the test matches nothing. Under `not` it matches only an event that holds a value.
- Text matches whatever its case, unless the rule uses `|cased`. `|re` keeps the pattern's own case rules.
- A column of any type is compared as text, so `EventID: 4688` finds a number or a string. `|gt` and `|lt` read the text as a number, and one that isn't a number matches nothing.
- A list column passes a test when any one of its values does.
- A list inside `_json` is compared as one text, `['a','b']`. `|contains` finds a value in it unless the value holds a backslash or a quote. A whole-value test doesn't find one.
- `|cidr` tests IPv4 and IPv6 ranges against an IPv4, IPv6 or text column.

A rule a source can't run is `waiting` or `rejected`, with the reason:

- the source lacks a field the rule can't do without
- without a field the source lacks, the rule would match nothing, everything or more
- the rule is longer than a hunt can run
- the source's naming standard has no renaming for the rule's product
- the rule is a keyword rule (`- needle`), which needs the whole event as text and no column holds it
- the source can't tell the rule's log source apart

## Which events a log source means

A rule's `logsource` names a `category`, a `service` or both. The standard's default field map says which events each one means (`log_sources`), and the engine ANDs that test into the rule. A source's `sigma` view adds or replaces entries:

```yaml
views:
  - standard: sigma
    taxonomy: windows
    log_sources:
      - category: process_creation
        where:
          - {winlog.channel: Microsoft-Windows-Sysmon/Operational, event.code: 1}
```

`where` lists alternatives, each a map of field to a value or a list of values, in the naming standard's field names. An empty `where` takes every event. A view that declares its own `category` or `service` is an entry with no test for it.

The source's entries win for every facet they cover. A rule naming both takes the source's entry for the pair, else each facet from the source where it has one and from the standard where it doesn't, else the standard's pair, else its two single entries.

A rule waits on a source with no entry for it, or one lacking a field in every alternative of an entry. A field that resolves only to a path inside `_json` counts as there, because only an event can say. A log source test the pySigma mapping adds is left out, because the entries replace it. The `ecs` and `sigma` maps list entries and `cim` lists none.

## Which field a rule reads

A source follows one naming standard: `rule_standard` on its `sigma` view, else the deployment's `fieldmap.default_standard`, which ships as `ecs`. The standard's default field map says how a rule's fields are renamed to it, by the rule's product ([dfe-schemas registries](https://github.com/hyperi-io/dfe-schemas/blob/main/docs/registries.md)). Another standard is a change of data, not of code.

Where an event holds other words than the rule writes, the field map says which. Sysmon's `Initiated: 'true'` is read as `egress`, and a rule testing a value the map has no word for is rejected. This applies only where the field is read where the standard's map puts it, so a field kept elsewhere, or one nothing maps, is read as the rule writes it.

A map also lists what its events never hold, such as a `DWORD` in `Details` under `ecs`. A rule looking for it, or testing that field with a regex, is rejected unless the source keeps the field elsewhere.

The first of these that has the renamed field is read:

1. What the source maps itself somewhere the standard's map doesn't put the field, which is not renamed at all: its `sigma` view's `custom_mappings`, then its own `sigma` field map, then the operator's `sigma/_default` map. That last one applies to every source, whatever its standard.
2. The column or `_json` path the standard's field map gives.
3. A column of that name, or of that name with its dots as underscores (`process_command_line`).
4. The same path inside `_json`.

A log source test reads its fields the same way, through the source's mapping of the Sigma name or the standard's.

A source that keeps the product's own names, such as raw CloudTrail, takes `rule_standard: sigma`. Its rules read the fields as they are written.

## Source views - Sigma-aligned columns

A person can query a source by Sigma's names (`Image`, `EventID`). Hunts don't read this view.
A source's `sigma` entry in `views` is the view definition: its `custom_mappings`
sit over the Sigma field maps, and each field reads a column or a path inside
`_json`. The deploy creates `{source}_sigma`, as for any naming standard, and
the rules are in [field-mapping.md](field-mapping.md).

dfe-schemas ships a default Sigma map, `registries/field-maps/sigma/_default.yaml`. It maps the Sigma names of Windows, macOS, Zeek and Kubernetes events to ECS columns, from the pySigma ECS pipelines. A field with an ECS column that depends on the rule's logsource (`CommandLine`, `User`, `OriginalFileName`) has no default there, so a source maps it.
