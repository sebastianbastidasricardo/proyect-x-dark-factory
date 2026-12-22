"""ASGI app: routing, auth, the section-4 order of checks, idempotency (section 12) and
every endpoint, stage-2 shaped: ecosystems beside every package, yanks, freezes, and
stage-1-document import. ``build_app(journal)`` replays the journal synchronously and
returns the ASGI callable ``app.server`` serves.
"""

from __future__ import annotations

import bisect
import json
from urllib.parse import unquote_plus

from app.domain import (
    ECOSYSTEMS,
    ApiError,
    fail,
    is_str,
    parse_version_for,
    range_to_json,
    require_object,
    validate_criticality,
    validate_day,
    validate_ecosystem,
    validate_id,
    validate_likelihood,
    validate_limit,
    validate_package,
    validate_range_for,
    validate_severity,
    validate_slots,
    validate_windows,
    validation_failed,
)
from app.planner import make_plan
from app.state import State, validate_import_document

# ----------------------------------------------------------------------
# routing
# ----------------------------------------------------------------------

ROUTE_DEFS = [
    ("GET", ["health"], "health"),
    ("POST", ["_test", "reset"], "test_reset"),
    ("GET", ["_test", "export"], "test_export"),
    ("POST", ["_test", "import"], "test_import"),
    ("POST", ["tokens"], "tokens"),
    ("POST", ["releases"], "releases"),
    ("POST", ["advisories"], "create_advisory"),
    ("POST", ["advisories", "{advisory_id}", "exploited"], "exploited"),
    ("GET", ["advisories", "{advisory_id}"], "get_advisory"),
    ("POST", ["deployments", "{deployment_id}", "scans"], "scan"),
    ("GET", ["deployments", "{deployment_id}"], "get_deployment"),
    ("POST", ["deployments", "{deployment_id}", "changes"], "change"),
    ("GET", ["exposures"], "exposures"),
    ("POST", ["plans"], "plans"),
    ("GET", ["summary"], "summary"),
    ("POST", ["yanks"], "yanks"),
    ("POST", ["freezes"], "freezes"),
]

PERMISSIONS = {
    "tokens": {"ops"},
    "releases": {"feed"},
    "create_advisory": {"feed"},
    "exploited": {"feed"},
    "get_advisory": {"ops"},
    "scan": {"scanner"},
    "get_deployment": {"team", "ops"},
    "change": {"ops"},
    "exposures": {"team", "ops"},
    "plans": {"ops"},
    "summary": {"ops"},
    "yanks": {"feed"},
    "freezes": {"team", "ops"},
}

IDEMPOTENT_ENDPOINTS = {
    "tokens", "releases", "create_advisory", "exploited", "scan", "change", "plans",
    "yanks", "freezes",
}


def _match_route(method: str, path: str):
    segments = [s for s in path.split("/") if s != ""]
    for rmethod, rsegments, name in ROUTE_DEFS:
        if rmethod != method or len(rsegments) != len(segments):
            continue
        params: dict[str, str] = {}
        ok = True
        for rs, s in zip(rsegments, segments):
            if rs.startswith("{") and rs.endswith("}"):
                params[rs[1:-1]] = s
            elif rs != s:
                ok = False
                break
        if ok:
            return name, params
    return None


def _parse_qs(qs: str) -> dict:
    out: dict[str, str] = {}
    for part in qs.split("&"):
        if not part:
            continue
        if "=" in part:
            k, v = part.split("=", 1)
        else:
            k, v = part, ""
        out[unquote_plus(k)] = unquote_plus(v)
    return out


# ----------------------------------------------------------------------
# ASGI plumbing
# ----------------------------------------------------------------------


async def _read_body(receive) -> bytes:
    body = b""
    more = True
    while more:
        message = await receive()
        if message["type"] != "http.request":
            continue
        body += message.get("body", b"")
        more = message.get("more_body", False)
    return body


async def _send_json(send, status: int, payload) -> None:
    data = json.dumps(payload).encode("utf-8")
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": data})


async def _send_empty(send, status: int) -> None:
    await send({"type": "http.response.start", "status": status, "headers": [(b"content-length", b"0")]})
    await send({"type": "http.response.body", "body": b""})


def _err(code: str, message: str) -> dict:
    return {"error": {"code": code, "message": message}}


def _parse_json(raw: bytes):
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        raise validation_failed("malformed JSON body")


async def _handle_lifespan(receive, send) -> None:
    while True:
        message = await receive()
        if message["type"] == "lifespan.startup":
            await send({"type": "lifespan.startup.complete"})
        elif message["type"] == "lifespan.shutdown":
            await send({"type": "lifespan.shutdown.complete"})
            return


# ----------------------------------------------------------------------
# journal replay
# ----------------------------------------------------------------------


def _replay_release(state: State, args: dict) -> None:
    key = parse_version_for(args["ecosystem"], args["version"])
    state.apply_release(args["ecosystem"], args["package"], key, args["version"], args["day"])


def _replay_advisory(state: State, args: dict) -> None:
    ranges = [validate_range_for(args["ecosystem"], r) for r in args["ranges"]]
    state.apply_advisory(
        args["advisory_id"], args["ecosystem"], args["package"], ranges,
        args["severity"], args["likelihood"], args["day"],
    )


def _replay_exploited(state: State, args: dict) -> None:
    state.apply_exploited(args["advisory_id"], args["day"])


def _replay_scan(state: State, args: dict) -> None:
    packages = []
    for p in args["packages"]:
        eco = p.get("ecosystem", "plain")
        key = parse_version_for(eco, p["version"])
        packages.append((eco, p["package"], key, p["version"]))
    state.apply_scan(args["deployment_id"], args["day"], packages)


def _replay_change(state: State, args: dict) -> None:
    state.apply_change(args["deployment_id"], args["day"], args.get("criticality"), args.get("windows"))


def _replay_token(state: State, args: dict) -> None:
    state.apply_token(args["kind"], args.get("team_id"), args["token"])


def _replay_plan(state: State, args: dict) -> None:
    state.apply_plan(args["day"], args["slots"], args["upgrades"])


def _replay_yank(state: State, args: dict) -> None:
    key = parse_version_for(args["ecosystem"], args["version"])
    state.apply_yank(args["ecosystem"], args["package"], key)


def _replay_freeze(state: State, args: dict) -> None:
    state.apply_freeze(args["deployment_id"], args["from"], args["until"])


_REPLAY_OPS = {
    "release": _replay_release,
    "advisory": _replay_advisory,
    "exploited": _replay_exploited,
    "scan": _replay_scan,
    "change": _replay_change,
    "token": _replay_token,
    "plan": _replay_plan,
    "yank": _replay_yank,
    "freeze": _replay_freeze,
}


def _apply_journal_record(state: State, record) -> None:
    if not isinstance(record, dict):
        return
    if record.get("kind") == "snapshot":
        state.load_reduced(record["state"])
        return
    if record.get("kind") == "call":
        caller = record["caller"]
        key = record["key"]
        status = record.get("status")
        op = record.get("op")
        state.idempotency[(caller, key)] = {
            "path": record["path"],
            "req_body": record["req_body"],
            "status": status,
            "response_body": record["response_body"],
        }
        if status in (200, 201) and op is not None:
            _REPLAY_OPS[op](state, record["args"])
            day = record.get("day")
            if day is not None:
                state.highest_day = max(state.highest_day, day)


# ----------------------------------------------------------------------
# body validators (spec section 4 body step) — pure, no state mutation
# ----------------------------------------------------------------------


def _validate_reset_body(body) -> dict:
    allowed = {"teams", "deployments", "feed_token", "scanner_token", "ops_token"}
    require_object(body, allowed, allowed)

    teams_raw = body["teams"]
    if not isinstance(teams_raw, list):
        raise validation_failed("teams must be a list")
    teams = []
    team_ids: set[str] = set()
    for t in teams_raw:
        require_object(t, {"team_id", "token"}, {"team_id", "token"}, where="team")
        tid = validate_id(t["team_id"], "team_id")
        token = t["token"]
        if not is_str(token) or token == "":
            raise validation_failed("team token must be a non-empty string")
        if tid in team_ids:
            raise validation_failed("duplicate team_id")
        team_ids.add(tid)
        teams.append({"team_id": tid, "token": token})

    deployments_raw = body["deployments"]
    if not isinstance(deployments_raw, list):
        raise validation_failed("deployments must be a list")
    deployments = []
    dep_ids: set[str] = set()
    for d in deployments_raw:
        require_object(
            d, {"deployment_id", "team_id", "criticality", "windows"},
            {"deployment_id", "team_id", "criticality", "windows"}, where="deployment",
        )
        did = validate_id(d["deployment_id"], "deployment_id")
        tid = d["team_id"]
        if not is_str(tid) or tid not in team_ids:
            raise validation_failed("deployment team_id must be a listed team")
        crit = validate_criticality(d["criticality"])
        windows = validate_windows(d["windows"])
        if did in dep_ids:
            raise validation_failed("duplicate deployment_id")
        dep_ids.add(did)
        deployments.append(
            {"deployment_id": did, "team_id": tid, "history": [[0, crit, windows]], "packages": [], "last_scan_day": None}
        )

    tokens = {}
    for field in ("feed_token", "scanner_token", "ops_token"):
        tok = body[field]
        if not is_str(tok) or tok == "":
            raise validation_failed(f"{field} must be a non-empty string")
        tokens[field] = tok

    all_tokens = [t["token"] for t in teams] + list(tokens.values())
    if len(set(all_tokens)) != len(all_tokens):
        raise validation_failed("tokens must be unique")

    return {
        "teams": teams,
        "feed_token": tokens["feed_token"],
        "scanner_token": tokens["scanner_token"],
        "ops_token": tokens["ops_token"],
        "all_tokens_ever": [],
        "deployments": deployments,
        "releases": [],
        "yanked": [],
        "advisories": [],
        "exposures": [],
        "freezes": [],
        "plans": [],
        "highest_day": 0,
        "idempotency": [],
    }


def _validate_tokens_body(body) -> dict:
    require_object(body, {"team_id", "token", "day", "role"}, {"token", "day"})
    has_role = "role" in body
    has_team = "team_id" in body
    if has_role == has_team:
        raise validation_failed("exactly one of role or team_id is required")
    token = body["token"]
    if not is_str(token) or token == "":
        raise validation_failed("token must be a non-empty string")
    day = validate_day(body["day"])
    if has_role:
        role = body["role"]
        if role not in ("feed", "scanner"):
            raise validation_failed("role must be feed or scanner")
        return {"day": day, "token": token, "kind": role, "team_id": None}
    team_id = body["team_id"]
    if not is_str(team_id):
        raise validation_failed("team_id must be a string")
    return {"day": day, "token": token, "kind": "team", "team_id": team_id}


def _validate_releases_body(body) -> dict:
    require_object(body, {"ecosystem", "package", "version", "day"}, {"package", "version", "day"})
    ecosystem = validate_ecosystem(body.get("ecosystem"))
    package = validate_package(body["package"])
    version_key = parse_version_for(ecosystem, body["version"])
    day = validate_day(body["day"])
    return {"ecosystem": ecosystem, "package": package, "version_key": version_key, "version_text": body["version"], "day": day}


def _ranges_to_json(ranges: list[dict]) -> list[dict]:
    return [range_to_json(r) for r in ranges]


def _validate_advisory_body(body) -> dict:
    require_object(
        body, {"advisory_id", "ecosystem", "package", "ranges", "severity", "likelihood", "day"},
        {"advisory_id", "package", "ranges", "severity", "likelihood", "day"},
    )
    advisory_id = validate_id(body["advisory_id"], "advisory_id")
    ecosystem = validate_ecosystem(body.get("ecosystem"))
    package = validate_package(body["package"])
    ranges_raw = body["ranges"]
    if not isinstance(ranges_raw, list) or not (1 <= len(ranges_raw) <= 10):
        raise validation_failed("ranges must have 1..10 entries")
    ranges = [validate_range_for(ecosystem, r) for r in ranges_raw]
    severity = validate_severity(body["severity"])
    likelihood = validate_likelihood(body["likelihood"])
    day = validate_day(body["day"])
    return {
        "advisory_id": advisory_id, "ecosystem": ecosystem, "package": package, "ranges": ranges,
        "severity": severity, "likelihood": likelihood, "day": day,
    }


def _validate_exploited_body(body) -> dict:
    require_object(body, {"day"}, {"day"})
    return {"day": validate_day(body["day"])}


def _validate_scan_body(body) -> dict:
    require_object(body, {"day", "packages"}, {"day", "packages"})
    day = validate_day(body["day"])
    pkgs_raw = body["packages"]
    if not isinstance(pkgs_raw, list):
        raise validation_failed("packages must be a list")
    seen: set[tuple[str, str]] = set()
    packages = []
    for p in pkgs_raw:
        require_object(p, {"ecosystem", "package", "version"}, {"package", "version"}, where="packages entry")
        eco = validate_ecosystem(p.get("ecosystem"))
        pkg = validate_package(p["package"])
        key = parse_version_for(eco, p["version"])
        pkg_key = (eco, pkg)
        if pkg_key in seen:
            raise validation_failed("package listed twice")
        seen.add(pkg_key)
        packages.append((eco, pkg, key, p["version"]))
    return {"day": day, "packages": packages}


def _validate_change_body(body) -> dict:
    require_object(body, {"day", "criticality", "windows"}, {"day"})
    if "criticality" not in body and "windows" not in body:
        raise validation_failed("change needs criticality or windows")
    day = validate_day(body["day"])
    criticality = validate_criticality(body["criticality"]) if "criticality" in body else None
    windows = validate_windows(body["windows"]) if "windows" in body else None
    return {"day": day, "criticality": criticality, "windows": windows}


def _validate_plans_body(body) -> dict:
    require_object(body, {"day", "slots"}, {"day", "slots"})
    day = validate_day(body["day"])
    slots = validate_slots(body["slots"])
    return {"day": day, "slots": slots}


def _validate_yank_body(body) -> dict:
    require_object(body, {"ecosystem", "package", "version", "day"}, {"package", "version", "day"})
    ecosystem = validate_ecosystem(body.get("ecosystem"))
    package = validate_package(body["package"])
    version_key = parse_version_for(ecosystem, body["version"])
    day = validate_day(body["day"])
    return {"ecosystem": ecosystem, "package": package, "version_key": version_key, "version_text": body["version"], "day": day}


def _validate_freeze_body(body) -> dict:
    require_object(body, {"deployment_id", "from", "until", "day"}, {"deployment_id", "from", "until", "day"})
    deployment_id = validate_id(body["deployment_id"], "deployment_id")
    day = validate_day(body["day"])
    from_day = validate_day(body["from"])
    until_day = validate_day(body["until"])
    if from_day < day:
        raise validation_failed("from must be at least day")
    if until_day < from_day:
        raise validation_failed("until must be at least from")
    return {"deployment_id": deployment_id, "from": from_day, "until": until_day, "day": day}


_VALIDATORS = {
    "tokens": _validate_tokens_body,
    "releases": _validate_releases_body,
    "create_advisory": _validate_advisory_body,
    "exploited": _validate_exploited_body,
    "scan": _validate_scan_body,
    "change": _validate_change_body,
    "plans": _validate_plans_body,
    "yanks": _validate_yank_body,
    "freezes": _validate_freeze_body,
}


# ----------------------------------------------------------------------
# path-id resolution (spec section 4, "the ids in the path")
# ----------------------------------------------------------------------


def _resolve_path_ids(state: State, caller: tuple, name: str, params: dict) -> None:
    if "advisory_id" in params:
        if params["advisory_id"] not in state.advisories:
            raise fail(404, "not_found", "unknown advisory_id")
    if "deployment_id" in params:
        dep = state.deployments.get(params["deployment_id"])
        if dep is None:
            raise fail(404, "not_found", "unknown deployment_id")
        if caller[0] == "team" and dep["team_id"] != caller[1]:
            raise fail(404, "not_found", "unknown deployment_id")


# ----------------------------------------------------------------------
# business logic — mutating endpoints. each returns (status, body, op, args)
# where op/args are None for a non-mutating (error) outcome.
# ----------------------------------------------------------------------


def _do_tokens(state: State, caller: tuple, params: dict, v: dict):
    if v["kind"] == "team" and v["team_id"] not in state.teams:
        raise fail(404, "not_found", "unknown team")
    if v["token"] in state.all_tokens_ever:
        raise fail(409, "token_taken", "token already held or retired")
    state.apply_token(v["kind"], v["team_id"], v["token"])
    if v["kind"] == "team":
        body = {"token": {"team_id": v["team_id"], "day": v["day"]}}
    else:
        body = {"token": {"role": v["kind"], "day": v["day"]}}
    args = {"kind": v["kind"], "team_id": v["team_id"], "token": v["token"]}
    return 200, body, "token", args


def _do_release(state: State, caller: tuple, params: dict, v: dict):
    key = (v["ecosystem"], v["package"], v["version_key"])
    if key in state.release_days:
        raise fail(409, "already_released", "already released")
    state.apply_release(v["ecosystem"], v["package"], v["version_key"], v["version_text"], v["day"])
    body = {"release": {"ecosystem": v["ecosystem"], "package": v["package"], "version": v["version_text"], "day": v["day"]}}
    args = {"ecosystem": v["ecosystem"], "package": v["package"], "version": v["version_text"], "day": v["day"]}
    return 201, body, "release", args


def _advisory_response(advisory_id, ecosystem, package, ranges, severity, likelihood, published_day, exploited_day) -> dict:
    return {
        "advisory": {
            "advisory_id": advisory_id,
            "ecosystem": ecosystem,
            "package": package,
            "ranges": _ranges_to_json(ranges),
            "severity": severity,
            "likelihood": likelihood,
            "published_day": published_day,
            "exploited_day": exploited_day,
        }
    }


def _do_create_advisory(state: State, caller: tuple, params: dict, v: dict):
    if v["advisory_id"] in state.advisories:
        raise fail(409, "already_exists", "advisory already exists")
    state.apply_advisory(v["advisory_id"], v["ecosystem"], v["package"], v["ranges"], v["severity"], v["likelihood"], v["day"])
    body = _advisory_response(v["advisory_id"], v["ecosystem"], v["package"], v["ranges"], v["severity"], v["likelihood"], v["day"], None)
    args = {
        "advisory_id": v["advisory_id"],
        "ecosystem": v["ecosystem"],
        "package": v["package"],
        "ranges": _ranges_to_json(v["ranges"]),
        "severity": v["severity"],
        "likelihood": v["likelihood"],
        "day": v["day"],
    }
    return 201, body, "advisory", args


def _do_exploited(state: State, caller: tuple, params: dict, v: dict):
    adv = state.advisories[params["advisory_id"]]
    if adv["exploited_day"] is not None:
        raise fail(409, "already_exploited", "advisory already flagged exploited")
    state.apply_exploited(params["advisory_id"], v["day"])
    body = _advisory_response(
        adv["advisory_id"], adv["ecosystem"], adv["package"], adv["ranges"],
        adv["severity"], adv["likelihood"], adv["published_day"], v["day"],
    )
    args = {"advisory_id": params["advisory_id"], "day": v["day"]}
    return 200, body, "exploited", args


def _do_scan(state: State, caller: tuple, params: dict, v: dict):
    did = params["deployment_id"]
    for eco, pkg, key, text in v["packages"]:
        if (eco, pkg, key) not in state.release_days:
            raise fail(409, "unknown_release", f"{eco}/{pkg} {text} has not been released")
    state.apply_scan(did, v["day"], v["packages"])
    body = {"deployment": state.deployment_view(did, v["day"])}
    args = {
        "deployment_id": did, "day": v["day"],
        "packages": [{"ecosystem": eco, "package": pkg, "version": text} for eco, pkg, key, text in v["packages"]],
    }
    return 200, body, "scan", args


def _do_change(state: State, caller: tuple, params: dict, v: dict):
    did = params["deployment_id"]
    state.apply_change(did, v["day"], v["criticality"], v["windows"])
    body = {"deployment": state.deployment_view(did, v["day"])}
    args = {"deployment_id": did, "day": v["day"], "criticality": v["criticality"], "windows": v["windows"]}
    return 200, body, "change", args


def _do_plans(state: State, caller: tuple, params: dict, v: dict):
    if v["day"] in state.plans:
        raise fail(409, "already_planned", "a plan already exists for this day")
    upgrades = make_plan(state, v["day"], v["slots"])
    state.apply_plan(v["day"], v["slots"], upgrades)
    body = {"plan": {"day": v["day"], "slots": v["slots"], "upgrades": upgrades}}
    args = {"day": v["day"], "slots": v["slots"], "upgrades": upgrades}
    return 201, body, "plan", args


def _do_yank(state: State, caller: tuple, params: dict, v: dict):
    pkg_key = (v["ecosystem"], v["package"])
    release_key = (v["ecosystem"], v["package"], v["version_key"])
    if release_key not in state.release_days:
        raise fail(409, "unknown_release", "version has not been released")
    if v["version_key"] in state.yanked.get(pkg_key, ()):
        raise fail(409, "already_yanked", "release already yanked")
    original_text = next(text for key, text in state.released_by_package[pkg_key] if key == v["version_key"])
    state.apply_yank(v["ecosystem"], v["package"], v["version_key"])
    body = {"yank": {"ecosystem": v["ecosystem"], "package": v["package"], "version": original_text, "day": v["day"]}}
    args = {"ecosystem": v["ecosystem"], "package": v["package"], "version": v["version_text"], "day": v["day"]}
    return 200, body, "yank", args


def _do_freeze(state: State, caller: tuple, params: dict, v: dict):
    did = v["deployment_id"]
    dep = state.deployments.get(did)
    if dep is None:
        raise fail(404, "not_found", "unknown deployment_id")
    if caller[0] == "team" and dep["team_id"] != caller[1]:
        raise fail(404, "not_found", "unknown deployment_id")
    state.apply_freeze(did, v["from"], v["until"])
    body = {"freeze": {"deployment_id": did, "from": v["from"], "until": v["until"], "day": v["day"]}}
    args = {"deployment_id": did, "from": v["from"], "until": v["until"]}
    return 201, body, "freeze", args


_DOERS = {
    "tokens": _do_tokens,
    "releases": _do_release,
    "create_advisory": _do_create_advisory,
    "exploited": _do_exploited,
    "scan": _do_scan,
    "change": _do_change,
    "plans": _do_plans,
    "yanks": _do_yank,
    "freezes": _do_freeze,
}


# ----------------------------------------------------------------------
# business logic — read endpoints
# ----------------------------------------------------------------------


def _do_get_advisory(state: State, caller: tuple, params: dict):
    adv = state.advisories[params["advisory_id"]]
    return 200, _advisory_response(
        adv["advisory_id"], adv["ecosystem"], adv["package"], adv["ranges"],
        adv["severity"], adv["likelihood"], adv["published_day"], adv["exploited_day"],
    )


def _do_get_deployment(state: State, caller: tuple, params: dict):
    did = params["deployment_id"]
    return 200, {"deployment": state.deployment_view(did, state.highest_day)}


def _do_summary(state: State, caller: tuple, params: dict):
    return 200, state.summary()


def _parse_exposures_query(qs: str) -> tuple:
    params = _parse_qs(qs)
    extra = set(params.keys()) - {"deployment_id", "limit", "after", "ecosystem"}
    if extra:
        raise validation_failed("unknown query parameter")
    limit = 100
    if "limit" in params:
        raw = params["limit"]
        if not raw.isdigit():
            raise validation_failed("limit must be an integer")
        limit = validate_limit(int(raw))
    after = None
    if "after" in params:
        raw = params["after"]
        parts = raw.split("/")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise validation_failed("after must be <deployment_id>/<advisory_id>")
        after = (parts[0], parts[1])
    ecosystem = None
    if "ecosystem" in params:
        eco = params["ecosystem"]
        if eco not in ECOSYSTEMS:
            raise validation_failed("ecosystem must be plain, wren, heron or crane")
        ecosystem = eco
    return params.get("deployment_id"), limit, after, ecosystem


def _do_exposures(state: State, caller: tuple, deployment_id, limit: int, after, ecosystem):
    if deployment_id is not None:
        dep = state.deployments.get(deployment_id)
        if dep is None or (caller[0] == "team" and dep["team_id"] != caller[1]):
            raise fail(404, "not_found", "unknown deployment_id")
        allowed_ids = {deployment_id}
    elif caller[0] == "team":
        allowed_ids = {did for did, dep in state.deployments.items() if dep["team_id"] == caller[1]}
    else:
        allowed_ids = None

    keys = state.sorted_open_exposures(allowed_ids, ecosystem)
    if after is not None:
        keys = keys[bisect.bisect_right(keys, after):]
    page = keys[: limit + 1]
    has_more = len(page) > limit
    page = page[:limit]
    day = state.highest_day
    exposures = [state.exposure_view(did, aid, state.exposures[(did, aid)], day) for did, aid in page]
    return 200, {"exposures": exposures, "has_more": has_more}


def _dispatch_read(state: State, caller: tuple, name: str, params: dict, query_string: str):
    if name == "get_advisory":
        return _do_get_advisory(state, caller, params)
    if name == "get_deployment":
        return _do_get_deployment(state, caller, params)
    if name == "summary":
        return _do_summary(state, caller, params)
    if name == "exposures":
        deployment_id, limit, after, ecosystem = _parse_exposures_query(query_string)
        return _do_exposures(state, caller, deployment_id, limit, after, ecosystem)
    raise fail(404, "not_found", "unknown path")


# ----------------------------------------------------------------------
# top-level HTTP handling
# ----------------------------------------------------------------------


async def _handle_reset(state: State, journal, body_bytes: bytes, send) -> None:
    try:
        body = _parse_json(body_bytes)
        reduced = _validate_reset_body(body)
    except ApiError as exc:
        await _send_json(send, exc.status, _err(exc.code, exc.message))
        return
    state.load_reduced(reduced)
    await journal.snapshot(state.to_reduced())
    await _send_empty(send, 204)


async def _handle_import(state: State, journal, body_bytes: bytes, send) -> None:
    try:
        body = _parse_json(body_bytes)
        validated = validate_import_document(body)
    except ApiError as exc:
        await _send_json(send, exc.status, _err(exc.code, exc.message))
        return
    state.load_reduced(validated)
    await journal.snapshot(state.to_reduced())
    await _send_empty(send, 204)


async def _handle_http(state: State, journal, scope, receive, send) -> None:
    method = scope["method"]
    raw_path = scope["path"]
    query_string = scope.get("query_string", b"").decode("utf-8")

    match = _match_route(method, raw_path)
    if match is None:
        await _send_json(send, 404, _err("not_found", "unknown path"))
        return
    name, params = match

    if name == "health":
        await _read_body(receive)
        await _send_json(send, 200, {"status": "ok"})
        return

    body_bytes = await _read_body(receive)

    if name == "test_reset":
        await _handle_reset(state, journal, body_bytes, send)
        return
    if name == "test_export":
        await _send_json(send, 200, state.export_document())
        return
    if name == "test_import":
        await _handle_import(state, journal, body_bytes, send)
        return

    try:
        headers = dict(scope.get("headers", []))
        auth = headers.get(b"authorization", b"")
        token = None
        if auth.startswith(b"Bearer "):
            token = auth[len(b"Bearer "):].decode("utf-8", "replace")
        if not token:
            raise fail(401, "unauthenticated", "missing bearer token")
        caller = state.resolve_caller(token)
        if caller is None:
            raise fail(401, "unauthenticated", "unknown token")

        allowed = PERMISSIONS.get(name, set())
        if caller[0] not in allowed:
            raise fail(403, "forbidden", "caller may not make this call")

        _resolve_path_ids(state, caller, name, params)

        if method == "GET":
            status, payload = _dispatch_read(state, caller, name, params, query_string)
            await _send_json(send, status, payload)
            return

        body = _parse_json(body_bytes)

        idem_key = None
        if name in IDEMPOTENT_ENDPOINTS:
            raw_key = headers.get(b"idempotency-key")
            if raw_key is None:
                raise validation_failed("missing Idempotency-Key header")
            try:
                idem_key = raw_key.decode("utf-8")
            except Exception:
                raise validation_failed("malformed Idempotency-Key header")
            if not (1 <= len(idem_key) <= 200):
                raise validation_failed("Idempotency-Key must be 1..200 characters")

        validated = _VALIDATORS[name](body)

        caller_key = State.caller_key(caller)

        if idem_key is not None:
            cached = state.idempotency.get((caller_key, idem_key))
            if cached is not None:
                if cached["path"] != raw_path or cached["req_body"] != body:
                    raise fail(409, "idempotency_key_reuse", "same key, different request")
                await _send_json(send, cached["status"], cached["response_body"])
                return

        day = validated.get("day")
        try:
            if day is not None and day < state.highest_day:
                raise fail(409, "stale_time", "day is lower than the highest accepted day")
            status, payload, op_name, op_args = _DOERS[name](state, caller, params, validated)
        except ApiError as exc:
            status = exc.status
            payload = _err(exc.code, exc.message)
            op_name = None
            op_args = None

        if idem_key is not None:
            state.idempotency[(caller_key, idem_key)] = {
                "path": raw_path, "req_body": body, "status": status, "response_body": payload,
            }
            record = {
                "kind": "call",
                "caller": caller_key,
                "key": idem_key,
                "path": raw_path,
                "req_body": body,
                "day": day,
                "status": status,
                "response_body": payload,
                "op": op_name,
                "args": op_args,
            }
            await journal.append(record)

        if status in (200, 201) and day is not None:
            state.highest_day = max(state.highest_day, day)

        await _send_json(send, status, payload)
    except ApiError as exc:
        await _send_json(send, exc.status, _err(exc.code, exc.message))


def build_app(journal):
    state = State()
    for record in journal.replay():
        _apply_journal_record(state, record)

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            await _handle_lifespan(receive, send)
            return
        if scope["type"] != "http":
            return
        await _handle_http(state, journal, scope, receive, send)

    return app
