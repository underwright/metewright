# Model/provider/harness entitlement catalog

Implemented slice: gh-203, versioned catalog snapshots + entitlement overlay.

Metewright's catalog answers a narrower question than a public model list: which
**provider + route/deployment + model/version + harness/version + entitlement or
billing account + configuration** combinations are known, what capabilities and
prices were declared or observed, and whether portfolio evidence makes a row
accessible to this tenant. It is evidence infrastructure for future preflight and
admission decisions, not a provider credential store and not proof that a public
model is available to the user.

## Data contract

Machine schemas:

- `schemas/model-catalog-import.schema.json`
- `schemas/model-catalog-override.schema.json`
- HTTP/request-response shape: `schemas/http-api.openapi.json`

A catalog candidate is keyed by the opaque stable hash of:

- provider;
- route/deployment (for example `subscription` versus `api`);
- model id/version;
- harness id/version;
- entitlement/billing-account reference;
- configuration such as region or route options.

Facts live in `fields`. Every field is an object:

```json
{
  "value": 3.5,
  "provenance": {
    "kind": "declared",
    "source": "provider-docs-fixture",
    "source_url": "https://example.invalid/pinned-catalog",
    "fetched_at": "2026-12-01T00:00:00Z",
    "effective_date": "2026-12-01"
  }
}
```

`kind` is `declared` or `observed` in public imports; `override` is reserved for
tenant/org overlay records. Optional provenance `region`/`route` fields may be
used when a fact is narrower than the candidate's own route/configuration.
Catalog facts cover context/output limits,
modalities, tool support, reasoning levels, caching, and pricing where published.
Unknown facts are omitted or summarized as explicit `unknown`; they are never
converted to zero. In particular an unpublished price stays `null`/`unknown`
end-to-end, while a published free price of `0` remains a known zero.

## Import snapshots

`POST /v1/catalog/import` and `metewright catalog import FILE` accept pinned
offline fixtures. Importers perform no live provider calls and require no provider
credentials. The normalized `provider-docs` adapter shape is the direct pinned
fixture shape. A pinned LiteLLM cost-map adapter is available where the source
license permits reuse:

```sh
metewright catalog import pinned-litellm.json --adapter litellm \
  --source-url https://example.invalid/pinned-litellm.json \
  --fetched-at 2026-12-01T00:00:00Z \
  --effective-date 2026-12-01
```

Every import is content-addressed as `cat-<hash>` and immutable. Re-importing the
same content is a duplicate no-op; importing changed public data creates a new
snapshot. Historical snapshots are retained, so a decision made against snapshot
N can be re-explained after snapshot N+1 arrives. `GET /v1/catalog/diff?from=N&to=M`
and `metewright catalog diff --from N --to M` export raw public-catalog changes;
overlays are not allowed to rewrite that diff.

## Tenant/org overrides

`POST /v1/catalog/overrides` and `metewright catalog override FILE` append
versioned tenant/org facts such as negotiated price or internal entitlement
metadata. HTTP writes must target the caller tenant header; cross-tenant override
writes are rejected. Overrides are stored separately from public snapshots and
are never updated or deleted by public refreshes. When an override changes a
field, the overlaid row carries the override value/provenance plus `public_value`
and `public_provenance` for audit.

Override appends are partial field revisions merged field-wise in sequence order:
appending a pricing correction does not retract an earlier negotiated context or
gateway override. Override versions are temporal. `created_at` is
server-generated append evidence; override requests cannot supply or backdate
it. The implicit/current catalog view applies newer overrides immediately;
when reading a named historical snapshot, only override versions visible at
that snapshot's import time are applied. This preserves the explanation
surface for decisions made against older snapshots.

## Entitlement accessibility overlay

`GET /v1/catalog/candidates` overlays portfolio evidence visible to the caller's
tenant/member principal (`X-Metewright-Tenant`/`X-Metewright-Member`, defaults
`default`/`default`). Private entitlements owned by another member do not leak
into the overlay:

- `accessible` — an active matching portfolio entitlement exists and its
  model/harness mapping covers the subscription-route candidate;
- `not-accessible` — the matching entitlement is revoked, does not map the
  model/harness, or is subscription evidence being incorrectly applied to a
  non-subscription route;
- `unknown` — there is no matching entitlement evidence or the entitlement has
  no model/harness mapping evidence.

Mapping dimensions are evidence-first: absent or null `model`/`harness` mapping
values do not imply broad access; use an explicit `*` when that dimension is
intentionally wildcarded.

Public catalog facts alone never imply access. This is why a candidate can be
present in the catalog, priced, and current while still `unknown`; it is also why
an API-route candidate is explicitly `not-accessible` under a subscription-only
portfolio entitlement instead of being silently treated as usable.

Retired rows remain queryable in historical snapshots but carry `offerable:
false`, so they are not offered as current candidates.

## API and CLI

- `POST /v1/catalog/import` — write-gated pinned snapshot import.
- `GET /v1/catalog/snapshots` — read-gated retained snapshot inventory.
- `GET /v1/catalog/candidates?snapshot=current|ID&provider=&harness=` —
  read-gated overlaid candidate list.
- `POST /v1/catalog/overrides` — write-gated append-versioned tenant/org overlay.
- `GET /v1/catalog/diff?from=N&to=M` — read-gated raw snapshot diff/export.

CLI equivalents:

```sh
metewright catalog import pinned.json --json
metewright catalog list --snapshot current --provider alpha --json
metewright catalog override override.json --json
metewright catalog diff --from cat-N --to cat-M --json
```

## Security and privacy

Catalog and override documents reject credential-like keys recursively. They may
contain source URLs, non-secret account labels, pricing, capabilities, and operator
metadata, but never API keys, cookies, session tokens, or provider authorization
material. Writes use the existing write bearer split; reads use the read bearer
split. Tenant/member headers remain principal assertions from the local operator
or a trusted proxy, exactly as in the portfolio registry.

## Validation

```bash
python scripts/validate_model_catalog.py
```

The validator uses only synthetic pinned fixtures. Positive cases import two
providers, overlay a synthetic subscription entitlement, distinguish API versus
subscription access, prove field provenance, diff snapshots, preserve org
overrides across refresh, and query retired models historically. Negative cases
prove unknown prices never become zero, public refresh does not clobber tenant
overrides, and unauthenticated/read-only writes are denied.
