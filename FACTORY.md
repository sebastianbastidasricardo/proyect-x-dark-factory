# The factory

A four-seat software factory in Band Desktop. One human task per stage goes in; a complete,
buildable stage folder, independently checked, comes out. Nothing in this document is
specific to the problem the factory was pointed at — the same seats and the same flow would
build a different service from a different specification.

## The seats

| Seat | Mandate | Owns | Never does |
|---|---|---|---|
| **Coordinator** | `mandates/coordinator.md` | The plan, the split into work items, the handoffs, the phase gate, the final report | Writes product code, or commits another seat's work |
| **Builder** | `mandates/builder.md` | Server-side implementation of its work items | Edits a file another seat owns, or accepts its own work |
| **Frontend** | `mandates/frontend.md` | User-facing surfaces, packaging and browser-level verification | Edits a file another seat owns |
| **Reviewer** | `mandates/reviewer.md` | The independent gate: runs the checks, accepts or rejects a named revision with evidence | Writes product code |

Each mandate names the harness, model and effort that seat actually runs. Seats share a
harness (Claude Code) and differ in model where the work differs in kind: the two seats
that reason about a whole specification at once run the larger model, the two that implement
against a bounded brief run the faster one.

## The flow

1. **One task in.** The human posts the stage's task once. The run is unattended from there:
   no approvals, no steering, no hints. Ambiguity is resolved from the specification or
   inside the band, and every assumption is recorded in the room.
2. **The coordinator reads only the current stage's requirements** and splits them into work
   items. Each item names an owner, the acceptance criteria *quoted from the requirements*,
   and the check that proves it.
3. **Handoffs are self-contained.** A work item carries the whole task and the complete
   requirement text as an attached room file, so a seat can start cold without reading the
   room's history. No handoff says "see above".
4. **Files have single owners.** Exactly one seat may edit a file at a time, and a seat that
   needs another seat's file asks in Chat instead of editing it. This is what lets three
   seats work the same stage in parallel without stepping on each other, and it is why
   interfaces between their files are written down in the handoff before anyone starts.
5. **Review runs beside the build, not after it.** The reviewer reads committed source
   against the requirements while a check is still running, so defects are filed before the
   build finishes.
6. **A stage closes only on a passing, independent check of a named committed revision**, run
   by the reviewer in the isolated mode the event specifies. The coordinator then lists every
   requirement in the document and marks each covered, with evidence — the requirements no
   shipped check exercises get explicit attention, because that is where hidden tests fail.
7. **The next stage starts from a copy.** The accepted folder is copied to the next stage's
   folder and extended there. An accepted stage is never touched again.

## Design choices, and what they cost

- **A separate reviewer seat that writes no product code.** It costs a seat's worth of model
  spend that produces no lines of source. It buys the only verdict in the factory that was
  not produced by the seat with an interest in the answer, and it is the reason a stage is
  never declared done on its author's say-so.
- **Handoffs that carry the full requirement text.** They are long, and long briefs cost
  tokens. They buy restartability: a seat that loses its context, or a seat added late, can
  pick up a work item from the item alone.
- **Single-owner files.** The cost is up-front interface design by the coordinator and some
  waiting when an interface has to change. It buys real parallelism — three seats on one
  stage — instead of serialized edits to one file.
- **Decisions made by the coordinator, not asked of the human.** Stack, storage and
  durability strategy were fixed in the kickoff handoff. The cost is that a wrong decision
  is expensive to unwind mid-stage. It buys an unattended run: the band never blocks on a
  reply that is not coming.
- **Quoting acceptance criteria instead of pointing at them.** Verbose, and it buys the one
  thing that decides this kind of event: code written to the specification rather than to
  the sample checks that ship with it.

## How bad work is caught, and recovered from

- **The reviewer rejects a named revision, not an idea.** A rejection carries the request
  sent, the behaviour expected, the behaviour observed, and the seat that owns the file.
  The fix goes back to that owner; the reviewer never fixes it, so the gate stays
  independent.
- **Every check is reproducible.** Each run keeps its own output folder and names the commit
  it tested, so a disputed result is settled by re-running a named revision rather than by
  argument.
- **Requirement coverage is enumerated before a stage closes**, clause by clause, with the
  probe that proved each one. A clause with no probe is treated as a defect, not as an
  omission.
- **A blocked stage is recorded, not retried forever.** If the band cannot proceed, the
  blocker and its evidence become that stage's outcome and the factory moves on. A finished
  earlier stage is worth more than an unfinished later one.
- **Only a stage that builds and serves from a clean container is kept.** A stage folder that
  does not start is removed rather than submitted, because a folder that fails to start costs
  that stage and every stage above it.

## Cost and time

Token spend per model is in `usage.json` at the repository root, generated from the seats'
own harness logs. It counts every session that worked in the band's workspace, including
sessions from factory development earlier the same day, not only the judged run.

Wall-clock per stage, from the human's task to the reviewer's acceptance:

| Stage | Task dispatched | Accepted | Elapsed | Accepted revision |
|---|---|---|---|---|
| 1 | 20:41 UTC | 21:36 UTC | 55 min | `3d05c27`, tagged `stage-1-accepted` |

## What the factory caught

The clearest case in this run, and the reason the reviewer seat pays for itself:

Stage 1's service passed all eight shipped sample checks, in isolated mode, on a named
revision. The reviewer rejected it anyway. Its own concurrency probe put 50 state-changing
requests in flight against the real container and found that **4 of them were never answered
at all**, with a slowest request of 28.95 s against a 1 s budget. It then located the cause
rather than reporting the symptom: in the durability journal's group commit, the re-kick path
returned while the fsync task was not yet `done()` — and inside that task's own `finally` it
never would be — so any writer that joined the batch after the swap was never fsynced and
never woken. It shipped a deterministic reproduction with the finding.

The owning seat fixed it, the reviewer re-ran the **whole** battery rather than the one
failing probe (the journal sits under every state-changing request, so a targeted re-check
would have proved nothing), and the stage was accepted on the next revision: 726 independent
checks, none failed.

Two smaller catches the same day: a `RUN.md` whose documented restart sequence could not work,
because `docker run --rm` removes the container that the `docker kill` + `docker start`
sequence then has nothing to start; and a dev-only test harness committed inside the delivered
stage folder, where it would have been read as code written to the shipped checks and copied
forward into every later stage.

## What the factory got wrong

Recorded because a factory that only lists its catches is not describing itself honestly.

Four planner designs were proposed across three seats, each argued from the specification.
**Exactly one survived measurement.** Window-scarcity weighting came back 12.9% worse.
An overdue-cliff forecast was 2.5% better in aggregate but won on only three of five
quarters — noise. A "strictly dominant" correctness fix to pre-emptive upgrades, which the
coordinator argued could not possibly lose, came back 0.019% worse: the argument was sound for
one day and the plan replays over ninety, where a safer but older target leaves a deployment
further behind. The coordinator was wrong and the measurement said so.

The lesson the factory keeps: a seat's reasoning about a change, however careful and however
senior the seat, is a hypothesis. The measuring rig — built early, before there was anything
to measure — is what turned four plausible arguments into one shipped improvement.

## How this run ended

This section was written after the run, outside the room, to record what happened. Times are UTC-5.

| Time | Event |
|---|---|
| 21 Dec 15:41 | The task was dispatched once, naming all four specifications |
| 21 Dec 16:08 | Band Desktop closed because of how it had been launched. It was reopened at 16:10 and the seats continued |
| 21 Dec 16:36 | Stage 1 accepted at `3d05c27` |
| 21 Dec 16:59 | All seats stopped: the shared Claude account reached its session usage limit |
| 21 Dec 21:22 | Band Desktop was restarted. The seats did not resume |
| 21 Dec 21:31 | **One human message** asked the Coordinator to resume the original task because the limit had reset. It carried no technical guidance |
| 21 Dec 21:51 | All seats stopped again at the next usage limit. The run ended here |

So this run had two human messages, not one. The Coordinator never posted a final report.

**Stage 2 is unfinished and was not accepted by the Reviewer.** On the shipped checks, outside
isolated mode, it passed 8 of 8 for stage 1 and 11 of 12 for stage 2. The failing check is the
dashboard: the Frontend seat wrote the page (`app/dashboard.py`), but the run stopped before the
Builder seat connected its route. The code was left as the seats wrote it. Stages 3 and 4 were not started.

**What we would change:** give each seat a token budget, use shorter messages, and have the
Coordinator checkpoint before a usage limit. Four seats sharing one account used up a session
window in about 20 minutes on the last attempt.

**Outside help.** A separate Claude Code assistant, not a seat, helped the human set up the
machine, draft the mandates and the dispatch, and prepare this section, the presentation and the
video. It wrote no stage code. Its sessions are excluded from `usage.json`. The seats ran on a
Windows host, so `usage.json` was produced with the harness's own counting functions pointed at
the Windows session logs.
