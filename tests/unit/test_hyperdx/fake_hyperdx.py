#  Project:      dfe-engine
#  File:         tests/unit/test_hyperdx/fake_hyperdx.py
#  Purpose:      Stand-ins for the fork's /dfe/sources surface, for tests of HyperDX source writes
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Stand-ins for the fork's ``/dfe`` surface: one in memory, one that raises."""

from collections.abc import Collection
from typing import Any

from dfe_engine.hyperdx.engine_sources import CONSOLE_SOURCES
from dfe_engine.packs.console import sources_read

# Two human teams plus the engine's own service team, which has no connection.
HUMAN_TEAMS = ["dfe-admins", "customer-acme"]
SERVICE_TEAM = "dfe"


class Exploding:
    """A client that raises rather than returning the non-fatal None."""

    async def delete_dfe_source(self, name: str) -> dict[str, Any] | None:
        """Raise as a client with no failure contract would."""
        raise RuntimeError("connection refused")

    async def list_dfe_sources(self) -> dict[str, Any] | None:
        """Raise as a client with no failure contract would."""
        raise RuntimeError("connection refused")

    async def put_dfe_source(self, name: str, spec: dict[str, Any]) -> dict[str, Any] | None:
        """Raise as a client with no failure contract would."""
        raise RuntimeError("connection refused")


class FakeHyperDX:
    """The fork's ``/dfe/sources`` and ``/dfe/packs`` in memory, with the client's failure contract.

    The real client is non-fatal: every call returns None rather than raising, so
    ``reachable=False`` is what an unreachable HyperDX looks like to a caller.
    """

    def __init__(
        self,
        *,
        reachable: bool = True,
        owned: bool = True,
        refusing_first_put: Collection[str] = (),
    ) -> None:
        self.reachable = reachable
        # False stands for the fork's 409: the name belongs to its seeded set.
        self.owned = owned
        # Names whose first PUT gets None, as one made while the circuit breaker is open does.
        self.refusing_first_put = set(refusing_first_put)
        self.sources: dict[str, dict[str, Any]] = {}
        # Each pack with the objects its teams took, the objects no team takes or lets go,
        # and the packs whose changes get a 5xx.
        self.packs: dict[str, dict[str, Any]] = {}
        self.refused_objects: set[str] = set()
        self.failing_packs: set[str] = set()
        self.pack_changes: list[str] = []
        self.puts = 0
        self.deletes = 0

    async def put_dfe_source(self, name: str, spec: dict[str, Any]) -> dict[str, Any] | None:
        if name in self.refusing_first_put:
            self.refusing_first_put.discard(name)
            return None
        if not self.reachable or not self.owned:
            return None
        self.puts += 1
        self.sources[name] = spec
        return {"name": name, "written": list(HUMAN_TEAMS), "skipped": [SERVICE_TEAM]}

    async def delete_dfe_source(self, name: str) -> dict[str, Any] | None:
        if not self.reachable:
            return None
        self.deletes += 1
        removed = HUMAN_TEAMS if self.sources.pop(name, None) is not None else []
        return {"name": name, "removed": list(removed)}

    async def list_dfe_sources(self) -> dict[str, Any] | None:
        if not self.reachable:
            return None
        return {
            "teams": [
                {
                    "team": f"id-{team}",
                    "teamName": team,
                    "sources": [
                        {"id": f"{team}-{name}", "name": name, "from": spec["from"]}
                        for name, spec in self.sources.items()
                    ],
                }
                for team in HUMAN_TEAMS
            ]
        }

    async def list_packs(self) -> list[dict[str, Any]] | None:
        if not self.reachable:
            return None
        return [
            {"name": name, "digest": body["digest"], "applied": body["applied"]}
            for name, body in self.packs.items()
        ]

    async def put_pack(self, name: str, body: dict[str, Any]) -> list[dict[str, Any]] | None:
        if not self.reachable or name in self.failing_packs:
            return None
        self.pack_changes.append(f"put {name}")
        # The console finds a source by its name in any case.
        known = {name.casefold() for name in (*self.sources, *CONSOLE_SOURCES)}
        taken = [
            o
            for o in body["objects"]
            if o["name"] not in self.refused_objects
            and {name.casefold() for name in sources_read(o["spec"])} <= known
        ]
        failed = self._refusals(body["teams"], [o for o in body["objects"] if o not in taken])
        self.packs[name] = {**body, "objects": taken, "applied": not failed}
        return failed

    async def delete_pack(self, name: str) -> list[dict[str, Any]] | None:
        if not self.reachable or name in self.failing_packs:
            return None
        self.pack_changes.append(f"delete {name}")
        if name not in self.packs:
            return []
        held = self.packs[name]
        held["objects"] = [o for o in held["objects"] if o["name"] in self.refused_objects]
        held["applied"] = False
        if not held["objects"]:
            del self.packs[name]
        return self._refusals(held["teams"], held["objects"])

    @staticmethod
    def _refusals(teams: list[str], objects: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {"team": team, "kind": o["kind"], "name": o["name"], "reason": "refused"}
            for o in objects
            for team in teams
        ]
