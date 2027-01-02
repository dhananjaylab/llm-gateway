"""
Phase 13b: people sign in to the console as themselves.

  oidc.py       the gateway as an OpenID Connect client (authorization code + PKCE, confidential client)
  sessions.py   server-side sessions in Redis; the browser holds only a random cookie
  principal.py  what the provider's claims allow: operator, or team lead of named teams
  service.py    ties the three together, including the periodic re-check with the provider

Nothing here changes /admin (admin key only) or /v1 (team keys only).
"""
