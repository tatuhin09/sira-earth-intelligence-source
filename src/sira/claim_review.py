"""Local, staged claim proposals and owner decisions. No active knowledge writes."""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3

from . import library
from .claim_independence import Evidence, assess_independence, required_text
from .models import utc_now

MAX_EVIDENCE = 12
MAX_PROPOSAL_BYTES = 1024 * 1024
REVIEW_POLICY = "source_independence_v1"


class ClaimReviewStore:
    def __init__(self, root: Path):
        self.root = root
        self.directory = root / "memory" / "claim_review"

    def _connect(self) -> sqlite3.Connection:
        if self.directory.parent.is_symlink() or self.directory.is_symlink():
            raise ValueError("unsafe claim review directory")
        self.directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        if self.directory.stat().st_mode & 0o077:
            raise ValueError("claim review directory must be private to its owner")
        database = self.directory / "queue.sqlite3"
        fd = os.open(database, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        connection = sqlite3.connect(database)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS proposals (
                    id TEXT PRIMARY KEY,
                    candidate TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'quarantined'
                        CHECK (status IN ('quarantined', 'owner_approved', 'rejected')),
                    decision TEXT
                )
            """)
        except sqlite3.Error:
            connection.close()
            raise
        return connection

    def propose_file(self, path: Path) -> dict:
        with path.open("rb") as source:
            contents = source.read(MAX_PROPOSAL_BYTES + 1)
        if len(contents) > MAX_PROPOSAL_BYTES:
            raise ValueError("proposal file exceeds 1 MiB")
        try:
            data = json.loads(contents)
        except (ValueError, UnicodeError, RecursionError):
            raise ValueError("proposal file must contain a JSON object") from None
        return self.propose(data)

    def propose(self, data: object) -> dict:
        if not isinstance(data, dict) or data.keys() - {"claim", "evidence", "library_query"}:
            raise ValueError("proposal accepts only claim, evidence and library_query")
        claim = required_text(data.get("claim"), 2000, "claim")
        submitted = data.get("evidence", [])
        if not isinstance(submitted, list) or len(submitted) > MAX_EVIDENCE:
            raise ValueError("evidence must be a list of at most 12 entries")
        evidence = [Evidence.submitted(item) for item in submitted]
        if "library_query" in data:
            query = required_text(data["library_query"], 300, "library query")
            if len(evidence) == MAX_EVIDENCE:
                raise ValueError("leave room for library evidence within the 12-entry limit")
            rows = library.search(self.root, query, limit=MAX_EVIDENCE - len(evidence), evidence_only=True)
            evidence.extend(Evidence.from_library(row) for row in rows)
        candidate = {
            "claim": claim,
            "evidence": [{**asdict(item), "content_sha256": item.content_sha256} for item in evidence],
            "independence": assess_independence(evidence),
            "review_policy": REVIEW_POLICY,
        }
        payload = json.dumps(candidate, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        proposal_id = sha256(payload.encode("utf-8")).hexdigest()
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR IGNORE INTO proposals(id, candidate, created_at) VALUES (?, ?, ?)",
                       (proposal_id, payload, utc_now()))
            return self._view(self._load(db, proposal_id))

    @staticmethod
    def _load(db: sqlite3.Connection, proposal_id: str) -> sqlite3.Row:
        if not re.fullmatch(r"[0-9a-f]{64}", proposal_id):
            raise ValueError("invalid claim proposal ID")
        row = db.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
        if row is None:
            raise ValueError("claim proposal not found")
        return row

    @staticmethod
    def _view(row: sqlite3.Row, *, detail: bool = False) -> dict:
        candidate = json.loads(row["candidate"])
        result = {"id": row["id"], "status": row["status"], "created_at": row["created_at"],
                  "evidence_count": len(candidate["evidence"]),
                  "possible_independent_sources": candidate["independence"]["possible_independent_sources"]}
        if detail:
            result.update(candidate)
            result["evidence"] = [{"number": i, **item} for i, item in enumerate(candidate["evidence"], 1)]
            result["decision"] = json.loads(row["decision"]) if row["decision"] else None
        return result

    def list(self, *, status: str = "quarantined", limit: int = 20) -> list[dict]:
        if status not in ("quarantined", "owner_approved", "rejected") or not 1 <= limit <= 100:
            raise ValueError("invalid claim queue filter")
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM proposals WHERE status = ? ORDER BY created_at, id LIMIT ?", (status, limit))
            return [self._view(row) for row in rows]

    def show(self, proposal_id: str) -> dict:
        with closing(self._connect()) as db:
            return self._view(self._load(db, proposal_id), detail=True)

    def review(self, proposal_id: str, *, approve: bool, support: tuple[int, ...] = (),
               note: str = "") -> dict:
        if not isinstance(note, str) or len(note) > 500:
            raise ValueError("review note must be at most 500 characters")
        with closing(self._connect()) as db, db:
            row = self._load(db, proposal_id)
            if row["status"] != "quarantined":
                raise ValueError("claim proposal already reviewed")
            if approve:
                candidate = json.loads(row["candidate"])
                if candidate["review_policy"] != REVIEW_POLICY:
                    raise ValueError("claim proposal uses an unsupported review policy")
                assessment = candidate["independence"]
                if (len(support) != 2 or any(type(i) is not int or i not in assessment["eligible"] for i in support)
                        or len({assessment["groups"][i - 1] for i in support}) != 2):
                    raise ValueError("select two eligible evidence items from distinct origin groups")
            elif support:
                raise ValueError("support is available only when approving a proposal")
            status = "owner_approved" if approve else "rejected"
            decision = json.dumps({"status": status, "reviewed_at": utc_now(), "support": support,
                                   "note": note.strip()}, ensure_ascii=False)
            updated = db.execute(
                "UPDATE proposals SET status = ?, decision = ? WHERE id = ? AND status = 'quarantined'",
                (status, decision, proposal_id))
            if updated.rowcount != 1:
                raise ValueError("claim proposal already reviewed")
            return self._view(self._load(db, proposal_id))
