"""Baseline plan computation: the starting policy of spec section 14.

Frontend may replace ``make_plan`` with a better policy later; this one only has to satisfy
section 1 rules 3 and 4, which it does by construction (it only ever proposes upgrades that
close an open exposure, so it never stops early while one remains available, and every
upgrade it proposes is to a released version newer than the one the deployment runs, on a
deployment whose windows include the day, at most one per deployment and package).
"""

from __future__ import annotations

from app.domain import version_in_any_range, version_to_str
from app.state import State


def make_plan(state: State, day: int, slots: int) -> list[dict]:
    candidates = []
    for (did, aid), exp in state.exposures.items():
        dep = state.deployments[did]
        crit, windows = state.criticality_windows_at(dep, day)
        if (day % 7) not in windows:
            continue
        pkg = exp["package"]
        cur_ver = exp["version"]
        released = state.released_by_package.get(pkg, [])
        newer = [v for v in released if v > cur_ver]
        if not newer:
            continue
        adv = state.advisories[aid]
        closing = [v for v in newer if not version_in_any_range(v, adv["ranges"])]
        if not closing:
            continue
        w = state.weight_of(did, aid, exp, day)
        candidates.append((w, did, aid, pkg, min(closing)))

    candidates.sort(key=lambda c: (-c[0], c[1], c[2]))

    upgrades = []
    used: set[tuple[str, str]] = set()
    for w, did, aid, pkg, target in candidates:
        if len(upgrades) >= slots:
            break
        if (did, pkg) in used:
            continue
        used.add((did, pkg))
        upgrades.append({"deployment_id": did, "package": pkg, "version": version_to_str(target)})

    upgrades.sort(key=lambda u: (u["deployment_id"], u["package"]))
    return upgrades
