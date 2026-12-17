"""Replay source-linked retrieval failures and measure transfer on public cases."""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

from .cyber import DefenseIndex, DIGEST, ID, StatementRanker, words
from .storage import RunStore, write_json

BENCHMARKS = Path(__file__).resolve().parents[2] / "benchmarks"
BASELINE_HASH = "1861a485f22aa6afd016753488a5261d861dd2f87e42c72553ed120e1b1dd2cc"


def snapshot(index):
    raw = (BENCHMARKS / "cyber_baseline.json").read_bytes()
    if sha256(raw).hexdigest() != BASELINE_HASH:
        raise ValueError("Unexpected baseline digest")
    report = json.loads(raw)
    if report["catalog_sha256"] != DIGEST:
        raise ValueError("Baseline and catalog versions differ")
    lessons = {}
    for gap in report["statement_only_diagnostic"]["review_queue"]:
        key = gap["example"]
        evidence = index.evidence(key)
        if evidence["id"] != gap["expected"]:
            raise ValueError("Baseline example label differs from source")
        lessons[key] = {"outcome": evidence["id"], "excerpt_sha256": evidence["excerpt_sha256"],
                        "previous_results": gap["retrieved"]}
    return {"schema": "sira.cyber.experience.v1", "catalog_sha256": DIGEST,
            "baseline_sha256": BASELINE_HASH, "lessons": lessons}


class ExperienceSearch:
    def __init__(self, root):
        self.catalog = DefenseIndex()
        memory = snapshot(self.catalog)
        self.path = root / "memory" / "cyber" / (BASELINE_HASH + ".json")
        if self.path.exists():
            if json.loads(self.path.read_bytes()) != memory:
                raise ValueError("Stored cyber experience differs from its source")
        else:
            write_json(self.path, memory)
        self.ranker = StatementRanker()
        self.lessons = {key: self.catalog.evidence(key) for key in memory["lessons"]}
        self.vectors = {key: self.ranker.vector(row["excerpt"]) for key, row in self.lessons.items()}

    def rank(self, question):
        _, baseline = self.ranker.compare(question)
        if ID.search(question):
            return baseline, baseline, None
        query = self.ranker.vector(question)
        nearest = max(self.vectors, key=lambda k: self._similarity(query, self.vectors[k]))
        if self._similarity(query, self.vectors[nearest]) < 0.45:
            return baseline, baseline, None
        code = self.lessons[nearest]["id"]
        return baseline, [code, *(k for k in baseline if k != code)], nearest

    @staticmethod
    def _similarity(left, right):
        return sum(weight * right.get(feature, 0) for feature, weight in left.items())

    def context(self, question):
        _, ranking, key = self.rank(question)
        return {"mode": "experimental_english", "evidence": [self.catalog.evidence(k) for k in ranking[:3]],
                "experience": self.lessons.get(key), "learned_examples": len(self.lessons)}

    def measure(self, cases):
        before = after = applied = 0
        gains, regressions, errors = [], [], []
        for case_id, expected, question in cases:
            base, candidate, key = self.rank(question)
            was, now = expected in base[:3], expected in candidate[:3]
            before += was
            after += now
            applied += key is not None
            if now and not was:
                gains.append(case_id)
            if was and not now:
                regressions.append(case_id)
            if not now:
                errors.append(case_id)
        return {"tasks": len(cases), "baseline_top3": before, "candidate_top3": after,
                "memory_used": applied, "gains": gains, "regressions": regressions, "misses": errors}


def evaluate(root):
    search = ExperienceSearch(root)
    examples = [(key, row["id"], row["excerpt"]) for key, row in search.lessons.items()]
    fixture = (BENCHMARKS / "cyber_transfer.json").read_bytes()
    test = json.loads(fixture)
    fresh = [(f"transfer-{n}", code, q) for n, (code, q) in enumerate(test, 1)]
    seen = {tuple(words(text)) for _, text, _ in search.catalog.passages.values()}
    if any(c not in search.catalog.outcomes or tuple(words(q)) in seen for _, c, q in fresh):
        raise ValueError("Invalid transfer fixture")
    # Count each unambiguous source example once, excluding the memorized inputs.
    remaining = [(k, c, t) for k, (c, t, _) in search.catalog.passages.items() if k != c]
    freq = Counter(tuple(words(t)) for _, _, t in remaining)
    remaining = [(k, c, t) for k, c, t in remaining
                 if k not in search.lessons and freq[tuple(words(t))] == 1]
    data = {"schema": "sira.cyber.experience_eval.v1", "baseline_sha256": BASELINE_HASH,
            "transfer_sha256": sha256(fixture).hexdigest(),
            "catalog_sha256": DIGEST, "replay": search.measure(examples),
            "new_wording": search.measure(fresh), "other_catalog_examples": search.measure(remaining)}
    path = RunStore(root).path / "cyber-experience.json"
    write_json(path, data)
    return {**data, "report": str(path)}
