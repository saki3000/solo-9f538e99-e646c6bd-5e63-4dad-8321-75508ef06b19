"""Deterministic replay of dispatch -> swap -> completion timelines.

A replay owns:

* one plugin path (the file operators hot-replace),
* an ordered timeline supplied by the caller,
* a generation counter (one initial load plus at most one swap),
* a bounded backlog of completed-but-unclaimed results (capacity 8).

Backpressure is explicit and observable: when a completion would push the
backlog past capacity, the replay pauses *before* recording that completion
and increments ``read_pauses``.  Claiming results frees slots; the replay then
resumes automatically.  Every batch therefore has exactly one result, results
are delivered in completion order, and peak backlog never exceeds 8.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import threading
import uuid
from dataclasses import dataclass
from typing import Any, Optional, TextIO

from . import loader

MAX_BATCHES = 64
MAX_BACKLOG = 8


class ReplayError(Exception):
    """A caller-visible problem with a replay request (HTTP 400)."""


class ReplayNotFound(ReplayError):
    """Unknown replay id (HTTP 404)."""


class StateError(ReplayError):
    """Operation does not make sense in the current state (HTTP 409)."""


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds")


@dataclass
class BatchRecord:
    batch_no: str
    dispatch_seq: int
    generation: int
    build_id: str
    callback_addr: str
    callback_level: Optional[int]
    plugin_module: str
    snapshot_sha256: str
    completed_seq: Optional[int] = None
    completed_after_swap: bool = False
    bound_generation_current_at_completion: Optional[bool] = None
    claimed_seq: Optional[int] = None

    def binding(self) -> dict:
        """Dispatch-time binding, available before completion."""
        return {
            "batch_no": self.batch_no,
            "callback_addr": self.callback_addr,
            "build_id": self.build_id,
            "plugin_generation": self.generation,
            "plugin_path": self.plugin_module,
            "dispatch_seq": self.dispatch_seq,
            "completed_seq": self.completed_seq,
            "completed_after_swap": self.completed_after_swap,
        }

    def result(self) -> dict:
        return {
            "batch_no": self.batch_no,
            "batch": self.batch_no,  # alias for convenience
            "callback_addr": self.callback_addr,
            "build_id": self.build_id,
            "callback_level": self.callback_level,
            "plugin_generation": self.generation,
            "plugin_path": self.plugin_module,
            "dispatch_seq": self.dispatch_seq,
            "completed_seq": self.completed_seq,
            "completed_after_swap": self.completed_after_swap,
            "bound_generation_current_at_completion": (
                self.bound_generation_current_at_completion
            ),
            "claimed_seq": self.claimed_seq,
        }


class Replay:
    def __init__(
        self,
        plugin_path: str,
        timeline: list[dict],
        workdir: str,
        replay_id: Optional[str] = None,
        auto_start: bool = True,
        journal_path: Optional[str] = None,
    ):
        self.id = replay_id or uuid.uuid4().hex[:12]
        self.plugin_path = os.path.abspath(plugin_path)
        self.timeline = _validate_timeline(timeline)
        self.workdir = workdir
        self.created_at = _now()
        self._journal_path = journal_path
        self._journal: Optional[TextIO] = None
        if journal_path:
            self._journal = open(journal_path, "a", encoding="utf-8")
        self._lock = threading.RLock()
        self._store = loader.PluginStore(os.path.join(workdir, "generations"))
        self._batches: dict[str, BatchRecord] = {}
        self._order: list[str] = []  # completion order
        self._backlog: list[BatchRecord] = []
        self._index = 0
        self._swap_done = False
        self._paused = False
        self._failed: Optional[dict] = None
        self._claimed = 0
        self._claimed_results: list[dict] = []
        self.stats = {
            "backlog_peak": 0,
            "read_pauses": 0,
            "events_processed": 0,
            "swap_failures": 0,
            "batches": len({e["batch_no"] for e in self.timeline if "batch_no" in e}),
            "dispatched": 0,
            "completed": 0,
            "claimed": 0,
        }
        self._initial_generation = self._store.snapshot_live(self.plugin_path)
        self._store.install(self._initial_generation)
        if auto_start:
            self._pump()

    # ------------------------------------------------------------------ state
    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    @property
    def failed(self) -> bool:
        with self._lock:
            return self._failed is not None

    @property
    def done(self) -> bool:
        with self._lock:
            return self._index >= len(self.timeline)

    def state(self) -> dict:
        with self._lock:
            return {
                "replay_id": self.id,
                "pid": os.getpid(),
                "plugin_path": self.plugin_path,
                "created_at": self.created_at,
                "state": self._state_name(),
                "paused": self._paused,
                "failed": self._failed is not None,
                "failure": dict(self._failed) if self._failed else None,
                "done": self._index >= len(self.timeline),
                "next_step": (
                    self.timeline[self._index]["type"]
                    if self._index < len(self.timeline)
                    else None
                ),
                "backlog": len(self._backlog),
                "backlog_capacity": MAX_BACKLOG,
                "stats": dict(self.stats),
                "generations": [g.to_dict() for g in self._store.generations],
                "batch_bindings": [b.binding() for b in self._batches.values()],
                "timeline": self.timeline,
            }

    def stats_view(self) -> dict:
        with self._lock:
            return {
                "replay_id": self.id,
                **self.stats,
                "backlog": len(self._backlog),
                "backlog_capacity": MAX_BACKLOG,
                "paused": self._paused,
                "failed": self._failed is not None,
                "state": self._state_name(),
            }

    def _journal_write(self, entry: dict) -> None:
        if self._journal is None:
            return
        entry = {"replay_id": self.id, **entry}
        self._journal.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self._journal.flush()

    def _state_name(self) -> str:
        if self._failed is not None:
            return "failed_swap"
        if self._paused:
            return "paused_waiting_for_read"
        if self._index >= len(self.timeline):
            return "done"
        return "running"

    # ------------------------------------------------------------------- pump
    def advance(self, max_events: Optional[int] = None) -> dict:
        with self._lock:
            if self._failed is not None:
                # An explicit advance is the caller's signal to retry the
                # failed swap.  The source file is re-read, so restoring the
                # correct build and advancing resumes the original replay.
                self._failed = None
                self._journal_write(
                    {"event": "swap_retry", "event_index": self._index}
                )
            self._pump(max_events=max_events)
            return self.state()

    def _pump(self, max_events: Optional[int] = None) -> None:
        """Process timeline events until paused, failed, exhausted or max_events."""
        processed = 0
        while self._index < len(self.timeline):
            if self._failed is not None:
                break
            if max_events is not None and processed >= max_events:
                break
            step = self.timeline[self._index]
            if step["type"] == "complete" and len(self._backlog) >= MAX_BACKLOG:
                # Wait for a reader to claim something.  The completion stays
                # at the head of the timeline, so it is not lost and the
                # backlog never exceeds its 8-entry capacity.
                self._paused = True
                self.stats["read_pauses"] += 1
                break
            self._paused = False
            if step["type"] == "swap":
                # A swap that fails is a recordable outcome, not an exception:
                # the event stays at the head of the timeline so the replay can
                # be retried with a fixed source, and callers still receive
                # whatever was already claimed.
                ok = self._swap(step["source"])
                if not ok:
                    break
            else:
                self._apply(step)
            self._index += 1
            processed += 1
            self.stats["events_processed"] += 1
            self._journal_write({"event": "step", "index": self._index - 1, "type": step["type"]})

    def _apply(self, step: dict) -> None:
        kind = step["type"]
        if kind == "dispatch":
            self._dispatch(step["batch_no"])
        elif kind == "complete":
            self._complete(step["batch_no"])

    def _dispatch(self, batch_no: str) -> None:
        gen = self._store.current
        if gen is None:  # pragma: no cover - install always leaves one
            raise StateError("no plugin generation is loaded")
        record = BatchRecord(
            batch_no=batch_no,
            dispatch_seq=self.stats["events_processed"] + 1,
            generation=gen.generation,
            build_id=gen.snapshot.build_id,
            callback_addr=hex(gen.callback_addr),
            callback_level=gen.callback_level,
            plugin_module=gen.snapshot.snapshot_path,
            snapshot_sha256=gen.snapshot.file_sha256,
        )
        self._batches[batch_no] = record
        self.stats["dispatched"] += 1
        self._journal_write(
            {
                "event": "dispatch",
                "batch_no": batch_no,
                "generation": record.generation,
                "build_id": record.build_id,
                "callback_addr": record.callback_addr,
            }
        )

    def _complete(self, batch_no: str) -> None:
        record = self._batches[batch_no]
        record.completed_seq = self.stats["events_processed"] + 1
        current_gen = self._store.current.generation if self._store.current else None
        record.bound_generation_current_at_completion = (
            current_gen == record.generation
        )
        record.completed_after_swap = self._swap_done and bool(
            record.bound_generation_current_at_completion is False
        )
        self._order.append(batch_no)
        self._backlog.append(record)
        self.stats["completed"] += 1
        if len(self._backlog) > self.stats["backlog_peak"]:
            self.stats["backlog_peak"] = len(self._backlog)
        self._journal_write(
            {
                "event": "complete",
                "batch_no": batch_no,
                "generation": record.generation,
                "build_id": record.build_id,
                "callback_addr": record.callback_addr,
                "completed_after_swap": record.completed_after_swap,
                "backlog": len(self._backlog),
            }
        )

    def _swap(self, source: Optional[str]) -> bool:
        """Install the swap source as the live plugin.  Returns success.

        The install is transactional: the new generation is verified (ELF
        build ID + ``qc_callback`` resolvable through ``dladdr``) *before*
        anything is committed.  On failure the live plugin file, the loaded
        generation and the snapshot directory are all left exactly as they
        were, and the reason is recorded for the status endpoint.
        """
        if self._swap_done:
            raise ReplayError("timeline contains more than one swap")
        if not source:
            raise ReplayError("swap event needs a source file")
        source = os.path.abspath(source)
        attempted_at = len(self._store.generations) + 1
        try:
            if not os.path.isfile(source):
                raise ReplayError(f"swap source not found: {source}")
            with open(source, "rb") as fh:
                payload = fh.read()
            if not payload:
                raise ReplayError(f"swap source is empty: {source}")
            # Load and verify the incoming build from memory, before touching
            # the live path.  A missing export, a bad ELF or an ambiguous
            # image fails here with the replay untouched.
            new_gen = self._store.snapshot_bytes(payload, self.plugin_path)
            old = self._store.current
            try:
                # Only now atomically replace the live plugin path; operators
                # drop the new build onto the same file name.
                tmp = f"{self.plugin_path}.swap-{self.id}-{self._index}"
                try:
                    with open(tmp, "wb") as out:
                        out.write(payload)
                    os.replace(tmp, self.plugin_path)
                except BaseException:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
                self._store.install(new_gen)
            except BaseException:
                self._store.discard(new_gen)
                raise
        except ReplayError:
            raise
        except Exception as exc:
            self._note_swap_failure(source, attempted_at, exc)
            return False

        self._journal_write(
            {
                "event": "swap",
                "source": source,
                "from_generation": old.generation if old else None,
                "to_generation": new_gen.generation,
                "from_build_id": old.snapshot.build_id if old else None,
                "to_build_id": new_gen.snapshot.build_id,
            }
        )
        # Hot-reload unloads the previous build.  Batches that were dispatched
        # under it keep their recorded callback address and snapshot build ID,
        # so they can still be attributed after this unload.
        if old is not None:
            old.unload()
        self._swap_done = True
        return True

    def _note_swap_failure(self, source: str, attempted_at: int, exc: Exception) -> None:
        reason = f"{type(exc).__name__}: {exc}"
        self.stats["swap_failures"] += 1
        self._failed = {
            "event": "swap",
            "event_index": self._index,
            "source": source,
            "attempted_generation": attempted_at,
            "reason": reason,
            "at": _now(),
            "live_generation": (
                self._store.current.generation if self._store.current else None
            ),
        }
        self._journal_write(
            {
                "event": "swap_failed",
                "source": source,
                "attempted_generation": attempted_at,
                "reason": reason,
                "live_generation": self._failed["live_generation"],
            }
        )

    # ----------------------------------------------------------------- claim
    def claim(self, max_results: int = 1) -> list[dict]:
        with self._lock:
            if max_results < 1:
                raise ReplayError("max must be >= 1")
            claimed: list[dict] = []
            while self._backlog and len(claimed) < max_results:
                record = self._backlog.pop(0)
                self._claimed += 1
                record.claimed_seq = self._claimed
                self.stats["claimed"] += 1
                entry = record.result()
                self._claimed_results.append(entry)
                claimed.append(entry)
            # A read may have freed backlog capacity; resume immediately so a
            # caller that keeps claiming drains the timeline too.  A failing
            # swap stops the pump but must not throw away the results just
            # claimed, so failures are absorbed here and surfaced via state.
            if self._paused or (self._backlog and self._index < len(self.timeline)):
                self._pump()
            if claimed:
                self._journal_write(
                    {
                        "event": "claim",
                        "batch_nos": [r["batch_no"] for r in claimed],
                        "backlog": len(self._backlog),
                        "paused": self._paused,
                    }
                )
            return claimed

    def results(self, limit: Optional[int] = None) -> list[dict]:
        with self._lock:
            if limit is None:
                return list(self._claimed_results)
            return list(self._claimed_results[:limit])

    def close(self) -> None:
        with self._lock:
            self._store.uninstall()
            for gen in self._store.generations:
                if gen.loaded:
                    gen.unload()
            self._store.generations.clear()
            if self._journal is not None:
                self._journal.close()
                self._journal = None


def _validate_timeline(timeline: Any) -> list[dict]:
    if not isinstance(timeline, list) or not timeline:
        raise ReplayError("timeline must be a non-empty list")
    timeline = [dict(step) for step in timeline]
    dispatches: dict[str, int] = {}
    completes: dict[str, int] = {}
    swaps = 0
    order: list[str] = []
    for i, step in enumerate(timeline):
        kind = step.get("type")
        if kind not in ("dispatch", "complete", "swap"):
            raise ReplayError(f"step {i}: type must be dispatch, complete or swap")
        if kind == "swap":
            swaps += 1
            if swaps > 1:
                raise ReplayError("timeline contains more than one swap")
            continue
        batch_no = step.get("batch_no", step.get("batch"))
        if not isinstance(batch_no, str) or not batch_no:
            raise ReplayError(f"step {i}: batch_no is required")
        step["batch_no"] = batch_no
        if batch_no not in order:
            order.append(batch_no)
        if kind == "dispatch":
            if batch_no in dispatches:
                raise ReplayError(f"batch {batch_no!r} dispatched twice")
            dispatches[batch_no] = i
        else:
            if batch_no in completes:
                raise ReplayError(f"batch {batch_no!r} completed twice")
            if batch_no not in dispatches:
                raise ReplayError(f"batch {batch_no!r} completed before dispatch")
            completes[batch_no] = i
    missing = [b for b in order if b not in completes]
    if missing:
        raise ReplayError(f"batches never completed: {', '.join(missing[:5])}")
    if len(order) > MAX_BATCHES:
        raise ReplayError(f"at most {MAX_BATCHES} batches per replay")
    if swaps == 0:
        raise ReplayError("timeline must contain exactly one swap")
    return timeline
