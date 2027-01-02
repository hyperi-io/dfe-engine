<!--
  Project:   dfe-engine
  File:      docs/control-plane/dfe-cli-design.md
  Purpose:   How the `dfe` client CLI is built and how it resolves profiles
  License:   BUSL-1.1
  Copyright: (c) 2026 HYPERI PTY LIMITED
-->

# The `dfe` CLI

`dfe` is the engine's HTTP client. Its command tree is generated from the engine's OpenAPI document, so an endpoint becomes a command with no CLI code. It is scalo's `SpecCli` (`src/dfe_engine/cli/auto/app.py`), modelled on the AWS and gcloud CLIs, and ships as the `dfe` console script in this package (`pyproject.toml`, `[project.scripts]`).

`dfe-engine` is the server. The two are separate entry points: `dfe` talks to an engine over HTTP, and its `local` group works on the deploy repo when no engine is running.

The command tree:

- One group per API tag, one command per operation: `dfe hunts list | get | create | apply | delete | run | status`.
- Path parameters are positional arguments, in path order. Body fields become flags, and `--cli-input-json`, `--cli-input-yaml` and `--generate-cli-skeleton` take or print the whole body.
- The tree is read from the committed `openapi/openapi.json`, which the image holds too, so it matches the engine version installed beside it. It lists every operation a deployment can switch on, so a command for one that is off answers 404. An installed wheel has no copy of the file and builds the app to read its document, which more than doubles a command's memory. An endpoint opts out with `x-scalo.cli.hidden`.
- Commands with no operation behind them are mounted on top: `login`, `logout`, `config`, `auth list`, `auth print-access-token`, `local`, `schema` and `kafka client-config`.

Global options:

- `--output json|yaml|table|text` (`DFE_ENGINE_OUTPUT`). The default is `json` off a terminal, else `yaml` for a get and `table` for a list.
- `--query <JMESPath>` projects the answer before it is printed.
- A list follows `next_page_token` to the end. `--no-paginate` fetches one page.
- `--verbose`, `--quiet`, `--debug`, `--yes` (skip a delete's confirmation) and `--no-input` (never prompt).

## The local command group

`dfe local` reads and writes a clone of the deploy repo through GitCrud with no daemon: `classes`, `ls`, `grep`, `get`, `log`, `versions`, `status`, `set`, `unset`, `rm`, `revert`, `restore` and `push`, plus `ch-cloud` for a ClickHouse Cloud service. `dfe local log` flags the commits made this way. A command that writes or pushes first undoes any write a killed daemon left part done in the clone, and names every file on stderr. That undo can drop uncommitted edits too. It keeps a commit the remote already holds. If the remote can't be asked, it takes the commit off and prints its id. On a clone that is only behind the remote, `push` moves it on, but where that would write over uncommitted changes it stops and names the files. Stop a daemon that uses the same clone before you run one.

## Profiles and credentials

Profiles live under `~/.config/dfe` (`DFE_ENGINE_CONFIG_HOME` moves the root): an INI file per profile in `configurations/` holding `url` and `account`, the active profile's name in `active_config`, and `credentials.json` (mode 0600) keyed by account. Resolution, first wins:

| Setting | Order |
|---|---|
| Endpoint | `--endpoint-url`, `DFE_ENGINE_API_URL`, the profile's `url` |
| Credential | `DFE_ENGINE_API_KEY`, `DFE_ENGINE_API_TOKEN`, stored |
| Profile | `--profile`, `DFE_ENGINE_PROFILE`, `active_config` |

A stored credential is the one saved for the profile's account.

`dfe login` stores an API key (`--api-key`), or signs in with `--username` for a JWT through `POST /api/v1/auth/login`. `dfe login` and `dfe auth reauth` ask for the password at a terminal, and read it as one line from a stdin that isn't one. `--password` still works, but shows in the process list and the shell's history. A command that can't write the profile exits 2 and names the folder. `dfe config set | get | list | configurations` reads and writes profiles.

A frozen single binary, a Homebrew tap, a container image and a browser OIDC login are not built.
