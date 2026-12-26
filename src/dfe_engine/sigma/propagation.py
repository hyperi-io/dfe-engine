#  Project:      dfe-engine
#  File:         sigma/propagation.py
#  Purpose:      Propagate SELECTED sigma rules -> sigma-bound DFE rules + hunts
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Propagate SELECTED sigma catalogue rules into sigma-bound DFE rules and hunts.

This is the last stage of the sigma pipeline. The earlier stages produced:
  * a curated CATALOGUE of normalised sigma rules (sigma/catalog.py) plus a
    SELECTION list of the rule ids an operator chose to implement, and
  * each source's fields (sigma/rule_fields.py), by the naming standard it follows.

For each selected rule this GENERATES a DFE detection Rule per matching source:

  sigma rule detection  --condition, plain_sql-->  ClickHouse WHERE condition
        over the source's table, carried on a Rule with a back-reference to the
        sigma ``id`` (``sigma_rule_id``) + a provenance marker, stored via the
        existing RuleRegistry. The generated rule is then bound into a per-source
        hunt (HuntConfigRegistry) so it actually runs.

It is a GENERATOR feeding the EXISTING rule/hunt stores - it never reimplements
their CRUD. Re-running is idempotent: a binding's id is deterministic per
(sigma id, source), so a re-propagate updates in place.

DRIFT is honoured. A binding is NOT silently regenerated over when either
  * the SIGMA catalogue rule is locally edited / has drift
    (``provenance.local_edited`` / ``provenance.drift``), or
  * the generated BINDING itself was hand-edited since generation (the stored
    WHERE-clause hash no longer matches),
unless an explicit ``force`` is passed. Such bindings are reported as
``skipped_drifted`` rather than clobbered. A brand-new binding (nothing to
clobber) is always generated.

Which SOURCE does a sigma rule bind to? Its ``logsource`` (product/category/
service) is matched to DFE sources via ``SigmaSourceMapper`` - a rule generates
one binding per matching source.

The hunt runner reads a source as ``database.table``, so every generated rule and
hunt names the table in the data database the propagator is given.
"""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from scalo.logger import logger
from sigma.rule import SigmaRule

from dfe_engine.gitcrud import ResourceNotFoundError
from dfe_engine.gitcrud.routing import ReviewRouting, WriteOutcome
from dfe_engine.hunts.customers import CUSTOMER_TENANT_IDS
from dfe_engine.hunts.hunt_config_registry import (
    HuntConfigNotFoundError,
    HuntConfigRegistry,
    default_display_name,
)
from dfe_engine.hunts.rule_condition import MAX_WHERE_BYTES, RESERVED_TOKENS
from dfe_engine.hunts.rule_guard import refuse_rule_condition
from dfe_engine.hunts.rule_model import Rule
from dfe_engine.hunts.rule_names import rule_entries
from dfe_engine.hunts.rule_registry import RuleNotFoundError, RuleRegistry
from dfe_engine.hunts.rule_rewriter import strip_time_placeholder
from dfe_engine.orgs.tenant_scope import tenant_ids_by_org
from dfe_engine.sigma.catalog import SigmaCatalogStore, SigmaSelectionStore, as_text
from dfe_engine.sigma.condition import Constant, Node, bind, rule_condition
from dfe_engine.sigma.naming import lower_logsource, unmarked
from dfe_engine.sigma.plain_sql import write_condition
from dfe_engine.sigma.rule_fields import RuleFields
from dfe_engine.sigma.source_mapper import SigmaSourceMapper

# Prefixes for the deterministic generated-artifact names. A binding rule keys on
# (source, sigma id) so a rule that matches N sources yields N distinct bindings.
# A hunt keys on source so all of a source's bindings share ONE per-source hunt.
BINDING_RULE_PREFIX = "sigma"
SIGMA_HUNT_PREFIX = "sigma_hunt"

# Sigma severity levels -> the Rule severity vocabulary (low/medium/high/critical).
# Sigma additionally has 'informational', which maps to the lowest DFE severity.
_SEVERITY_MAP = {
    "informational": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "critical": "critical",
}


def binding_rule_id(sigma_id: str, source: str) -> str:
    """Deterministic Rule id for the (sigma rule, source) binding.

    Hyphens are stripped from the UUID so the id is a clean
    ``sigma_<source>_<hex>`` matching the rules API name pattern
    (``[a-zA-Z0-9_-]+``), and re-propagation targets the SAME id (update, not
    duplicate).
    """
    return f"{BINDING_RULE_PREFIX}_{source}_{sigma_id.replace('-', '')}"


def sigma_hunt_name(source: str) -> str:
    """Deterministic per-source hunt name that runs a source's sigma bindings."""
    return f"{SIGMA_HUNT_PREFIX}_{source}"


def _where_hash(where_clause: str) -> str:
    """Short stable hash of a generated WHERE clause (binding hand-edit detector)."""
    return hashlib.sha256(where_clause.encode("utf-8")).hexdigest()[:16]


class NoReadableFieldError(ValueError):
    """A rule can't do without the fields its source lacks."""


@dataclass(frozen=True, slots=True)
class BoundRule:
    """A Sigma rule bound to a source's table, its log source test apart.

    Attributes:
        log_source: The events the rule's log source means, true for every one.
        condition: What the rule itself tests.
        missing: The fields the rule tests that the source lacks.
    """

    log_source: Node
    condition: Node
    missing: list[str]


@dataclass(frozen=True, slots=True)
class Converted:
    """A bound rule as SQL.

    Attributes:
        log_source: The log source test, empty where the log source means every event.
        condition: The rule's own condition.
        missing: The fields the rule tests that the source lacks.
    """

    log_source: str
    condition: str
    missing: list[str]

    @property
    def where(self) -> str:
        """The WHERE clause of the rule run by itself."""
        if not self.log_source:
            return self.condition
        return f"({self.log_source} AND {self.condition})"


def bind_rule(rule_dict: dict[str, Any], fields: RuleFields) -> BoundRule:
    """Bind a Sigma rule to a source's table.

    A test on a field the source lacks is false, as on an event without that field, so an
    ``or`` goes on without it. A rule that would then match more is refused.

    Args:
        rule_dict: The rule, as the catalogue holds it.
        fields: How to read each of the source's fields.

    Returns:
        The log source test, the rule's condition and the fields the source lacks.

    Raises:
        SigmaError: The rule doesn't parse, or holds something no condition can say.
        UnknownMappingError: The source's naming standard doesn't cover the rule's product.
        UnboundLogSourceError: The source can't say which events the log source means.
        NoReadableFieldError: Without its missing fields the rule matches nothing, or
            more than it says.
    """
    rule = SigmaRule.from_dict(rule_dict)
    rule.logsource = lower_logsource(rule.logsource)
    # A renaming may rewrite the rule's log source, so it is read first.
    logsource = rule.logsource
    renaming = fields.renaming(logsource)
    scope, dropped = fields.log_source(logsource)
    bound = bind(rule_condition(rule, renaming), fields)
    missing = sorted(unmarked(name) or name for name in bound.missing)
    if isinstance(bound.condition, Constant):
        raise NoReadableFieldError(f"the source has no field for {', '.join(missing)}")
    if bound.widened:
        gone = ", ".join(sorted(unmarked(name) or name for name in bound.widened))
        raise NoReadableFieldError(
            f"the source has no field for {gone}, which the rule leaves events out by"
        )
    return BoundRule(scope, bound.condition, sorted({*missing, *dropped}))


def convert_detection_to_where(
    rule_dict: dict[str, Any], fields: RuleFields, *, title: str | None = None
) -> Converted:
    """Write a Sigma rule as ClickHouse conditions over a source's table.

    Args:
        rule_dict: The rule, as the catalogue holds it.
        fields: How to read each of the source's fields.
        title: The title the rule is stored under, where it isn't the rule's own.

    Raises:
        SigmaError: The rule doesn't parse, or holds something no condition can say.
        ValueError: The source can't run the rule, for any reason :func:`bind_rule` gives,
            or the hunt runner would refuse its condition or its title.
    """
    bound = bind_rule(rule_dict, fields)
    scope = bound.log_source
    converted = Converted(
        "" if isinstance(scope, Constant) else write_condition(scope, fields),
        write_condition(bound.condition, fields),
        bound.missing,
    )
    if (size := len(converted.where.encode())) > MAX_WHERE_BYTES:
        raise ValueError(f"the condition is {size} bytes, and a hunt can run {MAX_WHERE_BYTES}")
    if refusal := refuse_rule_condition(converted.where):
        raise ValueError(refusal)
    # The runner replaces this one and fills the others, in the title as in the condition.
    title = str(rule_dict.get("title", "")) if title is None else title
    if strip_time_placeholder(converted.where) != converted.where or any(
        token in title for token in RESERVED_TOKENS
    ):
        raise ValueError(f"the rule holds one of {', '.join(RESERVED_TOKENS)}, which a hunt fills")
    return converted


def _binding_title(sigma_id: str, doc: dict[str, Any]) -> str:
    """The title a sigma rule's bindings are named with."""
    return str(doc.get("title") or (doc.get("rule", {}) or {}).get("title") or sigma_id)


def _with_requirement(error: str, rule_dict: dict[str, Any]) -> str:
    """Add what a rule says its log source needs, such as an audit setting."""
    logsource = rule_dict.get("logsource")
    needs = logsource.get("definition") if isinstance(logsource, dict) else None
    return f"{error}; the rule says it needs: {' '.join(str(needs).split())}" if needs else error


def sigma_level(rule_dict: dict[str, Any]) -> str:
    """DFE severity derived from the sigma rule ``level`` (default medium)."""
    level = str(rule_dict.get("level", "medium") or "medium").lower()
    return _SEVERITY_MAP.get(level, "medium")


def _catalogue_drifted(doc: dict[str, Any]) -> bool:
    """True when the SIGMA catalogue rule is locally edited or carries drift."""
    prov = doc.get("provenance", {}) or {}
    return bool(prov.get("local_edited", False)) or bool(prov.get("drift", False))


def binding_hand_edited(rule: Rule) -> bool:
    """True when a stored binding's WHERE clause was changed since generation.

    Compares the live WHERE clause against the hash captured at generation. A
    binding with no captured hash (not generated by this propagator) is treated as
    not-edited - there is nothing to protect.
    """
    prov = rule.sigma_provenance or {}
    stored = prov.get("generated_hash")
    if not stored:
        return False
    return _where_hash(rule.where_clause) != stored


def build_binding_rule(
    sigma_id: str,
    doc: dict[str, Any],
    source: str,
    where_clause: str,
    *,
    database: str,
    table: str,
    missing_fields: Sequence[str] = (),
) -> Rule:
    """Build the sigma-bound DFE Rule, which reads the source's *table*.

    It carries the ``sigma_rule_id`` back-reference and a
    ``sigma_provenance`` marker snapshot of the catalogue state + a WHERE-clause
    hash for later hand-edit detection. ``missing_fields`` are the fields the rule
    tests that the source lacks, kept so an operator can see what the rule can't check.
    """
    rule_dict = doc.get("rule", {}) or {}
    prov = doc.get("provenance", {}) or {}
    return Rule(
        rule_id=binding_rule_id(sigma_id, source),
        name=f"[sigma] {_binding_title(sigma_id, doc)}",
        severity=sigma_level(rule_dict),
        source=source,
        source_db=database,
        source_table=table,
        where_clause=where_clause,
        original_sql="",
        hunt_name=sigma_hunt_name(source),
        sigma_rule_id=sigma_id,
        sigma_provenance={
            "source": source,
            "sigma_rule_id": sigma_id,
            "upstream_modified": as_text(prov.get("upstream_modified")),
            "sigma_local_edited": bool(prov.get("local_edited", False)),
            "sigma_drift": bool(prov.get("drift", False)),
            "generated_hash": _where_hash(where_clause),
            "missing_fields": list(missing_fields),
        },
    )


# -- Report --------------------------------------------------


@dataclass
class PropagationReport:
    """Outcome of a propagate run over the current selection."""

    total_selected: int = 0
    created: list[str] = field(default_factory=list)  # binding rule ids created
    updated: list[str] = field(default_factory=list)  # binding rule ids regenerated
    skipped_drifted: list[dict[str, Any]] = field(default_factory=list)
    # {sigma_rule_id, logsource, reason}
    skipped_no_source: list[dict[str, Any]] = field(default_factory=list)
    failed: list[dict[str, Any]] = field(default_factory=list)  # {sigma_rule_id, source, error}
    hunts_touched: list[str] = field(default_factory=list)
    # Bindings this run didn't bind, each with why. They keep firing until deleted.
    stale_bindings: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # In production+team every generated rule and hunt is committed to its own
    # review branch, so a report listing them as created/updated without this says
    # the hunt runner has changes it will not see until each branch is merged.
    review_required: bool = False
    review_branches: list[str] = field(default_factory=list)
    pr_urls: list[str] = field(default_factory=list)
    # Set when a write failed and the run stopped there. The rest of the report is what
    # landed before it, with every review branch and PR already opened.
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        """The propagation report as a plain dict."""
        return {
            "total_selected": self.total_selected,
            "created": list(self.created),
            "updated": list(self.updated),
            "skipped_drifted": list(self.skipped_drifted),
            "skipped_no_source": list(self.skipped_no_source),
            "failed": list(self.failed),
            "hunts_touched": list(self.hunts_touched),
            "stale_bindings": list(self.stale_bindings),
            "warnings": list(self.warnings),
            "review_required": self.review_required,
            "review_branches": list(self.review_branches),
            "pr_urls": list(self.pr_urls),
            "error": self.error,
        }

    def apply_routing(self, routing: ReviewRouting) -> None:
        """Copy a run's folded write-routing onto the report."""
        self.review_required = routing.review_required
        self.review_branches = list(routing.branches)
        self.pr_urls = list(routing.pr_urls)


class PropagationError(Exception):
    """A write failed part way through a propagate run.

    Attributes:
        report: What the run did before it stopped, including every review branch and
            PR its earlier writes opened.
    """

    def __init__(self, report: PropagationReport, cause: Exception) -> None:
        super().__init__(f"propagation stopped: {cause}")
        self.report = report


# -- Propagator ----------------------------------------------


class SigmaPropagator:
    """Generate sigma-bound DFE rules + hunts from the current sigma selection.

    Bridges the sigma catalogue (gitcrud) to the existing rule + hunt registries
    (DirectoryConfigStore). It reads the selection + catalogue + source mappings
    and WRITES through the existing ``RuleRegistry`` / ``HuntConfigRegistry`` - it
    is a generator, not a second CRUD implementation. ``database`` is the data
    database the sources' tables live in (``effective_data_database``).
    ``orgs`` are the org registry's entries, which a new hunt's customers resolve
    against.
    """

    def __init__(
        self,
        *,
        catalog: SigmaCatalogStore,
        selection: SigmaSelectionStore,
        source_mapper: SigmaSourceMapper,
        rule_registry: RuleRegistry,
        hunt_registry: HuntConfigRegistry,
        actor: str,
        database: str,
        orgs: list[Any] | None = None,
    ) -> None:
        self._catalog = catalog
        self._selection = selection
        self._mapper = source_mapper
        self._rules = rule_registry
        self._hunts = hunt_registry
        self._actor = actor
        self._database = database
        self._orgs = list(orgs or [])

    # -- source binding --

    def _sources_for(self, doc: dict[str, Any]) -> list[str]:
        """Source labels a sigma rule's logsource maps to (via SigmaSourceMapper)."""
        logsource = (doc.get("rule", {}) or {}).get("logsource", {}) or {}
        if not isinstance(logsource, dict):
            return []
        facets = {name: logsource.get(name) or None for name in ("product", "category", "service")}
        if bad := [name for name, value in facets.items() if not isinstance(value, str | None)]:
            raise ValueError(f"the rule's logsource {', '.join(bad)} isn't text")
        matches = self._mapper.get_sources_for_logsource(**facets)
        # Deduplicate + stable order (a source could match on several axes).
        return sorted({s.source for s in matches})

    # -- rule binding (Task A) --

    def _apply_binding(
        self,
        sigma_id: str,
        doc: dict[str, Any],
        source: str,
        where: str,
        missing: list[str],
        *,
        force: bool,
    ) -> tuple[str, WriteOutcome | None]:
        """Create or regenerate one (sigma rule, source) binding.

        Returns ``created`` / ``updated`` / ``skipped_drifted`` and the git routing
        outcome of the write (None when nothing was written, or gitops is off).
        Honours drift: an EXISTING binding is not regenerated when the catalogue
        rule drifted OR the binding was hand-edited, unless ``force``.
        """
        rid = binding_rule_id(sigma_id, source)
        existing: Rule | None = None
        if self._rules.exists(rid):
            try:
                existing = self._rules.get(rid)
            except RuleNotFoundError:
                existing = None

        if existing is not None and not force:
            if _catalogue_drifted(doc) or binding_hand_edited(existing):
                return "skipped_drifted", None

        rule = build_binding_rule(
            sigma_id,
            doc,
            source,
            where,
            database=self._database,
            table=self._mapper.get_source(source).table_name,
            missing_fields=missing,
        )
        if existing is not None:
            # Preserve the original creation time so a re-propagate of an
            # unchanged rule is a true content no-op (no churn commit).
            rule = rule.model_copy(update={"created_at": existing.created_at})
        outcome = self._rules.save(rule, created_by=self._actor)
        return ("updated" if existing is not None else "created"), outcome

    # -- hunt binding (Task B) --

    def _bind_hunt(
        self,
        source: str,
        rule_ids: list[str],
        *,
        cron: str,
        target_table: str,
        customers: list[str],
    ) -> tuple[str, WriteOutcome | None]:
        """Create or update the per-source hunt so it runs ``rule_ids``.

        Returns the hunt name and the git routing outcome of the write.
        Preserves any existing rules (operator-added or pre-existing sigma
        bindings) and their per-rule YAML overrides - only ABSENT bindings are
        appended, mirroring the PUT /hunts merge contract. A brand-new hunt is
        seeded with sensible defaults the operator can later adjust via PUT.
        """
        hunt_name = sigma_hunt_name(source)
        try:
            existing = self._hunts.get(hunt_name)
        except HuntConfigNotFoundError:
            existing = None

        if existing is None:
            table = self._mapper.get_source(source).table_name
            config: dict[str, Any] = {
                "display_name": default_display_name(hunt_name),
                "cron": cron,
                "log_buffer": 60,
                "global_target_table_name": target_table,
                "global_source_table_name": f"{self._database}.{table}",
                "customers": list(customers),
                CUSTOMER_TENANT_IDS: tenant_ids_by_org(customers, self._orgs),
                "rules": [{"rule_name": rid} for rid in rule_ids],
            }
        else:
            config = dict(existing)
            merged = _merged_rule_entries(existing.get("rules"), rule_ids)
            config["rules"] = merged

        outcome = self._hunts.save(hunt_name, config, created_by=self._actor)
        return hunt_name, outcome

    def stored_hunts(self) -> dict[str, dict[str, Any]]:
        """Each stored hunt a run would bind rules into, by name, bar a disabled one.

        The run leaves the results tables of a stored hunt as they are.
        """
        sources: set[str] = set()
        for sigma_id in self._selection.list_selected():
            try:
                sources.update(self._sources_for(self._catalog.get_rule(sigma_id)))
            except ResourceNotFoundError, ValueError:
                continue
        stored: dict[str, dict[str, Any]] = {}
        for name in map(sigma_hunt_name, sorted(sources)):
            try:
                hunt = self._hunts.get(name)
            except HuntConfigNotFoundError:
                continue
            if hunt.get("enabled", True) is not False:
                stored[name] = hunt
        return stored

    # -- orchestration --

    def propagate(
        self,
        *,
        force: bool = False,
        create_hunts: bool = True,
        hunt_cron: str = "*/15 * * * *",
        hunt_target_table: str = "detection",
        hunt_customers: list[str] | None = None,
    ) -> PropagationReport:
        """Generate/refresh bindings + hunts for every SELECTED sigma rule.

        A new hunt reads the orgs ``hunt_customers`` names. Naming none, it reads
        no org and every fire fails until its customers are set through PUT /hunts.
        """
        selected = self._selection.list_selected()
        report = PropagationReport(total_selected=len(selected))
        # Each generated rule and hunt is its own routed write, so the run's review
        # state is the fold of every one of them.
        routing = ReviewRouting()
        try:
            self._propagate_into(
                report,
                routing,
                selected=selected,
                force=force,
                create_hunts=create_hunts,
                hunt_cron=hunt_cron,
                hunt_target_table=hunt_target_table,
                customers=list(hunt_customers or []),
            )
        except Exception as exc:
            # The branches and PRs the earlier writes opened exist on the forge, so the caller needs them named.
            report.error = str(exc)
            report.apply_routing(routing)
            raise PropagationError(report, exc) from exc
        return report

    def _propagate_into(
        self,
        report: PropagationReport,
        routing: ReviewRouting,
        *,
        selected: list[str],
        force: bool,
        create_hunts: bool,
        hunt_cron: str,
        hunt_target_table: str,
        customers: list[str],
    ) -> None:
        """Run the writes, filling *report* and *routing* as each one completes."""
        # rule ids to (re)bind into each source's hunt (created/updated/still-present).
        bindings_by_source: dict[str, list[str]] = {}
        fields_by_source: dict[str, RuleFields] = {}

        for sigma_id in selected:
            try:
                doc = self._catalog.get_rule(sigma_id)
            except ResourceNotFoundError:
                report.warnings.append(f"selected rule {sigma_id} is not in the catalogue")
                continue

            try:
                sources = self._sources_for(doc)
            except ValueError as exc:
                report.failed.append({"sigma_rule_id": sigma_id, "source": "", "error": str(exc)})
                continue
            if not sources:
                report.skipped_no_source.append(
                    {
                        "sigma_rule_id": sigma_id,
                        "logsource": (doc.get("rule", {}) or {}).get("logsource"),
                        "reason": "no source declares it",
                    }
                )
                continue

            for source in sources:
                try:
                    if source not in fields_by_source:
                        fields_by_source[source] = self._mapper.get_rule_fields(source)
                    converted = convert_detection_to_where(
                        doc.get("rule", {}) or {},
                        fields_by_source[source],
                        title=_binding_title(sigma_id, doc),
                    )
                except Exception as exc:  # one unconvertible rule must not sink the run
                    logger.warning(
                        "sigma propagate: convert failed",
                        sigma_id=sigma_id,
                        source=source,
                        error=str(exc),
                    )
                    error = _with_requirement(str(exc), doc.get("rule", {}) or {})
                    report.failed.append(
                        {"sigma_rule_id": sigma_id, "source": source, "error": error}
                    )
                    continue
                rid = binding_rule_id(sigma_id, source)
                status, outcome = self._apply_binding(
                    sigma_id, doc, source, converted.where, converted.missing, force=force
                )
                routing.record(outcome)
                if status == "created":
                    report.created.append(rid)
                elif status == "updated":
                    report.updated.append(rid)
                else:  # skipped_drifted
                    report.skipped_drifted.append(
                        {"rule_id": rid, "sigma_rule_id": sigma_id, "source": source}
                    )
                # Present bindings (incl. a drift-skipped one that still exists) are
                # bound into the hunt so it runs the full set for the source.
                bindings_by_source.setdefault(source, []).append(rid)

        if create_hunts:
            for source in sorted(bindings_by_source):
                hunt, outcome = self._bind_hunt(
                    source,
                    bindings_by_source[source],
                    cron=hunt_cron,
                    target_table=hunt_target_table,
                    customers=customers,
                )
                routing.record(outcome)
                report.hunts_touched.append(hunt)

        bound = {rid for rids in bindings_by_source.values() for rid in rids}
        report.stale_bindings.extend(self._stale(report, set(selected), bound))
        report.apply_routing(routing)

    def _stale(
        self, report: PropagationReport, selected: set[str], bound: set[str]
    ) -> list[dict[str, Any]]:
        """Every binding the run didn't bind, which keeps firing as it was, with why."""
        failures = {(f["sigma_rule_id"], f["source"]): f["error"] for f in report.failed}
        stale: list[dict[str, Any]] = []
        for row in self._rules.list_rules():
            sigma_id = row.get("sigma_rule_id")
            if not sigma_id or row["name"] in bound:
                continue
            source = row.get("source", "")
            if sigma_id not in selected:
                reason = "the rule is no longer selected"
            elif error := failures.get((sigma_id, source)) or failures.get((sigma_id, "")):
                reason = f"the rule now fails: {error}"
            else:
                reason = "this run didn't bind the rule to this source"
            stale.append(
                {
                    "rule_id": row["name"],
                    "sigma_rule_id": sigma_id,
                    "source": source,
                    "reason": reason,
                }
            )
        return stale

    # -- binding queries (for the API list/get/delete) --

    def list_bindings(self) -> list[dict[str, Any]]:
        """Every sigma-generated binding rule with its live drift state."""
        out: list[dict[str, Any]] = []
        for row in self._rules.list_rules():
            if not row.get("sigma_rule_id"):
                continue
            out.append(self._binding_summary(row["name"]))
        return out

    def get_binding(self, rule_id: str) -> dict[str, Any] | None:
        """One binding summary, or None if the rule is absent / not a sigma binding."""
        try:
            rule = self._rules.get(rule_id)
        except RuleNotFoundError:
            return None
        if not rule.sigma_rule_id:
            return None
        return self._binding_summary(rule_id, rule=rule)

    def _binding_summary(self, rule_id: str, *, rule: Rule | None = None) -> dict[str, Any]:
        """Summary row for a binding, with drift computed against the catalogue.

        ``drift`` is TRUE when the binding was hand-edited since generation, or the
        catalogue rule is now locally edited / has drift, or its upstream change
        signal has moved on since the binding was generated, or the catalogue rule
        has since been deleted (orphaned). This is what the operator reviews before
        a re-propagate would (with ``force``) overwrite the binding.
        """
        if rule is None:
            rule = self._rules.get(rule_id)
        prov = rule.sigma_provenance or {}
        sigma_id = rule.sigma_rule_id or ""
        hand_edited = binding_hand_edited(rule)

        catalogue_drift = False
        orphaned = False
        hunts = self._hunts.hunt_names_referencing_rule(rule_id)
        try:
            doc = self._catalog.get_rule(sigma_id) if sigma_id else None
        except ResourceNotFoundError:
            doc = None
        if sigma_id and doc is None:
            orphaned = True
        elif doc is not None:
            catalogue_drift = _catalogue_drifted(doc)
            live_upstream = as_text((doc.get("provenance", {}) or {}).get("upstream_modified"))
            if live_upstream != prov.get("upstream_modified"):
                catalogue_drift = True

        # A binding whose sigma rule is no longer selected is STALE - a deselect
        # left it behind and it keeps firing until pruned.
        stale = bool(sigma_id) and not self._selection.is_selected(sigma_id)

        return {
            "rule_id": rule_id,
            "sigma_rule_id": sigma_id,
            "display_name": rule.name,
            "source": rule.source or prov.get("source", ""),
            "source_table": rule.source_table or "",
            "severity": rule.severity,
            "missing_fields": list(prov.get("missing_fields") or []),
            "hunts": hunts,
            "hand_edited": hand_edited,
            "orphaned": orphaned,
            "selected": not stale,
            "stale": stale,
            "drift": bool(hand_edited or catalogue_drift or orphaned or stale),
        }

    def delete_binding(self, rule_id: str) -> ReviewRouting | None:
        """Delete a binding rule and unlink it from any hunt.

        Returns None if the rule is absent or is not a sigma binding, else the
        folded routing of the rule delete plus every hunt write the unlink caused.
        A generated per-source hunt that is emptied by the unlink is deleted. Any
        other hunt is left with the binding removed.
        """
        try:
            rule = self._rules.get(rule_id)
        except RuleNotFoundError:
            return None
        if not rule.sigma_rule_id:
            return None

        routing = ReviewRouting()
        for hunt_name in self._hunts.hunt_names_referencing_rule(rule_id):
            routing.record(self._unlink_rule_from_hunt(hunt_name, rule_id))

        routing.record(self._rules.delete(rule_id))
        return routing

    def _unlink_rule_from_hunt(self, hunt_name: str, rule_id: str) -> WriteOutcome | None:
        """Remove ``rule_id`` from a hunt. Delete the hunt if it is left empty."""
        try:
            config = self._hunts.get(hunt_name)
        except HuntConfigNotFoundError:
            return None
        remaining = [
            entry
            for entry in rule_entries(config.get("rules"))
            if entry.get("rule_name") != rule_id
        ]
        if not remaining:
            # An empty hunt is invalid (min one rule). Drop it entirely.
            return self._hunts.delete(hunt_name)
        config = dict(config)
        config["rules"] = remaining
        return self._hunts.save(hunt_name, config, created_by=self._actor)


# -- hunt rule-list helpers (mirror the PUT /hunts merge contract) --


def _merged_rule_entries(stored: Any, add_rule_ids: list[str]) -> list[dict[str, Any]]:
    """Existing entries (overrides preserved) plus any missing binding names."""
    entries = rule_entries(stored)
    present = {entry["rule_name"] for entry in entries}
    for rid in add_rule_ids:
        if rid not in present:
            entries.append({"rule_name": rid})
            present.add(rid)
    return entries
