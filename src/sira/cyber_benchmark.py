"""Reproducible, public development checks, separate from the private evaluator."""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import platform
import time

from .cyber import DIGEST, DefenseIndex, RULES, StatementRanker, review_window, words
from .storage import RunStore, code_digest, write_json

CASES = Path(__file__).resolve().parents[2] / "benchmarks/cyber_dev.json"


def _cases(index):
    raw = CASES.read_bytes()
    if sha256(raw).hexdigest() != "dac106351026f78861806e720bc7d74210d99f8ff6943dce1b13040207952421":
        raise ValueError("Unexpected cyber dev set digest. Check the training split.")
    cases = json.loads(raw)
    if len(cases) != 24 or sum(c["expected"] is None for c in cases) != 4:
        raise ValueError("Unexpected cyber development set")
    for row in cases:
        if row["expected"] is not None and row["expected"] not in index.outcomes:
            raise ValueError("Unknown development label")
    return cases, sha256(raw).hexdigest()


def _measure(index, cases, lang, expand):
    top1 = top3 = abstained = known = 0
    misses = []
    for row in cases:
        codes = [r["id"] for r in index.search(row[lang], expand=expand)]
        expected = row["expected"]
        if expected is None:
            abstained += int(not codes)
        else:
            known += 1
            top1 += int(codes[:1] == [expected])
            top3 += int(expected in codes)
            if expected not in codes:
                misses.append(expected)
    return {"known": known, "hit_at_1": top1, "hit_at_3": top3, "missed_outcomes": misses,
            "unknown": len(cases) - known, "correct_abstentions": abstained}


def _diagnose(index, cases):
    """Retrieve using only outcome statements, never the example used as input."""
    ranker = StatementRanker()
    dev = {c["expected"] for c in cases}
    metrics = {method: {"hit_at_1": 0, "hit_at_3": 0} for method in ("bm25", "fused")}
    gaps, gains, regressions = [], [], []
    total = 0
    for code, row in index.outcomes.items():
        if code not in dev:
            continue
        for key, text in row["examples"].items():
            lexical, fused = ranker.compare(text)
            total += 1
            for method, results in (("bm25", lexical), ("fused", fused)):
                metrics[method]["hit_at_1"] += int(results[:1] == [code])
                metrics[method]["hit_at_3"] += int(code in results[:3])
            if code not in fused[:3]:
                gaps.append({"example": key, "expected": code, "retrieved": fused[:3]})
                if code in lexical[:3]:
                    regressions.append(key)
            elif code not in lexical[:3]:
                gains.append(key)
    return {"tasks": total, "metrics": metrics, "review_queue": gaps,
            "top3_gains": gains, "top3_regressions": regressions, "activated": False}


def benchmark(root):
    start = time.perf_counter()
    index = DefenseIndex()
    cases, case_hash = _cases(index)
    metrics = {name: {lang: _measure(index, cases, lang, expand) for lang in ("bn", "en")}
               for name, expand in (("lexical", False), ("expanded", True))}
    probes = [
        ({"auth_failures": 4}, "incomplete", []),
        ({"auth_failures": 5}, "review_required", ["DE.AE-03"]),
        ({"logging_gaps": 1, "backup_failures": 2}, "review_required", ["PR.PS-04", "PR.DS-11"]),
        (dict.fromkeys(RULES, 0), "below_thresholds", []),
    ]
    passed = 0
    for counts, status, codes in probes:
        report = review_window(index, counts)
        passed += int(report["status"] == status and
                      [f["reference"]["id"] for f in report["findings"]] == codes)
    data = {"schema": "sira.cyber.dev.v1", "scope": "public development fixtures",
            "catalog_sha256": DIGEST, "dataset_sha256": case_hash, "code_sha256": code_digest(),
            "outcomes": len(index.outcomes), "passages": len(index.passages), "metrics": metrics,
            "statement_only_diagnostic": _diagnose(index, cases),
            "window_checks": {"passed": passed, "total": len(probes)},
            "elapsed_seconds": round(time.perf_counter() - start, 4), "api_requests": 0}
    path = RunStore(root).path / "cyber-benchmark.json"
    write_json(path, data)
    return {**data, "report": str(path)}


def training_examples(root):
    """Export example-to-outcome mappings, excluding every dev outcome."""
    index = DefenseIndex()
    cases, case_hash = _cases(index)
    dev = {c["expected"] for c in cases}
    frequency = Counter(tuple(words(text)) for row in index.outcomes.values()
                        for text in row["examples"].values())
    skipped = 0
    rows = []
    for code, row in index.outcomes.items():
        if code in dev:
            continue
        for key, example in row["examples"].items():
            if frequency[tuple(words(example))] > 1:
                skipped += 1
                continue
            rows.append({"example_id": key, "outcome_id": code, "source": index.source,
                         "instruction": "Identify the NIST CSF outcome illustrated by this example.",
                         "input": example, "answer": row["statement"] + " [" + code + "]"})
    path = RunStore(root).path / "cyber-training-candidates.json"
    write_json(path, {"status": "review_required", "dataset_sha256": case_hash,
                      "catalog_sha256": DIGEST, "source_sha256": index.source_hash, "rows": rows})
    return {"status": "review_required", "examples": len(rows),
            "excluded_duplicates": skipped, "file": str(path)}


def hardware():
    result = {"python": platform.python_version(), "machine": platform.machine(), "gpus": []}
    try:
        import torch
    except (ImportError, OSError):
        return {**result, "status": "torch_unavailable"}
    result["torch"] = str(torch.__version__)
    try:
        if torch.cuda.is_available():
            for number in range(torch.cuda.device_count()):
                gpu = torch.cuda.get_device_properties(number)
                result["gpus"].append({"name": gpu.name, "vram_bytes": gpu.total_memory,
                                       "capability": [gpu.major, gpu.minor]})
    except (RuntimeError, OSError, AssertionError):
        return {**result, "status": "cuda_probe_failed"}
    return {**result, "status": "cuda_available" if result["gpus"] else "cpu_only"}
