#  Project:      dfe-engine
#  File:         api/pack_owners.py
#  Purpose:      The installed pack an object came with, as far as a caller may be told
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A caller is told of the packs ``GET /packs`` would list for them, and of no other."""

from collections.abc import Callable

from fastapi import Request

from dfe_engine.api.deps import held_orgs, reads_every_org
from dfe_engine.auth.models import AuthContext
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.packs.record import Ref, take_records

PACK_DESCRIPTION = (
    "The installed pack it came with. Null where no record that can be read lists it, "
    "and where GET /packs wouldn't show the caller that pack"
)


def orgs_told_of_packs(request: Request, user: AuthContext) -> frozenset[str] | None:
    """Return the orgs whose packs *user* is told of, None for every pack.

    Call it outside :meth:`GitCrud.reading`, because it reads the org registry.
    """
    action = scopes_dict["packs_read"]
    if reads_every_org(request, user, action):
        return None
    return frozenset(org.name for org in held_orgs(request, user, action))


def take_pack_owners(gc: GitCrud, orgs: frozenset[str] | None) -> Callable[[], dict[Ref, str]]:
    """Copy the install records now, and return what gives each listed object's pack.

    Call what it returns outside :meth:`GitCrud.reading`. An object two records list is
    given the first by name.

    Args:
        gc: The deploy repo.
        orgs: The orgs whose packs count, as :func:`orgs_told_of_packs` gives them.
    """
    if orgs is not None and not orgs:
        return dict
    records = take_records(gc)

    def owners() -> dict[Ref, str]:
        found: dict[Ref, str] = {}
        for name, record in sorted(records().items()):
            if orgs is None or orgs.intersection(record.orgs):
                for ref in record.hashes:
                    found.setdefault(ref, name)
        return found

    return owners
