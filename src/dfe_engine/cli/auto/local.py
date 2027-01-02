#  Project:      dfe-engine
#  File:         cli/auto/local.py
#  Purpose:      `dfe local` - break-glass direct gitops CRUD when the daemon is dead
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""``dfe local`` - the break-glass command group for a DEAD ``dfe-engine`` daemon.

When the engine (and therefore the RBAC'd API window over gitops) is down, an
operator still needs to change the customer-owned deploy repo - the headline case
being a rogue pod: scale a helm var to 0, fix a KEDA dial. This group writes
DIRECTLY to the local gitops clone using the SAME GitCrud write-engine the API
uses (a second thin adapter over the one engine, never a reimplementation), so
every write lands as one YAML-in-git commit exactly like the daemon would produce.

Two things make it a BREAK-GLASS surface, not an RBAC bypass in disguise:

- There is no RBAC here (the daemon that enforces it is dead). Write authority IS
  git access to the clone. Every write shows a target header + a diff + a default
  y/N confirm first.
- Every write is marked unmistakably: subject prefixed ``[BREAK-GLASS] `` and the
  trailers ``DFE-Break-Glass: true`` / ``DFE-Actor:`` / ``DFE-Reason:`` (reason is
  REQUIRED). ``dfe local log`` flags these entries so the audit trail shows plainly
  that the change went round the daemon.

GitCrud is built standalone (no ``app.state`` - the daemon is dead) from
``settings.gitops`` via the same construction the daemon uses, but with
``push=False`` so a break-glass write only commits LOCALLY. Pushing is a separate
deliberate step (``dfe local push``, or the post-write prompt). This matches the
gitops-survivability model: the mutation is a git commit, publishing it is its own
act. In a clone a push-on daemon also uses, push straight after the commit: the
daemon's next publish or refresh resets the tree and discards an unpushed commit.
"""

import copy
import difflib
import functools
import getpass
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import typer
from dulwich import porcelain
from scalo.logger import logger
from scalo.secrets import SecretsError

from dfe_engine.cli.auto.exit import fail
from dfe_engine.cli.ch_cloud import ch_cloud_app
from dfe_engine.gitcrud import (
    GitCrud,
    ResourceNotFoundError,
    UnknownResourceClassError,
    VersionConflictError,
    get_path,
    list_versions,
    set_path,
)
from dfe_engine.gitcrud.commit_policy import (
    SKIP_CI,
    CommitContext,
    CommitPolicyError,
    build_message,
    type_for_class,
    validate_result,
)
from dfe_engine.gitcrud.engine import del_path
from dfe_engine.gitcrud.log import read_log
from dfe_engine.gitops.dulwich_auth import redact_credentials
from dfe_engine.gitops.repo import (
    GitopsDivergedError,
    GitopsHandEditsError,
    GitopsRemoteError,
    GitopsRepo,
)
from dfe_engine.manifest import ManifestError
from dfe_engine.settings import get_settings
from dfe_engine.source.site_writes import SourceBoundError
from dfe_engine.yaml_utils import yaml_dump_string

BREAK_GLASS_PREFIX = "[BREAK-GLASS] "
_MISSING = object()


# --- construction (standalone GitCrud over the local clone) ------------------


def _gitops():
    """Resolved gitops settings (local_path / repo_url / branch / push auth)."""
    return get_settings().gitops


def _resolve_repo_path(repo: str | None) -> str:
    """The clone path to operate on: ``--repo`` override, else configured local_path."""
    local = repo or _gitops().local_path
    if not local:
        fail("no gitops clone path: pass --repo <path> or set DFE_ENGINE_GITOPS_LOCAL_PATH.")
    return local


def _build_crud(repo: str | None) -> GitCrud:
    """Build GitCrud the SAME way the daemon does, but standalone + push-disabled.

    The daemon builds GitCrud from ``settings.gitops`` via gitcrud.factory. We mirror
    that construction here (no ``app.state`` - the daemon is dead) pointed at the
    local clone. ``push=False`` is deliberate: a break-glass write commits LOCALLY
    only, and publishing is a separate step (``dfe local push`` / the post-write
    prompt) so the operator never fires an unreviewed change straight at the remote.
    """
    gs = _gitops()
    grepo = GitopsRepo(
        local_path=_resolve_repo_path(repo),
        repo_url=gs.repo_url,
        branch=gs.branch,
        push=False,
        username=gs.username,
        token=gs.token,
        author_name=gs.author_name,
        author_email=gs.author_email,
        read=gs.read,
        pack=gs.pack,
        tls=get_settings().outbound_tls("forge"),
    )
    from dfe_engine.appmgmt import appconfig

    # The deploy repo's own write check judges an overlay by this deployment.
    appconfig.judge_writes_by(get_settings)
    try:
        crud = GitCrud(grepo)
    except GitopsRemoteError as exc:
        fail(f"the deploy repo could not be cloned: {exc}")
    _read_orgs(crud)
    return crud


def _build_writer(repo: str | None) -> GitCrud:
    """Build GitCrud for a write, on a clone with nothing left part done and nothing staged."""
    crud = _build_crud(repo)
    _recover(crud.repo)
    # A write commits the whole index, so a change staged by hand would go in under its reason.
    changes = porcelain.get_tree_changes(str(crud.repo_path)).values()
    if staged := sorted({os.fsdecode(path) for paths in changes for path in paths}):
        fail(
            "nothing was written. This clone holds staged changes the write would commit too. "
            "Commit or unstage them, then run this again:\n"
            + "\n".join(f"  {path}" for path in staged)
        )
    return crud


def _recover(repo: GitopsRepo) -> None:
    """Undo the write a killed daemon left part done, and say what was put back."""
    try:
        recovered = repo.recover_unfinished(ask_remote=True)
    except Exception as exc:  # dulwich raises its own types for a clone it can't use
        fail(f"this clone holds an unfinished write that can't be undone: {exc}")
    if recovered.taken_off:
        unasked = recovered.unasked
        why = (
            f", and the remote couldn't be asked whether it holds it: {unasked}" if unasked else ""
        )
        typer.echo(f"took commit {recovered.taken_off} off {repo.branch}{why}", err=True)
    if recovered.paths:
        typer.echo("put back what a killed daemon left:", err=True)
        for path in recovered.paths:
            typer.echo(f"  {path}", err=True)


def _read_orgs(crud: GitCrud) -> None:
    """Give the write check the orgs, where the engine's config directory is on this host."""
    from dfe_engine.orgs.credential_lock import CredentialLock
    from dfe_engine.orgs.home import HomeOrgStore
    from dfe_engine.orgs.registry import OrgRegistry
    from dfe_engine.orgs.tenancy import Tenancy
    from dfe_engine.orgs.token_listeners import TokenListenerStore
    from dfe_engine.source.registry import read_tenancy_from

    config_root = Path(get_settings().config_dir or "config")
    # The orgs are not in the clone, and reading none as the truth would compile every org away.
    if not (config_root / "orgs").is_dir():
        read_tenancy_from(None)
        return
    # Orgs or credentials this host holds and can't read may hold a relay.
    crud.relays_without_orgs = True

    def _tenancy() -> Tenancy | None:
        try:
            registry = OrgRegistry(config_root / "orgs")
            registry.home = HomeOrgStore(config_dir=config_root, crud=crud)
            registry.token_listeners = TokenListenerStore(config_dir=config_root, crud=crud)
            # Fewer orgs than are stored would compile the missing ones away.
            registry.require_readable()
            return Tenancy.read(registry)
        except Exception as exc:  # damaged org files must not block a break-glass write
            logger.warning("orgs not read, overlays are compared as stored", error=str(exc))
            return None

    # Built alone, since a registry makes its directories and this operator may only read them.
    lock = CredentialLock(config_root / "orgs" / ".ingest-credentials.lock")
    read_tenancy_from(_tenancy, hold=lock)


# --- break-glass commit marking ---------------------------------------------


def _oneline(value: object) -> str:
    """Collapse newlines so an operator-supplied reason/actor cannot forge trailers."""
    return " ".join(str(value).splitlines()).strip()


def _break_glass_message(ctype: str, scope: str, summary: str, actor: str, reason: str) -> str:
    """Compose a break-glass commit message: distinct subject + audit trailers.

    Reuses ``commit_policy.build_message`` to render + ASCII/budget-validate the
    conforming ``type(scope): summary`` subject, then WRAPS it: the literal
    ``[BREAK-GLASS] `` prefix (so it never reads as an ordinary ``cfg(...)`` commit
    and read_log's subject regex deliberately does not match it) plus the
    ``DFE-Break-Glass``/``DFE-Actor``/``DFE-Reason`` trailers. We cannot fold the
    prefix into build_message itself (validate_subject would reject the 14-char
    prefix + over-50 length), and commit_policy is owned elsewhere - so this is the
    thin break-glass wrapper the design calls for.
    """
    base = build_message(
        CommitContext(ctype=ctype, scope=_oneline(scope), summary=_oneline(summary), actor=actor)
    )
    subject = base.splitlines()[0]  # conforming "type(scope): summary", validated
    trailers = [
        "DFE-Break-Glass: true",
        f"DFE-Actor: {_oneline(actor)}",
        f"DFE-Reason: {_oneline(reason)}",
    ]
    return f"{BREAK_GLASS_PREFIX}{subject}\n\n" + "\n".join(trailers) + f"\n\n{SKIP_CI}"


def _bg_message_for_class(
    crud: GitCrud, cls: str, name: str, summary: str, actor: str, reason: str
) -> str:
    """Break-glass message with the commit TYPE resolved from the resource class."""
    rc = crud.resource_class(cls)
    return _break_glass_message(
        type_for_class(rc.rbac_prefix or rc.name), name, summary, actor, reason
    )


# --- guard / reason / diff / push UX ----------------------------------------


def _resolve_actor(actor: str | None) -> str:
    return actor or getpass.getuser()


def _resolve_reason(reason: str | None, *, allow_prompt: bool) -> str:
    """Return a non-empty break-glass reason, prompting when allowed.

    ``--reason`` is REQUIRED. Interactively (no ``--yes``) an omitted reason is
    prompted for. With ``--yes`` (CI / non-interactive) an omitted reason is a hard
    error rather than a silent unattributed write.
    """
    if reason and reason.strip():
        return reason.strip()
    if allow_prompt:
        try:
            entered = typer.prompt("Break-glass reason (required)", default="", show_default=False)
        except typer.Abort:
            entered = ""
        if entered and entered.strip():
            return entered.strip()
    fail("a break-glass reason is required: pass --reason '<why>'.")


def _guard(*, repo_path: Path, diff_text: str, yes: bool) -> None:
    """Print the target header + diff, then a default y/N confirm (skipped by --yes)."""
    gs = _gitops()
    remote = redact_credentials(gs.repo_url or "(none)")
    typer.echo(f"writing to {repo_path} (remote {remote}, branch {gs.branch})")
    typer.echo(diff_text)
    if yes:
        return
    if not typer.confirm("Proceed with this break-glass write?", default=False):
        raise typer.Abort()


def _keda_by_default(cls: str, name: str) -> bool:
    """Whether KEDA drives this document as the API reads it. On, if the manifest is broken.

    A broken app manifest can be what killed the daemon, so it must not stop the
    write that repairs it. The strict reading only adds a warning here.
    """
    try:
        from dfe_engine.appmgmt.scaling import keda_by_default
    except ManifestError as exc:
        typer.echo(f"safety: app manifest unreadable ({exc}); KEDA assumed on", err=True)
        return True
    return keda_by_default(cls, name)


def _safety_warn(cls: str, name: str, before: dict, after: dict, *, yes: bool) -> None:
    """Run the API's value-safety validator (``validate_result``) as a warning, not a block.

    The warning is OVERRIDABLE. Break-glass can override anything - RBAC is dead and git access is the
    authority - so this is not the API's hard 403. But it checks the SAME
    resulting document the daemon's routes check (``api/v1/helm.py``
    ``set_var_governed`` and ``delete_var_governed``), so a stressed operator
    who does not know the helm complexity gets the steer the API would give
    (e.g. an unpinned/floating image ref, or handing a stored replicaCount back
    to KEDA) BEFORE they commit a change that would not work or would re-break
    the daemon. This is the safety half of the API guard. The RBAC half
    (protected-var needs the ``helmvars:override`` grant) is deliberately
    dropped. ``--yes`` proceeds without asking.
    """
    try:
        kept = validate_result(before, after, keda_by_default=_keda_by_default(cls, name))
    except CommitPolicyError as exc:
        typer.echo(f"safety: {exc}", err=True)
        typer.echo("  (the daemon's API would reject this; break-glass can override it)", err=True)
        if not yes and not typer.confirm("Override this safety guard?", default=False):
            raise typer.Abort() from exc
        return
    for violation in kept:
        typer.echo(
            f"safety: {cls}/{name} already breaks a rule, left as it is: {violation}", err=True
        )


def _yaml_diff(before: dict | None, after: dict | None) -> str:
    """Unified diff of two YAML docs (empty doc -> no lines)."""
    b = yaml_dump_string(before).splitlines(keepends=True) if before else []
    a = yaml_dump_string(after).splitlines(keepends=True) if after else []
    diff = "".join(difflib.unified_diff(b, a, fromfile="before", tofile="after"))
    return diff or "(no textual change)"


def _do_push(repo_path: str) -> None:
    """Push the local clone's committed break-glass commits to the configured remote.

    Builds a push-enabled GitopsRepo over the SAME clone, so the auth URL, the write
    timeout and the retry budget are the daemon's, and pushes the local commits as a
    fast-forward. A remote that has moved on is refused with the commits kept, never
    reset away. No remote configured => a clean no-op.
    """
    gs = _gitops()
    if not gs.repo_url:
        typer.echo("no remote configured (DFE_ENGINE_GITOPS_REPO_URL unset); nothing pushed.")
        return
    repo = GitopsRepo(
        local_path=repo_path,
        repo_url=gs.repo_url,
        branch=gs.branch,
        push=True,
        username=gs.username,
        token=gs.token,
        author_name=gs.author_name,
        author_email=gs.author_email,
        read=gs.read,
        write=gs.write,
        pack=gs.pack,
        tls=get_settings().outbound_tls("forge"),
    )
    try:
        repo.ensure()
        _recover(repo)
        result = repo.push_local_commits()
    except GitopsDivergedError as exc:
        fail(
            f"{exc}. Nothing was pushed and the local commits are kept: bring {gs.branch} "
            "from the remote into this clone with git, then run `dfe local push` again."
        )
    except GitopsHandEditsError as exc:
        fail(
            f"nothing was pushed. This clone is behind {gs.branch} on the remote, and moving it on "
            "would write over files changed here and not committed. Commit them or put them back, "
            "then run `dfe local push` again:\n" + "\n".join(f"  {path}" for path in exc.paths)
        )
    except GitopsRemoteError as exc:
        fail(f"push to {redact_credentials(gs.repo_url)} failed: {exc}")
    if result.pushed:
        typer.echo(f"pushed to {redact_credentials(gs.repo_url)} ({gs.branch}).")
    else:
        typer.echo("nothing to push (local branch not ahead of remote).")


_UNPUSHED_WARNING = (
    "Run `dfe local push` now: a daemon that pushes from this same clone discards "
    "unpushed commits at its next publish or refresh."
)


def _maybe_push(repo_path: Path, *, push: bool | None, yes: bool) -> None:
    """Handle the post-write push: --push pushes, --no-push skips, else prompt.

    ``--yes`` (CI) suppresses the prompt and, absent an explicit ``--push``, leaves
    the commit local (safe default - publishing stays a deliberate act).
    """
    if push is False:
        typer.echo(f"committed locally; not pushed (--no-push). {_UNPUSHED_WARNING}")
        return
    do = push is True
    if push is None and not yes:
        do = typer.confirm("Push to the remote now?", default=False)
    if not do:
        typer.echo(f"committed locally; not pushed. {_UNPUSHED_WARNING}")
        return
    _do_push(str(repo_path))


def _finish_write(crud: GitCrud, *, push: bool | None, yes: bool) -> None:
    """Handle the post-write push, then consolidate the clone's packs if they are due.

    No daemon is running and no request waits on this clone, so the CLI gives it the
    consolidation the daemon's background task would.
    """
    _maybe_push(crud.repo_path, push=push, yes=yes)
    crud.repo.consolidate_if_due()


# --- shared options ----------------------------------------------------------

Repo = Annotated[
    str | None,
    typer.Option(
        metavar="PATH", help="Gitops clone path (default: configured DFE_ENGINE_GITOPS_LOCAL_PATH)."
    ),
]
Actor = Annotated[
    str | None, typer.Option(help="Operator identity for the audit trailer (default: OS user).")
]
Reason = Annotated[
    str | None, typer.Option(help="REQUIRED break-glass reason (prompted if omitted).")
]
Yes = Annotated[
    bool, typer.Option("--yes", "-y", help="Skip the confirm prompt (CI). Requires --reason.")
]
Push = Annotated[
    bool | None,
    typer.Option("--push/--no-push", help="Push after the local commit (default: prompt)."),
]


def _friendly(fn):
    """Turn the engine's typed errors into clean CLI failures (no tracebacks)."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any):
        try:
            return fn(*args, **kwargs)
        except (
            UnknownResourceClassError,
            ResourceNotFoundError,
            VersionConflictError,
            SourceBoundError,
            SecretsError,
            OSError,
            ValueError,
        ) as exc:
            fail(str(exc))

    return wrapper


def _parse_value(value: str) -> object:
    """Parse a CLI value as JSON (numbers/bools/null/objects), else the raw string."""
    import json

    try:
        return json.loads(value)
    except ValueError, TypeError:
        return value


# --- the command group -------------------------------------------------------


local_app = typer.Typer(
    no_args_is_help=True,
    rich_markup_mode=None,
    help="""Break-glass direct gitops CRUD for when the dfe-engine daemon is DEAD.

    Writes DIRECTLY to the local deploy-repo clone via the same GitCrud engine the
    API uses; every write is marked [BREAK-GLASS] and needs a --reason. Headline
    case - a rogue pod:

        dfe local set helmvars receiver-default keda.maxReplicaCount 0 --reason "rogue pod"

    Read first (classes/ls/get/log/versions/status), fix (set/unset/rm/revert/
    restore), then publish (push). Authority here is git access to the clone, not
    RBAC - the daemon that enforces RBAC is down.
    """,
)


@local_app.command("classes")
@_friendly
def classes_cmd(repo: Repo = None) -> None:
    """List the resource classes GitCrud can address (helmvars, governance, ...)."""
    crud = _build_crud(repo)
    for c in crud.registry.all():
        tag = " (versioned)" if c.versioned else ""
        typer.echo(f"{c.name:18} {c.directory}{tag}")


@local_app.command("ls")
@_friendly
def ls_cmd(cls: str, repo: Repo = None) -> None:
    """List resources in a class, e.g. `dfe local ls helmvars`."""
    names = _build_crud(repo).list(cls)
    if not names:
        typer.echo("(none)")
        return
    for n in names:
        typer.echo(n)


@local_app.command("grep")
@_friendly
def grep_cmd(term: str, repo: Repo = None) -> None:
    """Search the gitops repo's YAML for TERM, e.g. find every keda.maxReplicaCount dial."""
    root = Path(_resolve_repo_path(repo))
    hits = 0
    for pattern in ("*.yaml", "*.yml"):
        for f in sorted(root.rglob(pattern)):
            if ".git" in f.parts or not f.is_file():
                continue
            for i, line in enumerate(f.read_text(errors="replace").splitlines(), start=1):
                if term in line:
                    typer.echo(f"{f.relative_to(root)}:{i}: {line.strip()}")
                    hits += 1
    if not hits:
        typer.echo(f"no match for {term!r}")


@local_app.command("get")
@_friendly
def get_cmd(
    cls: str,
    name: str,
    path: Annotated[
        str | None, typer.Option(help="Dot-path of a single key, e.g. keda.maxReplicaCount.")
    ] = None,
    repo: Repo = None,
) -> None:
    """Show a resource doc, or one key with --path (e.g. keda.maxReplicaCount)."""
    doc = _build_crud(repo).get(cls, name)
    if path is None:
        typer.echo(yaml_dump_string(doc), nl=False)
        return
    value = get_path(doc, path, _MISSING)
    if value is _MISSING:
        fail(f"no such path {path!r} in {cls}/{name}")
    if isinstance(value, (dict, list)):
        typer.echo(yaml_dump_string(value), nl=False)
    else:
        typer.echo(str(value))


@local_app.command("log")
@_friendly
def log_cmd(
    limit: Annotated[int, typer.Option(help="Max entries to show (newest first).")] = 50,
    repo: Repo = None,
) -> None:
    """Show the gitcrud audit log, flagging break-glass commits with !! BREAK-GLASS."""
    entries, _ = read_log(_build_crud(repo), limit=limit)
    if not entries:
        typer.echo("no gitcrud history yet.")
        return
    for e in entries:
        # A break-glass commit is exactly one carrying DFE-Break-Glass: true. read_log
        # surfaces the [BREAK-GLASS] subject prefix as the (non-conforming) summary,
        # which is written atomically with that trailer - so the prefix flags them.
        flag = "!! BREAK-GLASS " if e.summary.startswith(BREAK_GLASS_PREFIX) else ""
        when = datetime.fromtimestamp(e.timestamp, tz=UTC).strftime("%Y-%m-%d %H:%M")
        typer.echo(f"{e.sha[:7]} {when} {e.actor:14} {flag}{e.summary}")


@local_app.command("versions")
@_friendly
def versions_cmd(cls: str, name: str, repo: Repo = None) -> None:
    """List published versions of a versioned resource (e.g. ch_tiers)."""
    versions = list_versions(_build_crud(repo), cls, name)
    if not versions:
        typer.echo("(no published versions)")
        return
    for v in versions:
        typer.echo(str(v))


@local_app.command("status")
@_friendly
def status_cmd(repo: Repo = None) -> None:
    """Show working-tree changes + unpushed-commit count for the clone."""
    from dulwich import porcelain

    repo_path = _resolve_repo_path(repo)
    gs = _gitops()
    crud = _build_crud(repo)
    typer.echo(f"repo: {repo_path}")
    typer.echo(f"branch: {gs.branch}  head: {crud.head_revision() or '(none)'}")

    st = porcelain.status(repo_path)
    staged = [*st.staged["add"], *st.staged["modify"], *st.staged["delete"]]
    dirty = staged or st.unstaged or st.untracked
    if not dirty:
        typer.echo("working tree: clean")
    else:
        typer.echo(
            f"working tree: {len(staged)} staged, "
            f"{len(st.unstaged)} modified, {len(st.untracked)} untracked"
        )

    ahead = _count_unpushed(repo_path, gs)
    if ahead is None:
        typer.echo("unpushed: unknown (no remote or remote unreachable)")
    else:
        typer.echo(f"unpushed commits: {ahead}")


def _count_unpushed(repo_path: str, gs) -> int | None:
    """Best-effort count of local commits ahead of the remote branch (None = unknown)."""
    if not gs.repo_url:
        return None
    try:
        from dulwich.objects import ObjectID
        from dulwich.repo import Repo

        remote = GitopsRepo(
            local_path=repo_path,
            repo_url=gs.repo_url,
            branch=gs.branch,
            username=gs.username,
            token=gs.token,
            read=gs.read,
            tls=get_settings().outbound_tls("forge"),
        )
        remote_head = remote.remote_head()
        if remote_head is None:
            return None
        remote_sha = ObjectID(remote_head.encode())
        with Repo(str(repo_path)) as r:
            local = r.head()
            if remote_sha == local:
                return 0
            reachable = {e.commit.id for e in r.get_walker(include=[remote_sha])}
            count = 0
            for entry in r.get_walker(include=[local]):
                if entry.commit.id in reachable:
                    break
                count += 1
            return count
    except Exception:
        return None


@local_app.command("set")
@_friendly
def set_cmd(
    cls: str,
    name: str,
    path: str,
    value: str,
    repo: Repo = None,
    actor: Actor = None,
    reason: Reason = None,
    yes: Yes = False,
    push: Push = None,
) -> None:
    """Set a dot-path via GitCrud.set_key, e.g. scale a rogue pod's keda dial to 0.

    dfe local set helmvars receiver-default keda.maxReplicaCount 0 --reason "rogue pod"
    """
    crud = _build_writer(repo)
    actor = _resolve_actor(actor)
    val = _parse_value(value)
    try:
        before = crud.get(cls, name)
    except ResourceNotFoundError:
        before = {}
    after = copy.deepcopy(before)
    set_path(after, path, val)
    _safety_warn(cls, name, before, after, yes=yes)
    reason = _resolve_reason(reason, allow_prompt=not yes)
    _guard(repo_path=crud.repo_path, diff_text=_yaml_diff(before, after), yes=yes)
    msg = _bg_message_for_class(crud, cls, name, f"set {path}", actor, reason)
    result = crud.set_key(cls, name, path, val, actor, message=msg)
    typer.echo(f"committed {result.commit_sha or '(unchanged)'}")
    _finish_write(crud, push=push, yes=yes)


@local_app.command("unset")
@_friendly
def unset_cmd(
    cls: str,
    name: str,
    path: str,
    repo: Repo = None,
    actor: Actor = None,
    reason: Reason = None,
    yes: Yes = False,
    push: Push = None,
) -> None:
    """Remove a dot-path via GitCrud.delete_key (revert a helm var to its default)."""
    crud = _build_writer(repo)
    actor = _resolve_actor(actor)
    before = crud.get(cls, name)
    after = copy.deepcopy(before)
    del_path(after, path)
    _safety_warn(cls, name, before, after, yes=yes)
    reason = _resolve_reason(reason, allow_prompt=not yes)
    _guard(repo_path=crud.repo_path, diff_text=_yaml_diff(before, after), yes=yes)
    msg = _bg_message_for_class(crud, cls, name, f"unset {path}", actor, reason)
    result = crud.delete_key(cls, name, path, actor, message=msg)
    typer.echo(f"committed {result.commit_sha or '(unchanged)'}")
    _finish_write(crud, push=push, yes=yes)


@local_app.command("rm")
@_friendly
def rm_cmd(
    cls: str,
    name: str,
    repo: Repo = None,
    actor: Actor = None,
    reason: Reason = None,
    yes: Yes = False,
    push: Push = None,
) -> None:
    """Delete a whole resource via GitCrud.delete (e.g. remove a helm overlay)."""
    crud = _build_writer(repo)
    actor = _resolve_actor(actor)
    before = crud.get(cls, name)  # ResourceNotFoundError if absent
    reason = _resolve_reason(reason, allow_prompt=not yes)
    _guard(repo_path=crud.repo_path, diff_text=_yaml_diff(before, {}), yes=yes)
    msg = _bg_message_for_class(crud, cls, name, "delete", actor, reason)
    result = crud.delete(cls, name, actor, message=msg)
    typer.echo(f"committed {result.commit_sha or '(unchanged)'}")
    _finish_write(crud, push=push, yes=yes)


@local_app.command("revert")
@_friendly
def revert_cmd(
    sha: str,
    repo: Repo = None,
    actor: Actor = None,
    reason: Reason = None,
    yes: Yes = False,
    push: Push = None,
) -> None:
    """Create a revert-commit that undoes an earlier commit's file changes.

    The one new op (GitCrud has no revert): compute the inverse of the
    target commit's tree diff and commit it back through GitopsRepo (dulwich, the
    same publish path), marked break-glass.
    """
    from dulwich.diff_tree import tree_changes
    from dulwich.objects import Blob, Commit
    from dulwich.repo import Repo

    crud = _build_writer(repo)
    actor = _resolve_actor(actor)
    repo_path = crud.repo_path

    with Repo(str(repo_path)) as r:
        try:
            commit = r[sha.encode()]
        except KeyError:
            fail(f"unknown commit: {sha}")
        if not isinstance(commit, Commit):
            fail(f"not a commit: {sha}")
        commit_tree = commit.tree
        parent = r[commit.parents[0]] if commit.parents else None
        parent_tree = parent.tree if isinstance(parent, Commit) else None

        artifacts: dict[str, str] = {}
        old_paths: set[str] = set()
        deletions: list[str] = []
        changes = list(tree_changes(r.object_store, parent_tree, commit_tree))
        for ch in changes:
            # revert = restore the PARENT's state: rewrite each path that existed in
            # the parent back to the parent blob, and delete any path the commit added.
            if ch.old and ch.old.path:
                p = ch.old.path.decode()
                blob = r[ch.old.sha]
                if not isinstance(blob, Blob):
                    fail(f"cannot revert {p}: it is not a file")
                artifacts[p] = blob.data.decode("utf-8")
                old_paths.add(p)
        for ch in changes:
            if ch.new and ch.new.path:
                p = ch.new.path.decode()
                if p not in old_paths:
                    deletions.append(p)
        # Against HEAD, so the preview holds every later change the revert takes out too.
        head = r[r.head()]
        head_tree = head.tree if isinstance(head, Commit) else None
        diff_text = _revert_diff(r, head_tree, artifacts, deletions)

    if not artifacts and not deletions:
        typer.echo("nothing to revert (commit changed no files).")
        return
    reason = _resolve_reason(reason, allow_prompt=not yes)
    _guard(repo_path=repo_path, diff_text=diff_text, yes=yes)
    short = sha[:7]
    msg = _break_glass_message("ops", short, f"revert {short}", actor, reason)
    result = crud.repo.publish(artifacts, msg, deletions=deletions)
    typer.echo(f"committed {result.commit_sha or '(unchanged)'}")
    _finish_write(crud, push=push, yes=yes)


def _blob_text(r, tree, rel: str) -> str:
    """Text of ``rel`` at a tree, or '' when absent."""
    from dulwich.object_store import tree_lookup_path

    if tree is None:
        return ""
    try:
        _, blob_sha = tree_lookup_path(r.get_object, tree, rel.encode())
        return r[blob_sha].data.decode("utf-8", errors="replace")
    except KeyError:
        return ""


def _revert_diff(r, tree, artifacts: dict[str, str], deletions: list[str]) -> str:
    """Unified diff from the content at ``tree`` to the reverted content."""
    parts: list[str] = []
    for p, new_text in sorted(artifacts.items()):
        cur = _blob_text(r, tree, p)
        parts.append(
            "".join(
                difflib.unified_diff(
                    cur.splitlines(keepends=True),
                    new_text.splitlines(keepends=True),
                    fromfile=f"a/{p}",
                    tofile=f"b/{p}",
                )
            )
        )
    for p in sorted(deletions):
        cur = _blob_text(r, tree, p)
        parts.append(
            "".join(
                difflib.unified_diff(
                    cur.splitlines(keepends=True), [], fromfile=f"a/{p}", tofile=f"b/{p} (deleted)"
                )
            )
        )
    return "\n".join(x for x in parts if x) or "(no textual change)"


@local_app.command("restore")
@_friendly
def restore_cmd(
    cls: str,
    name: str,
    version: int,
    repo: Repo = None,
    actor: Actor = None,
    reason: Reason = None,
    yes: Yes = False,
    push: Push = None,
) -> None:
    """Roll a versioned resource back to an earlier published version.

    Points ``current`` at the version and keeps the immutable version envelope intact,
    in a BREAK-GLASS-marked commit that carries the reason trailer.
    """
    crud = _build_writer(repo)
    actor = _resolve_actor(actor)
    versions = list_versions(crud, cls, name)  # ValueError if not versioned
    if version not in versions:
        fail(f"{cls}/{name}: no version {version} (have {versions})")
    before = crud.get(cls, name)
    after = copy.deepcopy(before)
    after["current"] = int(version)
    after["status"] = "published"
    _safety_warn(cls, name, before, after, yes=yes)
    reason = _resolve_reason(reason, allow_prompt=not yes)
    _guard(repo_path=crud.repo_path, diff_text=_yaml_diff(before, after), yes=yes)
    msg = _bg_message_for_class(crud, cls, name, f"restore v{version}", actor, reason)
    result = crud.put(cls, name, after, actor, message=msg)
    typer.echo(f"committed {result.commit_sha or '(unchanged)'}")
    _finish_write(crud, push=push, yes=yes)


@local_app.command("push")
@_friendly
def push_cmd(repo: Repo = None) -> None:
    """Push the clone's local (break-glass) commits to the configured remote."""
    _do_push(_resolve_repo_path(repo))


# --- ch-cloud ----------------------------------------------------------------

local_app.add_typer(ch_cloud_app, name="ch-cloud")
