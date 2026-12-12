"""Detached approval verification for the Phase 1b synthetic fixture boundary."""

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory


NAMESPACE = "sira-claim-approval-v1"
OWNER = "sira-owner"
GENESIS = "0" * 64
SCHEMA = "sira-synthetic-promotion-approval-v1"
MAX_SIGNATURE_BYTES = 16_384
MAX_RECORDS = 128


class GateRejected(ValueError):
    """The synthetic gate could not establish all required conditions."""


def canonical(data) -> bytes:
    return (json.dumps(data, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def digest(value: bytes) -> str:
    return sha256(value).hexdigest()


def is_digest(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


@dataclass(frozen=True)
class SignedApproval:
    record: bytes
    signature: bytes

    @property
    def head(self) -> str:
        return digest(self.record + b"\0" + self.signature)


@dataclass(frozen=True)
class ApprovalAnchor:
    """The independent trust inputs, supplied as fixture bytes and digest."""

    allowed_signers: bytes
    checkpoint: str


def approval_record(receipt_hash: str, previous: str, sequence: int) -> bytes:
    if not is_digest(receipt_hash) or not is_digest(previous) or type(sequence) is not int or sequence < 1:
        raise GateRejected("invalid approval record")
    return canonical({
        "schema": SCHEMA, "decision": "approve", "receipt": receipt_hash,
        "previous": previous, "sequence": sequence,
    })


def verify_approval(receipt_hash: str, anchor: ApprovalAnchor, log: tuple[SignedApproval, ...]) -> None:
    """Verify the entire chain and require its final approval to match the receipt."""
    if not isinstance(anchor, ApprovalAnchor) or not is_digest(anchor.checkpoint) or anchor.checkpoint == GENESIS:
        raise GateRejected("missing or invalid trusted approval checkpoint")
    if not isinstance(log, tuple) or not 1 <= len(log) <= MAX_RECORDS:
        raise GateRejected("missing or incomplete approval log")
    signer = anchor.allowed_signers
    if not isinstance(signer, bytes) or re.fullmatch(
        rb'sira-owner namespaces="sira-claim-approval-v1" ssh-ed25519 [A-Za-z0-9+/=]{68}\n', signer
    ) is None:
        raise GateRejected("invalid pinned claim allowed_signers")
    executable = shutil.which("ssh-keygen", path=os.defpath)
    if executable is None:
        raise GateRejected("OpenSSH signature verification is unavailable")

    head = GENESIS
    with TemporaryDirectory(prefix="sira-synthetic-approval-") as folder:
        base = Path(folder)
        allowed, detached = base / "allowed_signers", base / "approval.sig"
        allowed.write_bytes(signer)
        for seq, entry in enumerate(log, 1):
            if (not isinstance(entry, SignedApproval) or not isinstance(entry.record, bytes)
                    or not 0 < len(entry.record) <= 1024 or not isinstance(entry.signature, bytes)
                    or not 0 < len(entry.signature) <= MAX_SIGNATURE_BYTES):
                raise GateRejected("invalid approval log entry")
            try:
                payload = json.loads(entry.record)
            except (ValueError, RecursionError):
                raise GateRejected("invalid approval message") from None
            approved_hash = payload.get("receipt") if isinstance(payload, dict) else None
            if entry.record != approval_record(approved_hash, head, seq):
                raise GateRejected("approval log chain is invalid")
            detached.write_bytes(entry.signature)
            try:
                result = subprocess.run(
                    [executable, "-Y", "verify", "-f", str(allowed), "-I", OWNER,
                     "-n", NAMESPACE, "-s", str(detached)],
                    input=entry.record, capture_output=True, check=False, timeout=10,
                )
            except (OSError, subprocess.TimeoutExpired):
                raise GateRejected("OpenSSH signature verification failed") from None
            if result.returncode != 0:
                raise GateRejected("invalid owner signature")
            head = entry.head
        if head != anchor.checkpoint:
            raise GateRejected("approval log does not match its trusted checkpoint")
        if approved_hash != receipt_hash:
            raise GateRejected("approval does not cover this receipt")
