"""Tests for the shared API error-envelope builder."""
from __future__ import annotations

import json
import math
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator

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

    def test_output_conforms_to_canonical_json_schema(self) -> None:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        payloads = (
            create_error_envelope("NOT_FOUND", "The requested item was not found."),
            create_error_envelope(
                "INVALID_INPUT",
                "A required field is missing.",
                details={"field": "name", "context": {"allowed": ["name", "email"]}},
                request_id="req_12345678",
            ),
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                self.assertEqual(list(validator.iter_errors(payload)), [])

    def test_schema_rejects_invalid_envelope_shapes(self) -> None:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        validator = Draft202012Validator(schema)
        invalid_payloads = (
            {},
            {"error": {"code": "not_found", "message": "Safe"}},
            {"error": {"code": "NOT_FOUND"}},
            {"error": {"code": "NOT_FOUND", "message": "Safe", "trace": "secret"}},
            {"error": {"code": "NOT_FOUND", "message": "Safe"}, "request_id": "bad id"},
            {"error": {"code": "NOT_FOUND", "message": "x" * 513}},
            {"error": {"code": "NOT_FOUND", "message": "Safe", "details": []}},
        )
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                self.assertNotEqual(list(validator.iter_errors(payload)), [])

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

    def test_rejects_unbounded_details_depth_size_and_item_counts(self) -> None:
        too_deep: dict[str, object] = {}
        current = too_deep
        for _ in range(10):
            child: dict[str, object] = {}
            current["nested"] = child
            current = child
        cases = (
            too_deep,
            {"large": "x" * 16_385},
            {"items": list(range(257))},
            {1: "non-string key"},
        )
        for index, details in enumerate(cases):
            expected_error = TypeError if index == 3 else ValueError
            with self.subTest(details_type=type(details).__name__), self.assertRaises(expected_error):
                create_error_envelope("INVALID_INPUT", "Safe message", details=details)

    def test_rejects_circular_details_without_recursion_error(self) -> None:
        cyclic_object: dict[str, object] = {}
        cyclic_object["self"] = cyclic_object
        cyclic_array: list[object] = []
        cyclic_array.append(cyclic_array)

        for details in (cyclic_object, {"nested": cyclic_array}):
            with self.subTest(details_type=type(details).__name__), self.assertRaisesRegex(
                ValueError, "circular references"
            ):
                create_error_envelope("INVALID_INPUT", "Safe message", details=details)

    def test_accepts_repeated_non_circular_references(self) -> None:
        shared = {"value": "safe"}
        payload = create_error_envelope(
            "INVALID_INPUT", "Safe message", details={"left": shared, "right": shared}
        )
        self.assertEqual(payload["error"]["details"]["left"], payload["error"]["details"]["right"])

    def test_accepts_details_at_documented_limits(self) -> None:
        payload = create_error_envelope(
            "INVALID_INPUT",
            "Safe message",
            details={"items": list(range(256)), "label": "x" * 4_096},
        )
        self.assertEqual(len(payload["error"]["details"]["items"]), 256)


if __name__ == "__main__":
    unittest.main()
