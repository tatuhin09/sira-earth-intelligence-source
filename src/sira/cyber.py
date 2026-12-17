"""Offline defensive evidence retrieval and aggregate activity review."""
from collections import Counter
from hashlib import sha256
import json
from math import log
from pathlib import Path
import re
import unicodedata

CATALOG = Path(__file__).with_name("cyber_csf.json")
DIGEST = "f68d9a51afcd463e196037f84230469723e45faaab5464c902c0689d0b4825cc"
IGNORE = set("for what how which who where why does will there are can i with to and from data is be a of in when our we the do should".split())
# Query vocabulary only. Output text comes from the pinned catalog.
TERMS = {
    "ব্যাকআপ": "backups", "backup": "backups", "কপি": "copies",
    "ফিরিয়ে": "restoration", "পুনরুদ্ধার": "recovery restoration", "রিস্টোর": "restoration",
    "অখণ্ডতা": "integrity", "পরীক্ষা": "tested", "যাচাই": "verified",
    "গোপনীয়তা": "confidentiality", "সংরক্ষিত": "rest", "আদানপ্রদান": "transit",
    "লগ": "log records", "logs": "log records", "লগইন": "authenticated",
    "প্রমাণীকরণ": "authenticated authentication", "mfa": "multifactor authentication",
    "অ্যাক্সেস": "access", "অনুমতি": "permissions", "ন্যূনতম": "least privilege",
    "সরবরাহকারী": "suppliers", "সরবরাহ": "supply", "শৃঙ্খল": "chain",
    "ঝুঁকি": "risk", "নীতি": "policy", "ঝুঁকির": "risk", "সহনশীলতা": "tolerance",
    "সফটওয়্যার": "software", "হার্ডওয়্যার": "hardware", "তালিকা": "inventories",
    "inventory": "inventories", "নেটওয়ার্ক": "networks", "পর্যবেক্ষণ": "monitored",
    "প্রশিক্ষণ": "training", "ঘটনা": "incident", "ঘটনার": "incident",
    "তদন্ত": "investigation", "মূল": "root", "কারণ": "cause",
    "মেটাডেটা": "metadata", "প্রমাণ": "provenance", "সংরক্ষণ": "preserved",
    "অগ্রাধিকার": "prioritized", "দায়িত্ব": "responsibilities",
    "সতর্কতা": "events", "উৎস": "sources", "সমন্বয়": "correlated",
    "নিরাপদ": "secure", "উন্নয়ন": "development", "ডেভেলপমেন্ট": "development",
    "বিচ্ছিন্ন": "contained", "পুনরায়": "restored", "স্বাভাবিক": "normal",
    "অবস্থা": "status", "ঘোষণা": "declared", "মানদণ্ড": "criteria",
}
TERMS = {unicodedata.normalize("NFC", k): v for k, v in TERMS.items()}
WORD = re.compile(r"[a-z0-9]+|[\u0980-\u09e3\u09f0-\u09ff]+")
ID = re.compile(r"\b[A-Z]{2}\.[A-Z]{2}-\d{2}(?:\.\d+)?\b", re.I)


def words(text):
    return WORD.findall(unicodedata.normalize("NFC", text.casefold()))


class DefenseIndex:
    """BM25 over individual outcomes and examples, grouped by CSF subcategory."""

    def __init__(self, *, statements_only=False):
        raw = CATALOG.read_bytes()
        if sha256(raw).hexdigest() != DIGEST:
            raise ValueError("CSF catalog integrity check failed")
        data = json.loads(raw)
        self.source = data["source"]
        self.source_hash = data["source_sha256"]
        self.outcomes = data["outcomes"]
        self.passages = {}
        frequency = Counter()
        for code, row in self.outcomes.items():
            examples = [] if statements_only else row["examples"].items()
            for key, text in [(code, row["statement"]), *examples]:
                counts = Counter(words(text))
                frequency.update(counts.keys())
                self.passages[key] = (code, text, counts)
        size = len(self.passages)
        self.average = sum(c.total() for _, _, c in self.passages.values()) / size
        self.idf = {t: log((size + 1) / (n + 0.5)) for t, n in frequency.items()}

    def evidence(self, key):
        code, text, _ = self.passages[key]
        row = self.outcomes[code]
        return {"id": code, "function": row["function"], "category": row["category"],
                "outcome": row["statement"], "passage_id": key, "excerpt": text,
                "excerpt_sha256": sha256(text.encode()).hexdigest(), "url": self.source}

    def search(self, question, limit=3, *, expand=True):
        if not 1 <= len(question.strip()) <= 500 or not 1 <= limit <= 10:
            raise ValueError("Expected a 1–500 character question and limit 1–10")
        ids = list(dict.fromkeys(ID.findall(question.upper())))
        if ids:
            return [self.evidence(key) for key in ids if key in self.passages][:limit]
        tokens = set()
        for term in words(question):
            tokens.update(TERMS.get(term, term).split() if expand else [term])
        terms = (tokens - IGNORE) & self.idf.keys()
        best = {}
        for key, (code, _, counts) in self.passages.items():
            matched = terms & counts.keys()
            if not matched or max(self.idf[t] for t in matched) < 1.5:
                continue
            scale = 1.2 * (0.25 + 0.75 * counts.total() / self.average)
            score = sum(self.idf[t] * 2.2 * counts[t] / (counts[t] + scale) for t in sorted(matched))
            if code not in best or score > best[code][0]:
                best[code] = (score, key)
        ranked = sorted(best.values(), key=lambda pair: (-pair[0], pair[1]))
        return [self.evidence(key) for _, key in ranked[:limit]]

    def context(self, question, limit=3):
        hits = self.search(question, limit)
        return {"status": "references_found" if hits else "insufficient_evidence",
                "source_sha256": self.source_hash, "evidence": hits}

    def related(self, code):
        code = code.upper()
        if code not in self.outcomes:
            raise ValueError("Unknown CSF outcome")
        category = code.split("-")[0]
        return {"evidence": self.evidence(code), "category_id": category,
                "siblings": [k for k in self.outcomes if k.startswith(category + "-") and k != code],
                "examples": self.outcomes[code]["examples"]}


# Thresholds and actions are local triage heuristics. CSF supplies related outcomes.
RULES = {
    "auth_failures": (5, "DE.AE-03", "Compare failed sign-ins with other identity logs and expected activity."),
    "unexpected_admin_grants": (1, "PR.AA-05", "Check privileged changes against approved access requests."),
    "logging_gaps": (1, "PR.PS-04", "Check collector health and document missing intervals."),
    "backup_failures": (1, "PR.DS-11", "Check the last successful backup and schedule a restore test."),
    "endpoint_alerts": (1, "RS.MA-02", "Validate endpoint alerts with the incident response team."),
    "network_anomalies": (1, "DE.CM-01", "Compare the reported activity with normal service traffic."),
}


def review_window(index, counts):
    """Review a single, already aggregated 15-minute window. No raw event text."""
    if not isinstance(counts, dict) or not counts or not counts.keys() <= RULES.keys():
        raise ValueError("Expected recognized aggregate event counters")
    if any(type(v) is not int or not 0 <= v <= 10**9 for v in counts.values()):
        raise ValueError("Invalid event count")
    findings = []
    for signal, (threshold, code, action) in RULES.items():
        if counts.get(signal, 0) >= threshold:
            findings.append({"signal": signal, "count": counts[signal], "threshold": threshold,
                             "suggestion": action, "reference": index.evidence(code)})
    missing = sorted(RULES.keys() - counts.keys())
    status = "review_required" if findings else ("incomplete" if missing else "below_thresholds")
    return {"status": status, "window_minutes": 15, "unreported": missing, "findings": findings,
            "basis": "Local review thresholds, with related NIST CSF outcomes", "actions_taken": []}


def _strict_object(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("Duplicate field")
    return dict(pairs)


def review_events(index, stream):
    """Group normalized, disjoint counter increments from a single scope."""
    buckets = {}
    for line_no in range(1, 10002):
        line = stream.readline(513)
        if not line:
            break
        if line_no > 10000 or len(line) > 512:
            raise ValueError("Event batch exceeds limits")
        try:
            row = json.loads(line, object_pairs_hook=_strict_object)
            if not isinstance(row, dict) or set(row) != {"at", "signal", "count"}:
                raise ValueError
            at, signal, count = row["at"], row["signal"], row["count"]
            if type(at) is not int or not 0 <= at < 253402300800:
                raise ValueError
            if not isinstance(signal, str) or signal not in RULES:
                raise ValueError
            if type(count) is not int or not 0 <= count <= 10**9:
                raise ValueError
        except ValueError:
            raise ValueError(f"Invalid normalized event on line {line_no}") from None
        window = buckets.setdefault(at - at % 900, Counter())
        if len(buckets) > 96:
            raise ValueError("At most 96 windows per batch")
        window[signal] += count
    if not buckets:
        raise ValueError("Empty event batch")
    return {"windows": [{"start_unix": at, **review_window(index, counts)}
                        for at, counts in sorted(buckets.items())]}


class StatementRanker:
    """Experimental English retrieval using only CSF outcome statements."""

    def __init__(self):
        self.index = DefenseIndex(statements_only=True)
        docs = {code: self._features(text) for code, (_, text, _) in self.index.passages.items()}
        frequency = Counter(t for features in docs.values() for t in features)
        self.weights = {t: log((1 + len(docs)) / (1 + n)) for t, n in frequency.items()}
        self.vectors = {code: self._unit(features) for code, features in docs.items()}

    @staticmethod
    def _features(text):
        return {word[i:i+n] for word in words(text) if word not in IGNORE
                for n in (3, 4, 5) for i in range(len(word) - n + 1)}

    def _unit(self, features):
        vector = {t: self.weights[t] for t in sorted(features) if t in self.weights}
        norm = sum(x*x for x in vector.values()) ** 0.5 or 1
        return {t: x / norm for t, x in vector.items()}

    def vector(self, text):
        return self._unit(self._features(text))

    def compare(self, text):
        lexical = [hit["id"] for hit in self.index.search(text, 10, expand=False)]
        if ID.search(text):
            return lexical, lexical
        q = self.vector(text)
        scores = {key: sum(weight * q.get(t, 0) for t, weight in doc.items())
                  for key, doc in self.vectors.items()}
        character = sorted((k for k in scores if scores[k] > 0), key=lambda k: -scores[k])
        fused = Counter()
        for ranking in (character[:10], lexical):
            for rank, key in enumerate(ranking, 1):
                fused[key] += 1 / (3 + rank)
        return lexical, sorted(fused, key=lambda k: (-fused[k], k))
