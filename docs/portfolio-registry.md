# Developer subscription portfolio registry

The portfolio registry records **who owns which authorized subscription
entitlement** and how that entitlement may be shared. It is the multi-user
identity layer underneath future capacity views, assignment, and reservation
semantics. It is not a credential store, an identity provider, or a provider
entitlement transfer mechanism.

Implemented slice: gh-195, portfolio data model + registry API.

## Trust and authorization model

Two separate concepts are intentionally not conflated:

1. **Transport authorization** is the existing bearer split
   (`service.auth.read_env` / `write_env`). Writes require write authorization.
   Portfolio audit events also require write authorization because they can
   reveal private entitlement existence.
2. **Caller principal** is the tenant/member whose read visibility is being
   evaluated. The API reads `X-Metewright-Tenant` and `X-Metewright-Member`;
   absent headers mean the implicit `default` tenant and `default` member.
   These headers are principal assertions from the local operator or a trusted
   authenticating proxy. They are not credentials and must never be treated as
   proof independent of the deployment boundary.

Loopback single-user operation remains a degenerate portfolio of one. Remote
deployments must only accept these headers from a trusted proxy that strips
client-supplied identity headers and re-adds authenticated values.

## Data model

Both store backends (`sqlite` and `postgres`) create prefixed tables for:

- `portfolio_members` — tenant-scoped members or service principals, with
  `active`/`revoked` status;
- `portfolio_entitlements` — owned entitlement records keyed by opaque
  `tenant_id + entitlement_id`, with a uniqueness constraint on
  `(tenant, provider, account, seat)` so one canonical seat cannot be enrolled
  twice as separate capacity;
- `portfolio_pools` — entitlement-to-resource-pool mappings keyed by
  `(tenant, pool, entitlement)`. The default pool is account-scoped and uses a
  deterministic opaque id; multiple devices or harnesses reporting the same
  account/seat do not create a second pool, while distinct entitlements can
  intentionally map to the same shared resource pool;
- `portfolio_collectors` — owner-scoped collector registrations;
- `portfolio_policies` — consent/sharing state per entitlement;
- `portfolio_events` — append-oriented audit events for member/entitlement
  upserts and revocations.

Rows also carry the normalized JSON document. Index columns are the stable
privacy and lookup surface; JSON payload preserves additive non-secret fields
without destructive migrations.

### Entitlement fields

`PUT /v1/portfolio/entitlements` accepts:

```json
{
  "tenant_id": "factory",
  "entitlement_id": "ent-alice-claude",
  "owner_member_id": "member-alice",
  "provider": "claude",
  "account": "acct-alice",
  "seat": "primary",
  "plan": {"name": "pro"},
  "ownership_type": "personal",
  "authorized_scope": {"purpose": "development"},
  "permitted_execution_identities": [{"harness": "devin", "node": "node-a"}],
  "model_harness_mappings": [{"model": "sonnet", "harness": "devin"}],
  "collection_source": {"kind": "local-probe", "probe": "claude-usage-probe"},
  "windows": [{"kind": "rolling", "duration": "PT5H", "unit": "requests"}],
  "renewal": {"renews_at": "2027-01-15T00:00:00Z"},
  "declared_cost": {"amount": 20, "currency": "USD", "period": "monthly"},
  "pools": [],
  "collectors": [],
  "policy": {
    "mode": "private",
    "state": "enabled",
    "human_only": false,
    "advisory_only": false,
    "personal_reserved_percent": 0,
    "personal_reserved_schedule": null,
    "shared_with_member_ids": []
  }
}
```

If `pools` is omitted, validation creates one deterministic account-scope pool.
Ownership types are `personal`, `assigned`, `org_shared`, and `service`.
Sharing modes are:

- `private` — owner-only reads;
- `view_only_bands` — visible to active same-tenant members for coarse future
  capacity views;
- `assignable` — visible when unrestricted or when the caller is in
  `shared_with_member_ids`;
- `shared_pool` — a genuinely provider-authorized shared resource visible to
  active same-tenant members.

`policy.state: revoked` stops all non-owner visibility even if the mode is
shared. Revoking through the API also marks the entitlement itself `revoked`.

Credential-like keys are rejected recursively at any depth (`api_key`,
`access_token`, cookies, passwords, private keys, and similar names).
Entitlement records never contain provider credentials, session tokens,
cookies, or provider authorization material. The registry intentionally stores
identifiers, labels, provenance, and policy — never provider secrets.

## API surface

- `PUT /v1/portfolio/members` — write-gated upsert of a member or service
  principal. Returns 201/200.
- `GET /v1/portfolio/members` — read-gated member inventory for the caller
  tenant.
- `PUT /v1/portfolio/entitlements` — write-gated upsert of an entitlement,
  including nested pools/collectors/policy. Policy create/update is performed
  through this upsert rather than a separate mutable policy subresource; the
  revocation route is the safe delete/deactivate lifecycle. The owner must be
  an active member in the same tenant. Reusing one provider/account/seat identity for a second
  entitlement in the tenant returns 409.
- `GET /v1/entitlements` — read-gated scoped list for the caller principal.
  It returns only records the caller is permitted to read.
- `GET /v1/entitlements/{entitlement_id}` — read-gated detail with the same
  scoping. A non-owner reading a private record receives the same 404 as an
  absent record, so existence does not leak.
- `POST /v1/entitlements/{entitlement_id}/revoke` — write-gated revocation.
  The revocation is recorded in `portfolio_events`.
- `GET /v1/portfolio/events[?tenant=...]` — audit journal. This intentionally
  requires write-scope authorization even though it is a GET.

Machine schema: `schemas/http-api.openapi.json`.

## Migration and compatibility

Opening a store migrates existing mutable-registry seats and `config.json`
seats into the implicit `default/default` portfolio. `PUT /v1/seats` mirrors
new registry seats the same way. Migration is idempotent and keyed by canonical
`(provider, account, seat)`; repeated reports from multiple devices or harnesses
for one account converge on one entitlement and one account-scope pool instead
of double-counting capacity.

This layer is additive: existing seat registry CRUD, status, pick, forecast,
and single-user config behavior are unchanged.

## Validation

```bash
python scripts/validate_portfolio_registry.py
```

The validator uses only synthetic fixtures. Positive cases register a
5-member/service-principal × 7-entitlement portfolio, verify scoped reads for every member,
round-trip policies/pools/collectors, map two distinct entitlements to one
shared resource pool, revoke sharing, audit the revocation, and migrate a
single-user config seat. Negative cases verify private-record
non-disclosure, credential-like field rejection (422), write authorization,
write-only audit authorization, and duplicate-device pool non-duplication.
