<!--
  Project:   dfe-engine
  File:      docs/data-plane/source-catalogue.md
  Purpose:   The reference pipelines, the library seed and the source catalogue the engine ships
  License:   BUSL-1.1
  Copyright: (c) 2026 HYPERI PTY LIMITED
-->

# The source catalogue and seeded content

What the engine installs from dfe-infra and dfe-schemas and how a catalogue entry becomes a source. The flow a source compiles into is in [the source flow](source-flow.md).

## Content from dfe-infra and dfe-schemas

The reference pipelines the library and the console's copy-paste view show are pinned in dfe-infra `versions.yaml` under `content:`. The engine chart copies them into `/etc/dfe-engine/content` with one init container running the pinned app image, because a ConfigMap or a Helm value would re-serialise them into etcd on every Argo sync. `DFE_ENGINE_LIBRARY_SEED_DIR` points at `<mount>/library`. At startup each file under it becomes a library artefact in the group `stack`, labelled `origin=stack`: created when absent, and published as a new version only when its content differs from every version in the series. A restart with nothing changed writes nothing.

The source catalogue is the `catalogue/` tree of the installed dfe-schemas package, never the seeded schemas volume, because the seed never deletes and a dropped entry would survive there. Each file is the `POST /sources` write body for one source. A file that breaks the format in the dfe-schemas README is left out with a warning naming it.

An intake this engine doesn't know is left off its entry with a warning naming both. An entry with no other is left out.

A create with no intake takes every intake the entry lists. An entry with a fetcher takes that alone, because a source has one origin. The match depends on the intake:

- Beats matches either `data_stream.dataset`, which Elastic Agent stamps, or `event.dataset`, which a plain Filebeat module stamps.
- hyperi_agent matches `_tags.hyperi.dataset`, its OTLP attribute `hyperi_dataset` (`attributes` or `LogAttributes`, by dfe-receiver's OTLP mode), or `msgid` on a record with no such tag.
- edge_integration_linux, edge_integration_macos and windows_event (Fluent Bit, NXLog or an OpenTelemetry Collector) keep the `match` the entry is written with, on the fields the host sends, because they send no dataset.
- Receiver matches `_source` on the source name.
- An entry whose sole intake is receiver keeps the `match` it is written with instead, one `equals` test on a field its shipper sends, such as `@edgestream.event.src_type`.

A match routes records and never proves who sent them, because any host that can reach the listener can send any tag. A name given at create changes the `_source` label that entry's rule sets and leaves the match as written.

## Catalogue listing and availability

The catalogue routes are listed in [source-registry.md](source-registry.md). `tags` filters by holding directory, and `untagged` is the files in the catalogue root. The tag names and descriptions come from `registries/catalogue-tags.yaml`. Each entry's availability comes from the deployed transform's mounted `capability-catalog.json`: `available` when it lists the variant, `missing_variant` when it does not, `unknown` when no contract reads. A `missing_variant` entry is refused. To try unreleased catalogue changes, run `uv pip install -e ../dfe-schemas` in the engine venv.

## Linux audit and Sysmon records

With the `edge_integration_linux` intake, `linux-endpoint` matches on what an audit or Sysmon record holds. It then takes them from hyperi-agent, rsyslog, Filebeat, Auditbeat, Elastic Agent, Fluent Bit and an OpenTelemetry `filelog` receiver too. A create that names no intake includes it. Point the shipper at auditd's or Sysmon's own file, because a line of `/var/log/syslog` or `/var/log/messages` isn't matched. A line of Sysmon's own file starts with a syslog header, so have Fluent Bit or the `filelog` receiver parse it and send the event from `<Event` on. Filebeat, Elastic Agent and hyperi-agent name the file, so they need nothing.

On Windows, `windows-forwarded` takes every channel from Fluent Bit's `winevtlog`, the OpenTelemetry `windowseventlog` receiver and NXLog. The other entries that list the `windows_event` intake match `winlog.channel`, which dfe-receiver's Windows event collection sends. No entry reads raw `log stream` or `eslogger` output from macOS.
