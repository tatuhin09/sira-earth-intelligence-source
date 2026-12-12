"""Universal research execution over the Capability Broker provider chain.

The orchestrator executes research; it does not redefine provider policy,
grant access, spend money, or bypass the Capability Broker.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

from .capability_broker import STATUS_READY, broker_decision
from .config import Settings, load_optional_key
from .models import ProviderError
from .provider_cooldown import (
    clear_provider_cooldown,
    is_transient_provider_code,
    provider_cooldown,
    record_provider_cooldown,
)
from .research_contracts import (
    MAX_PROVIDER_ATTEMPTS,
    ProviderExecutionResult,
    ResearchAttempt,
    ResearchRequest,
)


class SearchProvider(Protocol):
    name: str
    cache_namespace: str

    def search(self, query: str, max_results: int) -> Any: ...


ProviderFactory = Callable[[Path], SearchProvider]


def _failure_from_exception(exc: Exception) -> tuple[str, bool, float | None, int]:
    if isinstance(exc, ProviderError):
        return (
            str(exc.code)[:500],
            is_transient_provider_code(str(exc.code)),
            exc.retry_after,
            max(0, int(exc.request_count)),
        )
    return ("provider_exception", False, None, 0)


def _batch_provider_errors(batch: Any) -> tuple[tuple[str, str], ...]:
    """Return bounded, provider-attributed errors exposed by a provider batch."""
    errors = getattr(batch, "provider_errors", ())
    if not isinstance(errors, (tuple, list)):
        return ()

    normalized: list[tuple[str, str]] = []
    for item in errors[:MAX_PROVIDER_ATTEMPTS]:
        if not isinstance(item, (tuple, list)) or len(item) < 2:
            continue
        provider_id, code = item[0], item[1]
        if not isinstance(provider_id, str) or not provider_id.strip():
            continue
        if not isinstance(code, str) or not code.strip():
            continue
        normalized.append((provider_id.strip()[:200], code.strip()[:500]))
    return tuple(normalized)


def _batch_failure(batch: Any) -> tuple[str | None, bool, float | None]:
    """Preserve aggregate error identity while detecting underlying transient failures."""
    errors = _batch_provider_errors(batch)
    terminal = getattr(batch, "terminal_error", None)

    if terminal:
        code = str(terminal)[:500]
        retryable = is_transient_provider_code(code) or any(
            is_transient_provider_code(error_code)
            for _, error_code in errors
        )
        return code, retryable, None

    if errors:
        code = errors[-1][1]
        retryable = any(
            is_transient_provider_code(error_code)
            for _, error_code in errors
        )
        return code, retryable, None

    return None, False, None


def _batch_records(batch: Any) -> tuple[Any, ...]:
    for attribute in ("papers", "records"):
        value = getattr(batch, attribute, None)
        if isinstance(value, tuple):
            return value
        if isinstance(value, list):
            return tuple(value)
    return ()


def _batch_requests(batch: Any) -> int:
    value = getattr(batch, "api_requests", 0)
    return max(0, int(value)) if type(value) is int else 0


def _default_provider_factories() -> dict[str, ProviderFactory]:
    """Lazy registry for providers already present in the repository."""

    def wikimedia(root: Path) -> SearchProvider:
        from .providers.wikimedia import WikimediaProvider
        return WikimediaProvider(timeout=Settings(root, max_results=3).timeout_seconds)

    def doaj(root: Path) -> SearchProvider:
        from .providers.doaj import DOAJProvider
        return DOAJProvider(timeout=Settings(root, max_results=3).timeout_seconds)

    def europe_pmc(root: Path) -> SearchProvider:
        from .providers.europe_pmc import EuropePMCProvider
        return EuropePMCProvider(timeout=Settings(root, max_results=3).timeout_seconds)

    def pubmed(root: Path) -> SearchProvider:
        from .providers.pubmed import PubMedProvider
        settings = Settings(root, max_results=3)
        return PubMedProvider(
            timeout=settings.timeout_seconds,
            api_key=load_optional_key(root, "SIRA_NCBI_API_KEY"),
            contact_email=os.environ.get("SIRA_NCBI_EMAIL", "").strip() or None,
        )

    def openalex(root: Path) -> SearchProvider:
        from .providers.openalex import OpenAlexProvider
        return OpenAlexProvider(timeout=Settings(root, max_results=3).timeout_seconds)

    def crossref(root: Path) -> SearchProvider:
        from .providers.crossref import CrossrefProvider
        return CrossrefProvider(timeout=Settings(root, max_results=3).timeout_seconds)

    def arxiv(root: Path) -> SearchProvider:
        from .providers.arxiv import ArxivProvider
        return ArxivProvider(timeout=Settings(root, max_results=3).timeout_seconds)

    def semantic_scholar(root: Path) -> SearchProvider:
        from .providers.semantic_scholar import SemanticScholarProvider
        return SemanticScholarProvider(
            api_key=load_optional_key(root, "SIRA_SEMANTIC_SCHOLAR_API_KEY"),
            timeout=Settings(root, max_results=3).timeout_seconds,
        )

    return {
        "wikimedia": wikimedia,
        "doaj": doaj,
        "europe_pmc": europe_pmc,
        "pubmed": pubmed,
        "openalex": openalex,
        "crossref": crossref,
        "arxiv": arxiv,
        "semantic_scholar": semantic_scholar,
    }


def _failure_result(
    request: ResearchRequest,
    provider_id: str,
    attempted: list[str],
    *,
    code: str,
    retryable: bool,
    retry_after: float | None,
    api_requests: int,
) -> ProviderExecutionResult:
    return ProviderExecutionResult(
        status="failed",
        provider_id=provider_id,
        capability=request.capability,
        api_requests=api_requests,
        retryable=retryable,
        retry_after=retry_after,
        failure={"code": code},
        providers_attempted=tuple(attempted),
        fallback_used=len(attempted) > 1,
    )


def execute_research(
    root: Path,
    request: ResearchRequest,
    *,
    environ: Mapping[str, str] | None = None,
    provider_factories: Mapping[str, ProviderFactory] | None = None,
    broker: Callable[..., Mapping[str, Any]] = broker_decision,
) -> dict[str, Any]:
    """Execute one research request through the broker-selected provider chain.

    Provider fallback is attempted only inside the chain returned by the
    Capability Broker. A successful provider terminates the chain; partial
    provider errors do not discard records already returned by that provider.
    """

    root = Path(root).resolve()
    env = os.environ if environ is None else environ
    decision = broker(
        root,
        request.capability,
        allow_metered=request.allow_metered,
        environ=env,
        persist=False,
    )

    decision_status = str(decision.get("status") or "")
    selected = decision.get("selected_provider_id")
    fallbacks = decision.get("fallback_provider_ids")

    chain: list[str] = []
    if isinstance(selected, str) and selected:
        chain.append(selected)
    if isinstance(fallbacks, list):
        for provider_id in fallbacks:
            if (
                isinstance(provider_id, str)
                and provider_id
                and provider_id not in chain
            ):
                chain.append(provider_id)

    if decision_status != STATUS_READY or not chain:
        return {
            "schema": "sira.research_execution.v1",
            "status": "unavailable",
            "capability": request.capability,
            "query": request.query,
            "records": [],
            "providers_attempted": [],
            "provider_chain": chain,
            "attempts": [],
            "api_requests": 0,
            "resource_usage": {"provider_attempts": 0, "api_requests": 0},
            "cache_hits": 0,
            "fallback_used": False,
            "failure": {
                "code": decision_status or "provider_unavailable",
                "broker_status": decision_status or None,
            },
            "allow_metered": request.allow_metered,
            "paid_spending": False,
            "broker_decision_id": decision.get("decision_id"),
            "provider_execution_performed": False,
        }

    factories = dict(_default_provider_factories())
    if provider_factories:
        factories.update(provider_factories)

    attempts: list[ResearchAttempt] = []
    attempted_ids: list[str] = []
    total_requests = 0
    cache_hits = 0
    last_failure: dict[str, Any] | None = None
    aggregate_records: list[Any] = []
    cooldown_now = time.time()
    saw_provider_success = False
    saw_successful_records = False
    saw_provider_failure = False
    skipped_cooldowns: list[dict[str, Any]] = []
    provider_execution_performed = False

    for provider_id in chain[:MAX_PROVIDER_ATTEMPTS]:
        factory = factories.get(provider_id)
        if factory is None:
            attempts.append(
                ResearchAttempt(
                    provider_id=provider_id,
                    capability=request.capability,
                    status="failed",
                    failure_code="provider_not_supported_by_consumer",
                )
            )
            last_failure = {"code": "provider_not_supported_by_consumer"}
            continue

        cooldown = provider_cooldown(root, provider_id, cooldown_now)
        if cooldown is not None:
            skipped_cooldowns.append(cooldown)
            continue

        attempted_ids.append(provider_id)
        try:
            provider = factory(root)
            provider_execution_performed = True
            batch = provider.search(request.query, request.max_results)
            api_requests = _batch_requests(batch)
            total_requests += api_requests

            records = _batch_records(batch)
            terminal_error, retryable, retry_after = _batch_failure(batch)
            cache_hit = bool(getattr(batch, "cache_hit", False))
            cache_hits += int(cache_hit)

            if records:
                aggregate_records.extend(records)
                if len(aggregate_records) > request.max_results:
                    del aggregate_records[request.max_results:]

            if terminal_error is not None:
                saw_provider_failure = True
                # Batch-level errors do not expose retry_after, so preserve
                # that absence rather than inventing a retry duration.
                underlying_errors = _batch_provider_errors(batch)
                transient_underlying = tuple(
                    (failed_provider_id, code)
                    for failed_provider_id, code in underlying_errors
                    if is_transient_provider_code(code)
                )

                if transient_underlying:
                    # Attribute cooldowns to the providers that actually failed,
                    # not to an aggregate wrapper such as "paper_auto".
                    for failed_provider_id, code in transient_underlying:
                        record_provider_cooldown(
                            root,
                            failed_provider_id,
                            ProviderError(
                                code,
                                True,
                                request_count=max(1, api_requests),
                            ),
                            cooldown_now,
                        )
                elif is_transient_provider_code(terminal_error):
                    # A transient terminal error without provider-attributed
                    # details belongs to the provider executed by this loop.
                    record_provider_cooldown(
                        root,
                        provider_id,
                        ProviderError(
                            terminal_error,
                            True,
                            request_count=max(1, api_requests),
                        ),
                        cooldown_now,
                    )

                attempts.append(
                    ResearchAttempt(
                        provider_id=provider_id,
                        capability=request.capability,
                        status="partial" if records else "failed",
                        api_requests=api_requests,
                        record_count=len(records),
                        cache_hit=cache_hit,
                        retryable=retryable,
                        retry_after=retry_after,
                        failure_code=terminal_error,
                    )
                )
                last_failure = {
                    "code": terminal_error,
                    "retryable": retryable,
                    "retry_after": retry_after,
                }
                continue

            saw_provider_success = True
            if records:
                saw_successful_records = True
            clear_provider_cooldown(root, provider_id)
            attempts.append(
                ResearchAttempt(
                    provider_id=provider_id,
                    capability=request.capability,
                    status="completed" if records else "no_results",
                    api_requests=api_requests,
                    record_count=len(records),
                    cache_hit=cache_hit,
                )
            )

            if aggregate_records:
                break

            # An empty successful provider does not establish that the
            # research goal has no evidence; continue through broker fallbacks.
            continue

        except KeyboardInterrupt:
            attempts.append(
                ResearchAttempt(
                    provider_id=provider_id,
                    capability=request.capability,
                    status="cancelled",
                )
            )
            return {
                "schema": "sira.research_execution.v1",
                "status": "cancelled",
                "capability": request.capability,
                "query": request.query,
                "records": list(aggregate_records),
                "providers_attempted": attempted_ids,
                "provider_chain": chain,
                "attempts": [item.to_dict() for item in attempts],
                "api_requests": total_requests,
                "resource_usage": {
                    "provider_attempts": len(attempted_ids),
                    "api_requests": total_requests,
                },
                "cache_hits": cache_hits,
                "fallback_used": bool(attempted_ids) and (len(attempted_ids) > 1 or attempted_ids[0] != chain[0]),
                "failure": {"code": "user_cancelled"},
                "allow_metered": request.allow_metered,
                "paid_spending": False,
                "broker_decision_id": decision.get("decision_id"),
                "provider_execution_performed": True,
            }
        except Exception as exc:
            saw_provider_failure = True
            code, retryable, retry_after, api_requests = _failure_from_exception(exc)
            total_requests += api_requests
            attempts.append(
                ResearchAttempt(
                    provider_id=provider_id,
                    capability=request.capability,
                    status="failed",
                    api_requests=api_requests,
                    retryable=retryable,
                    retry_after=retry_after,
                    failure_code=code,
                )
            )
            last_failure = {
                "code": code,
                "retryable": retryable,
                "retry_after": retry_after,
            }

            if isinstance(exc, ProviderError):
                record_provider_cooldown(root, provider_id, exc, cooldown_now)

    if aggregate_records:
        final_status = "completed" if saw_successful_records else "partial"
    elif saw_provider_success and not saw_provider_failure:
        final_status = "no_results"
    elif not attempted_ids and skipped_cooldowns:
        final_status = "unavailable"
        last_failure = {"code": "provider_cooldown"}
    else:
        final_status = "failed"

    return {
        "schema": "sira.research_execution.v1",
        "status": final_status,
        "capability": request.capability,
        "query": request.query,
        "records": list(aggregate_records),
        "providers_attempted": attempted_ids,
        "providers_skipped_cooldown": skipped_cooldowns,
        "provider_chain": chain,
        "attempts": [item.to_dict() for item in attempts],
        "api_requests": total_requests,
        "resource_usage": {
            "provider_attempts": len(attempted_ids),
            "api_requests": total_requests,
        },
        "cache_hits": cache_hits,
        "fallback_used": bool(attempted_ids) and (len(attempted_ids) > 1 or attempted_ids[0] != chain[0]),
        "failure": last_failure or {"code": "provider_unavailable"},
        "allow_metered": request.allow_metered,
        "paid_spending": False,
        "broker_decision_id": decision.get("decision_id"),
        "provider_execution_performed": provider_execution_performed,
    }
