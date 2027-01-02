#  Project:      dfe-engine
#  File:         feeds/models.py
#  Purpose:      The files of rule feeds: what an operator writes and what the fetch keeps
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The documents of rule feeds, each in its directory of ``config``.

A feed says where rules come from, a group which of them run for which orgs, a tuning what
they leave out, and a choice where a person overrules the engine. The catalogue holds each item as it was fetched.
"""

import json
import re
from collections.abc import Mapping
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Annotated, Any, Self
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    StringConstraints,
    ValidationInfo,
    field_validator,
    model_validator,
)

from dfe_engine.feeds.types import Tuning, refuse_deep
from dfe_engine.gitcrud.commit_policy import NAME_MAX
from dfe_engine.gitcrud.models import MAX_TUNING_BYTES
from dfe_engine.hunts.schedule import duration_to_seconds
from dfe_engine.names import FeedName
from dfe_engine.orgs.models import ORG_NAME_PATTERN
from dfe_engine.sigma.tuning import HeldFilter, read_filter

SECRET_PREFIX = "feeds/"  # noqa: S105, RUF100 - a path prefix in the secret store
"""Where a feed's secret sits, so a feed can't send another of the engine's secrets away."""

FETCH_RECORD = "_fetch"
"""The catalogue file that says where a feed's items came from."""

# The shortest wait between two fetches of one feed.
_LEAST_EVERY_SECONDS = 60
# The longest: past a year and a day a due time can leave the calendar.
_MOST_EVERY_SECONDS = 366 * 86400
# A backslash, whitespace or a control character.
_NOT_IN_A_URL = re.compile(r"[\\\s\x00-\x1f\x7f-\x9f]")

OrgName = Annotated[str, StringConstraints(pattern=ORG_NAME_PATTERN)]


def item_id_problem(item_id: str) -> str | None:
    """Return why *item_id* can't name a catalogue file, or None when it can."""
    if not item_id or len(item_id) > NAME_MAX or ".." in item_id:
        return "its id is empty, too long or holds '..'"
    if not all(char.isascii() and (char.isalnum() or char in "._-") for char in item_id):
        return "its id holds a character other than a letter, digit, '.', '_' or '-'"
    if item_id.startswith(("_", ".")):
        return "its id starts with '_' or '.'"
    return None


class _Doc(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    def to_doc(self) -> dict[str, Any]:
        """Return the document as its file holds it."""
        return self.model_dump(mode="json", by_alias=True, exclude_none=True)


class FeedFrom(StrEnum):
    """Where a feed's files come from."""

    GIT = "git"
    FILES = "files"
    VALHALLA = "valhalla"


class Trial(_Doc):
    """How a rule is tried before it runs."""

    days: int = Field(
        default=7,
        ge=0,
        le=90,
        description="Days of stored events a rule is counted over. 0 turns every rule on at once",
    )
    max_a_day: int = Field(
        default=100,
        ge=0,
        description="The most matches in a day a rule may have for an org and be turned on",
    )


def ambiguous_address(url: str) -> bool:
    """Whether *url* holds a character at which HTTP clients disagree on where its host ends."""
    return _NOT_IN_A_URL.search(url) is not None


class Feed(_Doc):
    """``config/feeds/<name>.yaml``: where rules come from and how they're tried."""

    # A refused location may hold a password, which an error mustn't quote.
    model_config = ConfigDict(hide_input_in_errors=True)

    type: str = Field(description="The feed type, which says how its files are read")
    from_: FeedFrom = Field(alias="from", description="git, files or valhalla")
    location: str = Field(
        min_length=1, description="The git URL, the directory, or the API's base URL"
    )
    branch: str = Field(default="main", min_length=1, description="The git branch")
    subdir: str = Field(default="", description="The directory in a git repository or directory")
    secret_path: str = Field(
        default="",
        description=f"Where the token or API key is in the secret store, under {SECRET_PREFIX}",
    )
    username: str = Field(default="", description="The git username a token goes with")
    every: str = Field(default="24h", description="How often it is fetched, such as 12h or 1d")
    enabled: bool = Field(
        default=True, description="Whether it is fetched. Its rules run either way"
    )
    trial: Trial = Field(default_factory=Trial)

    @field_validator("location")
    @classmethod
    def _one_spelling(cls, value: str, info: ValidationInfo) -> str:
        value = value.strip()
        if not value:
            raise ValueError("location is empty")
        # What is fetched is decided by scheme, which a URL may write in any case.
        scheme, separator, rest = value.partition("://")
        if not separator or info.data.get("from_") is FeedFrom.FILES:
            return value
        return f"{scheme.lower()}{separator}{rest}"

    @field_validator("every")
    @classmethod
    def _a_duration(cls, value: str) -> str:
        if duration_to_seconds(value) < _LEAST_EVERY_SECONDS:
            raise ValueError(f"a feed is fetched at most every {_LEAST_EVERY_SECONDS} seconds")
        if duration_to_seconds(value) > _MOST_EVERY_SECONDS:
            raise ValueError("a feed is fetched at least every 366 days")
        return value

    @field_validator("subdir")
    @classmethod
    def _inside(cls, value: str) -> str:
        path = PurePosixPath(value.strip())
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("subdir must be a path inside the feed")
        return "" if str(path) == "." else str(path)

    @field_validator("secret_path")
    @classmethod
    def _under_prefix(cls, value: str) -> str:
        parts = PurePosixPath(value).parts
        if value and (not value.startswith(SECRET_PREFIX) or ".." in parts or len(parts) < 2):
            raise ValueError(f"secret_path must name a secret under {SECRET_PREFIX}")
        return value

    @model_validator(mode="after")
    def _a_plain_address(self) -> Self:
        if self.from_ is FeedFrom.FILES:
            return self
        if ambiguous_address(self.location):
            raise ValueError("location may not hold a backslash, a space or a control character")
        try:
            parts = urlsplit(self.location)
        except ValueError:
            raise ValueError("location isn't a URL") from None
        if "@" in parts.netloc:
            raise ValueError("location may not hold a user or password, which secret_path is for")
        try:
            _ = parts.port
        except ValueError:
            # The port's own error quotes it, and it can be part of a password.
            raise ValueError("location's port must be a number up to 65535") from None
        return self

    @model_validator(mode="after")
    def _not_a_local_url(self) -> Self:
        if self.from_ is FeedFrom.GIT and self.location.strip().lower().startswith("file:"):
            raise ValueError("a git feed's location may not be a file:// URL")
        return self

    @property
    def every_seconds(self) -> int:
        """``every`` in seconds."""
        return duration_to_seconds(self.every)

    @property
    def origin(self) -> dict[str, str]:
        """What says which upstream the catalogue was fetched from."""
        return {
            "from": str(self.from_),
            "location": self.location,
            "branch": self.branch if self.from_ is FeedFrom.GIT else "",
            "subdir": self.subdir,
        }


class RuleGroup(_Doc):
    """``config/rule_groups/<name>.yaml``: which items of a feed run for which orgs."""

    feed: FeedName
    match: dict[str, list[str]] | None = Field(
        default=None,
        description=(
            "Labels an item must have, each with the values that will do. An empty mapping "
            "matches every item, and none matches only what include names"
        ),
    )
    include: list[str] = Field(default_factory=list, description="Item ids asked for besides")
    exclude: list[str] = Field(default_factory=list, description="Item ids never asked for")
    orgs: list[OrgName] = Field(default_factory=list, description="The orgs they run for")

    def asks_for(self, item_id: str, labels: Mapping[str, str]) -> bool:
        """Whether this group asks for the item with these labels."""
        if item_id in self.exclude:
            return False
        if item_id in self.include:
            return True
        if self.match is None:
            return False
        return all(labels.get(label) in values for label, values in self.match.items())

    def without_org(self, org: str) -> RuleGroup:
        """The group with *org* taken off."""
        return self.model_copy(update={"orgs": [other for other in self.orgs if other != org]})


class RuleTuning(_Doc):
    """``config/rule_tunings/<name>.yaml``: a Sigma Filter, which every org's rules take."""

    # A Sigma Filter may carry keys of its author's own.
    model_config = ConfigDict(extra="allow")

    title: str = Field(max_length=256, description="A line that says what it is")
    logsource: dict[str, Any] = Field(
        description="The product, category and service a rule must have to be touched"
    )
    filter: dict[str, Any] = Field(
        description=(
            "`rules`, which is `any` or a list of rule ids, names or titles, the selections, and the "
            "`condition` an event must also meet to match, such as `not selection`"
        )
    )

    _text: str = PrivateAttr()
    _held: HeldFilter = PrivateAttr()

    @model_validator(mode="before")
    @classmethod
    def _bounded(cls, data: Any) -> Any:
        refuse_deep(data, most_text=MAX_TUNING_BYTES)
        return data

    @model_validator(mode="after")
    def _a_sigma_filter(self) -> Self:
        doc = self.to_doc()
        self._held = read_filter(doc)
        self._text = json.dumps(doc, sort_keys=True)
        return self

    def named(self, name: str) -> Tuning:
        """Return the tuning as a feed type takes it, under the name of its file."""
        return Tuning(name, self._text, self._held)


class OrgChoice(_Doc):
    """What a person allows one org of one rule on one source."""

    limit: int | None = Field(
        default=None, ge=0, description="The most matches a day it accepts, in place of the feed's"
    )
    stop: bool = Field(default=False, description="Hold the rule for this org")


def _name_org_keys(schema: dict[str, Any]) -> None:
    # pydantic writes patternProperties alone, which lets any other key through.
    per_source = schema["additionalProperties"]
    [(pattern, held)] = per_source.pop("patternProperties").items()
    per_source["propertyNames"] = {"pattern": pattern}
    per_source["additionalProperties"] = held


class RuleChoice(_Doc):
    """``config/rule_choices/<feed>/<id>.yaml``: where a person overrules the engine."""

    off: bool = Field(default=False, description="Run the item nowhere")
    edit: str | None = Field(
        default=None, description="The person's own text, which runs in place of upstream's"
    )
    sources: dict[str, dict[OrgName, OrgChoice]] = Field(
        default_factory=dict,
        description="Per source and org, a limit or a stop",
        json_schema_extra=_name_org_keys,
    )

    @property
    def empty(self) -> bool:
        """Whether it overrules nothing."""
        return not self.off and self.edit is None and not any(self.sources.values())

    def for_org(self, source: str, org: str) -> OrgChoice | None:
        """What it says for *org* on *source*, or None."""
        return self.sources.get(source, {}).get(org)

    def without_org(self, org: str) -> RuleChoice:
        """The choice with *org* taken off every source."""
        sources = {
            source: {name: held for name, held in orgs.items() if name != org}
            for source, orgs in self.sources.items()
        }
        return self.model_copy(update={"sources": {k: v for k, v in sources.items() if v}})


class CatalogueItem(_Doc):
    """``config/catalogue/<feed>/<id>.yaml``: one item as fetched."""

    id: str
    title: str = ""
    level: str = Field(default="", description="The severity its rule takes")
    tags: list[str] = Field(default_factory=list)
    author: str = ""
    labels: dict[str, str] = Field(default_factory=dict)
    body: str = Field(description="Its text, which the feed type binds")
    path: str = Field(description="The upstream file it came from")
    link: str = Field(default="", description="Where a person reads it upstream")
    dropped: bool = Field(
        default=False,
        description="Upstream has no such item now, and it is kept for a person's edit",
    )


class FetchRecord(_Doc):
    """``config/catalogue/<feed>/_fetch.yaml``: what the catalogue was fetched from."""

    from_: str = Field(alias="from")
    location: str
    branch: str = ""
    subdir: str = ""
    revision: str
    problems: list[str] = Field(
        default_factory=list, description="The files and items the fetch couldn't take, and why"
    )

    @property
    def origin(self) -> dict[str, str]:
        """What says which upstream it was fetched from."""
        return {
            "from": self.from_,
            "location": self.location,
            "branch": self.branch,
            "subdir": self.subdir,
        }
