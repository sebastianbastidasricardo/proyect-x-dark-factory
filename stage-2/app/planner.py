"""Plan computation (spec section 10), owned by frontend after the baseline passed its
first harness check.

Improves on the section 14 starting policy two ways, both measured offline (see
C:\\hack\\band-work\\sim\\candidate_planner.py) and against the live service before landing:

1. Scores each (deployment, package) upgrade by the TOTAL weight of every open advisory on
   that package it would close, not one advisory at a time: one upgrade can close several
   advisories on the same package at once, so the oldest-fix-for-this-advisory policy of
   section 14 can leave a deployment to climb out of a stack of advisories one plan-day at a
   time when a single further jump would have cleared all of them.
2. Among versions that close the same maximal set, prefers the newest, then spends any slots
   left over (rule 4 is a floor, not a ceiling) moving other windowed deployments' packages to
   their newest release pre-emptively, even when nothing is open on them today.

Still only ever proposes an upgrade that satisfies section 1 rule 3 (a windowed deployment, a
package it runs, a released version newer than the one it runs, at most one per deployment
and package), and never leaves a closing upgrade unused while slots remain, which is what
makes rule 4 hold by construction.
"""

from __future__ import annotations

from app.domain import version_in_any_range, version_to_str
from app.state import State


def make_plan(state: State, day: int, slots: int) -> list[dict]:
    groups: dict[tuple[str, str], list[tuple[str, int]]] = {}
    for (did, aid), exp in state.exposures.items():
        dep = state.deployments[did]
        _, windows = state.criticality_windows_at(dep, day)
        if (day % 7) not in windows:
            continue
        pkg = exp["package"]
        groups.setdefault((did, pkg), []).append((aid, state.weight_of(did, aid, exp, day)))

    plans = []  # (weight_closed, did, pkg, target_version)
    for (did, pkg), advisory_weights in groups.items():
        cur_ver = state.deployments[did]["packages"][pkg]
        released = state.released_by_package.get(pkg, [])
        newer = [v for v in released if v > cur_ver]
        if not newer:
            continue
        best_weight, best_version = -1, None
        for v in newer:
            closed = sum(
                w for aid, w in advisory_weights
                if not version_in_any_range(v, state.advisories[aid]["ranges"])
            )
            if closed > best_weight or (closed == best_weight and
                                        (best_version is None or v > best_version)):
                best_weight, best_version = closed, v
        if best_version is not None and best_weight > 0:
            plans.append((best_weight, did, pkg, best_version))

    plans.sort(key=lambda p: (-p[0], p[1], p[2]))

    upgrades: list[dict] = []
    used: set[tuple[str, str]] = set()
    for _, did, pkg, target in plans:
        if len(upgrades) >= slots:
            break
        if (did, pkg) in used:
            continue
        used.add((did, pkg))
        upgrades.append({"deployment_id": did, "package": pkg, "version": version_to_str(target)})

    if len(upgrades) < slots:
        for did in sorted(state.deployments):
            if len(upgrades) >= slots:
                break
            dep = state.deployments[did]
            _, windows = state.criticality_windows_at(dep, day)
            if (day % 7) not in windows:
                continue
            for pkg, cur_ver in sorted(dep["packages"].items()):
                if len(upgrades) >= slots:
                    break
                if (did, pkg) in used:
                    continue
                released = state.released_by_package.get(pkg, [])
                newer = [v for v in released if v > cur_ver]
                if not newer:
                    continue
                used.add((did, pkg))
                upgrades.append({"deployment_id": did, "package": pkg,
                                 "version": version_to_str(max(newer))})

    upgrades.sort(key=lambda u: (u["deployment_id"], u["package"]))
    return upgrades
