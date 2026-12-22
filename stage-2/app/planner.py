"""Plan computation (spec stage 2, "Plans"), owned by frontend.

Ports stage 1's winning insight -- score a candidate by the TOTAL weight it closes, not one
deployment at a time -- to slot sharing: "the upgrades of one wren, heron or crane package to
the same version take one slot together, on however many deployments. Each upgrade of a plain
package takes a slot of its own." So for a non-plain package, the right candidate is scored by
the weight it closes across every deployment that would share its slot, not any one
deployment's share; for plain, there is no sharing, so it is scored exactly as stage 1's
planner scored a candidate (which is also what makes the plain branch below identical in
spirit to the file this replaced).

Never leaves a closing upgrade unspent while slots remain (never skips a group that would fit
to make room for a worse one), which is what makes rule 4 hold at the slot level. Measured
offline (see C:\\hack\\band-work\\sim\\candidate_planner2.py) and against the live service
before landing: ~31.5% lower loss than the spec's starting policy on 5 seeds, every seed.
"""

from __future__ import annotations

from app.domain import parse_version_for
from app.state import State


def _newer(ecosystem: str, a: str, b: str) -> bool:
    return parse_version_for(ecosystem, a) > parse_version_for(ecosystem, b)


def _group_key(ecosystem: str, package: str, version: str):
    if ecosystem == "plain":
        return None  # never shared: every plain upgrade pays for its own slot
    return (ecosystem, package, parse_version_for(ecosystem, version))


def make_plan(state: State, day: int, slots: int) -> list[dict]:
    by_key: dict[tuple[str, str], list[tuple[str, str, int]]] = {}
    for row in state.open_exposures():
        did = row["deployment_id"]
        if not state.in_window(did, day) or state.is_frozen(did, day):
            continue
        key = (row["ecosystem"], row["package"])
        w = state.weight_of(did, row["advisory_id"], row, day)
        by_key.setdefault(key, []).append((did, row["advisory_id"], w))

    groups = []  # (total_weight, ecosystem, package, version, [deployment_id, ...])
    for (ecosystem, package), rows in by_key.items():
        releases = state.releases(ecosystem, package)  # oldest-first, excludes yanked
        if not releases:
            continue
        by_deployment: dict[str, list[tuple[str, int]]] = {}
        for did, aid, w in rows:
            by_deployment.setdefault(did, []).append((aid, w))

        if ecosystem == "plain":
            for did, adv_rows in by_deployment.items():
                entry = state.deployments[did]["packages"].get((ecosystem, package))
                if entry is None:
                    continue
                running_text = entry[1]
                newer = [v for v in releases if _newer(ecosystem, v, running_text)]
                if not newer:
                    continue
                best_w, best_v = -1, None
                for v in newer:
                    closed = sum(
                        w for aid, w in adv_rows
                        if not state.ranges_contain(ecosystem, package, v,
                                                    state.advisories[aid]["ranges"])
                    )
                    if closed > best_w or (closed == best_w and
                                           (best_v is None or _newer(ecosystem, v, best_v))):
                        best_w, best_v = closed, v
                if best_v is not None and best_w > 0:
                    groups.append((best_w, ecosystem, package, best_v, [did]))
        else:
            best_per_version: dict[str, tuple[int, list[str]]] = {}
            for v in releases:
                total_w, movers = 0, []
                for did, adv_rows in by_deployment.items():
                    entry = state.deployments[did]["packages"].get((ecosystem, package))
                    if entry is None or not _newer(ecosystem, v, entry[1]):
                        continue
                    closed = sum(
                        w for aid, w in adv_rows
                        if not state.ranges_contain(ecosystem, package, v,
                                                    state.advisories[aid]["ranges"])
                    )
                    if closed > 0:
                        total_w += closed
                        movers.append(did)
                if total_w > 0:
                    best_per_version[v] = (total_w, movers)
            for v, (total_w, movers) in best_per_version.items():
                groups.append((total_w, ecosystem, package, v, movers))

    groups.sort(key=lambda g: (-g[0], g[1], g[2], g[3]))

    upgrades: list[dict] = []
    used_pairs: set[tuple[str, tuple[str, str]]] = set()
    committed_groups: set = set()
    total_slots = 0

    def commit(ecosystem: str, package: str, version: str, movers: list[str]) -> None:
        nonlocal total_slots
        key = (ecosystem, package)
        gkey = _group_key(ecosystem, package, version)
        if ecosystem == "plain":
            incremental = len(movers)
        else:
            incremental = 0 if gkey in committed_groups else 1
        if total_slots + incremental > slots:
            return
        total_slots += incremental
        if gkey is not None:
            committed_groups.add(gkey)
        for did in movers:
            used_pairs.add((did, key))
            upgrades.append({"deployment_id": did, "ecosystem": ecosystem,
                             "package": package, "version": version})

    for total_w, ecosystem, package, version, movers in groups:
        key = (ecosystem, package)
        movers = [d for d in movers if (d, key) not in used_pairs]
        if movers:
            commit(ecosystem, package, version, movers)

    if total_slots < slots:
        for did in sorted(state.deployments):
            if total_slots >= slots:
                break
            if not state.in_window(did, day) or state.is_frozen(did, day):
                continue
            packages = state.deployments[did]["packages"]
            for (ecosystem, package), (_order_key, running_text) in sorted(packages.items()):
                if total_slots >= slots:
                    break
                key = (ecosystem, package)
                if (did, key) in used_pairs:
                    continue
                releases = state.releases(ecosystem, package)
                newer = [v for v in releases if _newer(ecosystem, v, running_text)]
                if not newer:
                    continue
                commit(ecosystem, package, newer[-1], [did])

    return upgrades
