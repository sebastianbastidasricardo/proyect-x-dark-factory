"""The whole in-memory model: teams, deployments, tokens, releases, advisories, scans,
changes, exposures (kept incremental, never recomputed as a cross product), plans, the
idempotency cache and export/import.

Two kinds of mutation enter this model:

- "apply_*" methods assume their arguments are already validated and legal. They are the
  single source of truth for a state change and are used both by a live request (after
  main.py has validated it) and by replay (straight from a journal record, with no
  re-validation).
- ``load_reduced`` / ``to_reduced`` move the whole model to and from the compact dict
  snapshot format used by ``POST /_test/reset``, ``POST /_test/import``, ``GET /_test/export``
  and the journal's own snapshot record.
"""

from __future__ import annotations

import bisect
from typing import Any

from app.domain import fix_by, version_in_any_range, version_to_str, weight


FORMAT_MARKER = "exposure-stage1-v1"


class State:
    def __init__(self) -> None:
        self.teams: dict[str, dict] = {}  # team_id -> {"team_id", "token"}
        self.team_by_token: dict[str, str] = {}  # token -> team_id
        self.feed_token: str | None = None
        self.scanner_token: str | None = None
        self.ops_token: str | None = None
        self.all_tokens_ever: set[str] = set()

        # deployment_id -> {"deployment_id","team_id","history":[(day,crit,windows)],
        #                    "packages": {package: version_tuple}, "last_scan_day": int|None}
        self.deployments: dict[str, dict] = {}

        self.releases: dict[tuple[str, tuple], int] = {}  # (package, version) -> day
        self.released_by_package: dict[str, list[tuple]] = {}  # package -> sorted versions

        # advisory_id -> {"advisory_id","package","ranges":[{"introduced","fixed"}],
        #                  "severity","likelihood","published_day","exploited_day"}
        self.advisories: dict[str, dict] = {}
        self.advisories_by_package: dict[str, list[str]] = {}

        # (deployment_id, advisory_id) -> {"package","version","opened_day","fix_by"}
        self.exposures: dict[tuple[str, str], dict] = {}
        # deployment_id -> set(advisory_id): the open exposures of that deployment, kept in
        # lockstep with `exposures` so a scan only ever touches its own deployment's slice
        # instead of scanning every open exposure in the fleet.
        self.exposures_by_deployment: dict[str, set[str]] = {}

        self.plans: dict[int, dict] = {}  # day -> {"day","slots","upgrades"}

        self.highest_day: int = 0

        # (caller, key) -> {"path","req_body","status","response_body"}
        self.idempotency: dict[tuple[str, str], dict] = {}

    # ------------------------------------------------------------------
    # caller / token resolution
    # ------------------------------------------------------------------

    def resolve_caller(self, token: str) -> tuple | None:
        if token in self.team_by_token:
            return ("team", self.team_by_token[token])
        if token == self.feed_token:
            return ("feed",)
        if token == self.scanner_token:
            return ("scanner",)
        if token == self.ops_token:
            return ("ops",)
        return None

    @staticmethod
    def caller_key(caller: tuple) -> str:
        if caller[0] == "team":
            return f"team:{caller[1]}"
        return caller[0]

    # ------------------------------------------------------------------
    # deployment history (criticality/windows as of a day)
    # ------------------------------------------------------------------

    @staticmethod
    def criticality_windows_at(dep: dict, day: int) -> tuple[int, list[int]]:
        history = dep["history"]
        for entry_day, crit, windows in reversed(history):
            if entry_day <= day:
                return crit, windows
        d, crit, windows = history[0]
        return crit, windows

    # ------------------------------------------------------------------
    # apply_* — the only places state actually changes
    # ------------------------------------------------------------------

    def apply_release(self, package: str, version: tuple, day: int) -> None:
        self.releases[(package, version)] = day
        lst = self.released_by_package.setdefault(package, [])
        bisect.insort(lst, version)

    def _open_exposure(self, deployment_id: str, advisory_id: str, package: str, version: tuple, opened_day: int, severity: int) -> None:
        self.exposures[(deployment_id, advisory_id)] = {
            "package": package,
            "version": version,
            "opened_day": opened_day,
            "fix_by": fix_by(opened_day, severity),
        }
        self.exposures_by_deployment.setdefault(deployment_id, set()).add(advisory_id)

    def _close_exposure(self, deployment_id: str, advisory_id: str) -> None:
        del self.exposures[(deployment_id, advisory_id)]
        slice_ = self.exposures_by_deployment.get(deployment_id)
        if slice_ is not None:
            slice_.discard(advisory_id)
            if not slice_:
                del self.exposures_by_deployment[deployment_id]

    def apply_advisory(
        self, advisory_id: str, package: str, ranges: list[dict], severity: int, likelihood: int, day: int
    ) -> None:
        self.advisories[advisory_id] = {
            "advisory_id": advisory_id,
            "package": package,
            "ranges": ranges,
            "severity": severity,
            "likelihood": likelihood,
            "published_day": day,
            "exploited_day": None,
        }
        self.advisories_by_package.setdefault(package, []).append(advisory_id)
        for deployment_id, dep in self.deployments.items():
            if package not in dep["packages"]:
                continue
            ver = dep["packages"][package]
            if version_in_any_range(ver, ranges) and (deployment_id, advisory_id) not in self.exposures:
                self._open_exposure(deployment_id, advisory_id, package, ver, day, severity)

    def apply_exploited(self, advisory_id: str, day: int) -> None:
        self.advisories[advisory_id]["exploited_day"] = day

    def apply_scan(self, deployment_id: str, day: int, packages: list[tuple[str, tuple]]) -> None:
        dep = self.deployments[deployment_id]
        new_packages = dict(packages)

        for aid in list(self.exposures_by_deployment.get(deployment_id, ())):
            adv = self.advisories[aid]
            pkg = adv["package"]
            if pkg in new_packages and version_in_any_range(new_packages[pkg], adv["ranges"]):
                self.exposures[(deployment_id, aid)]["version"] = new_packages[pkg]
            else:
                self._close_exposure(deployment_id, aid)

        dep["packages"] = new_packages
        dep["last_scan_day"] = day

        for pkg, ver in new_packages.items():
            for aid in self.advisories_by_package.get(pkg, []):
                if (deployment_id, aid) in self.exposures:
                    continue
                adv = self.advisories[aid]
                if version_in_any_range(ver, adv["ranges"]):
                    self._open_exposure(deployment_id, aid, pkg, ver, day, adv["severity"])

    def apply_change(self, deployment_id: str, day: int, criticality: int | None, windows: list[int] | None) -> None:
        dep = self.deployments[deployment_id]
        eff_crit, eff_windows = self.criticality_windows_at(dep, day)
        new_crit = criticality if criticality is not None else eff_crit
        new_windows = windows if windows is not None else eff_windows
        dep["history"].append((day, new_crit, new_windows))

    def apply_token(self, kind: str, team_id: str | None, new_token: str) -> None:
        self.all_tokens_ever.add(new_token)
        if kind == "feed":
            self.feed_token = new_token
        elif kind == "scanner":
            self.scanner_token = new_token
        else:
            old = self.teams[team_id]["token"]
            self.team_by_token.pop(old, None)
            self.teams[team_id]["token"] = new_token
            self.team_by_token[new_token] = team_id

    def apply_plan(self, day: int, slots: int, upgrades: list[dict]) -> None:
        self.plans[day] = {"day": day, "slots": slots, "upgrades": upgrades}

    # ------------------------------------------------------------------
    # reads
    # ------------------------------------------------------------------

    def weight_of(self, did: str, aid: str, exp: dict, day: int) -> int:
        adv = self.advisories[aid]
        dep = self.deployments[did]
        crit, _ = self.criticality_windows_at(dep, day)
        return weight(crit, adv["severity"], adv["exploited_day"], day, exp["fix_by"])

    def exposure_view(self, did: str, aid: str, exp: dict, day: int) -> dict:
        adv = self.advisories[aid]
        return {
            "deployment_id": did,
            "advisory_id": aid,
            "package": exp["package"],
            "version": version_to_str(exp["version"]),
            "opened_day": exp["opened_day"],
            "fix_by": exp["fix_by"],
            "exploited": adv["exploited_day"] is not None,
            "overdue": day > exp["fix_by"],
        }

    def sorted_open_exposures(self, deployment_ids: set[str] | None) -> list[tuple[str, str]]:
        if deployment_ids is None:
            keys = list(self.exposures.keys())
        else:
            keys = [
                (did, aid)
                for did in deployment_ids
                for aid in self.exposures_by_deployment.get(did, ())
            ]
        keys.sort()
        return keys

    def summary(self) -> dict:
        day = self.highest_day
        total = 0
        overdue = 0
        exploited_open = 0
        risk = 0
        for (did, aid), exp in self.exposures.items():
            total += 1
            adv = self.advisories[aid]
            if day > exp["fix_by"]:
                overdue += 1
            if adv["exploited_day"] is not None:
                exploited_open += 1
            risk += self.weight_of(did, aid, exp, day)
        return {"day": day, "open_exposures": total, "overdue": overdue, "exploited_open": exploited_open, "risk": risk}

    def deployment_view(self, deployment_id: str, day: int) -> dict:
        dep = self.deployments[deployment_id]
        crit, windows = self.criticality_windows_at(dep, day)
        packages = [
            {"package": pkg, "version": version_to_str(ver)}
            for pkg, ver in sorted(dep["packages"].items(), key=lambda kv: kv[0])
        ]
        return {
            "deployment_id": deployment_id,
            "team_id": dep["team_id"],
            "criticality": crit,
            "windows": sorted(windows),
            "packages": packages,
            "last_scan_day": dep["last_scan_day"],
        }

    # ------------------------------------------------------------------
    # reduced-state snapshot (reset / import / export / journal snapshot)
    # ------------------------------------------------------------------

    def to_reduced(self) -> dict:
        return {
            "teams": [{"team_id": tid, "token": t["token"]} for tid, t in sorted(self.teams.items())],
            "feed_token": self.feed_token,
            "scanner_token": self.scanner_token,
            "ops_token": self.ops_token,
            "all_tokens_ever": sorted(self.all_tokens_ever),
            "deployments": [
                {
                    "deployment_id": did,
                    "team_id": dep["team_id"],
                    "history": [[d, c, list(w)] for d, c, w in dep["history"]],
                    "packages": [
                        {"package": pkg, "version": version_to_str(ver)}
                        for pkg, ver in sorted(dep["packages"].items())
                    ],
                    "last_scan_day": dep["last_scan_day"],
                }
                for did, dep in sorted(self.deployments.items())
            ],
            "releases": [
                {"package": pkg, "version": version_to_str(ver), "day": day}
                for (pkg, ver), day in sorted(self.releases.items())
            ],
            "advisories": [
                {
                    "advisory_id": aid,
                    "package": adv["package"],
                    "ranges": [
                        {
                            "introduced": version_to_str(r["introduced"]) if r["introduced"] else None,
                            "fixed": version_to_str(r["fixed"]) if r["fixed"] else None,
                        }
                        for r in adv["ranges"]
                    ],
                    "severity": adv["severity"],
                    "likelihood": adv["likelihood"],
                    "published_day": adv["published_day"],
                    "exploited_day": adv["exploited_day"],
                }
                for aid, adv in sorted(self.advisories.items())
            ],
            "exposures": [
                {
                    "deployment_id": did,
                    "advisory_id": aid,
                    "package": exp["package"],
                    "version": version_to_str(exp["version"]),
                    "opened_day": exp["opened_day"],
                    "fix_by": exp["fix_by"],
                }
                for (did, aid), exp in sorted(self.exposures.items())
            ],
            "plans": [
                {"day": p["day"], "slots": p["slots"], "upgrades": p["upgrades"]}
                for day, p in sorted(self.plans.items())
            ],
            "highest_day": self.highest_day,
            "idempotency": [
                {"caller": caller, "key": key, "path": v["path"], "req_body": v["req_body"], "status": v["status"], "response_body": v["response_body"]}
                for (caller, key), v in self.idempotency.items()
            ],
        }

    def load_reduced(self, data: dict) -> None:
        from app.domain import parse_version

        self.__init__()
        for t in data.get("teams", []):
            self.teams[t["team_id"]] = {"team_id": t["team_id"], "token": t["token"]}
            self.team_by_token[t["token"]] = t["team_id"]
            self.all_tokens_ever.add(t["token"])
        self.feed_token = data.get("feed_token")
        self.scanner_token = data.get("scanner_token")
        self.ops_token = data.get("ops_token")
        for tok in (self.feed_token, self.scanner_token, self.ops_token):
            if tok is not None:
                self.all_tokens_ever.add(tok)
        for tok in data.get("all_tokens_ever", []):
            self.all_tokens_ever.add(tok)

        for d in data.get("deployments", []):
            packages = {p["package"]: parse_version(p["version"]) for p in d.get("packages", [])}
            history = [(h[0], h[1], list(h[2])) for h in d.get("history", [])]
            self.deployments[d["deployment_id"]] = {
                "deployment_id": d["deployment_id"],
                "team_id": d["team_id"],
                "history": history,
                "packages": packages,
                "last_scan_day": d.get("last_scan_day"),
            }

        for r in data.get("releases", []):
            ver = parse_version(r["version"])
            self.releases[(r["package"], ver)] = r["day"]
            bisect.insort(self.released_by_package.setdefault(r["package"], []), ver)

        for a in data.get("advisories", []):
            ranges = [
                {
                    "introduced": parse_version(rg["introduced"]) if rg["introduced"] is not None else None,
                    "fixed": parse_version(rg["fixed"]) if rg["fixed"] is not None else None,
                }
                for rg in a["ranges"]
            ]
            self.advisories[a["advisory_id"]] = {
                "advisory_id": a["advisory_id"],
                "package": a["package"],
                "ranges": ranges,
                "severity": a["severity"],
                "likelihood": a["likelihood"],
                "published_day": a["published_day"],
                "exploited_day": a["exploited_day"],
            }
            self.advisories_by_package.setdefault(a["package"], []).append(a["advisory_id"])

        for e in data.get("exposures", []):
            did, aid = e["deployment_id"], e["advisory_id"]
            self.exposures[(did, aid)] = {
                "package": e["package"],
                "version": parse_version(e["version"]),
                "opened_day": e["opened_day"],
                "fix_by": e["fix_by"],
            }
            self.exposures_by_deployment.setdefault(did, set()).add(aid)

        for p in data.get("plans", []):
            self.plans[p["day"]] = {"day": p["day"], "slots": p["slots"], "upgrades": p["upgrades"]}

        self.highest_day = data.get("highest_day", 0)

        for e in data.get("idempotency", []):
            self.idempotency[(e["caller"], e["key"])] = {
                "path": e["path"],
                "req_body": e["req_body"],
                "status": e["status"],
                "response_body": e["response_body"],
            }

    def export_document(self) -> dict:
        doc = self.to_reduced()
        doc["_format"] = FORMAT_MARKER
        return doc


_REDUCED_TOP_KEYS = {
    "teams", "feed_token", "scanner_token", "ops_token", "all_tokens_ever", "deployments",
    "releases", "advisories", "exposures", "plans", "highest_day", "idempotency", "_format",
}


def validate_import_document(data: Any) -> dict:
    """Strict structural validation of a document claiming to be our own export."""
    from app.domain import validation_failed

    if not isinstance(data, dict):
        raise validation_failed("import document must be an object")
    if data.get("_format") != FORMAT_MARKER:
        raise validation_failed("not an exposure export document")
    extra = set(data.keys()) - _REDUCED_TOP_KEYS
    if extra:
        raise validation_failed("unknown field in import document")
    required = _REDUCED_TOP_KEYS - {"_format"}
    missing = required - set(data.keys())
    if missing:
        raise validation_failed("import document missing field")

    def check_str(v, where):
        if not isinstance(v, str):
            raise validation_failed(f"{where} must be a string")

    def check_int(v, where):
        if not isinstance(v, int) or isinstance(v, bool):
            raise validation_failed(f"{where} must be an integer")

    if not isinstance(data["teams"], list):
        raise validation_failed("teams must be a list")
    for t in data["teams"]:
        if not isinstance(t, dict) or set(t.keys()) != {"team_id", "token"}:
            raise validation_failed("malformed team in import document")
        check_str(t["team_id"], "team_id")
        check_str(t["token"], "token")

    for field in ("feed_token", "scanner_token", "ops_token"):
        v = data[field]
        if v is not None and not isinstance(v, str):
            raise validation_failed(f"{field} must be a string or null")

    if not isinstance(data["all_tokens_ever"], list) or not all(isinstance(x, str) for x in data["all_tokens_ever"]):
        raise validation_failed("all_tokens_ever must be a list of strings")

    if not isinstance(data["deployments"], list):
        raise validation_failed("deployments must be a list")
    for d in data["deployments"]:
        if not isinstance(d, dict) or set(d.keys()) != {"deployment_id", "team_id", "history", "packages", "last_scan_day"}:
            raise validation_failed("malformed deployment in import document")
        check_str(d["deployment_id"], "deployment_id")
        check_str(d["team_id"], "team_id")
        if not isinstance(d["history"], list) or not d["history"]:
            raise validation_failed("deployment history must be a non-empty list")
        for h in d["history"]:
            if not isinstance(h, list) or len(h) != 3:
                raise validation_failed("malformed history entry")
            check_int(h[0], "history.day")
            check_int(h[1], "history.criticality")
            if not isinstance(h[2], list) or not all(isinstance(x, int) and not isinstance(x, bool) for x in h[2]):
                raise validation_failed("malformed history windows")
        if not isinstance(d["packages"], list):
            raise validation_failed("deployment packages must be a list")
        for p in d["packages"]:
            if not isinstance(p, dict) or set(p.keys()) != {"package", "version"}:
                raise validation_failed("malformed package entry")
            check_str(p["package"], "package")
            check_str(p["version"], "version")
        if d["last_scan_day"] is not None:
            check_int(d["last_scan_day"], "last_scan_day")

    if not isinstance(data["releases"], list):
        raise validation_failed("releases must be a list")
    for r in data["releases"]:
        if not isinstance(r, dict) or set(r.keys()) != {"package", "version", "day"}:
            raise validation_failed("malformed release in import document")
        check_str(r["package"], "package")
        check_str(r["version"], "version")
        check_int(r["day"], "day")

    if not isinstance(data["advisories"], list):
        raise validation_failed("advisories must be a list")
    for a in data["advisories"]:
        if not isinstance(a, dict) or set(a.keys()) != {
            "advisory_id", "package", "ranges", "severity", "likelihood", "published_day", "exploited_day"
        }:
            raise validation_failed("malformed advisory in import document")
        check_str(a["advisory_id"], "advisory_id")
        check_str(a["package"], "package")
        if not isinstance(a["ranges"], list):
            raise validation_failed("ranges must be a list")
        for rg in a["ranges"]:
            if not isinstance(rg, dict) or set(rg.keys()) != {"introduced", "fixed"}:
                raise validation_failed("malformed range in import document")
            if rg["introduced"] is not None:
                check_str(rg["introduced"], "introduced")
            if rg["fixed"] is not None:
                check_str(rg["fixed"], "fixed")
        check_int(a["severity"], "severity")
        check_int(a["likelihood"], "likelihood")
        check_int(a["published_day"], "published_day")
        if a["exploited_day"] is not None:
            check_int(a["exploited_day"], "exploited_day")

    if not isinstance(data["exposures"], list):
        raise validation_failed("exposures must be a list")
    for e in data["exposures"]:
        if not isinstance(e, dict) or set(e.keys()) != {
            "deployment_id", "advisory_id", "package", "version", "opened_day", "fix_by"
        }:
            raise validation_failed("malformed exposure in import document")
        check_str(e["deployment_id"], "deployment_id")
        check_str(e["advisory_id"], "advisory_id")
        check_str(e["package"], "package")
        check_str(e["version"], "version")
        check_int(e["opened_day"], "opened_day")
        check_int(e["fix_by"], "fix_by")

    if not isinstance(data["plans"], list):
        raise validation_failed("plans must be a list")
    for p in data["plans"]:
        if not isinstance(p, dict) or set(p.keys()) != {"day", "slots", "upgrades"}:
            raise validation_failed("malformed plan in import document")
        check_int(p["day"], "day")
        check_int(p["slots"], "slots")
        if not isinstance(p["upgrades"], list):
            raise validation_failed("plan upgrades must be a list")
        for u in p["upgrades"]:
            if not isinstance(u, dict) or set(u.keys()) != {"deployment_id", "package", "version"}:
                raise validation_failed("malformed upgrade in import document")
            check_str(u["deployment_id"], "deployment_id")
            check_str(u["package"], "package")
            check_str(u["version"], "version")

    check_int(data["highest_day"], "highest_day")

    if not isinstance(data["idempotency"], list):
        raise validation_failed("idempotency must be a list")
    for e in data["idempotency"]:
        if not isinstance(e, dict) or set(e.keys()) != {"caller", "key", "path", "req_body", "status", "response_body"}:
            raise validation_failed("malformed idempotency entry")
        check_str(e["caller"], "caller")
        check_str(e["key"], "key")
        check_str(e["path"], "path")
        check_int(e["status"], "status")

    return data
