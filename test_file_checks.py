import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import check_work


CLI = Path(__file__).resolve().with_name("check-work")


class FileChecksTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)

    def check(self, extension, source, expected, *, args=(), env=None):
        path = self.directory / f"sample [1].{extension}"
        original = source.encode("utf-8")
        path.write_bytes(original)
        command = [sys.executable, str(CLI.with_name("check_work.py"))]
        if env is None and os.access(CLI, os.X_OK):
            command = [str(CLI)]
        process = subprocess.run(
            [*command, str(path), "--json", *args], capture_output=True, text=True, env=env, timeout=45,
        )
        self.assertEqual(process.stderr, "")
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(process.returncode, expected, process.stdout)
        result = json.loads(process.stdout)
        self.assertEqual(result["exit_code"], expected)
        return result

    def assert_finding(self, result, cause, line):
        findings = result.get("detail", result.get("findings"))
        self.assertTrue(any(cause in key and line in group["lines"]
                            for key, group in findings.items()), findings)

    def test_media_check_order_and_exit_codes(self):
        error = [("error", "invalid", None)]
        warning = [("warning", "warning", None)]
        candidate = [("suggestion", "compact", None)] * 2
        glb = [check_work.GLB_HEADER, check_work.GLB_VALIDATE, check_work.GLB_INSPECT]
        for suffix, names, responses, expected, counts, code in (
            (".glb", glb, [error], ["issues", "not_run", "not_run"], (1, 0), 1),
            (".glb", glb, [[], [], candidate], ["ok"] * 3, (0, 0), 0),
            (".epub", ["EPUBCheck", "Ace"], [error], ["issues", "not_run"], (1, 0), 1),
            (".epub", ["EPUBCheck", "Ace"], [warning, check_work.CheckIncomplete("Ace")],
             ["issues", "incomplete"], (0, 1), 2),
        ):
            with self.subTest(suffix=suffix, code=code):
                order = []

                def stub(name):
                    def verify(*args):
                        order.append(name)
                        response = responses[len(order) - 1]
                        if isinstance(response, Exception):
                            raise response
                        return response
                    return verify

                checks = [(name, stub(name)) for name, _ in check_work.FILE_CHECKS[suffix]]
                result = {}
                with patch.dict(check_work.FILE_CHECKS, {suffix: checks}):
                    check_work.check_file(self.directory / ("sample" + suffix), self.directory, suffix, result, {})
                self.assertEqual(order, names[:len(responses)])
                self.assertEqual(result["checks"], dict(zip(names, expected)))
                self.assertEqual(result["file_check"], dict(errors=counts[0], warnings=counts[1]))
                self.assertEqual(result["exit_code"], code)
                if code == 0:
                    self.assertEqual(result["suggestions"], {"compact": 2})
                if code == 2:
                    self.assertEqual(result["status"], "incomplete")

    def test_brief_non_html(self):
        normal = self.check("json", "{", 1)
        brief = self.check("json", "{", 1, args=("--brief",))
        self.assertEqual(brief["file_check"], normal["file_check"])
        self.assertEqual(list(brief["findings"]), list(normal["findings"]))

    def test_javascript(self):
        self.check("js", 'throw new Error("must not run");', 0)
        result = self.check("mjs", "\nexport const value = ;", 1)
        self.assertEqual(result["file_check"], {"errors": 1, "warnings": 0})
        self.assert_finding(result, "Node.js", 2)
        result = self.check("cjs", "\nvoid undefinedName;", 1)
        self.assert_finding(result, "no-undef", 2)

    def test_css(self):
        self.check("css", "body { color: red; }", 0)
        result = self.check("css", "\nbody { colro: red; }", 1, args=("--detail",))
        self.assert_finding(result, "property-no-unknown", 2)
        result = self.check("css", "\nbody { color: red", 1)
        self.assert_finding(result, "CssSyntaxError", 2)

    def test_python(self):
        self.check("py", 'raise RuntimeError("must not run")', 0)
        result = self.check("py", "\nreturn 1", 1)
        self.assert_finding(result, "return", 2)

    def test_typescript(self):
        source = "export const value: number = 1;"
        result = self.check("ts", source, 2)
        self.assertIn("tsconfig.json", result["reason"])
        config = self.directory / "tsconfig.json"
        config.write_text('{"compilerOptions":{"composite":true,"noCheck":true}}', encoding="utf-8")
        self.check("ts", source, 0)
        result = self.check("ts", '\nexport const value: number = "wrong";', 1)
        self.assert_finding(result, "TS2322", 2)
        self.assertCountEqual(os.listdir(self.directory), ["sample [1].ts", "tsconfig.json"])
        config.write_text('{\n"compilerOptions":{"target":"invalid"}}', encoding="utf-8")
        result = self.check("ts", source, 2)
        self.assert_finding(result, "プロジェクト設定 TS6046", 2)
        (self.directory / "other.ts").write_text("export {};", encoding="utf-8")
        config.write_text('{"files":["other.ts"]}', encoding="utf-8")
        result = self.check("ts", source, 2)
        self.assertTrue(any("検査対象に含まれていません" in key for key in result["findings"]))

    def test_json(self):
        self.check("json", '{"value":"NaN"}', 0)
        result = self.check("json", '{\n"value":}', 1)
        self.assert_finding(result, "JSON", 2)
        result = self.check("json", '{\n"text":"NaN",\n"value":NaN}', 1)
        self.assert_finding(result, "NaN", 3)

    def test_svg(self):
        svg = '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
        result = self.check("svg", svg + '<rect width="10" height="10"/></svg>', 0)
        self.assertEqual(result["checks"]["Playwright"], "ok")
        result = self.check("svg", svg + "\n<g></svg>", 1)
        self.assert_finding(result, "XML", 2)
        self.assertEqual(result["checks"]["Playwright"], "not_run")
        result = self.check("svg", "\n<svg/>", 1)
        self.assert_finding(result, "名前空間", 2)

    def test_shell(self):
        self.check("sh", '#!/bin/sh\nexit 12\n', 0)
        result = self.check("sh", '#!/bin/sh\nif true; then\n', 1)
        self.assert_finding(result, "ShellCheck", 2)

    def test_unavailable(self):
        result = self.check("txt", "", 2)
        self.assertIn("未対応", result["reason"])
        result = self.check("js", "", 2, env={**os.environ, "PATH": str(self.directory)})
        self.assertEqual(result["checks"]["Node.js"], "unavailable")
        self.assertEqual(result["checks"]["ESLint"], "unavailable")
        result = self.check("json", "{}", 2, args=("--shot", "unused.png"))
        self.assertIn("HTML 専用", result["reason"])


if __name__ == "__main__":
    unittest.main()
