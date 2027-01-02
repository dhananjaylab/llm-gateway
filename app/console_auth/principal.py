"""
What a signed-in person may see, read from the ID token.

  client role `operator`    everything the console can read
  client role `team-lead`   only the teams named by their groups, `/teams/<team_id>`
  neither                   refused

Both roles together means operator.
"""

from __future__ import annotations

import re

OPERATOR = "operator"
TEAM_LEAD = "team_lead"

OPERATOR_CLIENT_ROLE = "operator"
TEAM_LEAD_CLIENT_ROLE = "team-lead"
TEAM_GROUP_PREFIX = "/teams/"

# Team ids end up inside a Prometheus selector, so only these characters are accepted.
TEAM_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


def is_team_id(value: str) -> bool:
    return TEAM_ID_PATTERN.fullmatch(value) is not None


def _strings(value) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _client_roles(claims: dict, client_id: str) -> list[str]:
    access = claims.get("resource_access")
    entry = access.get(client_id) if isinstance(access, dict) else None
    return _strings(entry.get("roles")) if isinstance(entry, dict) else []


def role_and_teams(claims: dict, client_id: str) -> tuple[str | None, list[str]]:
    roles = _client_roles(claims, client_id)
    if OPERATOR_CLIENT_ROLE in roles:
        return OPERATOR, []  # an operator sees every team, so their groups do not matter
    if TEAM_LEAD_CLIENT_ROLE not in roles:
        return None, []
    teams = {
        group[len(TEAM_GROUP_PREFIX) :]
        for group in _strings(claims.get("groups"))
        if group.startswith(TEAM_GROUP_PREFIX)
    }
    return TEAM_LEAD, sorted(t for t in teams if is_team_id(t))  # sub-groups contain "/" and drop out
