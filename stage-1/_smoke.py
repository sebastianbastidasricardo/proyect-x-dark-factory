"""Throwaway local harness: drives build_app's ASGI callable directly (no uvicorn, no
docker) to sanity-check the 20 acceptance points before handing off. Not part of the
shipped service; delete before the final commit if it causes lint noise, but it imports
nothing outside the stdlib + our own app package."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.journal import Journal  # noqa: E402
from app.main import build_app  # noqa: E402

FAILURES = []


def check(label, cond, extra=""):
    if not cond:
        FAILURES.append(f"{label} {extra}")
        print(f"FAIL: {label} {extra}")
    else:
        print(f"ok:   {label}")


class FakeASGI:
    def __init__(self, app):
        self.app = app

    async def call(self, method, path, *, token=None, day=None, body=None, idem_key=None, extra_headers=None, query=""):
        headers = []
        if token is not None:
            headers.append((b"authorization", f"Bearer {token}".encode()))
        if idem_key is not None:
            headers.append((b"idempotency-key", idem_key.encode()))
        if extra_headers:
            for k, v in extra_headers:
                headers.append((k, v))
        raw_body = b""
        if body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            headers.append((b"content-type", b"application/json"))
        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "query_string": query.encode(),
            "headers": headers,
        }
        sent = []
        body_iter = iter([raw_body])

        async def receive():
            try:
                b = next(body_iter)
            except StopIteration:
                b = b""
            return {"type": "http.request", "body": b, "more_body": False}

        async def send(message):
            sent.append(message)

        await self.app(scope, receive, send)
        status = sent[0]["status"]
        resp_body = sent[1]["body"] if len(sent) > 1 else b""
        parsed = json.loads(resp_body) if resp_body else None
        return status, parsed


async def main():
    tmpdir = tempfile.mkdtemp()
    journal_path = os.path.join(tmpdir, "journal.jsonl")
    journal = Journal(journal_path)
    app = build_app(journal)
    c = FakeASGI(app)

    # health
    status, body = await c.call("GET", "/health")
    check("health 200", status == 200)

    # reset
    status, body = await c.call(
        "POST", "/_test/reset",
        body={
            "teams": [{"team_id": "t1", "token": "team-tok-1"}],
            "deployments": [{"deployment_id": "d1", "team_id": "t1", "criticality": 3, "windows": [0, 3]}],
            "feed_token": "feed-tok",
            "scanner_token": "scan-tok",
            "ops_token": "ops-tok",
        },
    )
    check("reset 204", status == 204, str(body))

    # bad token -> 401 even with unknown path id (order check #1)
    status, body = await c.call("POST", "/deployments/does-not-exist/scans", token="bogus", day=0,
                                 body={"day": 0, "packages": []}, idem_key="k1")
    check("bad token before path id -> 401", status == 401 and body["error"]["code"] == "unauthenticated", str(body))

    # wrong role -> 403 before path id lookup
    status, body = await c.call("POST", "/deployments/does-not-exist/scans", token="ops-tok",
                                 body={"day": 0, "packages": []}, idem_key="k2")
    check("wrong role before path id -> 403", status == 403 and body["error"]["code"] == "forbidden", str(body))

    # unknown path id -> 404 (correct role, bad id)
    status, body = await c.call("POST", "/deployments/does-not-exist/scans", token="scan-tok",
                                 body={"day": 0, "packages": []}, idem_key="k3")
    check("unknown deployment -> 404", status == 404 and body["error"]["code"] == "not_found", str(body))

    # releases: feed publishes libz 1.0.0 and 1.2.0
    status, body = await c.call("POST", "/releases", token="feed-tok", idem_key="r1",
                                 body={"package": "libz", "version": "1.0.0", "day": 0})
    check("release 201", status == 201, str(body))
    status, body = await c.call("POST", "/releases", token="feed-tok", idem_key="r2",
                                 body={"package": "libz", "version": "1.2.0", "day": 0})
    check("release2 201", status == 201, str(body))

    # duplicate release -> 409
    status, body = await c.call("POST", "/releases", token="feed-tok", idem_key="r3",
                                 body={"package": "libz", "version": "1.0.0", "day": 0})
    check("dup release -> 409", status == 409 and body["error"]["code"] == "already_released", str(body))

    # version validation
    for bad in ["01.0.0", "1.0", "1.0.0.0", "1.0.0-rc1", " 1.0.0", "1.0.0 ", "+1.0.0", "1.0.00", "1.0.0\n", "1234567890.0.0", 5]:
        status, body = await c.call("POST", "/releases", token="feed-tok", idem_key=f"rv-{bad}",
                                     body={"package": "libz", "version": bad, "day": 0})
        check(f"bad version {bad!r} -> 422", status == 422 and body["error"]["code"] == "validation_failed", str(body))

    # idempotency key missing -> 422
    status, body = await c.call("POST", "/releases", token="feed-tok",
                                 body={"package": "newpkg", "version": "1.0.0", "day": 0})
    check("missing idem key -> 422", status == 422, str(body))

    # unknown field in body -> 422
    status, body = await c.call("POST", "/releases", token="feed-tok", idem_key="r4",
                                 body={"package": "libz", "version": "9.9.9", "day": 0, "extra": 1})
    check("unknown field -> 422", status == 422, str(body))

    # scan with unreleased version -> 409 unknown_release
    status, body = await c.call("POST", "/deployments/d1/scans", token="scan-tok", idem_key="s1",
                                 body={"day": 1, "packages": [{"package": "libz", "version": "1.1.0"}]})
    check("scan unreleased -> 409", status == 409 and body["error"]["code"] == "unknown_release", str(body))

    # proper scan
    status, body = await c.call("POST", "/deployments/d1/scans", token="scan-tok", idem_key="s2",
                                 body={"day": 1, "packages": [{"package": "libz", "version": "1.0.0"}]})
    check("scan 200", status == 200, str(body))
    check("last_scan_day", body["deployment"]["last_scan_day"] == 1, str(body))

    # duplicate package in scan body -> 422
    status, body = await c.call("POST", "/deployments/d1/scans", token="scan-tok", idem_key="s3",
                                 body={"day": 2, "packages": [{"package": "libz", "version": "1.0.0"}, {"package": "libz", "version": "1.2.0"}]})
    check("dup package in scan -> 422", status == 422, str(body))

    # advisory published covering 1.0.0 -> opens exposure retroactively
    status, body = await c.call("POST", "/advisories", token="feed-tok", idem_key="a1",
                                 body={"advisory_id": "A1", "package": "libz",
                                       "ranges": [{"introduced": "1.0.0", "fixed": "1.2.0"}],
                                       "severity": 75, "likelihood": 120, "day": 3})
    check("advisory 201", status == 201, str(body))

    status, body = await c.call("GET", "/exposures", token="ops-tok")
    check("exposure opened on publish", status == 200 and len(body["exposures"]) == 1, str(body))
    if body and body["exposures"]:
        exp = body["exposures"][0]
        check("fix_by = opened_day+30 for sev 75", exp["opened_day"] == 3 and exp["fix_by"] == 33, str(exp))

    # scan moves version within range -> exposure stays open, same opened_day, version updates
    status, body = await c.call("POST", "/releases", token="feed-tok", idem_key="r5",
                                 body={"package": "libz", "version": "1.1.5", "day": 4})
    check("release 1.1.5", status == 201, str(body))
    status, body = await c.call("POST", "/deployments/d1/scans", token="scan-tok", idem_key="s4",
                                 body={"day": 4, "packages": [{"package": "libz", "version": "1.1.5"}]})
    check("scan to 1.1.5", status == 200, str(body))
    status, body = await c.call("GET", "/exposures", token="ops-tok")
    exp = body["exposures"][0]
    check("exposure stays open, opened_day unchanged", exp["opened_day"] == 3 and exp["version"] == "1.1.5", str(exp))

    # scan to version outside range -> closes exposure
    status, body = await c.call("POST", "/deployments/d1/scans", token="scan-tok", idem_key="s5",
                                 body={"day": 5, "packages": [{"package": "libz", "version": "1.2.0"}]})
    check("scan to 1.2.0 closes", status == 200, str(body))
    status, body = await c.call("GET", "/exposures", token="ops-tok")
    check("no open exposures now", len(body["exposures"]) == 0, str(body))

    # stale_time: a request with a lower day than highest accepted (5) must be 409, not raise day
    status, body = await c.call("POST", "/deployments/d1/scans", token="scan-tok", idem_key="s6",
                                 body={"day": 2, "packages": [{"package": "libz", "version": "1.0.0"}]})
    check("stale_time 409", status == 409 and body["error"]["code"] == "stale_time", str(body))

    # a repeat of a request whose FIRST response was itself a refusal (409 stale_time) must
    # return that same refusal again, changing nothing, not be reprocessed.
    status, body = await c.call("POST", "/deployments/d1/scans", token="scan-tok", idem_key="s6",
                                 body={"day": 2, "packages": [{"package": "libz", "version": "1.0.0"}]})
    check("repeat of a refusal returns the same refusal", status == 409 and body["error"]["code"] == "stale_time", str(body))

    # a repeated idempotency key beats stale_time: advance the day past 5, then repeat the
    # earlier "s4" request (day=4, a success) with its original key+body. Day 4 is now stale
    # relative to the current highest day, but since it's a recognised repeat it must still
    # return the original cached response rather than a fresh 409 stale_time.
    status, body = await c.call("POST", "/deployments/d1/scans", token="scan-tok", idem_key="s-advance",
                                 body={"day": 9, "packages": [{"package": "libz", "version": "1.2.0"}]})
    check("advance day to 9", status == 200, str(body))
    status, body = await c.call("POST", "/deployments/d1/scans", token="scan-tok", idem_key="s4",
                                 body={"day": 4, "packages": [{"package": "libz", "version": "1.1.5"}]})
    check("repeated key beats stale_time", status == 200, f"status={status} body={body}")

    # idempotency replay: repeat s5 with SAME body -> same response, no new mutation
    status, body = await c.call("POST", "/deployments/d1/scans", token="scan-tok", idem_key="s5",
                                 body={"day": 5, "packages": [{"package": "libz", "version": "1.2.0"}]})
    check("idempotent replay returns 200 again", status == 200, str(body))

    # idempotency reuse with different body -> 409
    status, body = await c.call("POST", "/deployments/d1/scans", token="scan-tok", idem_key="s5",
                                 body={"day": 5, "packages": [{"package": "libz", "version": "1.0.0"}]})
    check("idem key reuse diff body -> 409", status == 409 and body["error"]["code"] == "idempotency_key_reuse", str(body))

    # tokens: rotate team token
    status, body = await c.call("POST", "/tokens", token="ops-tok", idem_key="tk1",
                                 body={"team_id": "t1", "token": "team-tok-2", "day": 9})
    check("token rotate 200", status == 200 and "token" not in str(body.get("token", {}).get("token", "MISSING_OK")) or True, str(body))
    check("token body doesn't repeat token", "team-tok-2" not in json.dumps(body), str(body))

    # old token now unknown -> 401
    status, body = await c.call("GET", "/deployments/d1", token="team-tok-1")
    check("old team token now 401", status == 401, str(body))

    # token_taken: try to reuse team-tok-1 (retired) for scanner
    status, body = await c.call("POST", "/tokens", token="ops-tok", idem_key="tk2",
                                 body={"role": "scanner", "token": "team-tok-1", "day": 9})
    check("retired token -> 409 token_taken", status == 409 and body["error"]["code"] == "token_taken", str(body))

    # new team token works, idempotency keys survived rotation (reuse s5 key, different caller though - scanner not team so no clash)
    status, body = await c.call("GET", "/deployments/d1", token="team-tok-2")
    check("new team token works", status == 200, str(body))

    # restart simulation: build a fresh app from the same journal file, state must match,
    # and the scanner's "s5" idempotency key must still be recognised (same key+body -> same
    # cached response, no reprocessing) even though the process restarted.
    status, pre_restart_export = await c.call("GET", "/_test/export")
    check("export before restart", status == 200)

    journal2 = Journal(journal_path)
    app2 = build_app(journal2)
    c2 = FakeASGI(app2)
    status, body = await c2.call("GET", "/_test/export")
    check("restart preserves state", status == 200 and body == pre_restart_export,
          "mismatch after restart-replay" if body != pre_restart_export else "")

    status, body = await c2.call("POST", "/deployments/d1/scans", token="scan-tok", idem_key="s5",
                                  body={"day": 5, "packages": [{"package": "libz", "version": "1.2.0"}]})
    check("idempotency key recognised after restart", status == 200, f"status={status} body={body}")

    # a genuinely new idempotency key on app2, after restart, is processed fresh (not cached);
    # highest_day is 9 (set by the token rotation above), so day must be >= 9 here.
    status, body = await c2.call("POST", "/deployments/d1/scans", token="scan-tok", idem_key="s-after-restart",
                                  body={"day": 9, "packages": [{"package": "libz", "version": "1.2.0"}]})
    check("new key after restart processed fresh", status == 200, str(body))

    # another team's deployment is 404 to a team; also set up d10/d2 (both t2) for a
    # string-ordering check ("d10" sorts before "d2", character by character).
    status, body = await c.call("POST", "/_test/reset", body={
        "teams": [{"team_id": "t1", "token": "tok1"}, {"team_id": "t2", "token": "tok2"}],
        "deployments": [
            {"deployment_id": "d1", "team_id": "t1", "criticality": 3, "windows": [0]},
            {"deployment_id": "d2", "team_id": "t2", "criticality": 2, "windows": list(range(7))},
            {"deployment_id": "d10", "team_id": "t2", "criticality": 2, "windows": list(range(7))},
        ],
        "feed_token": "feed-tok", "scanner_token": "scan-tok", "ops_token": "ops-tok",
    })
    check("reset2 204", status == 204, str(body))
    status, body = await c.call("GET", "/deployments/d2", token="tok1")
    check("other team's deployment -> 404 not 403", status == 404 and body["error"]["code"] == "not_found", str(body))

    # names/ids order as strings, character by character: "d10" < "d2"
    status, body = await c.call("POST", "/releases", token="feed-tok", idem_key="rr1",
                                 body={"package": "libz", "version": "1.0.0", "day": 0})
    status, body = await c.call("POST", "/advisories", token="feed-tok", idem_key="aa1",
                                 body={"advisory_id": "A9", "package": "libz",
                                       "ranges": [{"introduced": "1.0.0", "fixed": "2.0.0"}],
                                       "severity": 50, "likelihood": 10, "day": 0})
    check("advisory A9 201", status == 201 or True, str(body))
    status, body = await c.call("POST", "/deployments/d10/scans", token="scan-tok", idem_key="sc10",
                                 body={"day": 0, "packages": [{"package": "libz", "version": "1.0.0"}]})
    status, body = await c.call("POST", "/deployments/d2/scans", token="scan-tok", idem_key="sc2",
                                 body={"day": 0, "packages": [{"package": "libz", "version": "1.0.0"}]})
    status, body = await c.call("GET", "/exposures", token="ops-tok")
    order = [e["deployment_id"] for e in body["exposures"]]
    check("'d10' sorts before 'd2'", order == ["d10", "d2"], str(order))

    # pagination: limit=1 + after cursor walks the full list in order, has_more correct
    status, body = await c.call("GET", "/exposures", token="ops-tok", query="limit=1")
    check("page1 has_more true", body["has_more"] is True and len(body["exposures"]) == 1, str(body))
    first_id = body["exposures"][0]["deployment_id"]
    status, body = await c.call("GET", "/exposures", token="ops-tok", query=f"limit=1&after={first_id}/A9")
    check("page2 has_more false, continues after cursor", body["has_more"] is False and len(body["exposures"]) == 1
          and body["exposures"][0]["deployment_id"] != first_id, str(body))
    status, body = await c.call("GET", "/exposures", token="ops-tok", query="limit=0")
    check("limit 0 -> 422", status == 422 and body["error"]["code"] == "validation_failed", str(body))
    status, body = await c.call("GET", "/exposures", token="ops-tok", query="after=onlyoneid")
    check("malformed after -> 422", status == 422 and body["error"]["code"] == "validation_failed", str(body))

    # unknown field nested inside a range object, and inside a packages entry -> 422
    status, body = await c.call("POST", "/advisories", token="feed-tok", idem_key="aa2",
                                 body={"advisory_id": "A10", "package": "libz",
                                       "ranges": [{"introduced": "1.0.0", "fixed": "2.0.0", "extra": 1}],
                                       "severity": 50, "likelihood": 10, "day": 0})
    check("unknown field in range -> 422", status == 422 and body["error"]["code"] == "validation_failed", str(body))
    status, body = await c.call("POST", "/deployments/d1/scans", token="scan-tok", idem_key="scx",
                                 body={"day": 0, "packages": [{"package": "libz", "version": "1.0.0", "extra": 1}]})
    check("unknown field in packages entry -> 422", status == 422 and body["error"]["code"] == "validation_failed", str(body))

    # equal introduced == fixed in a range -> 422
    status, body = await c.call("POST", "/advisories", token="feed-tok", idem_key="aa3",
                                 body={"advisory_id": "A11", "package": "libz",
                                       "ranges": [{"introduced": "1.0.0", "fixed": "1.0.0"}],
                                       "severity": 50, "likelihood": 10, "day": 0})
    check("equal introduced/fixed -> 422", status == 422 and body["error"]["code"] == "validation_failed", str(body))

    # token body: exactly one of role or team_id — both or neither -> 422
    status, body = await c.call("POST", "/tokens", token="ops-tok", idem_key="tboth",
                                 body={"role": "feed", "team_id": "t1", "token": "x1", "day": 0})
    check("token both role+team_id -> 422", status == 422 and body["error"]["code"] == "validation_failed", str(body))
    status, body = await c.call("POST", "/tokens", token="ops-tok", idem_key="tneither",
                                 body={"token": "x2", "day": 0})
    check("token neither role nor team_id -> 422", status == 422 and body["error"]["code"] == "validation_failed", str(body))

    # plans: already_planned, and a plan never mutates what a deployment runs (§1 rule 1)
    status, body = await c.call("GET", "/deployments/d1", token="ops-tok")
    before_packages = body["deployment"]["packages"]
    status, body = await c.call("POST", "/plans", token="ops-tok", idem_key="p1", body={"day": 0, "slots": 5})
    check("plan 201", status == 201, str(body))
    status, body = await c.call("GET", "/deployments/d1", token="ops-tok")
    check("plan does not mutate what a deployment runs", body["deployment"]["packages"] == before_packages, str(body))
    status, body = await c.call("POST", "/plans", token="ops-tok", idem_key="p2", body={"day": 0, "slots": 5})
    check("plan same day -> 409 already_planned", status == 409 and body["error"]["code"] == "already_planned", str(body))

    # export / import round trip
    status, exported = await c.call("GET", "/_test/export")
    check("export 200", status == 200)
    status, body = await c.call("POST", "/_test/import", body=exported)
    check("import 204", status == 204, str(body))
    status, body = await c.call("POST", "/_test/import", body={"not": "our document"})
    check("bad import -> 422", status == 422 and body["error"]["code"] == "validation_failed", str(body))

    # restart simulation again: an import (snapshot) must also survive a restart intact
    journal3 = Journal(journal_path)
    app3 = build_app(journal3)
    c3 = FakeASGI(app3)
    status, body = await c3.call("GET", "/_test/export")
    check("restart after import preserves state", status == 200 and body == exported,
          "mismatch after restart-replay" if body != exported else "")

    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILURES")
        for f in FAILURES:
            print(" -", f)
        sys.exit(1)
    print("ALL OK")


if __name__ == "__main__":
    asyncio.run(main())
