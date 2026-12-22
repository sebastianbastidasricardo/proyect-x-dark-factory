# Starfield Buildathon 2026 — Exposure

**Track:** `exposure` · **Team:** PROYECT X, one person and a four-seat software factory running in Band Desktop.

**Stage reached:** stage 1, accepted by the Reviewer seat. `stage-2/` is included as unfinished work: see
"How this run ended" in `FACTORY.md`.

This repository holds what the factory produced, not hand-written code. Every file under
`stage-N/` was written by a coding-agent seat in the room, from the stage's specification,
and committed by that seat under its own Git identity. There is one exception: commit `368e5c9` saves the
Builder seat's uncommitted stage-2 files, unchanged, after a usage limit stopped the seats.

## How to read this repository

| Path | What it is |
|---|---|
| `FACTORY.md` | The factory: the seats, the design choices and what they cost, how bad work is caught |
| `mandates/` | One mandate per seat, named after the seat as the room shows it, each naming the harness, model and effort that seat runs |
| `stage-1/` … | One folder per completed stage, each a complete, self-contained service: its `Dockerfile`, `RUN.md` and source |
| `room.json` | The room, downloaded from Band: the event log of the work |
| `usage.json` | Tokens the seats used, per model |

Each stage folder is independent. A stage was built by copying the previous accepted stage's
folder and extending the copy, so an earlier stage stays exactly as it was accepted.

## Running a stage

Each stage folder carries its own `RUN.md` with a build command and a run command that work
on a clean machine with nothing installed but Docker. Nothing else is needed: every
dependency is installed during `docker build`, and the service makes no outbound connection
at run time.

```sh
cd stage-1
# then follow stage-1/RUN.md
```

The service reads the port from the `PORT` environment variable and answers `GET /health`
with `200` once it is ready.

## Git authorship

Commits are attributed to the seat that made them (`Builder`, `Frontend`, `Reviewer`,
`Coordinator`, each at `<handle>@factory.local`), so `git log` reads as a record of which
seat did which work. No seat commits another seat's files.
