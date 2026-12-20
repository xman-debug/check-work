"""既定HTML検査の選別表示。ブラウザーの境界だけを模擬する。"""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import check_work as cw


class SelectionTest(unittest.TestCase):
    def setUp(self):
        self.detail = cw.Findings(False)
        self.result = {
            "exit_code": 1,
            "checks": {"axe": "ok", "storage": "not_run"},
            "storage_applicable": False,
            "html_check": {"errors": 0, "warnings": 1, "html_validate_errors": 4},
            "browser": {"axe_violations": 6},
        }
        self.detail.selection_rules.update({
            "no-implicit-button-type": 3, "no-inline-style": 1,
            "region": 2, "landmark-one-main": 1, "page-has-heading-one": 1,
        })

    def test_summary_and_storage(self):
        self.detail.brief = True
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(cw.finish(self.result, self.detail, True, False), 1)
        brief = json.loads(out.getvalue())
        self.assertEqual(brief["selection"]["penalty"], 36)
        self.assertEqual(brief["selection"]["axe_structure"], 4)
        self.assertNotIn("storage", brief["incomplete_checks"])
        self.result["storage_applicable"] = True
        self.assertIn("storage", cw.brief_result(self.result, self.detail)["incomplete_checks"])
        self.assertIsNone(cw.selection_summary(self.result, self.detail)["penalty"])

    def test_incomplete_precedes_static_findings(self):
        self.detail.exceeded = True
        with redirect_stdout(StringIO()):
            self.assertEqual(cw.finish(self.result, self.detail, True, False), 2)
        self.assertIsNone(self.result["selection"]["penalty"])

    def test_unavailable_and_runtime(self):
        self.result["browser"]["page_errors"] = 1
        self.assertEqual(cw.selection_summary(self.result, self.detail)["penalty"], 56)
        self.result["checks"]["axe"] = "unavailable"
        self.assertIsNone(cw.selection_summary(self.result, self.detail)["penalty"])

    def test_contrast_targets(self):
        targets = ["#private", ".row\n>\x1bbutton", "#" + "a" * 150, "#omitted"]
        report = {"status": "ok", "axe_rules": [["color-contrast", 4, targets]]}
        with patch.object(cw, "run_browser", return_value=report):
            browser = cw.browser_check(Path("demo.html"), Path("."), None, self.detail,
                                       detected_values=("private",))
        examples = browser["contrast_targets"]
        self.assertEqual(len(examples), 3)
        self.assertIn("非表示", examples[0])
        self.assertEqual(examples[1], ".row > button")
        self.assertEqual(len(examples[2]), 80)
        self.assertEqual(self.detail["axe color-contrast"]["count"], 4)


if __name__ == "__main__":
    unittest.main()
