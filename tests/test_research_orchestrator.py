from pathlib import Path
from tempfile import TemporaryDirectory
import hashlib
import json
import time
import unittest

from sira.models import ProviderError
from sira.research_contracts import ProviderExecutionResult, ResearchRequest
from sira.research_orchestrator import execute_research
from sira.provider_cooldown import cooldown_path


class _Batch:
    def __init__(self, records=(), api_requests=1, terminal_error=None):
        self.papers = tuple(records)
        self.api_requests = api_requests
        self.terminal_error = terminal_error
        self.provider_errors = ()


class _Paper:
    def __init__(self, paper_id="test-paper"):
        self.paper_id = paper_id


class ResearchOrchestratorTests(unittest.TestCase):
    def _root(self):
        return Path(self._tmp.name)

    def setUp(self):
        self._tmp = TemporaryDirectory()

    def tearDown(self):
        self._tmp.cleanup()

    def test_falls_back_to_next_broker_provider_after_failure(self):
        calls = []

        class Failing:
            name = "openalex"
            cache_namespace = "test"

            def search(self, query, max_results):
                calls.append(self.name)
                raise ProviderError("network_or_timeout", True, request_count=1)

        class Working:
            name = "crossref"
            cache_namespace = "test"

            def search(self, query, max_results):
                calls.append(self.name)
                return _Batch(records=(_Paper(),), api_requests=1)

        def broker(*args, **kwargs):
            return {
                "status": "ready",
                "decision_id": "cb_test",
                "selected_provider_id": "openalex",
                "fallback_provider_ids": ["crossref"],
            }

        result = execute_research(
            self._root(),
            ResearchRequest("test query", "paper_search"),
            broker=broker,
            provider_factories={
                "openalex": lambda root: Failing(),
                "crossref": lambda root: Working(),
            },
        )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(calls, ["openalex", "crossref"])
        self.assertEqual(result["providers_attempted"], ["openalex", "crossref"])
        self.assertTrue(result["fallback_used"])
        self.assertEqual(result["api_requests"], 2)

    def test_broker_unavailable_fails_closed_without_provider_execution(self):
        called = []

        def broker(*args, **kwargs):
            return {
                "status": "metered_policy_blocked",
                "selected_provider_id": None,
                "fallback_provider_ids": [],
            }

        result = execute_research(
            self._root(),
            ResearchRequest("test query", "google_search_grounding"),
            broker=broker,
            provider_factories={
                "gemini": lambda root: called.append(True),
            },
        )

        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(called, [])
        self.assertFalse(result["provider_execution_performed"])
        self.assertFalse(result["paid_spending"])

    def test_unsupported_consumer_provider_is_not_invented_or_bypassed(self):
        def broker(*args, **kwargs):
            return {
                "status": "ready",
                "decision_id": "cb_test",
                "selected_provider_id": "future_provider",
                "fallback_provider_ids": [],
            }

        result = execute_research(
            self._root(),
            ResearchRequest("test query", "paper_search"),
            broker=broker,
            provider_factories={},
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(
            result["failure"]["code"],
            "provider_not_supported_by_consumer",
        )
        self.assertEqual(result["providers_attempted"], [])
        self.assertEqual(len(result["attempts"]), 1)
        self.assertEqual(
            result["attempts"][0]["failure_code"],
            "provider_not_supported_by_consumer",
        )

    def test_all_provider_failures_are_preserved(self):
        class Failing:
            name = "one"
            cache_namespace = "test"

            def search(self, query, max_results):
                raise ProviderError("rate_limited", True, retry_after=2, request_count=1)

        class FailingTwo:
            name = "two"
            cache_namespace = "test"

            def search(self, query, max_results):
                raise ProviderError("network_or_timeout", True, request_count=1)

        def broker(*args, **kwargs):
            return {
                "status": "ready",
                "decision_id": "cb_test",
                "selected_provider_id": "one",
                "fallback_provider_ids": ["two"],
            }

        result = execute_research(
            self._root(),
            ResearchRequest("test query", "paper_search"),
            broker=broker,
            provider_factories={
                "one": lambda root: Failing(),
                "two": lambda root: FailingTwo(),
            },
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["providers_attempted"], ["one", "two"])
        self.assertEqual(len(result["attempts"]), 2)
        self.assertEqual(result["api_requests"], 2)
        self.assertEqual(result["failure"]["code"], "network_or_timeout")

        cooldown = cooldown_path(self._root(), "one")
        self.assertTrue(cooldown.is_file())

        payload = json.loads(cooldown.read_text(encoding="utf-8"))
        self.assertEqual(payload["provider"], "one")
        self.assertEqual(payload["code"], "rate_limited")
        self.assertEqual(
            payload["until_epoch"] - payload["recorded_at_epoch"],
            2.0,
        )

    def test_transient_provider_error_records_shared_cooldown(self):
        class Failing:
            name = "openalex"
            cache_namespace = "test"

            def search(self, query, max_results):
                raise ProviderError(
                    "http_429",
                    True,
                    retry_after=7,
                    request_count=1,
                )

        def broker(*args, **kwargs):
            return {
                "status": "ready",
                "decision_id": "cb_test",
                "selected_provider_id": "openalex",
                "fallback_provider_ids": [],
            }

        result = execute_research(
            self._root(),
            ResearchRequest("test query", "paper_search"),
            broker=broker,
            provider_factories={"openalex": lambda root: Failing()},
        )

        self.assertEqual(result["status"], "failed")

        path = cooldown_path(self._root(), "openalex")
        self.assertTrue(path.is_file())

        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["provider"], "openalex")
        self.assertEqual(payload["code"], "http_429")
        self.assertEqual(
            payload["until_epoch"] - payload["recorded_at_epoch"],
            7.0,
        )

    def test_successful_provider_clears_existing_shared_cooldown(self):
        root = self._root()
        path = cooldown_path(root, "crossref")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "provider": "crossref",
                    "code": "http_503",
                    "recorded_at_epoch": 1000.0,
                    "until_epoch": 2000.0,
                }
            ),
            encoding="utf-8",
        )

        class Working:
            name = "crossref"
            cache_namespace = "test"

            def search(self, query, max_results):
                return _Batch(records=(_Paper("success"),), api_requests=1)

        def broker(*args, **kwargs):
            return {
                "status": "ready",
                "decision_id": "cb_test",
                "selected_provider_id": "crossref",
                "fallback_provider_ids": [],
            }

        result = execute_research(
            root,
            ResearchRequest("test query", "paper_search"),
            broker=broker,
            provider_factories={"crossref": lambda root: Working()},
        )

        self.assertEqual(result["status"], "completed")
        self.assertFalse(path.exists())

    def test_active_cooldown_skips_provider_and_uses_fallback(self):
        root = self._root()
        calls = []

        cooldown_file = cooldown_path(root, "openalex")
        cooldown_file.parent.mkdir(parents=True, exist_ok=True)
        cooldown_file.write_text(
            json.dumps({
                "provider": "openalex",
                "code": "http_429",
                "recorded_at_epoch": time.time(),
                "until_epoch": time.time() + 100.0,
            }),
            encoding="utf-8",
        )

        class Working:
            name = "crossref"
            cache_namespace = "test-crossref"

            def search(self, query, max_results):
                calls.append(self.name)
                return _Batch(records=(_Paper(),), api_requests=1)

        result = execute_research(
            root,
            ResearchRequest("test query", "paper_search"),
            broker=lambda *args, **kwargs: {
                "status": "ready",
                "decision_id": "cb_cooldown_test",
                "selected_provider_id": "openalex",
                "fallback_provider_ids": ["crossref"],
            },
            provider_factories={
                "openalex": lambda root: self.fail(
                    "A provider in active cooldown must not be constructed"
                ),
                "crossref": lambda root: Working(),
            },
        )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(calls, ["crossref"])
        self.assertEqual(result["providers_attempted"], ["crossref"])
        self.assertEqual(
            [item["provider"] for item in result["providers_skipped_cooldown"]],
            ["openalex"],
        )
        self.assertTrue(result["provider_execution_performed"])
        self.assertTrue(result["fallback_used"])

    def test_all_providers_in_cooldown_perform_no_execution(self):
        root = self._root()
        factories_called = []

        for provider_name in ("openalex", "crossref"):
            cooldown_file = cooldown_path(root, provider_name)
            cooldown_file.parent.mkdir(parents=True, exist_ok=True)
            cooldown_file.write_text(
                json.dumps({
                    "provider": provider_name,
                    "code": "http_429",
                    "recorded_at_epoch": time.time(),
                    "until_epoch": time.time() + 100.0,
                }),
                encoding="utf-8",
            )

        def factory(root):
            factories_called.append(True)
            self.fail("No provider should be constructed during active cooldown")

        result = execute_research(
            root,
            ResearchRequest("test query", "paper_search"),
            broker=lambda *args, **kwargs: {
                "status": "ready",
                "decision_id": "cb_all_cooldown_test",
                "selected_provider_id": "openalex",
                "fallback_provider_ids": ["crossref"],
            },
            provider_factories={
                "openalex": factory,
                "crossref": factory,
            },
        )

        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["failure"]["code"], "provider_cooldown")
        self.assertEqual(result["providers_attempted"], [])
        self.assertEqual(len(result["providers_skipped_cooldown"]), 2)
        self.assertFalse(result["provider_execution_performed"])
        self.assertEqual(factories_called, [])

    def test_non_transient_provider_error_does_not_record_cooldown(self):
        root = self._root()

        class Failing:
            name = "openalex"
            cache_namespace = "test"

            def search(self, query, max_results):
                raise ProviderError(
                    "authentication_failed",
                    True,
                    request_count=1,
                )

        def broker(*args, **kwargs):
            return {
                "status": "ready",
                "decision_id": "cb_test",
                "selected_provider_id": "openalex",
                "fallback_provider_ids": [],
            }

        result = execute_research(
            root,
            ResearchRequest("test query", "paper_search"),
            broker=broker,
            provider_factories={"openalex": lambda root: Failing()},
        )

        self.assertEqual(result["status"], "failed")
        self.assertFalse(cooldown_path(root, "openalex").exists())

    def test_cooldown_uses_casefolded_provider_path(self):
        root = self._root()

        lower = cooldown_path(root, "OpenAlex")
        upper = cooldown_path(root, "openalex")

        self.assertEqual(lower, upper)
        self.assertEqual(
            lower.name,
            hashlib.sha256(b"openalex").hexdigest() + ".json",
        )

    def test_contracts_are_bounded_and_serializable(self):
        request = ResearchRequest(
            "  a   bounded query  ",
            "paper_search",
            metadata={"source": "test"},
        )
        self.assertEqual(request.query, "a bounded query")
        self.assertEqual(request.to_dict()["metadata"]["source"], "test")

        result = ProviderExecutionResult(
            status="completed",
            provider_id="openalex",
            capability="paper_search",
            records=(_Paper(),),
            api_requests=1,
            providers_attempted=("openalex",),
        )
        self.assertEqual(result.to_dict()["status"], "completed")
        self.assertEqual(result.to_dict()["api_requests"], 1)


    def test_aggregate_failure_preserves_underlying_transient_provider_error(self):
        class AggregateFailure:
            name = "paper_auto"
            cache_namespace = "test-paper-auto"

            def search(self, query, max_results):
                batch = _Batch(
                    records=(),
                    api_requests=2,
                    terminal_error="all_paper_providers_failed",
                )
                batch.provider_errors = (
                    ("semantic_scholar", "http_429"),
                    ("crossref", "authentication_failed"),
                )
                return batch

        result = execute_research(
            self._root(),
            ResearchRequest(query="test", capability="paper_search"),
            provider_factories={
                "paper_auto": lambda root: AggregateFailure(),
            },
            broker=lambda *args, **kwargs: {
                "status": "ready",
                "selected_provider_id": "paper_auto",
                "fallback_provider_ids": [],
                "decision_id": "aggregate-failure-test",
            },
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(
            result["attempts"][0]["failure_code"],
            "all_paper_providers_failed",
        )
        self.assertTrue(
            result["attempts"][0]["retryable"],
            "An underlying transient provider error must not be hidden "
            "by the aggregate failure code.",
        )

        transient_path = cooldown_path(self._root(), "semantic_scholar")
        permanent_path = cooldown_path(self._root(), "crossref")
        wrapper_path = cooldown_path(self._root(), "paper_auto")

        self.assertTrue(
            transient_path.is_file(),
            "Cooldown must be attributed to the provider that was rate-limited.",
        )
        self.assertFalse(
            permanent_path.exists(),
            "A permanent authentication error must not create a transient cooldown.",
        )
        self.assertFalse(
            wrapper_path.exists(),
            "An aggregate wrapper must not receive another provider's cooldown.",
        )

        payload = json.loads(transient_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["provider"], "semantic_scholar")
        self.assertEqual(payload["code"], "http_429")

    def test_no_results_falls_back_to_next_provider(self):
        calls = []

        class EmptyProvider:
            name = "openalex"
            cache_namespace = "test-openalex"

            def search(self, query, max_results):
                calls.append(self.name)
                return _Batch(records=(), api_requests=1)

        class ResultProvider:
            name = "crossref"
            cache_namespace = "test-crossref"

            def search(self, query, max_results):
                calls.append(self.name)
                return _Batch(
                    records=(_Paper("fallback-result"),),
                    api_requests=1,
                )

        result = execute_research(
            self._root(),
            ResearchRequest(query="test", capability="paper_search"),
            provider_factories={
                "openalex": lambda root: EmptyProvider(),
                "crossref": lambda root: ResultProvider(),
            },
            broker=lambda *args, **kwargs: {
                "status": "ready",
                "selected_provider_id": "openalex",
                "fallback_provider_ids": ["crossref"],
                "decision_id": "test-decision",
            },
        )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(calls, ["openalex", "crossref"])
        self.assertEqual(len(result["records"]), 1)
        self.assertTrue(result["fallback_used"])
        self.assertEqual(result["api_requests"], 2)

    def test_partial_records_survive_provider_error_and_fallback(self):
        calls = []

        class PartialProvider:
            name = "openalex"
            cache_namespace = "test-openalex"

            def search(self, query, max_results):
                calls.append(self.name)
                return _Batch(
                    records=(_Paper("partial-result"),),
                    api_requests=1,
                    terminal_error="network_or_timeout",
                )

        class FallbackProvider:
            name = "crossref"
            cache_namespace = "test-crossref"

            def search(self, query, max_results):
                calls.append(self.name)
                return _Batch(
                    records=(_Paper("fallback-result"),),
                    api_requests=1,
                )

        result = execute_research(
            self._root(),
            ResearchRequest(query="test", capability="paper_search"),
            provider_factories={
                "openalex": lambda root: PartialProvider(),
                "crossref": lambda root: FallbackProvider(),
            },
            broker=lambda *args, **kwargs: {
                "status": "ready",
                "selected_provider_id": "openalex",
                "fallback_provider_ids": ["crossref"],
                "decision_id": "test-decision",
            },
        )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(calls, ["openalex", "crossref"])
        self.assertEqual(
            {item.paper_id for item in result["records"]},
            {"partial-result", "fallback-result"},
        )
        self.assertEqual(result["api_requests"], 2)
        self.assertEqual(result["attempts"][0]["status"], "partial")
        self.assertEqual(
            result["attempts"][0]["failure_code"],
            "network_or_timeout",
        )

    def test_records_are_bounded_to_requested_max_results(self):
        class FirstProvider:
            name = "openalex"
            cache_namespace = "test-openalex"

            def search(self, query, max_results):
                return _Batch(
                    records=(
                        _Paper("one"),
                        _Paper("two"),
                        _Paper("three"),
                    ),
                    api_requests=1,
                )

        result = execute_research(
            self._root(),
            ResearchRequest(
                query="test",
                capability="paper_search",
                max_results=2,
            ),
            provider_factories={
                "openalex": lambda root: FirstProvider(),
            },
            broker=lambda *args, **kwargs: {
                "status": "ready",
                "selected_provider_id": "openalex",
                "fallback_provider_ids": [],
                "decision_id": "test-decision",
            },
        )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(result["records"]), 2)


if __name__ == "__main__":
    unittest.main()
