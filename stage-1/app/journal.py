"""Durable append-only journal with group-committed fsync.

A record is one JSON object per line. ``replay`` rebuilds the record list from the
last snapshot on; ``append`` and ``snapshot`` guarantee the record is on disk
before the coroutine returns, which is what lets the service claim that every
response it has sent stays true after a hard kill (spec section 2).
"""

from __future__ import annotations

import asyncio
import json
import os


class Journal:
    def __init__(self, path: str) -> None:
        self._path = path
        directory = os.path.dirname(os.path.abspath(path)) or "."
        os.makedirs(directory, exist_ok=True)
        is_new = not os.path.exists(path)
        self._fh = open(path, "ab", buffering=0)
        if is_new:
            self._fsync_dir(directory)
        self._write_lock = asyncio.Lock()
        self._waiters: list[asyncio.Future] = []
        self._fsync_task: asyncio.Task | None = None
        self._snapshot_gate = asyncio.Event()
        self._snapshot_gate.set()  # open: appends may proceed

    @staticmethod
    def _fsync_dir(directory: str) -> None:
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def replay(self) -> list[dict]:
        if not os.path.exists(self._path):
            return []
        with open(self._path, "rb") as f:
            data = f.read()
        if not data:
            return []
        raw_lines = data.split(b"\n")
        if raw_lines and raw_lines[-1] == b"":
            raw_lines.pop()
        records: list[dict] = []
        last_index = len(raw_lines) - 1
        for i, raw in enumerate(raw_lines):
            if not raw:
                continue
            try:
                records.append(json.loads(raw))
            except (json.JSONDecodeError, UnicodeDecodeError):
                if i == last_index:
                    break  # a torn final line is discarded
                raise
        last_snapshot = None
        for i, record in enumerate(records):
            if isinstance(record, dict) and record.get("kind") == "snapshot":
                last_snapshot = i
        if last_snapshot is not None:
            return records[last_snapshot:]
        return records

    async def append(self, record: dict) -> None:
        line = json.dumps(record, separators=(",", ":")).encode("utf-8") + b"\n"
        loop = asyncio.get_running_loop()
        while True:
            await self._snapshot_gate.wait()
            async with self._write_lock:
                if not self._snapshot_gate.is_set():
                    continue  # a snapshot started right as we woke; retry
                fut = loop.create_future()
                self._fh.write(line)
                self._waiters.append(fut)
                self._kick_fsync(loop)
                break
        await fut

    def _kick_fsync(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._fsync_task is not None and not self._fsync_task.done():
            return
        self._fsync_task = loop.create_task(self._run_fsync(loop))

    async def _run_fsync(self, loop: asyncio.AbstractEventLoop) -> None:
        # Let every append already scheduled in this tick join the same batch
        # before the fsync call is actually issued (group commit).
        await asyncio.sleep(0)
        async with self._write_lock:
            batch, self._waiters = self._waiters, []
            fd = self._fh.fileno()
        try:
            await loop.run_in_executor(None, os.fsync, fd)
        except Exception as exc:  # noqa: BLE001 - delivered to waiters, not re-raised
            for fut in batch:
                if not fut.done():
                    fut.set_exception(exc)
        else:
            for fut in batch:
                if not fut.done():
                    fut.set_result(None)
        finally:
            async with self._write_lock:
                # We are still `self._fsync_task` here (not yet returned), so
                # `_kick_fsync`'s done()-guard would see "in progress" and no-op,
                # stranding every waiter that joined after the batch was swapped
                # out. Clear it first so a non-empty `_waiters` always gets a
                # fresh task.
                self._fsync_task = None
                if self._waiters:
                    self._kick_fsync(loop)

    async def snapshot(self, state: dict) -> None:
        loop = asyncio.get_running_loop()
        # Close the gate before touching anything else: no append() can write to
        # the handle we are about to replace once this is cleared (each checks it
        # under the same lock right before writing), closing the race where a
        # write lands between draining `pending` and swapping the file.
        self._snapshot_gate.clear()
        try:
            # A drained task's own finally may have kicked a fresh one for
            # waiters that rolled over into it before the gate closed; keep
            # awaiting until no task is outstanding, not just the first one.
            while True:
                async with self._write_lock:
                    pending = self._fsync_task
                if pending is None:
                    break
                await pending
            line = json.dumps({"kind": "snapshot", "state": state},
                              separators=(",", ":")).encode("utf-8") + b"\n"
            directory = os.path.dirname(os.path.abspath(self._path)) or "."
            tmp_path = self._path + ".tmp"

            def _write_and_replace() -> None:
                with open(tmp_path, "wb", buffering=0) as f:
                    f.write(line)
                    os.fsync(f.fileno())
                os.replace(tmp_path, self._path)
                self._fsync_dir(directory)

            async with self._write_lock:
                self._fh.close()
                await loop.run_in_executor(None, _write_and_replace)
                self._fh = open(self._path, "ab", buffering=0)
        finally:
            self._snapshot_gate.set()
