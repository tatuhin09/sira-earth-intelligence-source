import math
import unittest

from sira.research_contracts import (
    MAX_FAILURE_TEXT,
    MAX_METADATA_JSON_CHARS,
    ProviderExecutionResult,
    ResearchAttempt,
    ResearchRequest,
)


class ResearchContractValidationTests(unittest.TestCase):
    def test_metadata_rejects_non_json_values(self):
        with self.assertRaises(ValueError):
            ResearchRequest("query", "paper_search", metadata={"bad": object()})

    def test_metadata_rejects_non_finite_numbers(self):
        with self.assertRaises(ValueError):
            ResearchRequest("query", "paper_search", metadata={"bad": math.nan})

    def test_metadata_rejects_oversized_serialized_data(self):
        with self.assertRaises(ValueError):
            ResearchRequest(
                "query",
                "paper_search",
                metadata={"large": "x" * MAX_METADATA_JSON_CHARS},
            )

    def test_failure_mapping_is_bounded(self):
        with self.assertRaises(ValueError):
            ProviderExecutionResult(
                status="failed",
                provider_id="openalex",
                capability="paper_search",
                failure={"code": "x" * (MAX_FAILURE_TEXT + 1)},
            )

    def test_failure_mapping_rejects_nested_arbitrary_values(self):
        with self.assertRaises(ValueError):
            ProviderExecutionResult(
                status="failed",
                provider_id="openalex",
                capability="paper_search",
                failure={"details": {"nested": "value"}},
            )

    def test_failure_mapping_rejects_too_many_entries(self):
        with self.assertRaises(ValueError):
            ProviderExecutionResult(
                status="failed",
                provider_id="openalex",
                capability="paper_search",
                failure={f"key{i}": i for i in range(33)},
            )

    def test_retry_after_rejects_non_finite_values(self):
        for value in (math.nan, math.inf, -math.inf):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    ProviderExecutionResult(
                        status="failed",
                        provider_id="openalex",
                        capability="paper_search",
                        retry_after=value,
                    )

    def test_attempted_provider_ids_are_validated(self):
        with self.assertRaises(ValueError):
            ProviderExecutionResult(
                status="failed",
                provider_id="openalex",
                capability="paper_search",
                providers_attempted=("   ",),
            )

    def test_resource_usage_rejects_normalized_key_collision(self):
        with self.assertRaises(ValueError):
            ProviderExecutionResult(
                status="completed",
                provider_id="openalex",
                capability="paper_search",
                resource_usage={"requests": 1, " requests ": 2},
            )

    def test_research_attempt_validates_counts_and_status(self):
        with self.assertRaises(ValueError):
            ResearchAttempt(
                provider_id="openalex",
                capability="paper_search",
                status="unknown",
            )
        with self.assertRaises(ValueError):
            ResearchAttempt(
                provider_id="openalex",
                capability="paper_search",
                status="completed",
                api_requests=-1,
            )

    def test_valid_contracts_remain_serializable(self):
        request = ResearchRequest(
            "test query",
            "paper_search",
            metadata={"source": "test"},
        )
        result = ProviderExecutionResult(
            status="completed",
            provider_id="openalex",
            capability="paper_search",
            providers_attempted=("openalex",),
            failure=None,
        )
        attempt = ResearchAttempt(
            provider_id="openalex",
            capability="paper_search",
            status="completed",
            api_requests=1,
        )

        self.assertEqual(request.to_dict()["metadata"]["source"], "test")
        self.assertEqual(result.to_dict()["providers_attempted"], ["openalex"])
        self.assertEqual(attempt.to_dict()["api_requests"], 1)


if __name__ == "__main__":
    unittest.main()
