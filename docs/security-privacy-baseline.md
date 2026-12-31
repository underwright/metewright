# Metewright security and privacy baseline

This baseline is the v1 enforcement boundary for the central service, harness-local probes,
orchestrator clients, and manual operators. Metewright measures capacity; it is not a credential
broker, credential store, secret manager, or execution control plane.

## Threat model

Assets:

- seat availability facts and derived capacity state;
- append-only observation journal integrity;
- operator and service bearer credentials used only for service access;
- privacy of account labels, node labels, harness topology, provider error excerpts, and usage metadata.

Actors and trust boundaries:

- **Harness-local probes** run beside an agent harness. They may read existing local harness state,
  but must never copy credentials into observations, logs, config, or the central service.
- **Central service** validates, redacts, and journals observations. It treats every observation as
  untrusted input even when it comes from a first-party probe.
- **Orchestrator clients** read status and write observations over the HTTP API. Network clients are
  untrusted until authenticated.
- **Manual operators** can attest state through the local CLI or an authorized write client. Operator
  power does not bypass schema validation, redaction, or idempotency checks.
- **Portfolio members** are ownership principals used for entitlement visibility. The service accepts
  `X-Metewright-Tenant` / `X-Metewright-Member` as principal assertions from the local operator or a
  trusted authenticating proxy. They are not credentials; a remote proxy must strip client-supplied
  values and re-add authenticated ones. Bearer authorization still governs whether the request may use
  the service at all.
- **Network attackers** may scan exposed ports, replay captured bearer headers, submit oversized or
  malformed bodies, probe error handling, or attempt to use Metewright as a credential drop.

Primary threats:

1. accidental credential persistence from probe output or provider error text;
2. unauthorized remote writes that poison availability state;
3. unauthorized reads that disclose fleet topology, account labels, or usage patterns;
4. plaintext interception when the service is deployed across machines;
5. accidental exposure caused by binding beyond localhost;
6. privacy-preserving retention conflicts with the append-only journal.

Out of scope for v1: full multi-user role management, organization policy, secret rotation
automation, and direct TLS termination inside the Python service. The portfolio registry adds a
narrow tenant/member ownership and consent boundary, but it is not a general RBAC system.

## Credential boundary

Metewright configuration must not contain secret-like keys. First-party probes read credentials only
from their harness-local locations, use them in memory for the specific read-only collection request,
and never persist or transmit them as evidence. Probe refresh tokens are not used; expired credentials
produce an `auth_expired` failure observation.

Model catalog imports and tenant/org overlays follow the same boundary. They may store non-secret
account labels, source URLs, pricing/capability metadata, and provenance, but credential-like keys are
rejected recursively; pinned import fixtures must not contain provider authorization material.
Tenant/org catalog override writes must match the caller tenant principal, preventing a write-authorized
caller in one tenant from silently replacing another tenant's overlay.

Service bearer credentials are different from provider credentials. They authorize access to the
Metewright API only and are supplied through environment variables, never config files:

- `service.auth.write_env` names the environment variable containing the write credential;
- `service.auth.read_env` optionally names the environment variable containing a read-only credential.

The environment variable names in config are metadata, not secrets. Values are never printed or stored
in the journal. Write authorization is stricter than read authorization: a read credential cannot write;
a write credential may read because writers already control the state they could infer.

## Secure network defaults

The service binds to `127.0.0.1` by default. A non-loopback bind is refused unless the operator makes
all of the following explicit:

```json
{
  "service": {
    "allow_remote": true,
    "tls_terminating_proxy": true,
    "auth": {
      "read_env": "METEWRIGHT_READ_TOKEN",
      "write_env": "METEWRIGHT_WRITE_TOKEN"
    }
  }
}
```

`examples/config/remote.json` is a complete structural example. At startup the write environment
variable must be present and non-empty. When `write_env` is configured, unauthenticated writes are
rejected even on loopback; reads are only gated when `read_env` is also configured. This lets local
operators test the same enforcement path used remotely.

HTTP API authorization:

- the dashboard shell at `/`/`/dashboard` is a static, data-free document; it is the
  one unauthenticated UI exception when read auth is configured and must never embed fleet data in that mode;
- read endpoints, allocation lookup, non-mutating advisory picks, and read-only preflight require
  `Authorization: Bearer <read-or-write-credential>` only when `read_env` is configured;
- `POST /v1/observations`, `POST /v1/collect`, portfolio registry/catalog mutations and revocations, lease-requested picks, allocation release, and consumption reports require
  `Authorization: Bearer <write-credential>` when auth is configured because they mutate capacity or registry state;
  `GET /v1/portfolio/events` also requires write authorization because audit events can reveal private entitlement existence;
- missing or malformed write auth returns `401`; a valid read-only credential used for a write returns `403`.

Loopback-only deployments with no credentials configured retain the local-machine trust boundary: any
local process that can already act as the operator can write. This is intentional for single-machine MVP
operation and is not a remote authorization model.

## Transport security

The stdlib HTTP service does not terminate TLS directly. Multi-machine deployment must place it behind
a TLS-terminating reverse proxy or equivalent private networking layer, and `allow_remote` requires the
explicit `tls_terminating_proxy` declaration. Operators must not expose the plain HTTP socket directly
to untrusted networks. Bearer credentials are bearer tokens: anyone who intercepts them can use them, so
plaintext remote transport is prohibited by policy even when authentication is correct.

Recommended proxy requirements:

- TLS 1.2+ with modern ciphers;
- private or tightly scoped network ingress;
- no request/response logging of `Authorization` headers;
- bounded body sizes and request timeouts;
- forwarding only the required `/` or `/dashboard` shell and `/v1` API paths.

## Redaction and minimization

All observations are recursively sanitized before validation and again defensively before persistence.
The sanitizer handles both secret-bearing object keys and common secret shapes in free text, including:

- bearer tokens and JSON Web Tokens;
- API keys with common provider prefixes;
- cookies and `Set-Cookie` header values;
- passwords, secrets, access tokens, refresh tokens, client secrets, authorization values, and private keys;
- cloud/provider token shapes such as AWS access key IDs, GitHub tokens, Slack tokens, and Google API keys;
- username/password credentials embedded in URLs.

Secret-shaped content is replaced with `[REDACTED]`; original values are not retained anywhere in the
journal. Redaction may be conservative. Usage measurements such as token counts must use names such as
`token_count` or `tokens_used` rather than secret-key names such as `access_token`.

Additional minimization rules:

- `identity.account`, `identity.seat`, `identity.observer.node`, and `identity.observer.harness` are
  operator-chosen labels. Use stable opaque labels rather than email addresses, usernames, hostnames with
  organizational detail, or credential identifiers.
- `provenance.detail` and `failure_observation.facts.redacted_excerpt` are short operational evidence,
  not raw provider responses or user prompts.
- probes must extract numeric/state facts and reset timestamps rather than uploading whole responses.
- service request logging is disabled by default; validation and operators must scan exported journal
  output for secret canaries when changing redaction code.

## Retention and append-only operation

The active SQLite journal is append-only: database triggers reject update and delete. This preserves
integrity and idempotency evidence, but retention is controlled by operator-managed journal rotation
rather than in-place mutation:

1. choose a retention epoch using `retention.max_observation_age_days` in config;
2. start a new database path for the next epoch (the `--db` argument is intentionally explicit);
3. keep the retired journal only as long as needed for audit, backtesting, or forecast evaluation;
4. export derived/non-secret data needed beyond that period, then delete the retired database files using
   normal operator data-destruction procedures.

Because redaction happens before ingest, routine retention should normally contain only minimized metadata.
Automatic retention enforcement is intentionally not in the v1 write path: destructive maintenance must
remain an explicit operator action outside the append-only journal.

## Validation

`python scripts/validate_security.py` validates the baseline with positive and negative cases, including:

- authorized local write success;
- read-only credential write denial;
- unauthenticated write rejection when auth is configured;
- read-only denial for lease issuance, while non-mutating advisory pick/preflight remains readable;
- non-loopback bind refusal under secure defaults;
- remote startup refusal when TLS/auth declarations or credentials are absent;
- persistence of redacted observations without synthetic token, cookie, key, JWT, password, URL-credential,
  or private-key canaries.

The script prints explicit PASS/FAIL lines and exits non-zero if any case fails.
