#  Project:      dfe-engine
#  File:         hunts/deploy_repo.py
#  Purpose:      Commit hunt and rule YAML into the deploy repo the runner syncs
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Deploy-repo backend for the hunt and rule registries.

The k8s hunt runner reads its hunt and rule YAML off a git-sync of the deploy
repo's ``config/hunts`` and ``config/rules`` (dfe-infra#213), and it cannot mount
the engine's own config directory -- that is a ReadWriteOnce PVC the engine pod
holds. So with gitops on, those two directories are the store: every create,
update and delete is one gitcrud commit, routed by the deployment's posture like
any other governed write (direct in dev/solo, a review PR in production+team).

The stored bytes are whatever the registry hands over -- no metadata block, no
rewriting -- because ``hunts/spec_loader.py`` and
``hunts/rule_compiler.py`` parse these files as they stand.

With gitops off (the docker tier) no backend is built and the registries keep
their DirectoryConfigStore over the shared config volume the docker runner reads.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from dfe_engine.gitcrud.commit_policy import (
    CommitContext,
    CommitPolicyError,
    build_message,
    message_actor,
    validate_name,
)
from dfe_engine.gitcrud.engine import ResourceNotFoundError, UnreadableResourceError
from dfe_engine.gitcrud.routing import WriteOutcome, WritePosture, branch_resource, pr_branch_name
from dfe_engine.yaml_utils import yaml_load_string

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from dfe_engine.derived_files import Unreadable
    from dfe_engine.gitcrud.engine import GitCrud
    from dfe_engine.gitcrud.forge import ForgeProvider
    from dfe_engine.settings import DFESettings


@dataclass(frozen=True, slots=True)
class PendingDoc:
    """A doc as a review branch would leave it, and as the branch's merge base held it."""

    branch: str
    name: str
    doc: dict[str, Any]
    base: dict[str, Any]
    actor: str | None
    """Who made the branch's last commit, None when the commit names nobody."""
    committed_at: int
    """When that commit was made, in seconds since the epoch."""


_EDITED = "edited meanwhile, read it again"


class EditedMeanwhileError(Exception):
    """A file changed after it was read, so the write made from it was not."""


def stored_text(path: Path, *, errors: str = "strict") -> str:
    """The text of the file at *path*, empty where there is none.

    Raises:
        UnreadableResourceError: The file can't be opened, or isn't UTF-8 under a strict
            *errors*, which :func:`open` takes.
    """
    try:
        return path.read_text(encoding="utf-8", errors=errors)
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError) as exc:
        raise UnreadableResourceError(f"{path.name} can't be read") from exc


def read_stored(path: Path, name: str, deploy: DeployRepoStore | None) -> tuple[str, Any]:
    """A stored file's text and the mapping in it, or no text and None where there is no file.

    Raises:
        UnreadableResourceError: The file can't be opened, or holds no mapping.
        YAMLError: The file isn't YAML.
    """
    text = stored_text(path) if deploy is None else deploy.text(name)
    doc = yaml_load_string(text) if text else None
    if not isinstance(doc, dict) and (text or path.exists()):
        raise UnreadableResourceError("the stored file is not a YAML mapping")
    return text, doc


def refuse_edited(path: Path, expected: str | None) -> None:
    """Raise EditedMeanwhileError where *path* no longer holds *expected*, None refusing nothing."""
    if expected is not None and stored_text(path) != expected:
        raise EditedMeanwhileError(_EDITED)


def read_mapping(raw: str | None) -> dict[str, Any]:
    """A branch file's YAML mapping, empty when absent or not a mapping the runner could load."""
    if raw is None:
        return {}
    try:
        doc = yaml_load_string(raw)
    except Exception:  # ruamel raises what a bad value does, and the runner refuses the file too
        return {}
    return doc if isinstance(doc, dict) else {}


class DeployRepoStore:
    """One gitcrud resource class, written with the deployment's write posture."""

    def __init__(
        self,
        crud: GitCrud,
        cls_name: str,
        *,
        environment: str,
        mode: str,
        forge: ForgeProvider | None = None,
    ) -> None:
        self._crud = crud
        self._cls_name = cls_name
        self._posture = WritePosture(environment=environment, mode=mode, forge=forge)

    @property
    def directory(self) -> Path:
        """Working-tree path of the class's directory in the deploy repo."""
        return self._crud.repo_path / self._crud.resource_class(self._cls_name).directory

    @property
    def holds_for_review(self) -> bool:
        """Whether a write goes to a review branch rather than main."""
        return self._posture.holds_for_review

    def names(self) -> list[str]:
        """Stored resource names (file stems), which are the runner's identities."""
        return self._crud.list(self._cls_name)

    def derived[T](self, derive: Callable[[str, dict], T]) -> dict[str, T | Unreadable]:
        """Return *derive* of every stored doc by name, parsed only where its bytes changed.

        See :meth:`GitCrud.derived`. A file no resource name can reach is left out, as
        :meth:`get` reads it as absent.
        """
        with self._crud.reading():
            names = [n for n in self.names() if self._crud.can_name(self._cls_name, n)]
            take = self._crud.taken(self._cls_name, names, derive)
        return take()

    def get(self, name: str) -> dict[str, Any] | None:
        """The stored doc, or None when the resource is absent.

        A name gitcrud refuses cannot name a stored file either, so it reads as
        absent and the caller's own 404 path handles it.
        """
        try:
            return self._crud.get(self._cls_name, name)
        except ResourceNotFoundError, CommitPolicyError:
            return None

    def text(self, name: str, *, errors: str = "strict") -> str:
        """The stored doc's YAML as written, empty where there is none.

        Raises:
            UnreadableResourceError: The file can't be opened, or links out of the repo.
        """
        validate_name(name)
        with self._crud.reading():
            return self._text(name, errors=errors)

    def _text(self, name: str, *, errors: str = "strict") -> str:
        path = self._path(name)
        if not path.resolve().is_relative_to(self._crud.repo_path.resolve()):
            raise UnreadableResourceError(f"{name} is a link out of the deploy repo")
        return stored_text(path, errors=errors)

    def _refuse_edited(self, name: str, expected: str | None) -> None:
        """Raise EditedMeanwhileError where *name* no longer holds *expected*, None refusing nothing."""
        if expected is not None:
            with self._crud.reading():
                if self._text(name) != expected:
                    raise EditedMeanwhileError(_EDITED)

    def _path(self, name: str) -> Path:
        return self.directory / f"{name}{self._crud.resource_class(self._cls_name).suffix}"

    def branch_resource(self, branch: str) -> str | None:
        """The resource of this class a review branch was opened for, by its name, or None."""
        return branch_resource(branch, self._rbac_class, self._cls_name)

    def branch_name_of(self, name: str) -> str | None:
        """What :meth:`branch_resource` gives for a branch opened for *name*."""
        return self.branch_resource(
            pr_branch_name(self._rbac_class, f"{self._cls_name}/{name}", "any")
        )

    def pending(
        self,
        *,
        bound: Literal["read", "write"] = "write",
        only: Callable[[str], bool] | None = None,
        holds: Callable[[str, Callable[[], str]], bool] = lambda _name, _read: True,
        unmerged: Callable[[str], None] | None = None,
        leave_out_damaged: bool = False,
    ) -> list[PendingDoc]:
        """Each doc merging a review branch would change, beside its merge-base doc.

        Args:
            bound: How the fetch waits on the forge (``GitopsRepo.review_branch_files``).
            only: Picks the branches to read by name. None reads every one.
            holds: Picks the docs to list by name and a call that reads one's text, before
                their branch's history is walked.
            unmerged: Told the name of each picked branch that main's history does not hold.
            leave_out_damaged: Leave out a branch with a damaged git object, for a listing
                that decides nothing.

        Raises:
            GitopsRemoteError: The deploy repo's review branches could not be fetched, or one
                has a damaged git object.
        """
        cls = self._crud.resource_class(self._cls_name)

        def listed(_branch: str, file: str, read: Callable[[], str]) -> bool:
            name = file.removesuffix(cls.suffix)
            return name != file and holds(name, read)

        return [
            PendingDoc(
                branch=change.branch,
                name=change.name.removesuffix(cls.suffix),
                doc=read_mapping(change.content),
                base=read_mapping(change.base_content),
                actor=message_actor(change.message),
                committed_at=change.committed_at,
            )
            for change in self._crud.repo.review_branch_files(
                cls.directory,
                bound=bound,
                only=only,
                holds=listed,
                unmerged=unmerged,
                leave_out_damaged=leave_out_damaged,
            )
        ]

    def put(
        self,
        name: str,
        doc: dict[str, Any],
        *,
        actor: str,
        create_only: bool = False,
        expected: str | None = None,
    ) -> WriteOutcome:
        """Write one doc verbatim and commit it, routed by posture.

        The outcome says where the change actually landed: a production+team write
        sits on a review branch, so a caller that reports it as applied is telling
        the operator the runner has it when it does not.

        Raises:
            EditedMeanwhileError: The file no longer holds *expected*, the text the doc was made from.
            DeployRepoBusyError: The head moved under every attempt at an *expected* write.
            ResourceExistsError: ``create_only``, and the name is taken on main or on an
                open review branch.
        """
        summary = "create" if create_only or self.get(name) is None else "update"
        message = self._message(name, summary, actor)

        def _attempt() -> WriteOutcome:
            revision = None if expected is None else self._crud.head_revision()
            self._refuse_edited(name, expected)

            def _write(branch: str):
                return self._crud.put(
                    self._cls_name,
                    name,
                    doc,
                    actor,
                    message,
                    base_revision=revision,
                    branch=branch,
                    create_only=create_only,
                )

            return self._route(name, summary, actor, _write, create_only=create_only)

        return self._crud.retry_on_conflict(_attempt)

    def on_read_head[T](self, attempt: Callable[[str | None], T]) -> T:
        """Run *attempt*, which reads and then writes against the revision it is given.

        It runs again when another writer's commit lands in between.
        """
        return self._crud.retry_on_conflict(lambda: attempt(self._crud.head_revision()))

    def put_many(
        self,
        docs: dict[str, dict[str, Any]],
        *,
        actor: str,
        scope: str,
        summary: str,
        base_revision: str | None = None,
    ) -> WriteOutcome:
        """Write several docs verbatim in ONE commit, routed by posture as one change.

        A production+team posture puts the whole change on one review branch, so the
        docs land together or not at all.

        Args:
            docs: Each resource's whole doc, by name.
            actor: Who made the change.
            scope: What the commit subject names the change by, such as ``org-acme``.
            summary: The commit subject's summary.
            base_revision: The revision the docs were read at. None writes over any other.

        Returns:
            Where the change landed.

        Raises:
            ConcurrencyConflictError: The head moved off *base_revision*.
        """
        message = self._message(scope, summary, actor)
        items = [(self._cls_name, name, doc) for name, doc in docs.items()]

        def _write(branch: str):
            return self._crud.put_many(
                items, actor, message, branch=branch, base_revision=base_revision
            )

        return self._route(scope, summary, actor, _write)

    def delete(self, name: str, *, actor: str, expected: str | None = None) -> WriteOutcome | None:
        """Remove one resource and commit it. None when it was not there.

        Raises:
            EditedMeanwhileError: The file no longer holds *expected*.
        """
        # Not parsed: a file that isn't YAML has to be deletable.
        try:
            validate_name(name)
        except CommitPolicyError:
            return None
        with self._crud.reading():
            if not self._path(name).is_file():
                return None
        message = self._message(name, "delete", actor)

        def _attempt() -> WriteOutcome:
            revision = None if expected is None else self._crud.head_revision()
            self._refuse_edited(name, expected)

            def _write(branch: str):
                return self._crud.delete(
                    self._cls_name, name, actor, message, base_revision=revision, branch=branch
                )

            return self._route(name, "delete", actor, _write)

        return self._crud.retry_on_conflict(_attempt)

    def _message(self, name: str, summary: str, actor: str) -> str:
        return build_message(
            CommitContext(
                ctype=self._rbac_class,
                scope=name,
                summary=summary,
                actor=actor,
                role=f"{self._rbac_class}:write",
            )
        )

    @property
    def _rbac_class(self) -> str:
        rc = self._crud.resource_class(self._cls_name)
        return rc.rbac_prefix or rc.name

    def _route(
        self,
        name: str,
        summary: str,
        actor: str,
        write: Callable[[str], Any],
        *,
        create_only: bool = False,
    ) -> WriteOutcome:
        return self._posture.route(
            gc=self._crud,
            cls_name=self._cls_name,
            name=name,
            actor=actor,
            title=f"{self._rbac_class}({name}): {summary}",
            write=write,
            create_only=create_only,
        )


def deploy_store(
    crud: GitCrud | None,
    cls_name: str,
    *,
    settings: DFESettings,
    forge: ForgeProvider | None = None,
) -> DeployRepoStore | None:
    """The deploy-repo backend for one hunt-domain class. None when gitops is off."""
    if crud is None:
        return None
    return DeployRepoStore(
        crud,
        cls_name,
        environment=settings.env,
        mode=settings.gitops.mode,
        forge=forge,
    )
