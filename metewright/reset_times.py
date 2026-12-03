import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

EXTRACTOR_VERSION = "reset-text-extractor/v1"
ISO_RE = re.compile(
    r"\b(20\d{2}-\d{2}-\d{2}[T ][0-2]\d:[0-5]\d(?::[0-5]\d(?:\.\d+)?)?\s*(?:Z|[+-][0-2]\d:?[0-5]\d)?)\b"
)
RESET_KEY_ISO_RE = re.compile(
    r"(?:reset_at|resets_at|resetAt|quota_reset)[\"'\s:=]+"
    r"(20\d{2}-\d{2}-\d{2}[T ][0-2]\d:[0-5]\d(?::[0-5]\d(?:\.\d+)?)?\s*(?:Z|[+-][0-2]\d:?[0-5]\d)?)",
    re.IGNORECASE,
)
EPOCH_RE = re.compile(
    r"(?:x-ratelimit-reset|rate_limit_reset|reset_epoch|reset_at_epoch|resetAtEpoch)[\"'\s:=]+(\d{10,16})",
    re.IGNORECASE,
)
RETRY_AFTER_RE = re.compile(r"(?:retry-after|retry_after)[\"'\s:=]+(\d+(?:\.\d+)?)\b", re.IGNORECASE)
RELATIVE_RE = re.compile(
    r"(?:resets?|reset(?:s)? window|try again|retry)\s+(?:in|after)\s+"
    r"((?:\d+(?:\.\d+)?\s*(?:hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\s*)+)",
    re.IGNORECASE,
)
RELATIVE_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b", re.IGNORECASE)
CLOCK_RE = re.compile(
    r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b(?:\s*\((America/[A-Za-z_]+)\)|\s+(UTC|GMT|[EP]T|[EP][SD]T))?",
    re.IGNORECASE,
)
TOMORROW_CLOCK_RE = re.compile(
    r"resets?\s+tomorrow\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*(UTC|GMT)?",
    re.IGNORECASE,
)
MONTH_CLOCK_RE = re.compile(
    r"resets?\s+(?:on\s+)?(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+(\d{1,2})(?:st|nd|rd|th)?"
    r"(?:\s*,?\s*(20\d{2}))?\s+at\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*(UTC|GMT)?",
    re.IGNORECASE,
)
HTTP_DATE_RE = re.compile(
    r"(?:resets?|reset_at|retry-after|x-ratelimit-reset)[\"'\s:=]+(?:at\s+)?"
    r"((?:Mon|Tue|Wed|Thu|Fri|Sat|Sun),\s+\d{1,2}\s+"
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+20\d{2}\s+"
    r"[0-2]\d:[0-5]\d:[0-5]\d\s+GMT)",
    re.IGNORECASE,
)
MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
TZ_ABBREVIATIONS = {
    "UTC": timezone.utc,
    "GMT": timezone.utc,
    "PT": ZoneInfo("America/Los_Angeles"),
    "PST": ZoneInfo("America/Los_Angeles"),
    "PDT": ZoneInfo("America/Los_Angeles"),
    "ET": ZoneInfo("America/New_York"),
    "EST": ZoneInfo("America/New_York"),
    "EDT": ZoneInfo("America/New_York"),
}


def format_time(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso(value):
    normalized = value.strip().replace(" ", "T", 1).replace(" ", "")
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    elif not re.search(r"[+-][0-2]\d:?[0-5]\d$", normalized):
        return None
    if re.search(r"[+-]\d{4}$", normalized):
        normalized = normalized[:-2] + ":" + normalized[-2:]
    try:
        return datetime.fromisoformat(normalized).astimezone(timezone.utc)
    except ValueError:
        return None


def result(reset_at, pattern, confidence):
    return {
        "reset_at": format_time(reset_at),
        "confidence": confidence,
        "provenance": {
            "kind": "inferred",
            "source": EXTRACTOR_VERSION,
            "detail": f"parsed-from-error:{pattern}",
        },
    }


def timezone_for(iana_name, abbreviation):
    if iana_name:
        try:
            return ZoneInfo(iana_name)
        except ZoneInfoNotFoundError:
            return None
    if abbreviation:
        return TZ_ABBREVIATIONS.get(abbreviation.upper())
    return timezone.utc


def future_only(value, now):
    return value if value > now else None


def extract_epoch(text, now):
    match = EPOCH_RE.search(text)
    if not match:
        return None
    raw = int(match.group(1))
    if raw >= 100_000_000_000_000:
        seconds = raw / 1_000_000
    elif raw >= 10_000_000_000:
        seconds = raw / 1000
    else:
        seconds = raw
    try:
        reset_at = datetime.fromtimestamp(seconds, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    if future_only(reset_at, now):
        return result(reset_at, "epoch-reset-field", "high")
    return None


def extract_keyed_iso(text, now):
    match = RESET_KEY_ISO_RE.search(text)
    if match:
        reset_at = parse_iso(match.group(1))
        if reset_at and future_only(reset_at, now):
            return result(reset_at, "machine-reset-field", "high")
    return None


def extract_http_date(text, now):
    match = HTTP_DATE_RE.search(text)
    if not match:
        return None
    try:
        reset_at = parsedate_to_datetime(match.group(1)).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None
    if future_only(reset_at, now):
        return result(reset_at, "http-date", "high")
    return None


def extract_retry_after(text, now):
    match = RETRY_AFTER_RE.search(text)
    if not match:
        return None
    reset_at = now + timedelta(seconds=float(match.group(1)))
    return result(reset_at, "retry-after-seconds", "high")


def extract_relative(text, now):
    match = RELATIVE_RE.search(text)
    if not match:
        return None
    total = timedelta()
    parts = RELATIVE_PART_RE.findall(match.group(1))
    if not parts:
        return None
    for amount, unit in parts:
        number = float(amount)
        if unit.lower().startswith("h"):
            total += timedelta(hours=number)
        elif unit.lower().startswith("m"):
            total += timedelta(minutes=number)
        else:
            total += timedelta(seconds=number)
    if total.total_seconds() <= 0:
        return None
    return result(now + total, "relative-reset", "medium")


def hour_minute(hour_text, minute_text, meridiem):
    hour = int(hour_text)
    minute = int(minute_text or 0)
    if minute > 59:
        return None
    if meridiem:
        if hour < 1 or hour > 12:
            return None
        hour %= 12
        if meridiem.lower() == "pm":
            hour += 12
    elif hour > 23:
        return None
    return hour, minute


def extract_clock(text, now):
    match = CLOCK_RE.search(text)
    if not match:
        return None
    parsed = hour_minute(match.group(1), match.group(2), match.group(3))
    if parsed is None:
        return None
    zone = timezone_for(match.group(4), match.group(5))
    if zone is None:
        return None
    hour, minute = parsed
    local_now = now.astimezone(zone)
    candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= local_now:
        candidate += timedelta(days=1)
    confidence = "medium" if match.group(4) or match.group(5) else "low"
    return result(candidate.astimezone(timezone.utc), "clock-reset", confidence)


def extract_tomorrow_clock(text, now):
    match = TOMORROW_CLOCK_RE.search(text)
    if not match:
        return None
    parsed = hour_minute(match.group(1), match.group(2), match.group(3))
    if parsed is None:
        return None
    zone = timezone_for(None, match.group(4) or "UTC")
    hour, minute = parsed
    tomorrow = now.astimezone(zone).date() + timedelta(days=1)
    candidate = datetime(tomorrow.year, tomorrow.month, tomorrow.day, hour, minute, tzinfo=zone)
    return result(candidate.astimezone(timezone.utc), "tomorrow-clock-reset", "medium")


def extract_month_clock(text, now):
    match = MONTH_CLOCK_RE.search(text)
    if not match:
        return None
    parsed = hour_minute(match.group(4), match.group(5), match.group(6))
    if parsed is None:
        return None
    hour, minute = parsed
    year = int(match.group(3) or now.year)
    month = MONTHS[match.group(1)[:3].lower()]
    day = int(match.group(2))
    zone = timezone_for(None, match.group(7) or "UTC")
    try:
        candidate = datetime(year, month, day, hour, minute, tzinfo=zone).astimezone(timezone.utc)
    except ValueError:
        return None
    if candidate <= now and match.group(3) is None:
        try:
            candidate = datetime(year + 1, month, day, hour, minute, tzinfo=zone).astimezone(timezone.utc)
        except ValueError:
            return None
    if future_only(candidate, now):
        confidence = "medium" if match.group(7) else "low"
        return result(candidate, "calendar-clock-reset", confidence)
    return None


def extract_reset_context_iso(text, now):
    for match in ISO_RE.finditer(text):
        context = text[max(0, match.start() - 80) : match.end() + 40].lower()
        if not re.search(r"reset|quota|rate.?limit|usage.?limit|retry", context):
            continue
        reset_at = parse_iso(match.group(1))
        if reset_at and future_only(reset_at, now):
            return result(reset_at, "reset-context-iso", "high")
    return None


def extract_reset_at(text, now=None):
    if now is None:
        now = datetime.now(timezone.utc)
    elif isinstance(now, str):
        now = parse_iso(now)
    if now is None or not isinstance(text, str) or not text.strip():
        return None
    now = now.astimezone(timezone.utc).replace(microsecond=0)
    for extractor in [
        extract_keyed_iso,
        extract_epoch,
        extract_http_date,
        extract_retry_after,
        extract_relative,
        extract_month_clock,
        extract_tomorrow_clock,
        extract_clock,
        extract_reset_context_iso,
    ]:
        extracted = extractor(text, now)
        if extracted is not None:
            return extracted
    return None
