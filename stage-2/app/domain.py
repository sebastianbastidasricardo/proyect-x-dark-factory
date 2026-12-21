"""Versions, ranges, names/ids, fix-by, weight and shared validators (spec sections 1, 3, 9, 11)."""

from __future__ import annotations

import re

PACKAGE_RE = re.compile(r"\A[a-z0-9][a-z0-9-]{0,63}\Z")
ID_RE = re.compile(r"\A[A-Za-z0-9_.:-]{1,64}\Z")
VERSION_RE = re.compile(r"\A(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\Z")


class ApiError(Exception):
    """Carries the HTTP status and the error code/message the spec requires."""

    def __init__(self, status: int, code: str, message: str | None = None) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message or code


def fail(status: int, code: str, message: str | None = None) -> "ApiError":
    return ApiError(status, code, message)


def validation_failed(message: str = "validation failed") -> ApiError:
    return ApiError(422, "validation_failed", message)


def is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def is_str(v) -> bool:
    return isinstance(v, str)


def parse_version(s) -> tuple[int, int, int]:
    if not is_str(s):
        raise validation_failed("version must be a string")
    m = VERSION_RE.match(s)
    if not m:
        raise validation_failed("malformed version")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def version_to_str(v: tuple[int, int, int]) -> str:
    return f"{v[0]}.{v[1]}.{v[2]}"


def validate_package(s) -> str:
    if not is_str(s) or not PACKAGE_RE.match(s):
        raise validation_failed("invalid package name")
    return s


def validate_id(s, field: str = "id") -> str:
    if not is_str(s) or not ID_RE.match(s):
        raise validation_failed(f"invalid {field}")
    return s


def validate_day(v) -> int:
    if not is_int(v) or v < 0:
        raise validation_failed("day must be a non-negative integer")
    return v


def validate_criticality(v) -> int:
    if not is_int(v) or v < 1 or v > 5:
        raise validation_failed("criticality must be an integer 1..5")
    return v


def validate_windows(v) -> list[int]:
    if not isinstance(v, list) or len(v) == 0:
        raise validation_failed("windows must be a non-empty list")
    seen = set()
    out = []
    for x in v:
        if not is_int(x) or x < 0 or x > 6:
            raise validation_failed("windows values must be integers 0..6")
        if x in seen:
            raise validation_failed("windows must be distinct")
        seen.add(x)
        out.append(x)
    return out


def validate_severity(v) -> int:
    if not is_int(v) or v < 0 or v > 100:
        raise validation_failed("severity must be an integer 0..100")
    return v


def validate_likelihood(v) -> int:
    if not is_int(v) or v < 0 or v > 1000:
        raise validation_failed("likelihood must be an integer 0..1000")
    return v


def validate_slots(v) -> int:
    if not is_int(v) or v < 0 or v > 1000:
        raise validation_failed("slots must be an integer 0..1000")
    return v


def validate_limit(v) -> int:
    if not is_int(v) or v < 1 or v > 500:
        raise validation_failed("limit must be an integer 1..500")
    return v


def validate_range(obj) -> dict:
    if not isinstance(obj, dict):
        raise validation_failed("range must be an object")
    extra = set(obj.keys()) - {"introduced", "fixed"}
    if extra:
        raise validation_failed("unknown field in range")
    if "introduced" not in obj or "fixed" not in obj:
        raise validation_failed("range missing introduced/fixed")
    introduced_raw = obj["introduced"]
    fixed_raw = obj["fixed"]
    introduced = parse_version(introduced_raw) if introduced_raw is not None else None
    fixed = parse_version(fixed_raw) if fixed_raw is not None else None
    if introduced is not None and fixed is not None and not (introduced < fixed):
        raise validation_failed("introduced must be older than fixed")
    return {"introduced": introduced, "fixed": fixed}


def version_in_range(v: tuple[int, int, int], rng: dict) -> bool:
    introduced = rng["introduced"]
    fixed = rng["fixed"]
    if introduced is not None and v < introduced:
        return False
    if fixed is not None and not (v < fixed):
        return False
    return True


def version_in_any_range(v: tuple[int, int, int], ranges: list[dict]) -> bool:
    return any(version_in_range(v, r) for r in ranges)


def fix_by(opened_day: int, severity: int) -> int:
    if severity >= 90:
        delta = 7
    elif severity >= 70:
        delta = 30
    elif severity >= 40:
        delta = 90
    else:
        delta = 180
    return opened_day + delta


def weight(criticality: int, severity: int, exploited_day, day: int, fix_by_day: int) -> int:
    w = criticality * severity
    if exploited_day is not None and exploited_day <= day:
        w *= 10
    if day > fix_by_day:
        w *= 5
    return w


def require_object(body, allowed: set, required: set, where: str = "body") -> dict:
    if not isinstance(body, dict):
        raise validation_failed(f"{where} must be an object")
    extra = set(body.keys()) - allowed
    if extra:
        raise validation_failed(f"unknown field in {where}: {sorted(extra)[0]}")
    missing = required - set(body.keys())
    if missing:
        raise validation_failed(f"missing field in {where}: {sorted(missing)[0]}")
    return body
