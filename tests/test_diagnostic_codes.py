"""Stable diagnostic codes: classification, rendering, and JSON shape."""

from __future__ import annotations

import json
import unittest

from protea.errors import ProteaError, diagnostic_code, render_json


class DiagnosticCodeTests(unittest.TestCase):
    def test_common_families_get_their_documented_code(self):
        cases = {
            "unknown variable 'total'": "E0301",
            "unknown function 'helper'": "E0302",
            "unknown type 'Point'": "E0303",
            "expected an expression": "E0202",
            "unexpected token '}'": "E0201",
            "thread fn is not supported": "E0203",
            "async fn is not supported": "E0204",
            "function main: call expects i64, got bool": "E0401",
            "method Point.hidden is priv to its module; mark it `pub` or `prot`": "E0602",
            "cannot find standard module 'std::nope'": "E0702",
            "reading 'x' read before it is initialized": "E0502",
            "internal compiler error: boom": "E0001",
        }
        for message, code in cases.items():
            with self.subTest(message=message):
                self.assertEqual(diagnostic_code(message), code)
                error = ProteaError(message)
                self.assertEqual(error.code, code)
                self.assertIn(f"error[{code}]", error.render())
                self.assertEqual(json.loads(render_json(error))["code"], code)

    def test_unclassified_message_keeps_the_old_shape(self):
        error = ProteaError("something entirely unexpected happened")
        self.assertIsNone(error.code)
        rendered = error.render()
        self.assertIn("error: something entirely unexpected happened", rendered)
        self.assertNotIn("[E", rendered)
        self.assertNotIn("code", json.loads(render_json(error)))

    def test_explicit_code_wins_over_classification(self):
        error = ProteaError("unknown variable 'x'", code="E9999")
        self.assertEqual(error.code, "E9999")

    def test_add_location_can_attach_a_code(self):
        error = ProteaError("expected an expression")
        error.add_location(code="E0202")
        self.assertEqual(error.code, "E0202")


if __name__ == "__main__":
    unittest.main()
