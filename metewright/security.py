import hmac
import ipaddress
import os
import re
from collections.abc import Mapping

REDACTED = "[REDACTED]"

EXACT_SECRET_KEYS = {
    "access_token",
    "api_key",
    "apikey",
    "auth",
    "authorization",
    "client_secret",
    "cookie",
    "id_token",
    "password",
    "passwd",
    "private_key",
    "refresh_token",
    "secret",
    "set_cookie",
    "token",
}
SECRET_KEY_SUFFIXES = ("_api_key", "_authorization", "_cookie", "_password", "_private_key", "_secret", "_token")

SECRET_PATTERNS = [
    (re.compile(r"(?s)-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----"), REDACTED),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}\b", re.IGNORECASE), "Bearer [REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), REDACTED),
    (re.compile(r"\b(?:sk|pk)-(?:ant-|oat-)?[A-Za-z0-9_-]{12,}\b"), REDACTED),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{16,}\b"), REDACTED),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}\b"), REDACTED),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), REDACTED),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), REDACTED),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), REDACTED),
]

COOKIE_HEADER_PATTERN = re.compile(r"(?i)\b(?:set-)?cookie(\s*[=:]\s*)([^\r\n]+)")
SECRET_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)\b(access[_-]?token|refresh[_-]?token|id[_-]?token|api[_-]?key|apikey|client[_-]?secret|secret|password|passwd|authorization)(\s*[=:]\s*)([^\s,;]+)"
)
URL_CREDENTIAL_PATTERN = re.compile(r"\b([a-z][a-z0-9+.-]*://[^\s:/?#]+:)([^\s@/?#]+)(@)", re.IGNORECASE)


def _normalized_key(key) -> str:
    snake_case = re.sub(r"(?<!^)(?=[A-Z])", "_", str(key))
    return snake_case.lower().replace("-", "_")


def is_secret_key(key) -> bool:
    normalized = _normalized_key(key)
    return "secret" in normalized or normalized in EXACT_SECRET_KEYS or normalized.endswith(SECRET_KEY_SUFFIXES)


def redact_text(value: str) -> str:
    redacted = value
    for pattern, replacement in SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    redacted = COOKIE_HEADER_PATTERN.sub(lambda match: "cookie" + match.group(1) + REDACTED, redacted)
    redacted = SECRET_ASSIGNMENT_PATTERN.sub(lambda match: match.group(1) + match.group(2) + REDACTED, redacted)
    return URL_CREDENTIAL_PATTERN.sub(lambda match: match.group(1) + REDACTED + match.group(3), redacted)


def redact_value(value):
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {key: REDACTED if is_secret_key(key) else redact_value(child) for key, child in value.items()}
    if isinstance(value, list):
        return [redact_value(child) for child in value]
    if isinstance(value, tuple):
        return tuple(redact_value(child) for child in value)
    return value


def sanitize_observation(observation):
    return redact_value(observation)


def is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def service_config(config: dict) -> dict:
    service = config.get("service", {})
    return service if isinstance(service, dict) else {}


def auth_config(config: dict) -> dict:
    auth = service_config(config).get("auth", {})
    return auth if isinstance(auth, dict) else {}


def configured_token(config: dict, name: str) -> str | None:
    env_name = auth_config(config).get(f"{name}_env")
    if not env_name:
        return None
    value = os.environ.get(str(env_name), "")
    return value or None


def bearer_token(header_value: str | None) -> str | None:
    if not header_value:
        return None
    scheme, separator, token = header_value.partition(" ")
    if not separator or scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def token_matches(presented: str | None, expected: str | None) -> bool:
    return bool(presented and expected and hmac.compare_digest(presented, expected))


AUTH_COOKIE_NAME = "metewright_token"


def request_credential(
    authorization_header: str | None,
    query_token: str | None = None,
    cookie_header: str | None = None,
) -> str | None:
    """Credential candidates for one request: Authorization header first, then
    a ?token= or ?access_token= query parameter, then the metewright_token
    cookie the dashboard sets after 'Use token'. Returns a header-shaped
    value."""
    if authorization_header:
        return authorization_header
    if query_token:
        return f"Bearer {query_token}"
    if cookie_header:
        for part in cookie_header.split(";"):
            name, _, value = part.strip().partition("=")
            if name == AUTH_COOKIE_NAME and value:
                return f"Bearer {value}"
    return None


def write_authorization(config: dict, authorization_header: str | None) -> str:
    write_token = configured_token(config, "write")
    if write_token is None:
        return "allowed"
    presented = bearer_token(authorization_header)
    if token_matches(presented, write_token):
        return "allowed"
    read_token = configured_token(config, "read")
    if token_matches(presented, read_token):
        return "forbidden"
    return "unauthenticated"


def read_authorized(config: dict, authorization_header: str | None) -> bool:
    read_token = configured_token(config, "read")
    if read_token is None:
        return True
    presented = bearer_token(authorization_header)
    return token_matches(presented, read_token) or token_matches(
        presented, configured_token(config, "write")
    )


def service_security_error(config: dict, host: str) -> str | None:
    service = service_config(config)
    auth = auth_config(config)
    remote = bool(service.get("allow_remote", False))
    if not is_loopback_host(host) and not remote:
        return (
            "non-local bind is disabled by secure default; set service.allow_remote only behind a TLS-terminating proxy"
        )
    if auth.get("write_env") and configured_token(config, "write") is None:
        return "configured write credential environment variable is unset or empty"
    if auth.get("read_env") and configured_token(config, "read") is None:
        return "configured read credential environment variable is unset or empty"
    if remote:
        if not service.get("tls_terminating_proxy", False):
            return "remote service requires service.tls_terminating_proxy=true"
        if not auth.get("write_env"):
            return "remote service requires service.auth.write_env"
    return None
