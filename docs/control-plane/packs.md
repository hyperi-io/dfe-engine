<!-- Project: dfe-engine -->
# Packs

A pack is a versioned folder of sources, rules, hunts, dashboards, saved searches, rule feeds and rule groups that ships inside the engine. Installing one writes its objects to the deploy repo as one commit. A default install has none.

## Using a pack

Each command calls one route, and a change is planned the same way whether it is written or not:

| CLI | API | What it does |
| --- | --- | --- |
| `dfe packs list` | `GET /api/v1/packs` | Every pack shipped or installed |
| `dfe packs get <name>` | `GET /api/v1/packs/{name}` | Its parameters, and the state of each object it owns |
| `dfe packs plan <name> --orgs <org>` | `POST /api/v1/packs/{name}/plan` | What a change would do, writing nothing |
| `dfe packs install <name> --orgs <org>` | `POST /api/v1/packs/{name}/install` | Installs it for the orgs named |
| `dfe packs update <name>` | `POST /api/v1/packs/{name}/update` | Moves it to the version shipped, or to new settings |
| `dfe packs remove <name>` | `POST /api/v1/packs/{name}/remove` | Removes what it wrote |

- `list` says in `update_available` whether the engine ships a different version from the one installed.
- `plan` reports an update where the pack is installed and an install where it isn't. `change` picks one of the three. A pack that isn't installed needs `orgs`, as its install does.
- `plan` works from `main`, so it doesn't see a review that already installs the pack.
- `install`, `update` and `remove` take `dry_run=true`, which returns the same report as `plan`.
- An update keeps the orgs and parameters it isn't given. A parameter sent as null goes back to the pack's default.
- Installing the same version with the same settings again writes nothing.
- Planning or changing a pack needs `packs:write` at system scope. An org admin has `packs:read` and sees the packs installed for its orgs. The fields that say what a pack needs, asks for and owns are null for it.

## The `xdr` pack

`xdr` holds three sources for endpoint events, `windows`, `linux` and `macos`, and one for [TLS compliance](#tls-compliance). Each needs `dfe-transform-elastic`. Each endpoint source has a dashboard of its hosts, rare programs, and services or launch items. The Windows and Linux ones show sign-ins and account changes too.

Its endpoint rules come from the [SigmaHQ repository](https://github.com/SigmaHQ/sigma) once a day, through the rule feed `sigmahq`. The rule group `xdr-core` runs SigmaHQ's Core package for the three systems: rules of status `stable` or `test` and level `high` or `critical`. The engine tries each rule on the last 7 days of events first and turns it on for an org when it matched at most 100 times on every one of them. A noisier rule waits for a person.

- The engine writes one hunt an endpoint source: `feeds_windows`, `feeds_linux` and `feeds_macos`. Each needs an alert destination of your own.
- To run more, such as medium rules, add a rule group on the same feed. An update of the pack keeps your group.
- Without internet access, point the feed's `location` at a git mirror of the repository.
- The rules are under SigmaHQ's own [Detection Rule License](https://github.com/SigmaHQ/Detection-Rule-License). Each stored rule keeps its author and link.

```sh
dfe packs plan xdr --orgs <org>
dfe packs install xdr --orgs <org>
```

The plan and install warn of a deployed source that matches one of the endpoint sources' datasets by name. A source that matches record content alone isn't reported.

### TLS compliance

The `compliance` source takes TLS check results, scan summaries and product records. Its dashboard shows the state of each host, and a host that sends endpoint events and no compliance record shows as `No report`. So does a host whose last scan is more than 26 hours older than the range's end. A host where only some check sets are that old shows as `Partly reported`, unless a newer set failed or checked nothing. Its rules run from two hunts of the pack's own, which need an alert destination too.

| Shipper | What it sends |
| --- | --- |
| hyperi-agent | Records of dataset `hyperi.compliance`, over HTTPS, syslog or OTLP |
| edge-integration-linux | Syslog with app name `hyperi-tls` |
| edge-integration-macos | Syslog with app name `hyperi-audit` and message ID `hyperi_report` |
| A Windows host | Its `HyperI-Compliance` event channel, through Winlogbeat, Windows Event Forwarding, Fluent Bit, OpenTelemetry, NXLog or hyperi-agent |
| Another HyperI reporter | A compliance finding or lifecycle record (`class_uid` 2003 or 6002) as the whole event, over HTTPS |

- Leave hyperi-agent's `agent.routing_tags` at `true`: with it off, a record names no dataset and doesn't reach the source.
- A Linux record's host is only as good as mutual TLS on the syslog listener makes it: without client certificates, anyone who reaches the listener can name any host.

## What a change writes

One commit holds every object and the install record. In production+team it is one [review branch](governed-ops-design.md) and the call returns 202. Every object goes through the checks its own save runs, and one rejection stops the whole change. A plan, a dry run and a rejected change write nothing to the deploy repo, ClickHouse or the console.

| Object | Written to | The install adds |
| --- | --- | --- |
| Source | `config/sources/` | Two labels and its deployed version |
| Rule | `config/rules/` | - |
| Hunt | `config/hunts/` | The install's orgs as its `customers` |
| Rule feed | `config/feeds/` | - |
| Rule group | `config/rule_groups/` | The install's orgs as its `orgs` |
| Dashboard, saved search | The install record | - |
| App overlay | `values/` | The whole file |
| Rule order | `governance/settings/ingest-order.yaml` | The new sources, at the front |
| Install record | `packs/<name>.yaml` | The whole file |

A source's labels are `pack` and `pack_version`, under `metadata.labels`. The record has the version, the orgs, the parameters, and each object's kind, name and hash.

The receiver's first matching rule takes a record, so a pack's new sources go ahead of the rest in the [rule order](../data-plane/source-routing.md#rule-order-and-compatibility-profiles). An update leaves an order an operator changed. A source the pack deletes is taken out of it, and no other name is. Two installs in review at once both change that file, so the second to merge may need a merge by hand.

## What follows the commit

A background pass brings what runs into step with the sources and packs on `main`. It runs after each change and every `DFE_ENGINE_GITOPS_CONVERGE_INTERVAL_SECONDS`, and finds what is due by comparing `main` with what the engine has done, so what fails is tried again. `unfinished` in `GET /api/v1/packs/{name}` says what the answering engine's last pass couldn't do for any pack. It is null before the first one, and always for an org admin. A pass that can't reach the deploy repo's remote changes nothing.

- It creates the sources' tables. The response lists those sources in `sources_pending`, and each one's `applied` turns true once its table is there. A source with no table of its own has null.
- It takes down the Search entry of a deleted source, which the response lists in `sources_removing`. Its tables and Kafka topics stay with what they hold. `topics_left` in the response lists the topics, to delete on the broker once nothing needs them.
- It commits the app overlays compiled from the sources, such as a fetcher's, each in a commit of its own. A source is in them once its table is made. Where the engine can't read a source, or can't ask ClickHouse for its table, no overlay loses a route that source may own and `unfinished` says so. The app of a disabled or deleted source still goes. The receiver's source routes stay as they are, and its ingest bindings and listener auth are still written.
- It gives the results table of each hunt its tenant policy.
- It sends the dashboards and saved searches to the console, into the team of each org the pack is installed for. `applied` turns true once the console has them.

## Who owns an object

The install record is what says a pack owns an object. An object with a hash that no longer matches the record was edited by an operator.

| Action | When | What happens |
| --- | --- | --- |
| `create`, `update`, `unchanged` | The object is as the pack left it | It follows the pack |
| `keep` | Edited, and the pack still has it | It stays as edited, and `differs` lists the paths |
| `release` | Dropped by the pack, and edited or used elsewhere | It stays and becomes the operator's |
| `delete` | Not edited, and the pack is removed or dropped it | It goes |
| `missing` | An operator deleted it | It stays deleted |

- Attaching an alert destination to a pack's hunt is an edit, and so is adding a label to its source.
- The orgs are the install's to set. An update takes an org the install dropped off an edited hunt too and gives it one the install added. A hunt left with no org takes all of the install's. Every other edit stays. An edited source still bound to an org the update drops stops the update.
- Deleting an org takes it off every pack, the packs' hunts, every rule group and rule choice, and the hunts written from rule feeds. A pack left with no org needs one at its next update, and a hunt left with none runs nothing until then.
- An org can't take a name that a pack change still in review gives a pack to.
- An edited object the pack later ships in the same form is the pack's again.
- Any change an operator made to a source's own app, such as its scaling or a transform's program, keeps the source when the pack drops it. An update of a source the pack still has goes ahead and leaves the app's changes alone.
- A dashboard or search edited in the console keeps its edits through an update and a remove. The console decides that for each team, so the response can't say so.
- Two reviews can each install a pack that holds the same object. It then belongs to both, and `unfinished` names the object and the packs. Removing one pack leaves it, and removing the last deletes it.
- Removing a pack leaves the tables with their rows, and the topics.
- A hunt, rule or source file that can't be read may use what the pack would delete, so a remove is rejected until it is mended or deleted.
- An edited hunt still reads the pack's rules and sources, so a remove is rejected until the hunt is deleted or pointed elsewhere.

## Refusals

A rejected change writes nothing. `conflict` alone is worth sending again unchanged. For `pack_object_taken`, `pack_in_use` and `pack_needs_unmet`, `objects` in the problem names each object or pack in the way.

| Code | Status | Meaning |
| --- | ---: | --- |
| `not_found` | 404 | The engine ships no such pack |
| `pack_not_installed` | 404 | There is no install to update or remove |
| `pack_object_taken` | 409 | An object of that name is there |
| `pack_in_use` | 409 | Something left behind needs what would go, or can't be read to tell |
| `pack_needs_unmet` | 409 | A pack, app or DFE version it needs isn't there |
| `pack_installed` | 409 | It is installed with other settings, so use `update` |
| `pack_record_unreadable` | 409 | A record in `packs/` doesn't parse, so fix it there |
| `pack_in_review` | 409 | A review branch installs it: merge or delete that |
| `conflict` | 409 | The deploy repo moved during the checks |
| `invalid_pack` | 422 | The folder breaks the format, or a parameter doesn't fit |
| `unknown_org` | 422 | An org isn't registered, or was deleted since |
| `validation_error` | 422 | The request is malformed, or an install names no org |
| `pack_content_refused` | 422 | An object's own save would reject it |

A pack never takes over an object that is there, even one an earlier install of it left behind. Without a deploy repo, every change answers 503 `not_configured`.

## Writing a pack

A pack is a folder under `src/dfe_engine/packs/`, named after the pack:

```text
bakery/
  pack.yaml
  sources/deliveries.yaml
  sources/oven-temps.yaml
  rules/cold-oven.yaml
  hunts/cold-oven.yaml
  console/dashboards/ovens.yaml
  console/searches/late-deliveries.yaml
```

```yaml
name: bakery
title: Bakery ovens
version: 1.0.0
summary: Oven temperatures and deliveries, with an alert on a cold oven.
licence: BUSL-1.1
needs:
  dfe: ">=2.2"
  packs: []
  apps:
    - app: dfe-archiver
covers:
  deliveries: [shop.orders, "till.*"]
parameters:
  min_celsius:
    type: integer
    description: The temperature an oven must hold.
  schedule:
    type: string
    description: When the hunt runs, as cron.
    default: "*/5 * * * *"
  shop_key:
    type: string
    description: Where the shop's API key is kept.
    secret: true
    default: env:SHOP_KEY
```

- Each content file is the body of that object's create call, named after the object.
- A hunt has no `customers` and a rule group no `orgs`. Both come from the install.
- A pack reads its own sources, rules and feeds, an operator's, and those of a pack in `needs.packs`. Content that reads any other pack's is rejected.
- `covers` lists the datasets each source takes, with `*` at the end for any ending. The plan and the install then warn of each deployed source with a match on one of them. It rejects nothing. A deployed source that matches on what a record holds, such as how its line starts, gets no warning. A test holds every shipped pack's datasets to those in the dfe-schemas catalogue and to hyperi-agent's own names, which the test lists.
- `needs.dfe` is a version range. Where the engine can't tell which DFE version runs, the response has a warning in place of the check.
- A pack holds YAML and JSON files alone. A symlink, any other file, an unknown directory or an unknown manifest key makes the whole pack invalid.
- A file is at most 1 MiB, a pack 8 MiB, and nothing nests more than 64 deep.
- Rule feeds go in `feeds/` and rule groups in `rule_groups/`. A group names a feed of the deploy repo, the pack's own or another.

## Apps, console content and parameters

### Apps

`needs.apps` names apps as `apps.yaml` does.

- An app that runs once for the stack has no `source`. Where nothing runs it, the pack's commit adds its overlay, `values/<app>-default-values.yaml`. A remove takes the overlay away unless an operator edited it, or another pack or source uses the app.
- An app that runs once a source names the source, as in `{app: dfe-fetcher, source: crates}`. The source is what deploys it, so the engine checks that it does and writes nothing. A source that is off or not deployed yet gets a warning.
- The check runs on the state after the change, so a pack can bring the app its own source needs.
- An app this DFE doesn't have, doesn't deploy in its profile or pins no chart for is rejected by name. `DFE_ENGINE_DEPLOYMENT_PINNED_CHARTS` lists the pinned ones. Where it is empty the response has a warning in place of that check.

### Console content

Each file is one dashboard or saved search in the console's own export form, and the file's name is its identity:

```yaml
name: Late deliveries
source: deliveries
select: _timestamp, _json
where: late
whereLanguage: lucene
```

- `source` is the name of a DFE source with a table of its own or of one the console seeds, in any case. The pack is rejected where there is none of that name. An update leaves out content whose source an operator deleted, with a warning, and the first update after the source is back restores it.
- A dashboard has a list of `tiles`. A tile can't have an alert: a pack alerts through its hunts.
- Where DFE runs without a console, the response has a warning. The content is checked all the same.

### Parameters

A parameter is a `string`, `integer`, `number`, `boolean`, `list` of strings or `org`. One with no `default` must be given.

- An `org` is one of the orgs the pack is installed for. An update that drops the org has to move the parameter too.
- A credential takes `secret: true`. Its value is a reference such as `vault:kv/shop#key` or `env:SHOP_KEY`, or a list of them, and the secret itself is rejected. A string or list parameter named like a credential has to be marked.
- `${data_database}` is the database the sources' tables are in. The engine fills it, so a pack doesn't declare it.
- `${min_celsius}` in a string value is filled after the YAML is parsed, so a value can't add structure to the file.
- A string that is one placeholder takes the value with its type. Inside longer text the value is written as text, and a list is rejected there.
- `$${` in a value is a literal `${`. A key is never filled, so one holding `${` is rejected.
- A filled value isn't escaped for SQL, so a parameter in a rule's `user_sql` is trusted text from a platform admin.
