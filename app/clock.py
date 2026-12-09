"""One clock for the whole app so tests can freeze time. All stored timestamps are UTC ISO-8601 with a Z suffix."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

UTC = timezone.utc
_fixed: datetime | None = None


def now() -> datetime:
    return _fixed if _fixed is not None else datetime.now(UTC).replace(microsecond=0)


def set_fixed(value: datetime | None) -> None:
    global _fixed
    _fixed = value.astimezone(UTC) if value else None


def advance(**kwargs) -> None:
    global _fixed
    if _fixed is None:
        raise RuntimeError("clock is not fixed")
    _fixed = _fixed + timedelta(**kwargs)


def iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso() -> str:
    return iso(now())


def parse(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def parse_loose(value) -> datetime | None:
    """Parse timestamps of unknown shape (ISO string, epoch seconds or epoch milliseconds). None when unusable."""
    if value is None or value == "":
        return None
    try:
        if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().replace(".", "", 1).isdigit()):
            number = float(value)
            if number > 1e11:
                number /= 1000.0
            return datetime.fromtimestamp(number, UTC).replace(microsecond=0)
        return parse(str(value)).replace(microsecond=0)
    except (ValueError, OverflowError, OSError):
        return None
