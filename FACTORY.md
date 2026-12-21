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

Measured per run and reported at the end of the run: wall-clock time per stage from the
human's task to the reviewer's acceptance, and token spend per model from `usage.json`.
Numbers for the submitted run are in the coordinator's final report in the room log and in
`usage.json` at the repository root.
