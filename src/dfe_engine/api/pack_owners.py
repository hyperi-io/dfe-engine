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


def take_pack_owners(
    request: Request, user: AuthContext, gc: GitCrud
) -> Callable[[], dict[Ref, str]]:
    """Copy the install records now, and return what gives each listed object's pack.

    Call what it returns outside :meth:`GitCrud.reading`. An object two records list is
    given the first by name.
    """
    action = scopes_dict["packs_read"]
    everything = reads_every_org(request, user, action)
    held = set() if everything else {org.name for org in held_orgs(request, user, action)}
    if not everything and not held:
        return dict
    records = take_records(gc)

    def owners() -> dict[Ref, str]:
        found: dict[Ref, str] = {}
        for name, record in sorted(records().items()):
            if everything or held.intersection(record.orgs):
                for ref in record.hashes:
                    found.setdefault(ref, name)
        return found

    return owners
