#  Project:      dfe-engine
#  File:         gitcrud/routing.py
#  Purpose:      Route a governed write to main (direct) or to a review PR
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Direct-to-main vs review-PR, decided BEFORE the write and enforced in code.

The auto-merge deployment gate (gitcrud/auto_merge.py) says a production DFE_ENGINE_ENV
with DFE_ENGINE_GITOPS_MODE=team may NOT auto-merge, and that posture has NO escape
hatch: a governed write must not land straight on the deploy repo's main
(docs/control-plane/gitops-commit-standard.md section 4). ``route_write`` enforces it
before the write: when the gate refuses, the write is committed to a short-lived
branch and a review PR is opened through the forge interface. If no forge is
configured it HARD-FAILS (never main). Dev / solo / effective auto-merge commit
straight to main. In production+team, only a write the engine compiles from what a
merged review changed (:class:`MergedReview`) commits to main.
"""

import hashlib
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from scalo.logger import logger

from dfe_engine.gitops.repo import GitopsRemoteError

from .auto_merge import apply_auto_merge, gate, resolve_state
from .commit_policy import resolve_mode, validate_name, validate_resource_path
from .forge import ForgeError

if TYPE_CHECKING:
    from dfe_engine.settings import DFESettings

    from .engine import GitCrud
    from .forge import ForgeProvider


_MAX_SLUG = 200
"""The longest part of a review branch's name, under a file name's 255 bytes."""


class ReviewRequiredError(Exception):
    """A production+team write may not hit main and no forge can open a PR.

    Surfaced by the API as 409: the operator must configure a forge (or switch to
    a solo/dev posture) -- there is deliberately no direct-to-main fallback.
    """


class _Published(Protocol):
    """The subset of PublishResult / InvokeResult route_write consumes."""

    changed: bool
    commit_sha: str | None


@dataclass
class WriteOutcome:
    """What route_write did: a direct commit, an opened PR, or a no-op."""

    changed: bool
    commit_sha: str | None = None
    auto_merged: bool = False
    review_required: bool = False
    pr_url: str | None = None
    branch: str | None = None


@dataclass
class ReviewRouting:
    """Where a MULTI-write run's changes landed, collected across its writes.

    A run that writes several resources gets one outcome per write, so a caller
    reporting the run as applied has to fold them together -- the run is
    review-required as soon as ANY of its writes was routed off main.
    """

    review_required: bool = False
    branches: list[str] = field(default_factory=list)
    pr_urls: list[str] = field(default_factory=list)

    def record(self, outcome: WriteOutcome | None) -> None:
        """Fold one write's outcome in. A direct or off-gitops write adds nothing."""
        if outcome is None or not outcome.review_required:
            return
        self.review_required = True
        if outcome.branch and outcome.branch not in self.branches:
            self.branches.append(outcome.branch)
        if outcome.pr_url and outcome.pr_url not in self.pr_urls:
            self.pr_urls.append(outcome.pr_url)

    def fold(self, other: ReviewRouting) -> None:
        """Fold in every write another collection recorded."""
        if not other.review_required:
            return
        self.review_required = True
        self.branches.extend(b for b in other.branches if b not in self.branches)
        self.pr_urls.extend(u for u in other.pr_urls if u not in self.pr_urls)

    @property
    def first_pr_url(self) -> str | None:
        """The PR to send an operator to first. The rest ride on the response body."""
        return self.pr_urls[0] if self.pr_urls else None


@dataclass(frozen=True, slots=True)
class MergedReview:
    """A review that merged to main, cited by each write the engine compiles from its change.

    The engine builds one from what main records, never from request input, so an
    operator's write can't claim one.

    Attributes:
        resource: What the review changed, such as ``sources/fw-logs``.
        version: The version main records for it.

    Raises:
        ResourceNameError: Either field holds anything a resource name can't, so
            neither can add a line to a commit message.
    """

    resource: str
    version: str

    def __post_init__(self) -> None:
        validate_resource_path(self.resource)
        validate_name(self.version)

    def __str__(self) -> str:
        """``sources/fw-logs@1.0.0``."""
        return f"{self.resource}@{self.version}"

    @property
    def trailer(self) -> dict[str, str]:
        """The commit trailer naming the review a write follows."""
        return {"DFE-Follows-Review": str(self)}


def branch_slug(resource: str) -> str:
    """What a review branch's name keeps of a resource's: a dash at either end is dropped.

    A long one is cut and ends in a digest of the whole, because a git ref is a file and
    each part of its path has 255 bytes at most.
    """
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", resource).strip("-") or "resource"
    # git refuses a ref part holding ".." or ending in ".lock".
    slug = re.sub(r"\.lock$", "-lock", re.sub(r"\.{2,}", ".", slug))
    if len(slug) <= _MAX_SLUG:
        return slug
    digest = hashlib.sha256(resource.encode()).hexdigest()[:16]
    return f"{slug[: _MAX_SLUG - 17]}-{digest}"


def pr_branch_name(rbac_class: str, resource: str, request_id: str) -> str:
    """``dfe/<class>/<slug>/<request-id>`` -- a safe, unique review-branch name."""
    rid = request_id or uuid.uuid4().hex[:8]
    return f"dfe/{rbac_class}/{branch_slug(resource)}/{rid}"


def create_branch_name(rbac_class: str, resource: str) -> str:
    """The one review branch a create of *resource* may open, in any case of its name.

    Two replicas that create one name push one branch, and the forge takes only the first.
    The digest keeps apart two names one slug is made from.
    """
    key = resource.casefold()
    digest = hashlib.sha256(key.encode()).hexdigest()[:8]
    return pr_branch_name(rbac_class, key, f"new-{digest}")


def branch_resource(branch: str, rbac_class: str, cls_name: str) -> str | None:
    """The resource of *cls_name* a :func:`pr_branch_name` branch was opened for, or None.

    A slug drops what a branch name can't carry, so two resources may give one name and only
    the branch's files tell them apart.
    """
    prefix = f"dfe/{rbac_class}/{cls_name}-"
    return branch.removeprefix(prefix).rsplit("/", 1)[0] if branch.startswith(prefix) else None


def route_write(
    *,
    gc: GitCrud,
    forge: ForgeProvider | None,
    environment: str,
    mode: str,
    rbac_class: str,
    resource: str,
    actor: str,
    title: str,
    body: str,
    write: Callable[[str], _Published],
    protected: bool = False,
    request_id: str = "",
    follows_review: bool = False,
    branch: str = "",
) -> WriteOutcome:
    """Resolve direct-vs-PR, then perform the write on the chosen target.

    ``write(branch)`` does the actual gitcrud write: ``branch=""`` commits to the
    tracked branch (main). A non-empty branch commits to that review branch. It
    must return an object exposing ``changed`` + ``commit_sha`` (PublishResult or
    InvokeResult). Enforcement is scoped to the auto-merge gate refusal (team +
    production). Every other posture keeps its current direct-to-main behaviour.

    ``follows_review`` is True only for a write the engine compiles from what a
    merged review changed. In production+team it commits to main rather than
    opening a second review, unless the write is protected or governance-class.

    ``branch`` names the review branch a held write takes, in place of a random one. A
    write that an open review already carries answers with that review.
    """
    state = resolve_state(gc, environment=environment, mode=mode)
    resolved = resolve_mode(
        environment=environment,
        rbac_class=rbac_class,
        protected=protected,
        auto_merge=state.effective,
    )
    # state.allowed is the deployment gate: True in dev / solo (direct-commit is
    # sanctioned there), False only in production+team -- the posture this guard
    # exists for. Route to a PR ONLY when the gate refuses AND the change would
    # otherwise have gone direct to main.
    held = resolved == "pr" and not state.allowed
    # Following a merged review lifts the production posture's PR, never a protected
    # or governance write's.
    lifted = held and follows_review and not protected and rbac_class != "governance"
    if not held or lifted:
        res = write("")
        auto_merged = False
        if res.changed:
            auto_merged = apply_auto_merge(
                state,
                environment=environment,
                rbac_class=rbac_class,
                protected=protected,
                actor=actor,
                resource=resource,
                commit_sha=res.commit_sha,
            )
            if lifted:
                logger.info(
                    "production+team write committed to main: it follows a merged review",
                    actor=actor,
                    resource=resource,
                    commit=res.commit_sha,
                )
        return WriteOutcome(changed=res.changed, commit_sha=res.commit_sha, auto_merged=auto_merged)

    # Production + team: refuse direct-to-main. Route to a review branch + PR.
    if forge is None:
        raise ReviewRequiredError(
            "direct-to-main refused in production with DFE_ENGINE_GITOPS_MODE=team; a "
            "review PR is required but no git forge is configured (set "
            "DFE_ENGINE_GITOPS_FORGE_* / DFE_ENGINE_GITOPS_REPO_URL, or use a solo/dev posture)"
        )
    asked = branch or pr_branch_name(rbac_class, resource, request_id)
    res = write(asked)
    if not res.changed:
        # A no-op write (same value) -- nothing pushed, no PR to open.
        return WriteOutcome(changed=False)
    branch = landed_on(res, asked)
    pr_url = None
    try:
        # Asked for an open review too, whose PR may have been closed or never opened.
        pr_url = forge.open_pull_request(
            head=branch, base=gc.repo.branch, title=title, body=body
        ).url
    except ForgeError as exc:
        # The same change on another replica may have opened it since this one's push.
        if not exc.exists:
            raise _PrNotOpenedError(exc) from exc
    logger.warning(
        "REVIEW REQUIRED: production+team governed write routed to a PR (not main)",
        actor=actor,
        resource=resource,
        branch=branch,
        pr=pr_url,
    )
    return WriteOutcome(
        changed=True,
        commit_sha=res.commit_sha,
        review_required=True,
        pr_url=pr_url,
        branch=branch,
    )


class _PrNotOpenedError(ForgeError, GitopsRemoteError):
    """The push landed and its PR didn't open, which the API answers as an unconfirmed change."""

    def __init__(self, refused: ForgeError) -> None:
        super().__init__(str(refused), status=refused.status)
        self.unconfirmed = True


def landed_on(res: _Published, asked: str) -> str:
    """The review branch a write is on: *asked*, or the one that carried the change already."""
    return getattr(res, "branch", None) or asked


@dataclass(frozen=True, slots=True)
class WritePosture:
    """The deployment's write posture, which decides where a governed write lands.

    Attributes:
        environment: ``DFE_ENGINE_ENV``.
        mode: ``DFE_ENGINE_GITOPS_MODE``.
        forge: Opens the review PR, None where no forge is configured.
    """

    environment: str
    mode: str
    forge: ForgeProvider | None = None

    @classmethod
    def from_settings(
        cls, settings: DFESettings, forge: ForgeProvider | None = None
    ) -> WritePosture:
        """The posture the settings declare."""
        return cls(environment=settings.env, mode=settings.gitops.mode, forge=forge)

    @property
    def holds_for_review(self) -> bool:
        """True where a governed write goes to a review branch, never main: production with team mode."""
        return not gate(self.environment, self.mode)[0]

    @classmethod
    def from_loaded_settings(cls) -> WritePosture:
        """The loaded settings' posture with no forge, so production+team writes a branch."""
        from dfe_engine.settings import get_settings

        return cls.from_settings(get_settings())

    def route(
        self,
        *,
        gc: GitCrud,
        cls_name: str,
        name: str,
        actor: str,
        title: str,
        write: Callable[[str], _Published],
        create_only: bool = False,
        request_id: str = "",
    ) -> WriteOutcome:
        """Write one resource of *cls_name* to main, or to a review branch where main is refused.

        A *create_only* write takes the resource's one create branch, and *request_id* names
        the last segment of any other.

        Production with team mode refuses main. With no forge to open the PR, the change still goes to a branch and never to
        main, and takes effect once someone merges it.
        """
        rc = gc.resource_class(cls_name)
        rbac_class = rc.rbac_prefix or rc.name
        resource = f"{cls_name}/{name}"
        branch = create_branch_name(rbac_class, resource) if create_only else ""
        if request_id and not branch:
            branch = pr_branch_name(rbac_class, resource, request_id)
        try:
            return route_write(
                gc=gc,
                forge=self.forge,
                environment=self.environment,
                mode=self.mode,
                rbac_class=rbac_class,
                resource=resource,
                actor=actor,
                title=title,
                body=(
                    f"Governed change to {resource} by {actor}. Opened for review "
                    "because production+team may not commit straight to main."
                ),
                write=write,
                branch=branch,
            )
        except ReviewRequiredError:
            asked = branch or pr_branch_name(rbac_class, resource, "")
            res = write(asked)
            if not res.changed:
                return WriteOutcome(changed=False)
            branch = landed_on(res, asked)
            logger.warning(
                "REVIEW REQUIRED: change committed to a branch; no forge to open a PR, "
                "so it takes effect only once the branch is merged",
                actor=actor,
                resource=resource,
                branch=branch,
            )
            return WriteOutcome(
                changed=True,
                commit_sha=res.commit_sha,
                review_required=True,
                branch=branch,
            )


class GovernedWrites:
    """A store's gitcrud writes, each landing where :class:`WritePosture` puts it.

    Every write held for review is folded into :attr:`routing`, which the API route
    reads to answer with the review headers.

    Args:
        crud: The GitCrud the store writes through.
        posture: Where writes land. None takes the loaded settings' posture, with no forge.
    """

    def __init__(self, crud: GitCrud, *, posture: WritePosture | None = None) -> None:
        self._crud = crud
        self._posture = posture
        self.routing = ReviewRouting()

    def __call__(
        self, cls_name: str, name: str, actor: str, title: str, write: Callable[[str], _Published]
    ) -> WriteOutcome:
        """Run *write* on main, or on a review branch where production+team refuses main."""
        if self._posture is None:
            self._posture = WritePosture.from_loaded_settings()
        outcome = self._posture.route(
            gc=self._crud, cls_name=cls_name, name=name, actor=actor, title=title, write=write
        )
        self.routing.record(outcome)
        return outcome
