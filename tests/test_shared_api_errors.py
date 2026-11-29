"""Tests for the shared API error-envelope builder."""
from __future__ import annotations

import json
import math
import unittest
from pathlib import Path

from universal_platform.engineering.shared_api_errors import create_error_envelope


SCHEMA_PATH = (
    Path(__file__).resolve().parents[1]
    / "schemas"
    / "shared"
    / "error-envelope.schema.json"
)


class SharedApiErrorEnvelopeTests(unittest.TestCase):
    def test_builds_minimal_error_without_optional_fields(self) -> None:
        self.assertEqual(
            create_error_envelope("NOT_FOUND", "The requested item was not found."),
            {
                "error": {
                    "code": "NOT_FOUND",
                    "message": "The requested item was not found.",
                }
            },
        )

    def test_includes_safe_details_and_request_id(self) -> None:
        details = {"field": "name", "reason": "required"}
        result = create_error_envelope(
            "INVALID_INPUT",
            "A required field is missing.",
            details=details,
            request_id="req_12345678",
        )
        self.assertEqual(result["error"]["details"], details)
        self.assertEqual(result["request_id"], "req_12345678")
        self.assertNotIn("request_id", result["error"])

    def test_output_fields_match_shared_json_schema(self) -> None:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        payload = create_error_envelope(
            "INVALID_INPUT",
            "A required field is missing.",
            details={"field": "name"},
            request_id="req_12345678",
        )
        self.assertTrue(set(schema["required"]).issubset(payload))
        error_schema = schema["properties"]["error"]
        self.assertTrue(set(error_schema["required"]).issubset(payload["error"]))
        self.assertRegex(
            payload["error"]["code"], error_schema["properties"]["code"]["pattern"]
        )
        self.assertLessEqual(
            len(payload["error"]["message"]),
            error_schema["properties"]["message"]["maxLength"],
        )
        self.assertRegex(
            payload["request_id"], schema["properties"]["request_id"]["pattern"]
        )

    def test_rejects_invalid_error_codes(self) -> None:
        for code in ("not_found", "1_BAD", "A", "HAS SPACE", "BAD-CODE", None):
            with self.subTest(code=code), self.assertRaises(ValueError):
                create_error_envelope(code, "Safe message")  # type: ignore[arg-type]

    def test_rejects_empty_or_oversized_messages(self) -> None:
        for message in ("", "x" * 513, None):
            with self.subTest(message=message), self.assertRaises(ValueError):
                create_error_envelope("INVALID_INPUT", message)  # type: ignore[arg-type]

    def test_rejects_invalid_details_and_request_ids(self) -> None:
        with self.assertRaises(ValueError):
            create_error_envelope(
                "INVALID_INPUT", "Safe message", details=["not", "a", "mapping"]
            )  # type: ignore[arg-type]
        for request_id in ("bad id", "short", "x" * 129):
            with self.subTest(request_id=request_id), self.assertRaises(ValueError):
                create_error_envelope(
                    "INVALID_INPUT", "Safe message", request_id=request_id
                )

    def test_rejects_non_json_details_and_non_finite_numbers(self) -> None:
        details_cases = (
            {"object": object()},
            {"number": math.nan},
            {"number": math.inf},
        )
        for details in details_cases:
            with self.subTest(details=details), self.assertRaises(ValueError):
                create_error_envelope("INVALID_INPUT", "Safe message", details=details)

    def test_details_are_detached_from_caller_mutations(self) -> None:
        details = {"nested": {"field": "name"}}
        result = create_error_envelope("INVALID_INPUT", "Safe message", details=details)
        details["nested"]["field"] = "changed"
        self.assertEqual(result["error"]["details"]["nested"]["field"], "name")


if __name__ == "__main__":
    unittest.main()
