"""Persistent resource pacing and crash-safe cycle journaling for SIRA."""
from __future__ import annotations

from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import time
from typing import Any, Mapping
from uuid import uuid4

from .models import utc_now
from .storage import write_json

LOCK_TIMEOUT_SECONDS = 30.0

RELIABILITY_POLICY_VERSION = 1
METERED_MIN_INTERVAL_SECONDS = 120
METERED_WINDOW_SECONDS = 15 * 60
METERED_ATTEMPT_LIMIT = 3
MAX_METERED_HISTORY = 32
IDLE_DELAY_SECONDS = 30
NORMAL_DELAY_SECONDS = 15
TRANSIENT_BACKOFF_BASE_SECONDS = 30
TRANSIENT_BACKOFF_MAX_SECONDS = 15 * 60
CONFIGURATION_COOLDOWN_SECONDS = 15 * 60
INTERNAL_FAILURE_COOLDOWN_SECONDS = 60

_TRANSIENT_CODES = {
    "http_429", "http_502", "http_503", "http_504", "timeout", "network_error",
    "connection_error", "temporarily_unavailable", "provider_unavailable",
}
_CONFIGURATION_CODES = {
    "http_401", "http_403", "missing_model_key", "missing_api_key", "invalid_api_key",
    "configuration_error", "credential_error", "authentication_error",
}


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat()


def _safe_nonnegative(value: object, default: float = 0.0) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return float(value)
    return float(default)


def _resource_usage(cycle: Mapping[str, Any]) -> Mapping[str, Any]:
    value = cycle.get("resource_usage")
    return value if isinstance(value, Mapping) else {}


def classify_cycle(cycle: Mapping[str, Any]) -> str:
    """Classify a completed cycle without trusting provider text or HTTP bodies."""
    outcome = str(cycle.get("outcome") or "").strip().lower()
    status = str(cycle.get("status") or "").strip().lower()
    error = cycle.get("error") if isinstance(cycle.get("error"), Mapping) else {}
    error_code = str(error.get("code") or "").strip().lower()
    error_type = str(error.get("type") or "").strip().lower()
    tokens = {outcome, error_code}

    if any(token in _TRANSIENT_CODES or token.startswith("http_5") for token in tokens if token):
        return "transient_external"
    if any(token in _CONFIGURATION_CODES for token in tokens if token):
        return "configuration"
    if any(word in outcome for word in ("missing_key", "credential", "authentication", "configuration")):
        return "configuration"
    if "providererror" in error_type and status == "failed":
        return "transient_external"
    if status == "failed":
        return "internal"
    return "none"


class RuntimeReliabilityStore:
    """Bounded persistent scheduler state; contains no credentials or provider payloads."""

    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.runtime_dir = self.root / "runtime"
        self.path = self.runtime_dir / "reliability.json"

    @staticmethod
    def _default() -> dict[str, Any]:
        return {
            "schema_version": 1,
            "policy_version": RELIABILITY_POLICY_VERSION,
            "metered_attempts": [],
            "transient_streak": 0,
            "next_cycle_not_before_epoch": 0.0,
            "last_failure_class": "none",
            "last_outcome": None,
            "updated_at": None,
        }

    def _load(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return self._default()
        except (OSError, UnicodeError, json.JSONDecodeError):
            # Corrupt pacing state must not authorize extra metered calls. Fail
            # closed for one configuration cooldown while remaining recoverable.
            state = self._default()
            state["next_cycle_not_before_epoch"] = time.time() + CONFIGURATION_COOLDOWN_SECONDS
            state["last_failure_class"] = "configuration"
            return state
        if not isinstance(raw, dict) or raw.get("schema_version") != 1:
            return self._default()
        attempts = raw.get("metered_attempts")
        if not isinstance(attempts, list):
            attempts = []
        clean_attempts = [
            float(value) for value in attempts[-MAX_METERED_HISTORY:]
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0
        ]
        streak = raw.get("transient_streak")
        if not isinstance(streak, int) or isinstance(streak, bool) or streak < 0:
            streak = 0
        return {
            "schema_version": 1,
            "policy_version": RELIABILITY_POLICY_VERSION,
            "metered_attempts": clean_attempts,
            "transient_streak": min(streak, 20),
            "next_cycle_not_before_epoch": _safe_nonnegative(raw.get("next_cycle_not_before_epoch")),
            "last_failure_class": str(raw.get("last_failure_class") or "none")[:80],
            "last_outcome": str(raw.get("last_outcome"))[:120] if raw.get("last_outcome") is not None else None,
            "updated_at": raw.get("updated_at") if isinstance(raw.get("updated_at"), str) else None,
        }

    def _save(self, state: Mapping[str, Any]) -> None:
        self.runtime_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        payload = dict(state)
        payload["schema_version"] = 1
        payload["policy_version"] = RELIABILITY_POLICY_VERSION
        payload["updated_at"] = utc_now()
        write_json(self.path, payload)

    def metered_budget(self, *, now_epoch: float | None = None) -> dict[str, Any]:
        now = time.time() if now_epoch is None else float(now_epoch)
        state = self._load()
        cutoff = now - METERED_WINDOW_SECONDS
        attempts = sorted(value for value in state["metered_attempts"] if value >= cutoff and value <= now)
        retry_after = 0
        reason = "available"
        allowed = True
        if len(attempts) >= METERED_ATTEMPT_LIMIT:
            allowed = False
            reason = "rolling_budget_exhausted"
            retry_after = max(1, int((attempts[0] + METERED_WINDOW_SECONDS) - now))
        elif attempts and now - attempts[-1] < METERED_MIN_INTERVAL_SECONDS:
            allowed = False
            reason = "minimum_interval"
            retry_after = max(1, int(METERED_MIN_INTERVAL_SECONDS - (now - attempts[-1])))
        return {
            "allowed": allowed,
            "reason": reason,
            "retry_after_seconds": retry_after,
            "attempts_in_window": len(attempts),
            "attempt_limit": METERED_ATTEMPT_LIMIT,
            "window_seconds": METERED_WINDOW_SECONDS,
            "minimum_interval_seconds": METERED_MIN_INTERVAL_SECONDS,
        }

    def record_metered_attempt(self, *, now_epoch: float | None = None) -> dict[str, Any]:
        now = time.time() if now_epoch is None else float(now_epoch)
        state = self._load()
        cutoff = now - METERED_WINDOW_SECONDS
        attempts = [value for value in state["metered_attempts"] if value >= cutoff and value <= now]
        attempts.append(now)
        state["metered_attempts"] = attempts[-MAX_METERED_HISTORY:]
        self._save(state)
        return {"recorded": True, "attempted_at_epoch": now, "attempted_at": _iso(now)}

    def record_cycle(self, cycle: Mapping[str, Any], *, now_epoch: float | None = None) -> dict[str, Any]:
        now = time.time() if now_epoch is None else float(now_epoch)
        state = self._load()
        failure_class = classify_cycle(cycle)
        if failure_class == "transient_external":
            streak = min(int(state.get("transient_streak") or 0) + 1, 20)
            delay = min(TRANSIENT_BACKOFF_MAX_SECONDS, TRANSIENT_BACKOFF_BASE_SECONDS * (2 ** (streak - 1)))
        elif failure_class == "configuration":
            streak = 0
            delay = CONFIGURATION_COOLDOWN_SECONDS
        elif failure_class == "internal":
            streak = 0
            delay = INTERNAL_FAILURE_COOLDOWN_SECONDS
        else:
            streak = 0
            status = str(cycle.get("status") or "")
            if status == "idle_no_candidate":
                delay = IDLE_DELAY_SECONDS
            elif status == "deferred_resource_budget":
                delay = max(1, int(_safe_nonnegative(cycle.get("retry_after_seconds"), NORMAL_DELAY_SECONDS)))
            else:
                metered = int(_safe_nonnegative(_resource_usage(cycle).get("metered_model_requests")))
                delay = max(NORMAL_DELAY_SECONDS, METERED_MIN_INTERVAL_SECONDS if metered else 0)
        state["transient_streak"] = streak
        state["next_cycle_not_before_epoch"] = now + float(delay)
        state["last_failure_class"] = failure_class
        state["last_outcome"] = str(cycle.get("outcome"))[:120] if cycle.get("outcome") is not None else None
        self._save(state)
        return {
            "failure_class": failure_class,
            "transient_streak": streak,
            "delay_seconds": int(delay),
            "next_cycle_not_before_epoch": now + float(delay),
            "next_cycle_not_before": _iso(now + float(delay)),
            "worker_should_continue": failure_class != "internal",
        }

    def next_cycle_delay(self, *, now_epoch: float | None = None) -> int:
        now = time.time() if now_epoch is None else float(now_epoch)
        state = self._load()
        return max(0, int(state["next_cycle_not_before_epoch"] - now))

    def status(self, *, now_epoch: float | None = None) -> dict[str, Any]:
        now = time.time() if now_epoch is None else float(now_epoch)
        state = self._load()
        budget = self.metered_budget(now_epoch=now)
        return {
            "policy_version": RELIABILITY_POLICY_VERSION,
            "transient_streak": state["transient_streak"],
            "next_cycle_in_seconds": self.next_cycle_delay(now_epoch=now),
            "last_failure_class": state["last_failure_class"],
            "last_outcome": state["last_outcome"],
            "metered_budget": budget,
            "state_file": str(self.path),
        }


def _write_json_replace_nofollow_at(
    dir_fd: int, name: str, value: Mapping[str, Any]
) -> None:
    existing = _read_regular_nofollow_at(dir_fd, name)
    del existing
    temporary = f".{name}.{uuid4().hex}.tmp"
    try:
        _write_json_exclusive_nofollow_at(dir_fd, temporary, value)
        os.replace(temporary, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        os.fsync(dir_fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=dir_fd)
        except FileNotFoundError:
            pass


class ActiveCycleJournal:
    """One atomic marker used only to detect a process killed mid-cycle."""

    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.runtime_dir = self.root / "runtime"
        self.path = self.runtime_dir / "active_cycle.json"

    def _locked_runtime(self, timeout: float | None = None) -> tuple[int, int]:
        limit = LOCK_TIMEOUT_SECONDS if timeout is None else timeout
        deadline = time.monotonic() + limit
        runtime_fd = _open_runtime_dir(self.root)
        lock_fd = None
        try:
            lock_fd = os.open(
                ".active_cycle.lock",
                os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW,
                0o600,
                dir_fd=runtime_fd,
            )
            while True:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return runtime_fd, lock_fd
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            "active cycle lock contention timeout"
                        ) from None
                    time.sleep(0.01)
        except BaseException:
            if lock_fd is not None:
                os.close(lock_fd)
            os.close(runtime_fd)
            raise

    @staticmethod
    def _unlock_runtime(runtime_fd: int, lock_fd: int) -> None:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
            os.close(runtime_fd)

    def start(self, *, generation: int, cycle_id: str, phase: str) -> dict[str, Any]:
        self.runtime_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        payload = {
            "schema_version": 1,
            "kind": "active_autonomous_cycle",
            "cycle_id": cycle_id,
            "generation": int(generation),
            "phase": str(phase),
            "started_at": utc_now(),
            "updated_at": utc_now(),
        }
        runtime_fd, lock_fd = self._locked_runtime()
        try:
            _write_json_exclusive_nofollow_at(runtime_fd, "active_cycle.json", payload)
        except FileExistsError as exc:
            raise RuntimeError("active cycle journal already exists") from exc
        finally:
            self._unlock_runtime(runtime_fd, lock_fd)
        return payload

    def update(self, phase: str, **fields: Any) -> dict[str, Any]:
        runtime_fd, lock_fd = self._locked_runtime()
        try:
            payload = _read_json_nofollow_at(runtime_fd, "active_cycle.json")
            if not isinstance(payload, dict) or payload.get("kind") != "active_autonomous_cycle":
                raise RuntimeError("active cycle journal is invalid")
            payload["phase"] = str(phase)
            for key, value in fields.items():
                if key in {"opportunity_id", "memory_id", "evidence_id", "research_id", "handoff_id", "target_selection_id"}:
                    payload[key] = value
            payload["updated_at"] = utc_now()
            _write_json_replace_nofollow_at(runtime_fd, "active_cycle.json", payload)
        except (FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("active cycle journal is unavailable") from exc
        finally:
            self._unlock_runtime(runtime_fd, lock_fd)
        return payload

    def read(self) -> dict[str, Any]:
        runtime_fd, lock_fd = self._locked_runtime()
        try:
            payload = _read_json_nofollow_at(runtime_fd, "active_cycle.json")
        except FileNotFoundError:
            raise
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("active cycle journal is invalid") from exc
        finally:
            self._unlock_runtime(runtime_fd, lock_fd)
        if not isinstance(payload, dict) or payload.get("kind") != "active_autonomous_cycle":
            raise RuntimeError("active cycle journal is invalid")
        return payload

    def remove_if_unchanged(self, expected: Mapping[str, Any]) -> bool:
        """Remove the journal only if it still equals what recovery inspected."""
        try:
            runtime_fd, lock_fd = self._locked_runtime()
        except OSError:
            return False
        try:
            try:
                current = _read_json_nofollow_at(runtime_fd, "active_cycle.json")
            except FileNotFoundError:
                # No journal: success only if no cleanup-pending marker
                # remains (same rule as finish()).
                try:
                    os.stat(
                        "active_cycle_cleanup_pending.json",
                        dir_fd=runtime_fd,
                        follow_symlinks=False,
                    )
                except FileNotFoundError:
                    return True
                except OSError:
                    return False
                return False
            except (OSError, UnicodeError, json.JSONDecodeError):
                return False
            if current != dict(expected):
                return False
            os.unlink("active_cycle.json", dir_fd=runtime_fd)
            try:
                os.fsync(runtime_fd)
            except OSError:
                # Removal is not provably durable: restore the evidence.
                try:
                    _write_json_exclusive_nofollow_at(
                        runtime_fd, "active_cycle.json", current
                    )
                except (OSError, TypeError, ValueError):
                    # Could not restore either: leave a blocking marker.
                    try:
                        _write_json_exclusive_nofollow_at(
                            runtime_fd,
                            "active_cycle_cleanup_pending.json",
                            {
                                "schema_version": 1,
                                "kind": "active_cycle_cleanup_pending",
                                "status": "reconciliation_required",
                                "cycle_id": current.get("cycle_id"),
                                "journal": str(self.path),
                            },
                        )
                    except (OSError, TypeError, ValueError):
                        pass
                return False
            return True
        except OSError:
            return False
        finally:
            self._unlock_runtime(runtime_fd, lock_fd)

    def finish(self, *, status: str, outcome: object) -> bool:
        try:
            runtime_fd, lock_fd = self._locked_runtime()
        except OSError:
            return False
        try:
            payload = _read_json_nofollow_at(runtime_fd, "active_cycle.json")
            if not isinstance(payload, dict) or payload.get("kind") != "active_autonomous_cycle":
                return False
            pending = {
                "schema_version": 1,
                "kind": "active_cycle_cleanup_pending",
                "status": "reconciliation_required",
                "cycle_id": payload.get("cycle_id"),
                "journal": str(self.path),
            }
            try:
                _write_json_exclusive_nofollow_at(
                    runtime_fd, "active_cycle_cleanup_pending.json", pending
                )
            except FileExistsError:
                try:
                    existing = _read_json_nofollow_at(
                        runtime_fd, "active_cycle_cleanup_pending.json"
                    )
                except FileNotFoundError:
                    # The marker vanished while we inspected it. State is
                    # uncertain and the journal is still present: do not
                    # fall through to the "no journal" success path.
                    return False
                if existing != pending:
                    return False
            os.unlink("active_cycle.json", dir_fd=runtime_fd)
            try:
                os.fsync(runtime_fd)
            except OSError:
                try:
                    _write_json_exclusive_nofollow_at(runtime_fd, "active_cycle.json", payload)
                except (OSError, TypeError, ValueError):
                    pass
                return False
            try:
                os.unlink("active_cycle_cleanup_pending.json", dir_fd=runtime_fd)
                os.fsync(runtime_fd)
            except OSError:
                return False
        except FileNotFoundError:
            # No journal left. Report success only if no cleanup-pending
            # marker remains; a surviving marker means an earlier cleanup
            # did not finish and recovery must still reconcile it.
            try:
                os.stat(
                    "active_cycle_cleanup_pending.json",
                    dir_fd=runtime_fd,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                return True
            except OSError:
                return False
            return False
        except (OSError, UnicodeError, json.JSONDecodeError):
            return False
        finally:
            self._unlock_runtime(runtime_fd, lock_fd)
        return True


def persist_terminal_cycle(root: Path, result: Mapping[str, Any]) -> dict[str, Any]:
    """Persist a terminal cycle, retaining recovery evidence on primary failure."""
    root = Path(root).resolve()
    cycle_id = result.get("cycle_id")
    if not isinstance(cycle_id, str) or not cycle_id:
        raise ValueError("terminal cycle requires a cycle_id")
    primary = root / "runtime" / "last_cycle.json"
    payload = dict(result)
    try:
        write_json(primary, payload)
    except OSError as primary_error:
        fallback = root / "runtime" / "recovery" / f"finalization_{cycle_id}.json"
        fallback_payload = {
            "schema_version": 1,
            "kind": "autonomous_cycle_finalization_recovery",
            "cycle_id": cycle_id,
            "status": "finalization_fallback_persisted",
            "logical_status": result.get("status"),
            "logical_outcome": result.get("outcome"),
            "primary_error": type(primary_error).__name__,
            "cycle": payload,
            "created_at": utc_now(),
            "artifact": str(fallback),
        }
        try:
            write_json(fallback, fallback_payload)
        except OSError as fallback_error:
            raise RuntimeError("terminal cycle persistence failed") from fallback_error
        return {
            "status": "finalization_fallback_persisted",
            "artifact": str(fallback),
            "primary_artifact": str(primary),
        }
    return {"status": "persisted", "artifact": str(primary)}


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _valid_terminal_cycle(payload: Mapping[str, Any], cycle_id: str) -> bool:
    return (
        payload.get("cycle_id") == cycle_id
        and payload.get("status") in {"completed", "failed", "stopped_by_request"}
        and isinstance(payload.get("outcome"), str)
        and bool(payload.get("outcome"))
        and payload.get("outcome") != "running"
    )


def _fallback_terminal_cycle(root: Path, cycle_id: str) -> dict[str, Any] | None:
    recovery_dir = (Path(root) / "runtime" / "recovery").resolve()
    fallback = recovery_dir / f"finalization_{cycle_id}.json"
    try:
        if (
            fallback.is_symlink()
            or not fallback.is_file()
            or fallback.resolve().parent != recovery_dir
        ):
            return None
    except OSError:
        return None
    record = _read_recovery_artifact_json(root, fallback)
    if not isinstance(record, dict) or record.get("kind") != "autonomous_cycle_finalization_recovery":
        return None
    if record.get("schema_version") != 1 or record.get("cycle_id") != cycle_id:
        return None
    cycle = record.get("cycle")
    if not isinstance(cycle, dict) or not _valid_terminal_cycle(cycle, cycle_id):
        return None
    if record.get("logical_status") != cycle.get("status") or record.get("logical_outcome") != cycle.get("outcome"):
        return None
    if cycle.get("outcome") == "promotion_committed":
        promotion = cycle.get("promotion")
        if not (
            isinstance(promotion, dict)
            and promotion.get("status") == "promoted"
            and promotion.get("decision_code") == "engineering_promotion_committed"
            and promotion.get("promotion_performed") is True
        ):
            return None
    return cycle


def _reconciliation_path(root: Path) -> Path:
    return Path(root).resolve() / "runtime" / "reconciliation_required.json"


def _safe_recovery_artifact(root: Path, value: object) -> Path | None:
    if not isinstance(value, str):
        return None
    recovery_root = (Path(root) / "runtime" / "recovery").resolve()
    path = Path(value)
    try:
        if path.is_symlink() or not path.is_file() or path.resolve().parent != recovery_root:
            return None
    except OSError:
        return None
    return path


def _open_dir_nofollow(path: Path, *, dir_fd: int | None = None) -> int:
    if not hasattr(os, "O_NOFOLLOW"):
        raise OSError("secure directory traversal is unavailable")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    return os.open(path, flags, dir_fd=dir_fd)


def _open_runtime_dir(root: Path) -> int:
    root_fd = _open_dir_nofollow(Path(root).resolve())
    try:
        return _open_dir_nofollow("runtime", dir_fd=root_fd)
    finally:
        os.close(root_fd)


def _open_recovery_dir(root: Path) -> int:
    runtime_fd = _open_runtime_dir(root)
    try:
        return _open_dir_nofollow("recovery", dir_fd=runtime_fd)
    finally:
        os.close(runtime_fd)


def _read_regular_nofollow_at(dir_fd: int, name: str) -> bytes:
    if not hasattr(os, "O_NOFOLLOW"):
        raise OSError("secure file access is unavailable")
    fd = os.open(name, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        file_stat = os.fstat(fd)
        if not stat.S_ISREG(file_stat.st_mode):
            raise OSError(errno.EISDIR, "recovery evidence is not a regular file")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _write_json_exclusive_nofollow_at(
    dir_fd: int, name: str, value: Mapping[str, Any]
) -> None:
    encoded = (
        json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    ).encode("utf-8")
    if not hasattr(os, "O_NOFOLLOW"):
        raise OSError("secure file creation is unavailable")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC
    flags |= os.O_NOFOLLOW
    fd = os.open(name, flags, 0o600, dir_fd=dir_fd)
    try:
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        if fd >= 0:
            os.close(fd)
    os.fsync(dir_fd)


def _read_json_nofollow_at(dir_fd: int, name: str) -> Any:
    return json.loads(_read_regular_nofollow_at(dir_fd, name).decode("utf-8"))


def _artifact_name(root: Path, artifact: Path) -> str:
    recovery_root = (Path(root) / "runtime" / "recovery").resolve()
    if artifact.resolve().parent != recovery_root:
        raise OSError("recovery artifact is outside the recovery directory")
    return artifact.name


def _read_recovery_artifact_bytes(root: Path, artifact: Path) -> bytes:
    recovery_fd = _open_recovery_dir(root)
    try:
        return _read_regular_nofollow_at(recovery_fd, _artifact_name(root, artifact))
    finally:
        os.close(recovery_fd)


def _read_recovery_artifact_json(root: Path, artifact: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(_read_recovery_artifact_bytes(root, artifact).decode("utf-8"))
    except (FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _write_recovery_artifact_if_absent(
    root: Path, artifact: Path, value: Mapping[str, Any]
) -> None:
    try:
        recovery_fd = _open_recovery_dir(root)
    except FileNotFoundError:
        recovery_dir = Path(root) / "runtime" / "recovery"
        recovery_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        recovery_fd = _open_recovery_dir(root)
    try:
        name = _artifact_name(root, artifact)
        try:
            existing = json.loads(
                _read_regular_nofollow_at(recovery_fd, name).decode("utf-8")
            )
            if existing != dict(value):
                raise RuntimeError(
                    "recovery artifact conflicts with existing evidence"
                )
        except FileNotFoundError:
            try:
                _write_json_exclusive_nofollow_at(recovery_fd, name, value)
            except FileExistsError:
                existing = _read_recovery_artifact_json(root, artifact)
                if existing != dict(value):
                    raise RuntimeError(
                        "recovery artifact conflicts with existing evidence"
                    )
        except OSError:
            raise RuntimeError("recovery artifact conflicts with existing evidence")
    finally:
        os.close(recovery_fd)


def _read_runtime_json(root: Path, name: str) -> Any:
    runtime_fd = _open_runtime_dir(root)
    try:
        return _read_json_nofollow_at(runtime_fd, name)
    finally:
        os.close(runtime_fd)


def _read_reconciliation(root: Path) -> dict[str, Any] | None:
    try:
        runtime_fd = _open_runtime_dir(root)
    except FileNotFoundError:
        return None
    except OSError:
        return {"status": "reconciliation_required", "reason": "reconciliation_barrier_unreadable"}
    try:
        try:
            payload = _read_json_nofollow_at(runtime_fd, "reconciliation_required.json")
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.EISDIR}:
                return {"status": "reconciliation_required", "reason": "reconciliation_barrier_invalid_file"}
            return {"status": "reconciliation_required", "reason": "reconciliation_barrier_unreadable"}
        except UnicodeError:
            return {"status": "reconciliation_required", "reason": "reconciliation_barrier_unreadable"}
        except json.JSONDecodeError:
            payload = None
    finally:
        os.close(runtime_fd)
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != 1
        or payload.get("kind") != "autonomous_cycle_reconciliation"
        or not isinstance(payload.get("cycle_id"), str)
        or not payload.get("cycle_id")
        or payload.get("status") != "reconciliation_required"
    ):
        return {
            "schema_version": 1,
            "kind": "autonomous_cycle_reconciliation",
            "status": "reconciliation_required",
            "reason": "reconciliation_barrier_corrupt",
            **(
                {"cycle_id": payload.get("cycle_id")}
                if isinstance(payload, dict) and isinstance(payload.get("cycle_id"), str)
                else {}
            ),
        }
    for key in ("handoff_id", "opportunity_id", "research_id"):
        if key in payload and payload[key] is not None and not isinstance(payload[key], str):
            return {
                "status": "reconciliation_required",
                "reason": "reconciliation_barrier_identity_invalid",
                "cycle_id": payload.get("cycle_id"),
            }
    artifact = _safe_recovery_artifact(root, payload.get("recovery_artifact"))
    digest = payload.get("recovery_artifact_sha256")
    if artifact is None or not isinstance(digest, str):
        return {
            "status": "reconciliation_required",
            "reason": "reconciliation_barrier_evidence_invalid",
            "cycle_id": payload.get("cycle_id"),
        }
    try:
        if hashlib.sha256(_read_recovery_artifact_bytes(root, artifact)).hexdigest() != digest:
            return {
                "status": "reconciliation_required",
                "reason": "reconciliation_barrier_evidence_digest_mismatch",
                "cycle_id": payload.get("cycle_id"),
            }
    except OSError:
        return {
            "status": "reconciliation_required",
            "reason": "reconciliation_barrier_evidence_unreadable",
            "cycle_id": payload.get("cycle_id"),
        }
    return payload


def _persist_recovery_report(root: Path, report: Mapping[str, Any]) -> None:
    write_json(Path(root) / "runtime" / "last_recovery.json", dict(report))


def _recovery_intent_path(root: Path) -> Path:
    return Path(root).resolve() / "runtime" / "recovery" / "reconciliation_intent.json"


def _read_recovery_intent(root: Path) -> dict[str, Any] | None:
    try:
        recovery_fd = _open_recovery_dir(root)
    except FileNotFoundError:
        return None
    except OSError:
        return {
            "status": "reconciliation_required",
            "reason": "recovery_intent_unreadable",
        }
    try:
        try:
            payload = _read_json_nofollow_at(recovery_fd, "reconciliation_intent.json")
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return {
                    "status": "reconciliation_required",
                    "reason": "recovery_intent_invalid_file",
                }
            return {
                "status": "reconciliation_required",
                "reason": "recovery_intent_unreadable",
            }
        except UnicodeError:
            return {
                "status": "reconciliation_required",
                "reason": "recovery_intent_unreadable",
            }
        except json.JSONDecodeError:
            payload = None
    finally:
        os.close(recovery_fd)
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != 1
        or payload.get("kind") != "autonomous_recovery_intent"
        or payload.get("status") != "reconciliation_required"
        or not isinstance(payload.get("cycle_id"), str)
        or not payload.get("cycle_id")
    ):
        return {
            "status": "reconciliation_required",
            "reason": "recovery_intent_corrupt",
        }
    artifact = _safe_recovery_artifact(root, payload.get("recovery_artifact"))
    digest = payload.get("recovery_artifact_sha256")
    if artifact is None or not isinstance(digest, str):
        return {
            "status": "reconciliation_required",
            "reason": "recovery_intent_evidence_invalid",
            "cycle_id": payload.get("cycle_id"),
        }
    try:
        if hashlib.sha256(_read_recovery_artifact_bytes(root, artifact)).hexdigest() != digest:
            return {
                "status": "reconciliation_required",
                "reason": "recovery_intent_digest_mismatch",
                "cycle_id": payload.get("cycle_id"),
            }
    except OSError:
        return {
            "status": "reconciliation_required",
            "reason": "recovery_intent_evidence_unreadable",
            "cycle_id": payload.get("cycle_id"),
        }
    return payload


def _persist_recovery_intent(root: Path, intent: Mapping[str, Any]) -> None:
    path = _recovery_intent_path(root)
    recovery_fd = _open_recovery_dir(root)
    try:
        try:
            existing = _read_json_nofollow_at(recovery_fd, path.name)
        except FileNotFoundError:
            existing = None
        except OSError:
            raise RuntimeError("recovery intent conflicts with existing evidence")
        if existing is not None and existing != dict(intent):
            raise RuntimeError("recovery intent conflicts with existing evidence")
        if existing is None:
            try:
                _write_json_exclusive_nofollow_at(recovery_fd, path.name, intent)
            except FileExistsError:
                existing = _read_json_nofollow_at(recovery_fd, path.name)
                if existing != dict(intent):
                    raise RuntimeError("recovery intent conflicts with existing evidence")
    finally:
        os.close(recovery_fd)


def _clear_recovery_intent(root: Path, cycle_id: str) -> bool:
    path = _recovery_intent_path(root)
    try:
        recovery_fd = _open_recovery_dir(root)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    try:
        try:
            intent = _read_json_nofollow_at(recovery_fd, path.name)
        except FileNotFoundError:
            return True
        except (OSError, UnicodeError, json.JSONDecodeError):
            return False
        if (
            not isinstance(intent, dict)
            or intent.get("status") != "reconciliation_required"
            or intent.get("cycle_id") != cycle_id
        ):
            return False
        os.unlink(path.name, dir_fd=recovery_fd)
        try:
            os.fsync(recovery_fd)
        except OSError:
            try:
                _write_json_exclusive_nofollow_at(recovery_fd, path.name, intent)
            except (OSError, TypeError, ValueError):
                pass
            return False
    except FileNotFoundError:
        return True
    except OSError:
        return False
    finally:
        os.close(recovery_fd)
    return True


def _persist_completion_or_restore_barrier(
    root: Path,
    report: Mapping[str, Any],
    barrier: Mapping[str, Any] | None,
) -> None:
    try:
        _persist_recovery_report(root, report)
    except OSError:
        if isinstance(barrier, dict):
            runtime_fd = _open_runtime_dir(root)
            try:
                try:
                    _read_json_nofollow_at(runtime_fd, "reconciliation_required.json")
                except FileNotFoundError:
                    _write_json_exclusive_nofollow_at(
                        runtime_fd, "reconciliation_required.json", barrier
                    )
                except OSError:
                    raise RuntimeError("reconciliation barrier restoration target is invalid")
            finally:
                os.close(runtime_fd)
        raise


def _clear_reconciliation(
    root: Path,
    cycle_id: str,
    *,
    expected: Mapping[str, Any] | None = None,
) -> bool:
    barrier = _read_reconciliation(root)
    if barrier is None:
        return True
    if (
        barrier.get("status") != "reconciliation_required"
        or barrier.get("cycle_id") != cycle_id
        or "recovery_artifact_sha256" not in barrier
    ):
        return False
    if expected is not None:
        for key in ("handoff_id", "opportunity_id", "research_id"):
            value = expected.get(key)
            if value is not None and barrier.get(key) != value:
                return False
    try:
        runtime_fd = _open_runtime_dir(root)
    except OSError:
        return False
    try:
        os.unlink("reconciliation_required.json", dir_fd=runtime_fd)
        os.fsync(runtime_fd)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    finally:
        os.close(runtime_fd)
    return True


def _persist_reconciliation_barrier(
    root: Path, barrier: Mapping[str, Any]
) -> bool:
    runtime_fd = _open_runtime_dir(root)
    try:
        try:
            existing = _read_json_nofollow_at(runtime_fd, "reconciliation_required.json")
        except FileNotFoundError:
            existing = None
        except OSError:
            raise RuntimeError("reconciliation barrier conflicts with existing evidence")
        if existing is not None:
            existing = _read_reconciliation(root)
        if existing is not None:
            if existing.get("status") != "reconciliation_required":
                raise RuntimeError("reconciliation barrier conflicts with existing evidence")
            identity_keys = (
                "cycle_id",
                "handoff_id",
                "opportunity_id",
                "research_id",
                "recovery_artifact",
                "recovery_artifact_sha256",
            )
            if any(existing.get(key) != barrier.get(key) for key in identity_keys):
                raise RuntimeError("reconciliation barrier conflicts with existing evidence")
            return False
        try:
            _write_json_exclusive_nofollow_at(
                runtime_fd, "reconciliation_required.json", barrier
            )
        except FileExistsError:
            existing = _read_reconciliation(root)
            if existing is None or any(
                existing.get(key) != barrier.get(key)
                for key in (
                    "cycle_id",
                    "handoff_id",
                    "opportunity_id",
                    "research_id",
                    "recovery_artifact",
                    "recovery_artifact_sha256",
                )
            ):
                raise RuntimeError("reconciliation barrier conflicts with existing evidence")
            return False
        return True
    finally:
        os.close(runtime_fd)


def _same_recovery_decision(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    keys = (
        "status", "action", "interrupted_cycle_id", "interrupted_phase",
        "reason", "cycle",
    )
    return all(left.get(key) == right.get(key) for key in keys)


def _recovered_terminal_cycle(root: Path, journal: Mapping[str, Any]) -> dict[str, Any] | None:
    cycle_id = journal.get("cycle_id")
    if not isinstance(cycle_id, str):
        return None
    last_cycle = _read_json(Path(root) / "runtime" / "last_cycle.json")
    fallback = _fallback_terminal_cycle(root, cycle_id)
    if (
        fallback is not None
        and isinstance(last_cycle, dict)
        and last_cycle.get("cycle_id") == cycle_id
        and any(
            last_cycle.get(key) != fallback.get(key)
            for key in ("status", "outcome", "handoff_id", "opportunity_id", "research_id", "evidence_id")
            if key in last_cycle or key in fallback
        )
    ):
        return None
    if isinstance(last_cycle, dict) and last_cycle.get("cycle_id") == cycle_id:
        if _valid_terminal_cycle(last_cycle, cycle_id) and last_cycle.get("outcome") != "promotion_committed":
            return dict(last_cycle)
    if fallback is not None:
        return fallback

    handoff_id = journal.get("handoff_id")
    if not isinstance(handoff_id, str) or not handoff_id.startswith("ohf_"):
        return None
    root = Path(root).resolve()
    handoff = _read_json(
        root / "improvements" / "opportunities" / "handoffs" / f"{handoff_id}.json"
    )
    if not isinstance(handoff, dict) or handoff.get("handoff_id") != handoff_id:
        return None
    for key in ("opportunity_id", "research_id"):
        journal_value = journal.get(key)
        handoff_value = handoff.get(key)
        if journal_value is not None and handoff_value is not None and journal_value != handoff_value:
            return None
    memory = handoff.get("outcome_memory")
    outcome_path = (
        Path(memory["artifact"])
        if isinstance(memory, dict) and isinstance(memory.get("artifact"), str)
        else None
    )
    outcome_root = (root / "improvements" / "outcomes").resolve()
    if outcome_path is None or outcome_path.resolve().parent != outcome_root:
        return None
    outcome = _read_json(outcome_path)
    if not isinstance(outcome, dict) or outcome.get("handoff_id") != handoff_id:
        return None
    for key in ("opportunity_id", "research_id"):
        if outcome.get(key) != handoff.get(key):
            return None
    try:
        raw = outcome_path.read_bytes()
    except OSError:
        return None
    expected_sha = memory.get("artifact_sha256") if isinstance(memory, dict) else None
    if not isinstance(expected_sha, str) or hashlib.sha256(raw).hexdigest() != expected_sha:
        return None
    if outcome.get("outcome") != handoff.get("outcome"):
        return None
    if outcome.get("outcome") == "promotion_committed":
        promotion = handoff.get("promotion")
        if not (
            isinstance(promotion, dict)
            and promotion.get("status") == "promoted"
            and promotion.get("decision_code") == "engineering_promotion_committed"
            and promotion.get("promotion_performed") is True
        ):
            return None
    promoted = outcome.get("promotion_performed") is True
    promotion = handoff.get("promotion")
    return {
        "schema_version": 1,
        "kind": "self_improvement_cycle",
        "cycle_id": cycle_id,
        "status": "completed",
        "target_kind": "opportunity",
        "target_selection_id": journal.get("target_selection_id"),
        "opportunity_id": handoff.get("opportunity_id"),
        "evidence_id": journal.get("evidence_id"),
        "research_id": handoff.get("research_id"),
        "handoff_id": handoff_id,
        "outcome": outcome.get("outcome"),
        "promotion_performed": promoted,
        "main_tree_modified": promoted,
        "terminal_engineering_status": handoff.get("status"),
        "promotion_status": promotion.get("status") if isinstance(promotion, dict) else None,
        "rollback_verified": (
            promotion.get("rollback_verified") is True
            if isinstance(promotion, dict)
            else False
        ),
        "recovered_from": str(outcome_path),
        "completed_at": outcome.get("created_at"),
    }


def recover_interrupted_cycle(root: Path, *, recovered_by_generation: int) -> dict[str, Any]:
    root = Path(root).resolve()
    journal = ActiveCycleJournal(root)
    try:
        raw = journal.read()
    except FileNotFoundError:
        try:
            cleanup_pending = _read_runtime_json(
                root, "active_cycle_cleanup_pending.json"
            )
        except (FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError):
            cleanup_pending = None
        if (
            isinstance(cleanup_pending, dict)
            and cleanup_pending.get("kind") == "active_cycle_cleanup_pending"
            and cleanup_pending.get("status") == "reconciliation_required"
        ):
            return {
                "status": "reconciliation_required",
                "reason": "active_cycle_cleanup_pending",
                "cycle_id": cleanup_pending.get("cycle_id"),
                "recovered_by_generation": recovered_by_generation,
            }
        if os.path.lexists(root / "runtime" / "active_cycle_cleanup_pending.json"):
            # A marker exists but is malformed, unreadable, a directory or
            # a symlink. It cannot be trusted, and must not read as "clean".
            return {
                "status": "reconciliation_required",
                "reason": "active_cycle_cleanup_marker_invalid",
                "recovered_by_generation": recovered_by_generation,
            }
        barrier = _read_reconciliation(root)
        if barrier is not None:
            cycle_id = barrier.get("cycle_id")
            recovery = _read_json(root / "runtime" / "last_recovery.json")
            if isinstance(cycle_id, str) and isinstance(recovery, dict):
                terminal = _recovered_terminal_cycle(
                    root,
                    {
                        "cycle_id": cycle_id,
                        "handoff_id": barrier.get("handoff_id"),
                        "opportunity_id": barrier.get("opportunity_id"),
                        "research_id": barrier.get("research_id"),
                    },
                )
                if (
                    terminal is not None
                    and recovery.get("action") == "recovered_terminal_outcome"
                    and recovery.get("interrupted_cycle_id") == cycle_id
                    and recovery.get("journal_cleanup") == "completed"
                ):
                    artifact = _safe_recovery_artifact(root, barrier.get("recovery_artifact"))
                    artifact_record = (
                        _read_recovery_artifact_json(root, artifact)
                        if artifact is not None
                        else None
                    )
                    if (
                        isinstance(artifact_record, dict)
                        and artifact_record.get("kind") == "autonomous_cycle_recovery"
                        and artifact_record.get("status") == "recovered_terminal_cycle"
                        and artifact_record.get("action") == "recovered_terminal_outcome"
                        and artifact_record.get("interrupted_cycle_id") == cycle_id
                        and artifact_record.get("cycle") == terminal
                        and artifact_record.get("artifact") == str(artifact)
                        and recovery.get("artifact") == str(artifact)
                        and recovery.get("recovery_id") == artifact_record.get("recovery_id")
                    ):
                        completed = dict(recovery)
                        completed["recovery_state"] = "barrier_cleanup_pending"
                        completed["barrier_cleanup"] = "pending"
                        _persist_recovery_report(root, completed)
                        barrier_payload = dict(barrier)
                        if _clear_reconciliation(
                            root,
                            cycle_id,
                            expected={
                                "handoff_id": terminal.get("handoff_id"),
                                "opportunity_id": terminal.get("opportunity_id"),
                                "research_id": terminal.get("research_id"),
                            },
                        ):
                            completed["barrier_cleanup"] = "completed"
                            completed["recovery_state"] = "recovery_complete"
                            _persist_completion_or_restore_barrier(
                                root, completed, barrier_payload
                            )
                            if _clear_recovery_intent(root, cycle_id):
                                return completed
                            completed["barrier_cleanup"] = "pending"
                            completed["recovery_state"] = "recovery_intent_cleanup_pending"
                            _persist_recovery_report(root, completed)
            return {
                **barrier,
                "recovered_by_generation": recovered_by_generation,
            }
        intent = _read_recovery_intent(root)
        if intent is not None:
            return {
                **intent,
                "recovered_by_generation": recovered_by_generation,
            }
        return {"status": "nothing_to_recover", "recovered_by_generation": recovered_by_generation}
    except TimeoutError:
        # Another process holds the journal lock. The journal's state is
        # unknown, so recovery must neither archive nor delete anything.
        return {
            "status": "reconciliation_required",
            "reason": "active_cycle_lock_unavailable",
            "recovered_by_generation": recovered_by_generation,
        }
    except RuntimeError:
        return {
            "status": "reconciliation_required",
            "reason": "active_cycle_journal_invalid",
            "recovered_by_generation": recovered_by_generation,
        }
    except (OSError, UnicodeError, json.JSONDecodeError):
        # read() converts file-content errors to RuntimeError, so only a
        # failure to open or lock the journal reaches here. The journal's
        # state is unknown: never archive or delete it.
        return {
            "status": "reconciliation_required",
            "reason": "active_cycle_journal_access_failed",
            "recovered_by_generation": recovered_by_generation,
        }
    if not isinstance(raw, dict):
        raw = {"cycle_id": None, "generation": None, "phase": "unknown_corrupt"}
    if os.path.lexists(root / "runtime" / "active_cycle_cleanup_pending.json"):
        # finish() already declared this cycle's cleanup unresolved. The
        # journal is still present, so the outcome is uncertain: keep both
        # as evidence and require reconciliation instead of abandoning it.
        return {
            "status": "reconciliation_required",
            "reason": "active_cycle_cleanup_pending",
            "cycle_id": raw.get("cycle_id"),
            "recovered_by_generation": recovered_by_generation,
        }
    cycle_id = raw.get("cycle_id")
    terminal = _recovered_terminal_cycle(root, raw)
    if terminal is not None:
        cycle_id = str(raw.get("cycle_id"))
        recovery_id = "rr_" + cycle_id.removeprefix("sc_")
        report = {
            "schema_version": 1,
            "kind": "autonomous_cycle_recovery",
            "recovery_id": recovery_id,
            "created_at": utc_now(),
            "status": "recovered_terminal_cycle",
            "action": "recovered_terminal_outcome",
            "interrupted_cycle_id": raw.get("cycle_id"),
            "interrupted_generation": raw.get("generation"),
            "interrupted_phase": raw.get("phase"),
            "recovered_by_generation": recovered_by_generation,
            "cycle": terminal,
            "recovery_state": "journal_cleanup_pending",
            "journal_cleanup": "pending",
        }
        recovery_dir = root / "runtime" / "recovery"
        report["artifact"] = str(recovery_dir / f"{recovery_id}.json")
        if not (root / "runtime" / "last_cycle.json").exists():
            write_json(root / "runtime" / "last_cycle.json", terminal)
        existing = _read_recovery_artifact_json(root, Path(report["artifact"]))
        if existing is not None and not _same_recovery_decision(existing, report):
            raise RuntimeError("terminal recovery artifact conflicts with existing evidence")
        if existing is None:
            _write_recovery_artifact_if_absent(root, Path(report["artifact"]), report)
        intent = {
            "schema_version": 1,
            "kind": "autonomous_recovery_intent",
            "status": "reconciliation_required",
            "cycle_id": cycle_id,
            "recovery_artifact": report["artifact"],
            "recovery_artifact_sha256": hashlib.sha256(
                _read_recovery_artifact_bytes(root, Path(report["artifact"]))
            ).hexdigest(),
        }
        _persist_recovery_intent(root, intent)
        _persist_recovery_report(root, report)
        cleaned = journal.finish(status="recovered", outcome=terminal.get("outcome"))
        if cleaned:
            report["journal_cleanup"] = "completed"
            report["recovery_state"] = "barrier_cleanup_pending"
            report["barrier_cleanup"] = "pending"
            _persist_recovery_report(root, report)
            barrier_payload = _read_reconciliation(root)
            if _clear_reconciliation(
                root,
                cycle_id,
                expected={
                    "handoff_id": terminal.get("handoff_id"),
                    "opportunity_id": terminal.get("opportunity_id"),
                    "research_id": terminal.get("research_id"),
                },
            ):
                report["barrier_cleanup"] = "completed"
                report["recovery_state"] = "recovery_complete"
                _persist_completion_or_restore_barrier(
                    root, report, barrier_payload
                )
                if _clear_recovery_intent(root, cycle_id):
                    return report
                report["barrier_cleanup"] = "pending"
                report["recovery_state"] = "recovery_intent_cleanup_pending"
                _persist_recovery_report(root, report)
            else:
                report["recovery_state"] = "barrier_cleanup_pending"
        else:
            report["journal_cleanup"] = "pending_recovery"
            report["recovery_state"] = "journal_cleanup_pending"
            _persist_recovery_report(root, report)
        return report
    fallback = _fallback_terminal_cycle(root, cycle_id)
    last_cycle = _read_json(root / "runtime" / "last_cycle.json")
    conflicting_terminal = (
        fallback is not None
        and isinstance(last_cycle, dict)
        and last_cycle.get("cycle_id") == cycle_id
        and any(
            last_cycle.get(key) != fallback.get(key)
            for key in ("status", "outcome", "handoff_id", "opportunity_id", "research_id", "evidence_id")
            if key in last_cycle or key in fallback
        )
    )
    ambiguous_phase = raw.get("phase") in {"promotion", "post_verification", "outcome_memory"}
    if ambiguous_phase or isinstance(raw.get("handoff_id"), str) or conflicting_terminal:
        cycle_id = str(raw.get("cycle_id"))
        recovery_id = "rr_" + cycle_id.removeprefix("sc_")
        recovery_dir = root / "runtime" / "recovery"
        artifact = recovery_dir / f"{recovery_id}.json"
        report = {
            "schema_version": 1,
            "kind": "autonomous_cycle_recovery",
            "recovery_id": recovery_id,
            "created_at": utc_now(),
            "status": "reconciliation_required",
            "action": "block_and_reconcile",
            "interrupted_cycle_id": raw.get("cycle_id"),
            "interrupted_generation": raw.get("generation"),
            "interrupted_phase": raw.get("phase"),
            "recovered_by_generation": recovered_by_generation,
            "reason": "promotion_outcome_unresolved",
            "artifact": str(artifact),
        }
        barrier = {
            "schema_version": 1,
            "kind": "autonomous_cycle_reconciliation",
            "status": "reconciliation_required",
            "cycle_id": raw.get("cycle_id"),
            "handoff_id": raw.get("handoff_id"),
            "opportunity_id": raw.get("opportunity_id"),
            "research_id": raw.get("research_id"),
            "reason": "promotion_outcome_unresolved",
            "recovery_artifact": str(artifact),
        }
        existing = _read_recovery_artifact_json(root, artifact)
        if existing is not None and not _same_recovery_decision(existing, report):
            raise RuntimeError("reconciliation artifact conflicts with existing evidence")
        if existing is None:
            _write_recovery_artifact_if_absent(root, artifact, report)
        barrier["recovery_artifact_sha256"] = hashlib.sha256(
            _read_recovery_artifact_bytes(root, artifact)
        ).hexdigest()
        _persist_reconciliation_barrier(root, barrier)
        write_json(root / "runtime" / "last_recovery.json", report)
        return report
    cycle_id = str(raw.get("cycle_id"))
    recovery_id = "rr_" + cycle_id.removeprefix("sc_")
    recovery_dir = root / "runtime" / "recovery"
    artifact = recovery_dir / f"{recovery_id}.json"
    report = {
        "schema_version": 1,
        "kind": "autonomous_cycle_recovery",
        "recovery_id": recovery_id,
        "created_at": utc_now(),
        "status": "recovered_interrupted_cycle",
        "action": "abandoned_and_reselect",
        "interrupted_cycle_id": raw.get("cycle_id"),
        "interrupted_generation": raw.get("generation"),
        "interrupted_phase": raw.get("phase"),
        "recovered_by_generation": recovered_by_generation,
        "artifact": str(artifact),
    }
    existing = _read_recovery_artifact_json(root, artifact)
    if existing is not None and not _same_recovery_decision(existing, report):
        raise RuntimeError("recovery artifact conflicts with existing evidence")
    if existing is None:
        _write_recovery_artifact_if_absent(root, artifact, report)
    write_json(root / "runtime" / "last_recovery.json", report)
    if not journal.remove_if_unchanged(raw):
        # The journal changed (or could not be locked) after inspection, so
        # it may belong to a live cycle. Keep it and require reconciliation.
        blocked = {
            **report,
            "status": "reconciliation_required",
            "action": "block_and_reconcile",
            "reason": "active_cycle_journal_changed_during_recovery",
        }
        write_json(root / "runtime" / "last_recovery.json", blocked)
        return blocked
    return report


def run_reliability_check(root: Path) -> dict[str, Any]:
    """Offline diagnostic for pacing, budget, and interrupted-cycle recovery."""
    root = Path(root).resolve()
    with tempfile.TemporaryDirectory(prefix="sira-reliability-check-") as tmp:
        check_root = Path(tmp)
        store = RuntimeReliabilityStore(check_root)
        checks: dict[str, bool] = {}
        checks["initial_budget_open"] = bool(store.metered_budget(now_epoch=1000.0)["allowed"])
        store.record_metered_attempt(now_epoch=1000.0)
        checks["minimum_interval_blocks"] = store.metered_budget(now_epoch=1050.0)["reason"] == "minimum_interval"
        first = store.record_cycle({"status": "completed", "outcome": "http_503"}, now_epoch=1100.0)
        second = store.record_cycle({"status": "completed", "outcome": "http_503"}, now_epoch=1130.0)
        checks["transient_backoff_grows"] = second["delay_seconds"] > first["delay_seconds"]
        journal = ActiveCycleJournal(check_root)
        journal.start(generation=1, cycle_id="sc_" + "c" * 32, phase="writer_handoff")
        recovery = recover_interrupted_cycle(check_root, recovered_by_generation=2)
        checks["interrupted_cycle_reselected"] = recovery.get("action") == "abandoned_and_reselect" and not journal.path.exists()
        status = "passed" if all(checks.values()) else "failed"
    report = {
        "schema_version": 1,
        "kind": "runtime_reliability_check",
        "policy_version": RELIABILITY_POLICY_VERSION,
        "created_at": utc_now(),
        "status": status,
        "checks": checks,
        "api_requests": 0,
        "metered_model_requests": 0,
        "paid_spending": False,
    }
    artifact = root / "runtime" / "checks" / f"reliability_{uuid4().hex}.json"
    report["artifact"] = str(artifact)
    write_json(artifact, report)
    return report
