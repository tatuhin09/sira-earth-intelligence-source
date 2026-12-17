"""Default-off Phase 1b harness. All snapshots and state live in SQLite memory."""

from contextlib import closing
from dataclasses import dataclass
import sqlite3
from threading import RLock

from .phase1b_approval import ApprovalAnchor, GateRejected, SignedApproval, digest, is_digest, verify_approval
from .phase1b_evaluation import Binding, Receipt, Score, bind, evaluate, fixture_payload, score


@dataclass(frozen=True)
class Snapshot:
    hash: str
    payload: bytes


@dataclass(frozen=True)
class _State:
    active: str
    previous: str | None
    epoch: int
    paused: bool


@dataclass(frozen=True)
class DryRun:
    receipt: Receipt
    score: Score
    active_before: str
    active_after: str
    rolled_back: bool


def _checked(receipt: Receipt, active: Snapshot, candidate: bytes, epoch: int,
             anchor: ApprovalAnchor, log: tuple[SignedApproval, ...]) -> Score:
    expected = bind(active.hash, digest(candidate), epoch)
    if type(receipt) is not Receipt or receipt.binding != expected:
        raise GateRejected("receipt binding is stale or mismatched")
    result = score(receipt)
    if receipt.hash != evaluate(active.payload, candidate, epoch).hash:
        raise GateRejected("receipt does not match the sealed evaluation")
    if result.failed_conditions:
        raise GateRejected("promotion conditions failed: " + ", ".join(result.failed_conditions))
    verify_approval(receipt.hash, anchor, log)
    return result


class SyntheticPhase1b:
    """An opt-in mutation fixture. There is no filesystem, runtime or live-store input."""

    def __init__(self, *, enable_fixture_mutations: bool = False):
        if type(enable_fixture_mutations) is not bool:
            raise GateRejected("invalid fixture mutation flag")
        self._mutations = enable_fixture_mutations
        self._lock = RLock()
        self._db = sqlite3.connect(":memory:", check_same_thread=False)
        self._db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE snapshots(
                hash TEXT PRIMARY KEY, payload BLOB NOT NULL, verified INTEGER NOT NULL CHECK(verified IN (0, 1))
            );
            CREATE TABLE state(
                id INTEGER PRIMARY KEY CHECK(id = 1),
                active TEXT NOT NULL REFERENCES snapshots(hash),
                previous TEXT REFERENCES snapshots(hash),
                epoch INTEGER NOT NULL,
                paused INTEGER NOT NULL CHECK(paused IN (0, 1))
            );
        """)
        baseline = fixture_payload(wrong=tuple(f"zone-1-{i:02d}" for i in range(1, 8)))
        with self._db:
            self._db.execute("INSERT INTO snapshots VALUES (?, ?, 1)", (digest(baseline), baseline))
            self._db.execute("INSERT INTO state VALUES (1, ?, NULL, 0, 1)", (digest(baseline),))

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _state(self) -> _State:
        row = self._db.execute("SELECT active, previous, epoch, paused FROM state WHERE id = 1").fetchone()
        return _State(row[0], row[1], row[2], bool(row[3]))

    def _snapshot(self, snapshot_hash: str, *, verified: bool) -> Snapshot:
        row = self._db.execute("SELECT payload, verified FROM snapshots WHERE hash = ?", (snapshot_hash,)).fetchone()
        if row is None or (verified and row[1] != 1) or digest(row[0]) != snapshot_hash:
            raise GateRejected("snapshot is missing, unverified or corrupt")
        return Snapshot(snapshot_hash, row[0])

    def read_active(self) -> Snapshot:
        with self._lock:
            return self._snapshot(self._state().active, verified=True)

    def _require_mutations(self) -> None:
        if not self._mutations:
            raise GateRejected("synthetic mutations are disabled")

    def _require_learning(self, state: _State) -> None:
        self._require_mutations()
        if state.paused:
            raise GateRejected("learning kill switch is on")

    def set_kill_switch(self, enabled: bool) -> None:
        self._require_mutations()
        if type(enabled) is not bool:
            raise GateRejected("invalid kill switch state")
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            if self._state().paused != enabled:
                self._db.execute("UPDATE state SET paused = ?, epoch = epoch + 1 WHERE id = 1", (enabled,))

    def stage(self, candidate: bytes) -> str:
        """Demonstrate the guard on new learning work without starting a worker."""
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            state = self._state()
            self._require_learning(state)
            active = self._snapshot(state.active, verified=True)
            evaluation = evaluate(active.payload, candidate, state.epoch)
            candidate_hash = evaluation.binding.candidate_hash
            self._db.execute("INSERT OR IGNORE INTO snapshots VALUES (?, ?, 0)", (candidate_hash, candidate))
            return candidate_hash

    def evaluate(self, candidate: bytes) -> Receipt:
        with self._lock:
            state = self._state()
            active = self._snapshot(state.active, verified=True)
        return evaluate(active.payload, candidate, state.epoch)

    def promote(self, receipt: Receipt, *, anchor: ApprovalAnchor, log: tuple[SignedApproval, ...]) -> Snapshot:
        with self._lock:
            state = self._state()
            self._require_learning(state)
            if (type(receipt) is not Receipt or type(receipt.binding) is not Binding
                    or receipt.binding.snapshot_hash != state.active):
                raise GateRejected("receipt baseline is stale")
            if not is_digest(receipt.binding.candidate_hash):
                raise GateRejected("invalid receipt candidate hash")
            active = self._snapshot(state.active, verified=True)
            candidate = self._snapshot(receipt.binding.candidate_hash, verified=False)
        _checked(receipt, active, candidate.payload, state.epoch, anchor, log)
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            current = self._state()
            self._require_learning(current)
            if current != state:
                raise GateRejected("snapshot or kill-switch state changed during verification")
            if self._snapshot(candidate.hash, verified=False) != candidate:
                raise GateRejected("candidate changed during verification")
            self._db.execute("UPDATE snapshots SET verified = 1 WHERE hash = ?", (candidate.hash,))
            self._db.execute("UPDATE state SET active = ?, previous = ?, epoch = epoch + 1 WHERE id = 1",
                             (candidate.hash, active.hash))
        return candidate

    def rollback(self, *, expected_active_hash: str) -> Snapshot:
        """Restore the preceding verified fixture in a single transaction."""
        self._require_mutations()
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            state = self._state()
            if state.active != expected_active_hash or state.previous is None:
                raise GateRejected("rollback target or expected active snapshot is invalid")
            self._snapshot(state.active, verified=True)
            previous = self._snapshot(state.previous, verified=True)
            self._db.execute("UPDATE state SET active = ?, previous = NULL, epoch = epoch + 1 WHERE id = 1",
                             (previous.hash,))
        return previous

    def dry_run(self, candidate: bytes, receipt: Receipt, *,
                anchor: ApprovalAnchor, log: tuple[SignedApproval, ...]) -> DryRun:
        """Reproduce and verify a receipt, then roll back the scratch candidate."""
        if self._mutations:
            raise GateRejected("dry run requires the default read-only fixture")
        with self._lock:
            state = self._state()
            active = self._snapshot(state.active, verified=True)
        with closing(sqlite3.connect(":memory:")) as scratch:
            scratch.execute("CREATE TABLE candidate(payload BLOB NOT NULL)")
            scratch.execute("BEGIN")
            try:
                scratch.execute("INSERT INTO candidate VALUES (?)", (candidate,))
                staged = scratch.execute("SELECT payload FROM candidate").fetchone()[0]
                reproduced = evaluate(active.payload, staged, state.epoch)
                result = _checked(receipt, active, staged, state.epoch, anchor, log)
            finally:
                scratch.rollback()
            rolled_back = scratch.execute("SELECT COUNT(*) FROM candidate").fetchone()[0] == 0
        after = self.read_active()
        if not rolled_back or after != active:
            raise GateRejected("dry run did not preserve the fixture baseline")
        return DryRun(reproduced, result, active.hash, after.hash, rolled_back)
