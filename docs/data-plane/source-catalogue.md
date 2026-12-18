<!--
  Project:   dfe-engine
  File:      docs/data-plane/source-catalogue.md
  Purpose:   The reference pipelines, the library seed and the source catalogue the engine ships
  License:   BUSL-1.1
  Copyright: (c) 2026 HYPERI PTY LIMITED
-->

# The source catalogue and seeded content

What the engine installs from dfe-infra and dfe-schemas, and how a catalogue entry becomes a source. The flow a source compiles into is in [the source flow](source-flow.md).

## Content from dfe-infra and dfe-schemas

The reference pipelines the library and the console's copy-paste view show are pinned in dfe-infra `versions.yaml` under `content:`. The engine chart copies them into `/etc/dfe-engine/content` with one init container running the pinned app image, because a ConfigMap or a Helm value would re-serialise them into etcd on every Argo sync. `DFE_ENGINE_LIBRARY_SEED_DIR` points at `<mount>/library`. At startup each file under it becomes a library artefact in the group `stack`, labelled `origin=stack`: created when absent, and published as a new version only when its content differs from every version in the series. A restart with nothing changed writes nothing.

The source catalogue is the `catalogue/` tree of the installed dfe-schemas package, never the seeded schemas volume, because the seed never deletes and a dropped entry would survive there. Each file is the `POST /sources` write body for one source. A file that breaks the format in the dfe-schemas README is left out with a warning naming it.

A create with no intake takes the first of fetcher, beats and receiver the entry lists. The match depends on the intake:

- Beats matches either `data_stream.dataset`, which Elastic Agent stamps, or `event.dataset`, which a plain Filebeat module stamps, so the match is `any` of the two.
- Receiver matches `_source` on the source name.
- An entry whose sole intake is receiver keeps the `match` it is written with instead, one `equals` test on a field its shipper sends, such as `@edgestream.event.src_type`.

A name given at create changes the `_source` label that entry's rule sets and leaves the match as written.

The catalogue routes are listed in [source-registry.md](source-registry.md). `tags` filters by holding directory, and `untagged` is the files in the catalogue root. The tag names and descriptions come from `registries/catalogue-tags.yaml`. Each entry's availability comes from the deployed transform's mounted `capability-catalog.json`: `available` when it lists the variant, `missing_variant` when it does not, `unknown` when no contract reads. A `missing_variant` entry is refused. To try unreleased catalogue changes, run `uv pip install -e ../dfe-schemas` in the engine venv.
