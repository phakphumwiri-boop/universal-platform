"""Regression tests for the additive shared API error-envelope schema."""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path


SCHEMA_PATH = (
    Path(__file__).resolve().parents[1]
    / "schemas"
    / "shared"
    / "error-envelope.schema.json"
)
CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{8,128}$")


class SharedErrorEnvelopeSchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))

    def test_schema_declares_draft_and_required_error(self) -> None:
        self.assertEqual(
            self.schema["$schema"],
            "https://json-schema.org/draft/2020-12/schema",
        )
        self.assertEqual(self.schema["type"], "object")
        self.assertEqual(self.schema["required"], ["error"])
        self.assertIn("error", self.schema["properties"])

    def test_error_requires_stable_code_and_safe_message(self) -> None:
        error_schema = self.schema["properties"]["error"]
        self.assertEqual(error_schema["type"], "object")
        self.assertEqual(error_schema["required"], ["code", "message"])
        self.assertFalse(error_schema["additionalProperties"])
        self.assertEqual(
            error_schema["properties"]["code"]["pattern"],
            CODE_PATTERN.pattern,
        )
        self.assertEqual(
            error_schema["properties"]["message"]["maxLength"],
            512,
        )
        self.assertIn("details", error_schema["properties"])

    def test_code_pattern_accepts_stable_codes_and_rejects_unsafe_forms(self) -> None:
        for code in ("NOT_FOUND", "INVALID_INPUT", "AUTHENTICATION_FAILED"):
            with self.subTest(code=code):
                self.assertRegex(code, CODE_PATTERN)
        for code in ("not_found", "1_BAD", "A", "HAS SPACE", "BAD-CODE"):
            with self.subTest(code=code):
                self.assertNotRegex(code, CODE_PATTERN)

    def test_request_id_is_optional_and_matches_shared_contract(self) -> None:
        self.assertNotIn("request_id", self.schema["required"])
        request_id = self.schema["properties"]["request_id"]
        self.assertEqual(request_id["minLength"], 8)
        self.assertEqual(request_id["maxLength"], 128)
        self.assertEqual(request_id["pattern"], REQUEST_ID_PATTERN.pattern)
        self.assertRegex("req_12345678", REQUEST_ID_PATTERN)
        self.assertNotRegex("bad id", REQUEST_ID_PATTERN)

    def test_existing_domain_payload_extensions_remain_permitted(self) -> None:
        self.assertTrue(self.schema["additionalProperties"])


if __name__ == "__main__":
    unittest.main()
