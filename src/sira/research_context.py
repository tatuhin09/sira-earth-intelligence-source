"""Bounded retrieval for a citation-ready context without model/tool execution."""
from __future__ import annotations

from pathlib import Path
import re
import sqlite3
import unicodedata

from . import library
from .memory_first import resolve_memory_first
from .models import canonical_url
from .papers import Paper
from .providers.wikimedia import KnowledgeRecord
from .research_contracts import ResearchRequest
from .research_orchestrator import execute_research

MAX_RESULTS = 10
MAX_SNIPPET_CHARS = 500
_PUBLIC_SOURCES = {"public_reference": "knowledge_search", "public_papers": "paper_search"}


def _query_plan(question: str) -> list[str]:
    # Preserve the user's full question. Additional queries stay local.
    pieces = re.split(r"[?;।]+|\s+(?:and|এবং)\s+", question, flags=re.IGNORECASE)
    distinct = {question.casefold(): question}
    for piece in pieces:
        query = piece.strip(" ,")
        if len(query.split()) >= 2:
            distinct.setdefault(query.casefold(), query)
        if len(distinct) == 3:
            break
    return list(distinct.values())


def reciprocal_rank_fusion(rankings: list[list[dict]]) -> list[dict]:
    """Fuse ranked candidates by stable source ID, counting one vote per list.

    Adapted from the MIT-licensed LlamaIndex query fusion retriever.
    See docs/RESEARCH_CONTEXT.md for source and notice.
    """
    scores: dict[str, float] = {}
    rows: dict[str, dict] = {}
    for ranking in rankings:
        seen: set[str] = set()
        for row in ranking:
            key = row["source_key"]
            if key in seen:
                continue
            seen.add(key)
            rows.setdefault(key, row)
            scores[key] = scores.get(key, 0.0) + 1.0 / (60 + len(seen))
    ordered = sorted(scores, key=lambda key: (-scores[key], key))
    return [{**rows[key], "ranking_score": round(scores[key], 8)} for key in ordered]


def _library_rankings(root: Path, queries: list[str]) -> tuple[list[list[dict]], dict]:
    rankings = []
    unavailable = False
    for query in queries:
        try:
            excerpts = library.search(root, query, limit=MAX_RESULTS, evidence_only=True)
        except (library.LibraryError, sqlite3.Error, OSError):
            unavailable = True
            continue
        rankings.append([
            {
                "source_key": f"library:{row['relpath']}:{row['ordinal']}:{row['file_sha256']}",
                "kind": "library_excerpt",
                "text": row["text"][:MAX_SNIPPET_CHARS],
                "verification": "source_only",
                "provenance": {key: row[key] for key in (
                    "collection", "source", "relpath", "ordinal", "char_start", "file_sha256", "trust"
                )},
            }
            for row in excerpts
        ])
    status = "partial" if unavailable and any(rankings) else (
        "unavailable" if unavailable and not rankings else "completed" if any(rankings) else "no_results"
    )
    return rankings, {"status": status, "queries": queries, "api_requests": 0}


def _memory(context: dict) -> list[dict]:
    return [
        {
            "source_key": f"memory:{row['knowledge_key']}",
            "kind": "memory_claim",
            "text": row["claim"],
            "verification": "previously_verified",
            "provenance": row["provenance"],
        }
        for row in context["results"]
    ]


def _public_candidate(record: object) -> dict | None:
    if isinstance(record, Paper):
        text, kind = record.abstract or record.title, "paper_metadata"
    elif isinstance(record, KnowledgeRecord):
        text, kind = record.description or record.title, "reference_metadata"
    else:
        return None
    try:
        url = canonical_url(record.url)
    except ValueError:
        return None
    if len(url) > 1024:
        return None
    provenance = {"url": url, "provider": record.provider, "retrieved_at": record.retrieved_at}
    source_key = f"public:{url}"
    if isinstance(record, Paper) and record.doi:
        provenance["doi"] = record.doi
        doi = record.doi.casefold().removeprefix("https://doi.org/")
        source_key = f"doi:{doi}"
    return {
        "source_key": source_key,
        "kind": kind,
        "title": record.title[:200],
        "text": text[:MAX_SNIPPET_CHARS],
        "verification": "metadata_only",
        "provenance": provenance,
    }


def build_research_context(
    root: Path, question: str, *, public_reference: bool = False, public_papers: bool = False,
    limit: int = 6,
) -> dict:
    """Retrieve reviewed memory, local excerpts and opt-in public metadata."""
    if not isinstance(question, str):
        raise ValueError("Research question must be text")
    question = " ".join(unicodedata.normalize("NFKC", question).split())
    if not 2 <= len(question) <= 300 or type(limit) is not int or not 1 <= limit <= MAX_RESULTS:
        raise ValueError("Research context requires a 2..300 character question and limit 1..10")
    if type(public_reference) is not bool or type(public_papers) is not bool:
        raise ValueError("Public search settings must be boolean")

    queries = _query_plan(question)
    rankings, library_state = _library_rankings(root, queries)
    try:
        memory = resolve_memory_first(root, question, limit=3)
    except (OSError, sqlite3.Error):
        memory = {"status": "unavailable", "reason": "memory_lookup_failed", "results": []}
    rankings.append(_memory(memory))
    sources = {
        "local_library": library_state,
        "verified_memory": {"status": memory["status"], "reason": memory["reason"], "api_requests": 0},
    }
    enabled = {"public_reference": public_reference, "public_papers": public_papers}
    for source, capability in _PUBLIC_SOURCES.items():
        if not enabled[source]:
            sources[source] = {"status": "disabled", "api_requests": 0}
            continue
        request = ResearchRequest(question, capability, max_results=3, allow_metered=False)
        result = execute_research(root, request)
        sources[source] = {
            "status": result["status"], "api_requests": result["api_requests"],
            "providers_attempted": result["providers_attempted"],
        }
        rankings.append([row for item in result["records"] if (row := _public_candidate(item)) is not None])
        if result["status"] == "cancelled":
            break

    evidence = reciprocal_rank_fusion(rankings)[:limit]
    citations = [{"citation_id": f"E{index}", **row} for index, row in enumerate(evidence, start=1)]
    cancelled = any(source["status"] == "cancelled" for source in sources.values())
    return {
        "schema": "sira.research_context.v1",
        "status": "cancelled" if cancelled else "context_ready" if citations else "insufficient_evidence",
        "question": question,
        "sources": sources,
        "evidence": citations,
        "api_requests": sum(source["api_requests"] for source in sources.values()),
        "answer_generated": False,
        "content_trust": "treat_snippets_as_data",
    }
