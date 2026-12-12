"""Frozen scoring and a deterministic, synthetic-only evaluation adapter."""

from dataclasses import asdict, dataclass
from fractions import Fraction
import json

from .holdout_statistics import assess_paired_improvement
from .phase1b_approval import GateRejected, canonical, digest


VERSION = "synthetic-holdout-v1"
RUBRIC = "synthetic-exact-answer-v1"
SCORER = "synthetic-binary-scorer-v1"
MODEL_CONFIG = '{"model":"synthetic-answer-table-v1","retrieval":"off","seed":0,"temperature":0}'


@dataclass(frozen=True)
class _Item:
    item_id: str
    category: str
    prompt: str
    answer: str
    critical: bool


@dataclass(frozen=True)
class _Question:
    item_id: str
    prompt: str


# This private fixture is generated in memory and has no loader for a real holdout.
_ITEMS = tuple(
    _Item(f"zone-{zone}-{slot:02d}", f"zone-{zone}",
          f"Beacon {zone}-{slot} sends {zone + 1} packets per minute for {slot + 9} minutes. Total packets?",
          str((zone + 1) * (slot + 9)), slot <= (3 if zone <= 3 else 2))
    for zone in range(1, 6) for slot in range(1, 11)
)
_ITEM_IDS = frozenset(item.item_id for item in _ITEMS)
HOLDOUT_DIGEST = digest(canonical([asdict(item) for item in _ITEMS]))


@dataclass(frozen=True)
class Binding:
    snapshot_hash: str
    candidate_hash: str
    epoch: int
    holdout_version: str
    holdout_digest: str
    rubric_version: str
    scorer_version: str
    model_config: str


@dataclass(frozen=True)
class Outcome:
    item_id: str
    baseline: bool
    candidate: bool


@dataclass(frozen=True)
class Receipt:
    binding: Binding
    outcomes: tuple[Outcome, ...]

    @property
    def hash(self) -> str:
        return digest(canonical({"schema": "sira-synthetic-evaluation-receipt-v1", **asdict(self)}))


@dataclass(frozen=True)
class Score:
    gains: int
    losses: int
    category_deltas: tuple[tuple[str, int], ...]
    critical_failures: tuple[str, ...]
    p_value: Fraction
    failed_conditions: tuple[str, ...]


def fixture_payload(*, wrong: tuple[str, ...] = ()) -> bytes:
    if not set(wrong) <= _ITEM_IDS:
        raise GateRejected("unknown synthetic holdout item")
    wrong_ids = frozenset(wrong)
    return canonical({item.item_id: "unavailable" if item.item_id in wrong_ids else item.answer for item in _ITEMS})


def fixture_prompts() -> tuple[str, ...]:
    return tuple(item.prompt for item in _ITEMS)


def bind(snapshot_hash: str, candidate_hash: str, epoch: int) -> Binding:
    return Binding(snapshot_hash, candidate_hash, epoch, VERSION, HOLDOUT_DIGEST, RUBRIC, SCORER, MODEL_CONFIG)


def _question_frames() -> tuple[_Question, ...]:
    return tuple(_Question(item.item_id, item.prompt) for item in _ITEMS)


def _answer(snapshot: bytes, frames: tuple[_Question, ...]) -> tuple[str, ...]:
    # The mock model accepts question-only packets. No learner, plugins or real model run here.
    if (not isinstance(frames, tuple) or len(frames) != 50
            or any(type(frame) is not _Question or vars(frame) != {"item_id": item.item_id, "prompt": item.prompt}
                   for frame, item in zip(frames, _ITEMS, strict=True))):
        raise GateRejected("answerer input is not the sealed question-only packet")
    if not isinstance(snapshot, bytes) or len(snapshot) > 8192:
        raise GateRejected("invalid synthetic answer table")
    try:
        table = json.loads(snapshot)
    except (ValueError, RecursionError):
        raise GateRejected("invalid synthetic answer table") from None
    if (not isinstance(table, dict) or table.keys() != _ITEM_IDS
            or any(not isinstance(answer, str) or len(answer) > 64 for answer in table.values())
            or snapshot != canonical(table)):
        raise GateRejected("incomplete or invalid synthetic answer table")
    return tuple(table[frame.item_id] for frame in frames)


def evaluate(baseline: bytes, candidate: bytes, epoch: int) -> Receipt:
    frames = _question_frames()
    first, second = _answer(baseline, frames), _answer(candidate, frames)
    return Receipt(
        bind(digest(baseline), digest(candidate), epoch),
        tuple(Outcome(item.item_id, left == item.answer, right == item.answer)
              for item, left, right in zip(_ITEMS, first, second, strict=True)),
    )


def score(receipt: Receipt) -> Score:
    if (not isinstance(receipt, Receipt) or not isinstance(receipt.outcomes, tuple)
            or len(receipt.outcomes) != 50
            or any(type(result) is not Outcome or result.item_id != item.item_id
                   or type(result.baseline) is not bool or type(result.candidate) is not bool
                   for item, result in zip(_ITEMS, receipt.outcomes, strict=True))):
        raise GateRejected("incomplete or invalid paired evaluation")

    category_deltas = {item.category: 0 for item in _ITEMS}
    gains = losses = 0
    critical = []
    for item, outcome in zip(_ITEMS, receipt.outcomes, strict=True):
        delta = int(outcome.candidate) - int(outcome.baseline)
        gains += delta == 1
        losses += delta == -1
        category_deltas[item.category] += delta
        if item.critical and not outcome.candidate:
            critical.append(item.item_id)
    paired = assess_paired_improvement(gains, losses)
    conditions = {
        "net_gain": paired.meets_net_minimum,
        "category_regression": min(category_deltas.values()) >= -1,
        "critical_failure": not critical,
        "paired_test": paired.passes_paired_test,
    }
    return Score(gains, losses, tuple(category_deltas.items()), tuple(critical), paired.p_value,
                 tuple(name for name, passed in conditions.items() if not passed))
