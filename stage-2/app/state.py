"""The whole in-memory model: teams, deployments, tokens, ecosystem-keyed releases and
advisories, yanks, freezes, exposures (kept incremental, never recomputed as a cross
product), plans, the idempotency cache and export/import (including taking over a stage-1
service's exported state).

A package key is the pair ``(ecosystem, package)`` everywhere, never a bare name. A version
is stored as a comparable "order key" (for comparisons) paired with the original text (for
display, since every record keeps the text it was given rather than a canonical form).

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

from app.domain import (
    ECOSYSTEMS,
    fix_by,
    parse_version_for,
    range_to_json,
    validation_failed,
    version_in_any_range_for,
    weight,
)

FORMAT_MARKER = "exposure-stage2-v1"
STAGE1_FORMAT_MARKER = "exposure-stage1-v1"


class State:
    def __init__(self) -> None:
        self.teams: dict[str, dict] = {}  # team_id -> {"team_id", "token"}
        self.team_by_token: dict[str, str] = {}  # token -> team_id
        self.feed_token: str | None = None
        self.scanner_token: str | None = None
        self.ops_token: str | None = None
        self.all_tokens_ever: set[str] = set()

        # deployment_id -> {"deployment_id","team_id","history":[(day,crit,windows)],
        #                    "packages": {(ecosystem,package): (order_key,text)},
        #                    "last_scan_day": int|None}
        self.deployments: dict[str, dict] = {}

        self.release_days: dict[tuple[str, str, tuple], int] = {}  # (eco,pkg,order_key) -> day
        self.released_by_package: dict[tuple[str, str], list[tuple[tuple, str]]] = {}
        self.yanked: dict[tuple[str, str], set[tuple]] = {}  # (eco,pkg) -> set(order_key)

        # advisory_id -> {"advisory_id","ecosystem","package",
        #                  "ranges":[{"introduced_key","introduced_text","fixed_key","fixed_text"}],
        #                  "severity","likelihood","published_day","exploited_day"}
        self.advisories: dict[str, dict] = {}
        self.advisories_by_package: dict[tuple[str, str], list[str]] = {}

        # (deployment_id, advisory_id) -> {"ecosystem","package","version_key","version_text",
        #                                   "opened_day","fix_by"}
        self.exposures: dict[tuple[str, str], dict] = {}
        # deployment_id -> set(advisory_id): the open exposures of that deployment, kept in
        # lockstep with `exposures` so a scan only ever touches its own deployment's slice
        # instead of scanning every open exposure in the fleet.
        self.exposures_by_deployment: dict[str, set[str]] = {}

        self.freezes: dict[str, list[tuple[int, int]]] = {}  # deployment_id -> [(from,until)]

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

    def apply_release(self, ecosystem: str, package: str, order_key: tuple, text: str, day: int) -> None:
        pkg_key = (ecosystem, package)
        self.release_days[(ecosystem, package, order_key)] = day
        bisect.insort(self.released_by_package.setdefault(pkg_key, []), (order_key, text))

    def apply_yank(self, ecosystem: str, package: str, order_key: tuple) -> None:
        self.yanked.setdefault((ecosystem, package), set()).add(order_key)

    def _open_exposure(
        self, deployment_id: str, advisory_id: str, ecosystem: str, package: str,
        order_key: tuple, text: str, opened_day: int, severity: int,
    ) -> None:
        self.exposures[(deployment_id, advisory_id)] = {
            "ecosystem": ecosystem,
            "package": package,
            "version_key": order_key,
            "version_text": text,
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
        self, advisory_id: str, ecosystem: str, package: str, ranges: list[dict],
        severity: int, likelihood: int, day: int,
    ) -> None:
        self.advisories[advisory_id] = {
            "advisory_id": advisory_id,
            "ecosystem": ecosystem,
            "package": package,
            "ranges": ranges,
            "severity": severity,
            "likelihood": likelihood,
            "published_day": day,
            "exploited_day": None,
        }
        pkg_key = (ecosystem, package)
        self.advisories_by_package.setdefault(pkg_key, []).append(advisory_id)
        for deployment_id, dep in self.deployments.items():
            entry = dep["packages"].get(pkg_key)
            if entry is None:
                continue
            order_key, text = entry
            if version_in_any_range_for(order_key, ranges) and (deployment_id, advisory_id) not in self.exposures:
                self._open_exposure(deployment_id, advisory_id, ecosystem, package, order_key, text, day, severity)

    def apply_exploited(self, advisory_id: str, day: int) -> None:
        self.advisories[advisory_id]["exploited_day"] = day

    def apply_scan(self, deployment_id: str, day: int, packages: list[tuple[str, str, tuple, str]]) -> None:
        dep = self.deployments[deployment_id]
        new_packages = {(eco, pkg): (key, text) for eco, pkg, key, text in packages}

        for aid in list(self.exposures_by_deployment.get(deployment_id, ())):
            adv = self.advisories[aid]
            pkg_key = (adv["ecosystem"], adv["package"])
            entry = new_packages.get(pkg_key)
            if entry is not None and version_in_any_range_for(entry[0], adv["ranges"]):
                exp = self.exposures[(deployment_id, aid)]
                exp["version_key"], exp["version_text"] = entry
            else:
                self._close_exposure(deployment_id, aid)

        dep["packages"] = new_packages
        dep["last_scan_day"] = day

        for (eco, pkg), (order_key, text) in new_packages.items():
            for aid in self.advisories_by_package.get((eco, pkg), []):
                if (deployment_id, aid) in self.exposures:
                    continue
                adv = self.advisories[aid]
                if version_in_any_range_for(order_key, adv["ranges"]):
                    self._open_exposure(deployment_id, aid, eco, pkg, order_key, text, day, adv["severity"])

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

    def apply_freeze(self, deployment_id: str, from_day: int, until_day: int) -> None:
        self.freezes.setdefault(deployment_id, []).append((from_day, until_day))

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
            "ecosystem": exp["ecosystem"],
            "package": exp["package"],
            "version": exp["version_text"],
            "opened_day": exp["opened_day"],
            "fix_by": exp["fix_by"],
            "exploited": adv["exploited_day"] is not None,
            "overdue": day > exp["fix_by"],
        }

    def sorted_open_exposures(self, deployment_ids: set[str] | None = None, ecosystem: str | None = None) -> list[tuple[str, str]]:
        if deployment_ids is None:
            candidates = self.exposures.items()
        else:
            candidates = (
                ((did, aid), self.exposures[(did, aid)])
                for did in deployment_ids
                for aid in self.exposures_by_deployment.get(did, ())
            )
        if ecosystem is not None:
            keys = [k for k, exp in candidates if exp["ecosystem"] == ecosystem]
        else:
            keys = [k for k, _ in candidates]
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
            {"ecosystem": eco, "package": pkg, "version": text}
            for (eco, pkg), (_key, text) in sorted(dep["packages"].items())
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
    # the planner "view" interface (agreed with frontend)
    # ------------------------------------------------------------------

    def open_exposures(self) -> list[dict]:
        rows = []
        for (did, aid), exp in self.exposures.items():
            adv = self.advisories[aid]
            rows.append({
                "deployment_id": did,
                "advisory_id": aid,
                "ecosystem": exp["ecosystem"],
                "package": exp["package"],
                "version": exp["version_text"],
                "opened_day": exp["opened_day"],
                "fix_by": exp["fix_by"],
                "exploited_day": adv["exploited_day"],
            })
        return rows

    def releases(self, ecosystem: str, package: str) -> list[str]:
        pkg_key = (ecosystem, package)
        gone = self.yanked.get(pkg_key, ())
        return [text for order_key, text in self.released_by_package.get(pkg_key, []) if order_key not in gone]

    def is_frozen(self, deployment_id: str, day: int) -> bool:
        return any(start <= day <= until for start, until in self.freezes.get(deployment_id, ()))

    def in_window(self, deployment_id: str, day: int) -> bool:
        dep = self.deployments[deployment_id]
        _crit, windows = self.criticality_windows_at(dep, day)
        return (day % 7) in windows

    def advisories_for(self, ecosystem: str, package: str) -> list[str]:
        return list(self.advisories_by_package.get((ecosystem, package), []))

    def ranges_contain(self, ecosystem: str, package: str, version: str, ranges: list[dict]) -> bool:
        del package  # ranges are already resolved to this ecosystem; package is informational
        order_key = parse_version_for(ecosystem, version)
        return version_in_any_range_for(order_key, ranges)

    # ------------------------------------------------------------------
    # reduced-state snapshot (reset / import / export / journal snapshot)
    # ------------------------------------------------------------------

    def to_reduced(self) -> dict:
        release_text = {
            (eco, pkg, key): text
            for (eco, pkg), entries in self.released_by_package.items()
            for key, text in entries
        }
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
                        {"ecosystem": eco, "package": pkg, "version": text}
                        for (eco, pkg), (_key, text) in sorted(dep["packages"].items())
                    ],
                    "last_scan_day": dep["last_scan_day"],
                }
                for did, dep in sorted(self.deployments.items())
            ],
            "releases": [
                {"ecosystem": eco, "package": pkg, "version": text, "day": self.release_days[(eco, pkg, key)]}
                for (eco, pkg), entries in sorted(self.released_by_package.items())
                for key, text in entries
            ],
            "yanked": [
                {"ecosystem": eco, "package": pkg, "version": release_text[(eco, pkg, key)]}
                for (eco, pkg), keys in sorted(self.yanked.items())
                for key in sorted(keys)
            ],
            "advisories": [
                {
                    "advisory_id": aid,
                    "ecosystem": adv["ecosystem"],
                    "package": adv["package"],
                    "ranges": [range_to_json(r) for r in adv["ranges"]],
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
                    "ecosystem": exp["ecosystem"],
                    "package": exp["package"],
                    "version": exp["version_text"],
                    "opened_day": exp["opened_day"],
                    "fix_by": exp["fix_by"],
                }
                for (did, aid), exp in sorted(self.exposures.items())
            ],
            "freezes": [
                {"deployment_id": did, "from": f, "until": u}
                for did in sorted(self.freezes)
                for f, u in self.freezes[did]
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
            packages = {}
            for p in d.get("packages", []):
                eco = p.get("ecosystem", "plain")
                key = parse_version_for(eco, p["version"])
                packages[(eco, p["package"])] = (key, p["version"])
            history = [(h[0], h[1], list(h[2])) for h in d.get("history", [])]
            self.deployments[d["deployment_id"]] = {
                "deployment_id": d["deployment_id"],
                "team_id": d["team_id"],
                "history": history,
                "packages": packages,
                "last_scan_day": d.get("last_scan_day"),
            }

        for r in data.get("releases", []):
            eco = r.get("ecosystem", "plain")
            key = parse_version_for(eco, r["version"])
            self.release_days[(eco, r["package"], key)] = r["day"]
            bisect.insort(self.released_by_package.setdefault((eco, r["package"]), []), (key, r["version"]))

        for y in data.get("yanked", []):
            eco = y.get("ecosystem", "plain")
            key = parse_version_for(eco, y["version"])
            self.yanked.setdefault((eco, y["package"]), set()).add(key)

        for a in data.get("advisories", []):
            eco = a.get("ecosystem", "plain")
            ranges = [
                {
                    "introduced_key": parse_version_for(eco, rg["introduced"]) if rg["introduced"] is not None else None,
                    "introduced_text": rg["introduced"],
                    "fixed_key": parse_version_for(eco, rg["fixed"]) if rg["fixed"] is not None else None,
                    "fixed_text": rg["fixed"],
                }
                for rg in a["ranges"]
            ]
            self.advisories[a["advisory_id"]] = {
                "advisory_id": a["advisory_id"],
                "ecosystem": eco,
                "package": a["package"],
                "ranges": ranges,
                "severity": a["severity"],
                "likelihood": a["likelihood"],
                "published_day": a["published_day"],
                "exploited_day": a["exploited_day"],
            }
            self.advisories_by_package.setdefault((eco, a["package"]), []).append(a["advisory_id"])

        for e in data.get("exposures", []):
            did, aid = e["deployment_id"], e["advisory_id"]
            eco = e.get("ecosystem", "plain")
            self.exposures[(did, aid)] = {
                "ecosystem": eco,
                "package": e["package"],
                "version_key": parse_version_for(eco, e["version"]),
                "version_text": e["version"],
                "opened_day": e["opened_day"],
                "fix_by": e["fix_by"],
            }
            self.exposures_by_deployment.setdefault(did, set()).add(aid)

        for f in data.get("freezes", []):
            self.freezes.setdefault(f["deployment_id"], []).append((f["from"], f["until"]))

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


# ----------------------------------------------------------------------
# import validation — both our own stage-2 documents and stage-1's
# ----------------------------------------------------------------------

def _check_str(v, where: str) -> None:
    if not isinstance(v, str):
        raise validation_failed(f"{where} must be a string")


def _check_int(v, where: str) -> None:
    if not isinstance(v, int) or isinstance(v, bool):
        raise validation_failed(f"{where} must be an integer")


def _check_ecosystem_field(obj: dict, where: str) -> str:
    eco = obj.get("ecosystem", "plain")
    if eco not in ECOSYSTEMS:
        raise validation_failed(f"{where}: unknown ecosystem")
    return eco


_STAGE2_TOP_KEYS = {
    "teams", "feed_token", "scanner_token", "ops_token", "all_tokens_ever", "deployments",
    "releases", "yanked", "advisories", "exposures", "freezes", "plans", "highest_day",
    "idempotency", "_format",
}


def _validate_stage2_document(data: dict) -> dict:
    extra = set(data.keys()) - _STAGE2_TOP_KEYS
    if extra:
        raise validation_failed("unknown field in import document")
    required = _STAGE2_TOP_KEYS - {"_format"}
    missing = required - set(data.keys())
    if missing:
        raise validation_failed("import document missing field")

    if not isinstance(data["teams"], list):
        raise validation_failed("teams must be a list")
    for t in data["teams"]:
        if not isinstance(t, dict) or set(t.keys()) != {"team_id", "token"}:
            raise validation_failed("malformed team in import document")
        _check_str(t["team_id"], "team_id")
        _check_str(t["token"], "token")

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
        _check_str(d["deployment_id"], "deployment_id")
        _check_str(d["team_id"], "team_id")
        if not isinstance(d["history"], list) or not d["history"]:
            raise validation_failed("deployment history must be a non-empty list")
        for h in d["history"]:
            if not isinstance(h, list) or len(h) != 3:
                raise validation_failed("malformed history entry")
            _check_int(h[0], "history.day")
            _check_int(h[1], "history.criticality")
            if not isinstance(h[2], list) or not all(isinstance(x, int) and not isinstance(x, bool) for x in h[2]):
                raise validation_failed("malformed history windows")
        if not isinstance(d["packages"], list):
            raise validation_failed("deployment packages must be a list")
        for p in d["packages"]:
            if not isinstance(p, dict) or set(p.keys()) - {"ecosystem", "package", "version"} or \
                    "package" not in p or "version" not in p:
                raise validation_failed("malformed package entry")
            _check_ecosystem_field(p, "package entry")
            _check_str(p["package"], "package")
            _check_str(p["version"], "version")
        if d["last_scan_day"] is not None:
            _check_int(d["last_scan_day"], "last_scan_day")

    if not isinstance(data["releases"], list):
        raise validation_failed("releases must be a list")
    for r in data["releases"]:
        if not isinstance(r, dict) or set(r.keys()) - {"ecosystem", "package", "version", "day"} or \
                not {"package", "version", "day"} <= set(r.keys()):
            raise validation_failed("malformed release in import document")
        _check_ecosystem_field(r, "release")
        _check_str(r["package"], "package")
        _check_str(r["version"], "version")
        _check_int(r["day"], "day")

    if not isinstance(data["yanked"], list):
        raise validation_failed("yanked must be a list")
    for y in data["yanked"]:
        if not isinstance(y, dict) or set(y.keys()) - {"ecosystem", "package", "version"} or \
                not {"package", "version"} <= set(y.keys()):
            raise validation_failed("malformed yank in import document")
        _check_ecosystem_field(y, "yank")
        _check_str(y["package"], "package")
        _check_str(y["version"], "version")

    if not isinstance(data["advisories"], list):
        raise validation_failed("advisories must be a list")
    for a in data["advisories"]:
        if not isinstance(a, dict) or set(a.keys()) - {
            "advisory_id", "ecosystem", "package", "ranges", "severity", "likelihood", "published_day", "exploited_day"
        } or not {"advisory_id", "package", "ranges", "severity", "likelihood", "published_day", "exploited_day"} <= set(a.keys()):
            raise validation_failed("malformed advisory in import document")
        _check_ecosystem_field(a, "advisory")
        _check_str(a["advisory_id"], "advisory_id")
        _check_str(a["package"], "package")
        if not isinstance(a["ranges"], list):
            raise validation_failed("ranges must be a list")
        for rg in a["ranges"]:
            if not isinstance(rg, dict) or set(rg.keys()) != {"introduced", "fixed"}:
                raise validation_failed("malformed range in import document")
            if rg["introduced"] is not None:
                _check_str(rg["introduced"], "introduced")
            if rg["fixed"] is not None:
                _check_str(rg["fixed"], "fixed")
        _check_int(a["severity"], "severity")
        _check_int(a["likelihood"], "likelihood")
        _check_int(a["published_day"], "published_day")
        if a["exploited_day"] is not None:
            _check_int(a["exploited_day"], "exploited_day")

    if not isinstance(data["exposures"], list):
        raise validation_failed("exposures must be a list")
    for e in data["exposures"]:
        if not isinstance(e, dict) or set(e.keys()) - {
            "deployment_id", "advisory_id", "ecosystem", "package", "version", "opened_day", "fix_by"
        } or not {"deployment_id", "advisory_id", "package", "version", "opened_day", "fix_by"} <= set(e.keys()):
            raise validation_failed("malformed exposure in import document")
        _check_ecosystem_field(e, "exposure")
        _check_str(e["deployment_id"], "deployment_id")
        _check_str(e["advisory_id"], "advisory_id")
        _check_str(e["package"], "package")
        _check_str(e["version"], "version")
        _check_int(e["opened_day"], "opened_day")
        _check_int(e["fix_by"], "fix_by")

    if not isinstance(data["freezes"], list):
        raise validation_failed("freezes must be a list")
    for f in data["freezes"]:
        if not isinstance(f, dict) or set(f.keys()) != {"deployment_id", "from", "until"}:
            raise validation_failed("malformed freeze in import document")
        _check_str(f["deployment_id"], "deployment_id")
        _check_int(f["from"], "from")
        _check_int(f["until"], "until")

    if not isinstance(data["plans"], list):
        raise validation_failed("plans must be a list")
    for p in data["plans"]:
        if not isinstance(p, dict) or set(p.keys()) != {"day", "slots", "upgrades"}:
            raise validation_failed("malformed plan in import document")
        _check_int(p["day"], "day")
        _check_int(p["slots"], "slots")
        if not isinstance(p["upgrades"], list):
            raise validation_failed("plan upgrades must be a list")
        for u in p["upgrades"]:
            if not isinstance(u, dict) or set(u.keys()) - {"deployment_id", "ecosystem", "package", "version"} or \
                    not {"deployment_id", "package", "version"} <= set(u.keys()):
                raise validation_failed("malformed upgrade in import document")
            _check_ecosystem_field(u, "upgrade")
            _check_str(u["deployment_id"], "deployment_id")
            _check_str(u["package"], "package")
            _check_str(u["version"], "version")

    _check_int(data["highest_day"], "highest_day")

    if not isinstance(data["idempotency"], list):
        raise validation_failed("idempotency must be a list")
    for e in data["idempotency"]:
        if not isinstance(e, dict) or set(e.keys()) != {"caller", "key", "path", "req_body", "status", "response_body"}:
            raise validation_failed("malformed idempotency entry")
        _check_str(e["caller"], "caller")
        _check_str(e["key"], "key")
        _check_str(e["path"], "path")
        _check_int(e["status"], "status")

    return data


_STAGE1_TOP_KEYS = {
    "teams", "feed_token", "scanner_token", "ops_token", "all_tokens_ever", "deployments",
    "releases", "advisories", "exposures", "plans", "highest_day", "idempotency", "_format",
}


def _validate_and_translate_stage1_document(data: dict) -> dict:
    """Strict structural validation of a stage-1 export, then translation into stage-2's
    reduced shape with every package in `plain`. Idempotency entries are copied verbatim —
    a repeat of a response stage-1 completed must be played back exactly as it was."""
    extra = set(data.keys()) - _STAGE1_TOP_KEYS
    if extra:
        raise validation_failed("unknown field in stage-1 import document")
    required = _STAGE1_TOP_KEYS - {"_format"}
    missing = required - set(data.keys())
    if missing:
        raise validation_failed("stage-1 import document missing field")

    if not isinstance(data["teams"], list):
        raise validation_failed("teams must be a list")
    for t in data["teams"]:
        if not isinstance(t, dict) or set(t.keys()) != {"team_id", "token"}:
            raise validation_failed("malformed team in import document")
        _check_str(t["team_id"], "team_id")
        _check_str(t["token"], "token")

    for field in ("feed_token", "scanner_token", "ops_token"):
        v = data[field]
        if v is not None and not isinstance(v, str):
            raise validation_failed(f"{field} must be a string or null")

    if not isinstance(data["all_tokens_ever"], list) or not all(isinstance(x, str) for x in data["all_tokens_ever"]):
        raise validation_failed("all_tokens_ever must be a list of strings")

    if not isinstance(data["deployments"], list):
        raise validation_failed("deployments must be a list")
    translated_deployments = []
    for d in data["deployments"]:
        if not isinstance(d, dict) or set(d.keys()) != {"deployment_id", "team_id", "history", "packages", "last_scan_day"}:
            raise validation_failed("malformed deployment in import document")
        _check_str(d["deployment_id"], "deployment_id")
        _check_str(d["team_id"], "team_id")
        if not isinstance(d["history"], list) or not d["history"]:
            raise validation_failed("deployment history must be a non-empty list")
        for h in d["history"]:
            if not isinstance(h, list) or len(h) != 3:
                raise validation_failed("malformed history entry")
            _check_int(h[0], "history.day")
            _check_int(h[1], "history.criticality")
            if not isinstance(h[2], list) or not all(isinstance(x, int) and not isinstance(x, bool) for x in h[2]):
                raise validation_failed("malformed history windows")
        if not isinstance(d["packages"], list):
            raise validation_failed("deployment packages must be a list")
        packages = []
        for p in d["packages"]:
            if not isinstance(p, dict) or set(p.keys()) != {"package", "version"}:
                raise validation_failed("malformed package entry")
            _check_str(p["package"], "package")
            _check_str(p["version"], "version")
            packages.append({"ecosystem": "plain", "package": p["package"], "version": p["version"]})
        if d["last_scan_day"] is not None:
            _check_int(d["last_scan_day"], "last_scan_day")
        translated_deployments.append({**d, "packages": packages})

    if not isinstance(data["releases"], list):
        raise validation_failed("releases must be a list")
    translated_releases = []
    for r in data["releases"]:
        if not isinstance(r, dict) or set(r.keys()) != {"package", "version", "day"}:
            raise validation_failed("malformed release in import document")
        _check_str(r["package"], "package")
        _check_str(r["version"], "version")
        _check_int(r["day"], "day")
        translated_releases.append({"ecosystem": "plain", **r})

    if not isinstance(data["advisories"], list):
        raise validation_failed("advisories must be a list")
    translated_advisories = []
    for a in data["advisories"]:
        if not isinstance(a, dict) or set(a.keys()) != {
            "advisory_id", "package", "ranges", "severity", "likelihood", "published_day", "exploited_day"
        }:
            raise validation_failed("malformed advisory in import document")
        _check_str(a["advisory_id"], "advisory_id")
        _check_str(a["package"], "package")
        if not isinstance(a["ranges"], list):
            raise validation_failed("ranges must be a list")
        for rg in a["ranges"]:
            if not isinstance(rg, dict) or set(rg.keys()) != {"introduced", "fixed"}:
                raise validation_failed("malformed range in import document")
            if rg["introduced"] is not None:
                _check_str(rg["introduced"], "introduced")
            if rg["fixed"] is not None:
                _check_str(rg["fixed"], "fixed")
        _check_int(a["severity"], "severity")
        _check_int(a["likelihood"], "likelihood")
        _check_int(a["published_day"], "published_day")
        if a["exploited_day"] is not None:
            _check_int(a["exploited_day"], "exploited_day")
        translated_advisories.append({"ecosystem": "plain", **a})

    if not isinstance(data["exposures"], list):
        raise validation_failed("exposures must be a list")
    translated_exposures = []
    for e in data["exposures"]:
        if not isinstance(e, dict) or set(e.keys()) != {
            "deployment_id", "advisory_id", "package", "version", "opened_day", "fix_by"
        }:
            raise validation_failed("malformed exposure in import document")
        _check_str(e["deployment_id"], "deployment_id")
        _check_str(e["advisory_id"], "advisory_id")
        _check_str(e["package"], "package")
        _check_str(e["version"], "version")
        _check_int(e["opened_day"], "opened_day")
        _check_int(e["fix_by"], "fix_by")
        translated_exposures.append({"ecosystem": "plain", **e})

    if not isinstance(data["plans"], list):
        raise validation_failed("plans must be a list")
    translated_plans = []
    for p in data["plans"]:
        if not isinstance(p, dict) or set(p.keys()) != {"day", "slots", "upgrades"}:
            raise validation_failed("malformed plan in import document")
        _check_int(p["day"], "day")
        _check_int(p["slots"], "slots")
        if not isinstance(p["upgrades"], list):
            raise validation_failed("plan upgrades must be a list")
        upgrades = []
        for u in p["upgrades"]:
            if not isinstance(u, dict) or set(u.keys()) != {"deployment_id", "package", "version"}:
                raise validation_failed("malformed upgrade in import document")
            _check_str(u["deployment_id"], "deployment_id")
            _check_str(u["package"], "package")
            _check_str(u["version"], "version")
            upgrades.append({"ecosystem": "plain", **u})
        translated_plans.append({**p, "upgrades": upgrades})

    _check_int(data["highest_day"], "highest_day")

    if not isinstance(data["idempotency"], list):
        raise validation_failed("idempotency must be a list")
    for e in data["idempotency"]:
        if not isinstance(e, dict) or set(e.keys()) != {"caller", "key", "path", "req_body", "status", "response_body"}:
            raise validation_failed("malformed idempotency entry")
        _check_str(e["caller"], "caller")
        _check_str(e["key"], "key")
        _check_str(e["path"], "path")
        _check_int(e["status"], "status")

    return {
        "teams": data["teams"],
        "feed_token": data["feed_token"],
        "scanner_token": data["scanner_token"],
        "ops_token": data["ops_token"],
        "all_tokens_ever": data["all_tokens_ever"],
        "deployments": translated_deployments,
        "releases": translated_releases,
        "yanked": [],
        "advisories": translated_advisories,
        "exposures": translated_exposures,
        "freezes": [],
        "plans": translated_plans,
        "highest_day": data["highest_day"],
        "idempotency": data["idempotency"],
    }


def validate_import_document(data: Any) -> dict:
    """Strict structural validation of a document claiming to be our own export, or an
    export the stage-1 service produced. Returns a stage-2-shaped reduced dict either way."""
    if not isinstance(data, dict):
        raise validation_failed("import document must be an object")
    fmt = data.get("_format")
    if fmt == STAGE1_FORMAT_MARKER:
        return _validate_and_translate_stage1_document(data)
    if fmt == FORMAT_MARKER:
        return _validate_stage2_document(data)
    raise validation_failed("not a recognised export document")
