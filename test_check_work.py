from contextlib import redirect_stdout
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from textwrap import dedent
import unittest
from unittest.mock import patch

import check_work
from check_work import (
    CANVAS_TEXT_WARNING, SECRET_PATTERN_WARNING, InlineContent, browser_check,
    emit, js_warning_count, scan_secret_patterns, uses_local_storage,
)


CLI = Path(__file__).resolve().with_name("check_work.py")
SHELF = Path(os.environ.get("CHECK_WORK_TOOLS_DIR")
             or Path(__file__).resolve().parent).expanduser()
HTML_CHECK = shutil.which(str(SHELF / "bin" / "html-check")) or shutil.which("html-check")
BINS = SHELF / "pw" / "node_modules" / ".bin"
NODE = shutil.which("node")
HTML_VALIDATE = NODE and shutil.which(str(BINS / "html-validate"))
STYLELINT = NODE and shutil.which(str(BINS / "stylelint"))
ESLINT = NODE and shutil.which(str(BINS / "eslint"))
HTML = """<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>検査用</title>
</head>
<body>{}</body>
</html>
"""
STORAGE_HTML = HTML.replace("</head>", "<style>button {{ min-height: 44px; }}</style></head>")
STORAGE_SAMPLE = """<main><h1>保存</h1><button type="button">保存する</button></main>
<script>
document.querySelector('button').addEventListener('click', () => {
    try {
        localStorage.setItem('check-work', 'saved');
    } catch (error) {
        if (!['SecurityError', 'QuotaExceededError'].includes(error.name)) throw error;
    }
});
</script>"""


class CheckWorkTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.source = self.folder / "確認 #1.html"

    def write_html(self, body):
        self.source.write_text(HTML.format(body), encoding="utf-8")

    def cli(self, *args, env=None):
        process = subprocess.run(
            [sys.executable, str(CLI), str(self.source), *args],
            capture_output=True, encoding="utf-8", timeout=65, env=env,
        )
        self.assertEqual(process.stderr, "")
        limit = 42 if "--detail" in args else 12
        self.assertLessEqual(len(process.stdout.splitlines()), limit)
        return process

    def cli_json(self, *args, env=None):
        process = self.cli(*args, "--json", env=env)
        self.assertEqual(len(process.stdout.splitlines()), 1)
        result = json.loads(process.stdout)
        self.assertEqual(process.returncode, result["exit_code"])
        return result

    def assert_incomplete(self, *args):
        result = self.cli_json(*args)
        self.assertEqual((result["status"], result["exit_code"]), ("incomplete", 2))
        process = self.cli(*args)
        self.assertEqual(process.returncode, 2, process.stdout)
        self.assertIn("判定 検査未完了", process.stdout)
        return result

    def require_browser(self, result):
        browser = result["browser"]
        if browser["status"] == "unavailable":
            self.skipTest("Playwright 利用不可")
        self.assertEqual(browser["status"], "ok")
        return browser

    def test_interaction_headlines_and_limits(self):
        issues = [{"status": "FAIL", "code": "axe-rule", "target": f"#item{i}"} for i in range(8)]
        issues.extend([
            {"status": "FAIL", "code": "control-covered", "target": "#header > a", "classHint": "logo"},
            {"status": "FAIL", "code": "control-covered", "target": "#menuBtn"},
            {"status": "FAIL", "code": "page-error", "target": 42},
            {"status": "WARNING", "code": "audio-load", "target": "sample.wav"},
        ])
        anchors = {"counts": {}, "missing": [], "capped": False}
        exploration = {"issues": issues, "omissions": {"時間上限": 20}, "required_unverified": ["時間上限"]}
        summary = check_work.interaction_summary(issues, exploration, {}, anchors)
        result = {"exit_code": 1, "exploration": exploration, "anchors": anchors,
                  "interaction_counts": {"FAIL": 11, "WARNING": 1, "UNVERIFIED": 1},
                  "interaction_summary": summary}
        for mode in ("text", "json", "brief"):
            detail = check_work.Findings(False)
            detail.brief = mode == "brief"
            with redirect_stdout(StringIO()) as output:
                self.assertEqual(check_work.finish(result.copy(), detail, mode != "text", False), 1)
            if mode == "text":
                lines = output.getvalue().splitlines()
                self.assertIn("control-covered 2件", lines[0])
                self.assertIn(".logo", lines[0])
                self.assertIn("#menuBtn", lines[0])
                self.assertIn("page-error 1件", lines[1])
                self.assertTrue(any("時間上限" in line and "FAIL" not in line for line in lines))
            else:
                report = json.loads(output.getvalue())["interaction_summary"]
                self.assertEqual(report["limits"]["omissions"], {"時間上限": 20})
                groups = report["findings"]
                self.assertEqual(groups[0]["targets"], ["#header > a (.logo)", "#menuBtn"])
                self.assertEqual(groups[1]["targets"], [42])
                self.assertEqual(groups[2]["count"], 8)
                self.assertEqual(len(groups[2]["targets"]), 3)
                self.assertEqual(groups[3]["status"], "WARNING")
        self.assertEqual(check_work.interaction_summary([], exploration, {}, anchors)["findings"], [])

    @unittest.skipUnless(HTML_VALIDATE, "html-validate 利用不可")
    def test_brief_failure_and_long_history(self):
        self.write_html('<img src="data:,">')
        profile = self.folder / "bad.json"
        profile.write_text('{"seed":0}')
        args = ("--interaction-profile", profile)
        normal = self.cli_json(*args)
        brief = self.cli_json(*args, "--brief")
        for key in ("verdict", "exit_code", "interaction_counts", "reason"):
            self.assertEqual(brief[key], normal[key])
        self.assertEqual((brief["verdict"], brief["exit_code"]), ("FAIL", 2))
        self.assertIn("Playwright", brief["incomplete_checks"])
        self.assertIn("環境", brief["next"])
        self.assertEqual(self.cli("--brief").returncode, 2)
        normal["exploration"] = {"history": ["long path"] * 10000}
        detail = check_work.Findings(False)
        for kind in ("one", "two", "three", "four", "ページエラー test"):
            for line in (99, 5, 4, 3, 2):
                check_work.add_finding(detail, kind, line)
        short = check_work.brief_result(normal, detail)
        self.assertEqual(list(short["findings"]), ["ページエラー test", "one", "two"])
        self.assertEqual(short["omitted_groups"], 2)
        self.assertEqual(short["findings"]["one"], {"count": 5, "lines": [2, 3, 4], "omitted_lines": 2})
        self.assertNotIn("long path", json.dumps(short))

    def test_brief_group_limit_keeps_exit_and_record(self):
        detail = check_work.Findings(False)
        detail.brief = True
        with patch.object(check_work, "DETAIL_GROUPS", 3):
            for i in range(10000):
                check_work.add_finding(detail, str(i), i)
        result = {"exit_code": 1, "interaction_record": "record.json", "checks": {"storage_persistence": "fail"}}
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(check_work.finish(result, detail, True, False), 1)
        brief = json.loads(output.getvalue())
        self.assertTrue(brief["truncated"])
        self.assertEqual(len(detail), 3)
        self.assertEqual(brief["storage_persistence"], "fail")
        self.assertEqual(brief["interaction_record"], "record.json")

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_brief_diagnostic_budget_and_redaction(self):
        token = "ghp_" + "Z" * 25
        self.write_html(f"""<main><h1>診断</h1><script>
console.error('x'.repeat(9000));
console.error('{token}');
</script></main>""")
        normal = self.cli_json()
        self.require_browser(normal)
        brief = self.cli_json("--brief")
        self.assertEqual(brief["exit_code"], normal["exit_code"])
        self.assertEqual(brief["browser"]["console_errors"], normal["browser"]["console_errors"])
        self.assertEqual(brief["html_check"]["js_static_warnings"], normal["html_check"]["js_static_warnings"])
        self.assertIn("diagnostics", brief["incomplete_checks"])
        self.assertNotIn(token, json.dumps(brief))
        self.assertIn(SECRET_PATTERN_WARNING, brief["findings"])

    @unittest.skipUnless(shutil.which("magick") or shutil.which("convert"), "画像検査ツール利用不可")
    def test_shared_baseline_cache_and_omitted_labels(self):
        command = shutil.which("magick") or shutil.which("convert")
        def png(color):
            return subprocess.check_output([command, "-size", "3x2", "xc:" + color, "png:-"])

        red, blue = png("red"), png("blue")
        old = self.folder / "old"
        old.mkdir()
        shared = old / "shared.png"
        labels = ["a", "b", "c", "requested", "one", "two", "three", "four"]
        shots = [{"label": label, "image": shared.name} for label in labels]
        shots.append({"label": "failed", "status": "failed", "reason": "old"})
        (old / "shots.json").write_text(json.dumps({"version": 1, "shots": shots}))

        def run(name, replacement, *, partial=False):
            stage = self.folder / name
            stage.mkdir()

            def captures():
                shared.write_bytes(red)
                for label in labels[:1 if partial else 3]:
                    if label == "c":
                        shared.write_bytes(replacement)
                    (stage / label).write_bytes(red if partial else blue)
                    yield {"label": label, "png": label}
                if not partial:
                    yield {"label": "requested", "reason": "failed"}
            return check_work.save_captures(captures(), stage / "out", old, stage,
                                            viewport_css_px={"width": 3, "height": 2})

        with patch.object(check_work, "image_pixels", wraps=check_work.image_pixels) as decode:
            visual = run("changed", blue)
        self.assertEqual(decode.call_count, 5)
        self.assertEqual([s["status"] for s in visual["shots"]], ["changed", "changed", "unchanged", "failed"])
        self.assertEqual(visual["shots"][1]["box"], [0, 0, 3, 2])
        self.assertEqual(visual["baseline_only"], labels[4:])
        manifest = Path(visual["manifest"])
        self.assertEqual(json.loads(manifest.read_bytes())["baseline_only"], labels[4:])
        for name, color in zip(visual["shots"][1]["review"], ("red", "blue")):
            self.assertEqual(check_work.image_pixels(command, manifest.parent / name),
                             check_work.image_pixels(command, png(color)))
        output = StringIO()
        with redirect_stdout(output):
            emit({"exit_code": 2, "visual": visual}, False)
        self.assertIn("前回のみ 4件（one、two、three）", output.getvalue())
        self.assertNotIn("four", output.getvalue())
        partial = run("partial", red, partial=True)
        self.assertEqual(partial["status"], "ok")
        self.assertEqual(partial["shots"][0]["status"], "unchanged")
        self.assertEqual(partial["baseline_only"], labels[1:])
        with self.assertRaises(check_work.CheckError):
            run("corrupt", red[:24])

    def test_persistence_requires_reload_after_last_fill(self):
        self.write_html('<main><h1>入力</h1><input id="memo"></main>')
        profile = self.folder / "profile.json"
        steps = [{"tap": "#memo"}, {"reload": True}, {"fill": "#memo", "value": "春"},
                 {"expect": {"note": "春"}}]
        profile.write_text(json.dumps({"observe": {"note": {"value": "#memo"}},
                                       "checks": {"persistence": [{"name": "test", "steps": steps}]}}))
        result = self.cli_json("--interaction-profile", profile)
        self.assertEqual(result["exit_code"], 2)
        self.assertIn("reload", result["reason"])

    def test_shot_protects_interaction_files(self):
        self.write_html("")
        source = self.folder / "input.json"
        alias = self.folder / "alias.png"
        record = check_work.interaction_artifact({}, {}, {}, None, None)
        source.write_text("{}")
        alias.hardlink_to(source)
        for option in ("profile", "compare", "replay", "record"):
            target = source if option != "record" else self.folder / "new.json"
            if option != "profile":
                source.write_text(json.dumps(record))
            before = source.read_bytes()
            result = self.cli_json("--interaction-" + option, target, "--shot",
                                   alias if option == "profile" else target)
            self.assertEqual(result["exit_code"], 2)
            self.assertIn("スクリーンショット", result["reason"])
            self.assertEqual(source.read_bytes(), before)
            self.assertFalse((self.folder / "new.json").exists())

    def test_page_error_during_measurement(self):
        # タイマーに頼らず DOM 計測中に一度だけページの例外を発生させる。
        self.write_html("""<main><h1>計測</h1></main><script>
const walker = document.createTreeWalker.bind(document);
document.createTreeWalker = (...args) => {
    document.createTreeWalker = walker;
    queueMicrotask(() => { throw new Error("during measurement"); });
    return walker(...args);
};
</script>""")
        result = self.cli_json("--detail")
        browser = self.require_browser(result)
        self.assertEqual((browser["page_errors"], result["exit_code"]), (1, 1))
        self.assertIn("ページエラー during measurement", result["detail"])

    def test_interpolated_storage(self):
        for script, expected in (
            ('`x ${({a: `${localStorage}`}).a}`', True),
            ('`${window["localStorage"]}`', True),
            (r'`localStorage \${localStorage} ${"localStorage"}`', False),
            ('`${/* localStorage */ 1} localStorage`', False),
        ):
            self.assertEqual(uses_local_storage([check_work.InlineSource(script, 1)]), expected, script)
        self.write_html("""<main><h1>保存</h1></main>
<script>document.title = `${localStorage.getItem("x")}`;</script>""")
        result = self.cli_json()
        browser = self.require_browser(result)
        self.assertEqual(result["checks"]["storage"], "ok")
        self.assertEqual(browser["local_storage_errors"]["getter"], 1)
        self.assertEqual(result["exit_code"], 1)

    def test_disabled_onclick(self):
        self.write_html("""<main><h1>操作</h1>
<button type="button" disabled onclick="throw new Error()">OK</button></main>""")
        result = self.cli_json()
        browser = self.require_browser(result)
        self.assertEqual(browser["interaction"]["performed"], 0)
        self.assertEqual((browser["interaction_errors"], result["exit_code"]), (0, 0))

    def test_surrogate_output(self):
        self.write_html(r'<main><h1>診断</h1></main><script>console.error("\ud800");</script>')
        result = self.cli_json("--detail")
        self.assertEqual(self.require_browser(result)["console_errors"], 1)
        self.assertEqual(result["exit_code"], 1)
        self.assertIn("\ud800", str(next(k for k in result["detail"] if k.startswith("コンソール"))))
        self.assertIn(r"\ud800", self.cli("--detail").stdout)

    def test_comparison_input_and_redaction(self):
        record = check_work.interaction_artifact({}, {}, {}, None, None)
        token = "ghp_" + "a" * 20
        issue = dict(id="x", check="dom", checkpoints=[], code="test", status="FAIL", target=token)
        for key in ("target", "code", "status", "actual"):
            for value in (["1e999"] if key == "actual" else ["1e999", "123"]):
                data = json.dumps(dict(record, findings=[{**issue, key: "BAD"}])).replace('"BAD"', value)
                with self.assertRaises(check_work.CheckError):
                    check_work.parse_interaction_record(data)
        for code in ("page-error", "console-error"):
            runtime = dict(record, findings=[dict(issue, check="runtime", code=code, target=12)])
            self.assertEqual(check_work.parse_interaction_record(json.dumps(runtime)), runtime)
        previous = self.folder / "prior.json"
        previous.write_text(json.dumps(dict(record, findings=[issue])))
        self.write_html("<main><h1>比較</h1></main>")
        output = StringIO()
        with patch.object(check_work, "browser_check", return_value={"status": "unavailable"}), redirect_stdout(output):
            check_work.main([str(self.source), "--json", "--interaction-compare", str(previous)])
        self.assertNotIn(token, output.getvalue())
        self.assertIn("非表示", json.loads(output.getvalue())["interaction_comparison"]["unverified"][0]["target"])

    def test_unverified_anchor_is_not_resolved(self):
        def record(html):
            parser = InlineContent(check_links=True)
            parser.feed(html)
            parser.close()
            return check_work.interaction_artifact({}, {}, {}, parser.anchors("file:///doc.html"), None)
        link = '<a href="#bad">x</a>'
        previous = record(link)
        for html in ('<base href="http://[">' + link, '<a href="#%FF">x</a>'):
            counts = check_work.compare_interactions(previous, record(html))["counts"]
            self.assertEqual((counts["resolved"], counts["unverified"]), (0, 1))
        self.assertEqual(check_work.compare_interactions(previous, record(""))["counts"]["resolved"], 1)

    @unittest.skipUnless(HTML_VALIDATE, "html-validate 利用不可")
    def test_execution_error_precedes_static_fail(self):
        self.write_html('<img src="data:,">')
        profile = self.folder / "bad.json"
        profile.write_text('{"seed":0}')
        for args in (("--interaction-profile", profile), ("--interactions", "--shot", self.folder / "absent/x.png")):
            result = self.cli_json(*args)
            self.assertGreater(result["html_check"]["html_validate_errors"], 0)
            self.assertEqual((result["verdict"], result["exit_code"]), ("FAIL", 2))
            self.assertEqual(result["checks"]["Playwright"], "failed")

    def test_invalid_lint_reports(self):
        self.write_html("")
        css = self.folder / "empty.css"
        css.touch()
        for report in ([], [{}], [None], [{"filePath": "/dev/stdin", "errorCount": 0, "messages": [None]}]):
            with self.subTest(report=report), patch.object(check_work, "optional_lint", return_value=report), \
                    patch.object(check_work.shutil, "which", return_value="stub"):
                checks = {}
                self.assertEqual(check_work.optional_lint_counts(self.source, [], SHELF, None, checks), {})
                self.assertEqual(checks, {"html-validate": "failed", "stylelint": "failed"})
                with self.assertRaises(check_work.CheckError):
                    check_work.stylelint_findings(css, SHELF, ".css")
                with patch.object(check_work, "eslint_report", return_value=report):
                    self.assertEqual(check_work.eslint_count([], SHELF, None, checks), {})
                    self.assertEqual(checks["eslint"], "failed")
        self.assertFalse(check_work.valid_lint_report([{"source": "a", "warnings": [None]}], "stylelint", {"a"}))

    @unittest.skipUnless(os.name == "posix", "POSIX 専用")
    def test_timeout_kills_descendants(self):
        marker = self.folder / "marker"
        child = f"import time; time.sleep(0.8); open({str(marker)!r}, 'x').close()"
        parent = f"import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',{child!r}]); time.sleep(3)"
        with self.assertRaises(check_work.CheckIncomplete):
            check_work.run_tool([sys.executable, "-c", parent], "test", browser_process=True, timeout=0.4)
        time.sleep(1)
        self.assertFalse(marker.exists())

    def test_baseline_structure(self):
        manifest = self.folder / "shots.json"
        item = {"label": "initial", "image": "initial.png"}
        for shots in ({}, [None], [{}], [item, item], [dict(item, image="../bad.png")], [{"label": "x"}],
                      [dict(item, status="failed")], [dict(item, status=123)]):
            manifest.write_text(json.dumps(dict(version=1, shots=shots)))
            with self.assertRaises(check_work.CheckError):
                check_work.baseline_images(self.folder)
        manifest.write_text(json.dumps(dict(version=1, shots=[item, dict(label="x", status="failed", reason="test")])))
        self.assertEqual(check_work.baseline_images(self.folder), {"initial": "initial.png"})

    def test_capture_reservation_cleanup(self):
        for populated in (False, True):
            stage = self.folder / str(populated)
            stage.mkdir()
            output = self.folder / "dest"
            def fail(path):
                if populated:
                    (path / "keep").touch()
                raise PermissionError("test")
            with patch.object(Path, "replace", side_effect=fail), self.assertRaises(PermissionError):
                check_work.save_captures([dict(label="initial", reason="test")], output, None, stage, viewport_css_px={})
            self.assertEqual(output.exists(), populated)
            self.assertEqual((output / "keep").exists(), populated)

    def test_epubcheck_location_limit(self):
        msg = dict(severity="ERROR", ID="X", locations=[])
        for extra in (1, 2):
            report = dict(checker={}, messages=[dict(msg, additionalLocations=extra), msg])
            proc = subprocess.CompletedProcess([], 1, json.dumps(report), b"")
            with patch.object(check_work, "REPORT_ITEMS", 2), patch.object(check_work, "run_tool", return_value=proc), \
                    patch.object(check_work, "tool_executable", return_value="stub"):
                if extra == 1:
                    self.assertEqual(len(check_work.epubcheck_findings(None, None, None)), 2)
                else:
                    with self.assertRaises(check_work.CheckIncomplete):
                        check_work.epubcheck_findings(None, None, None)

    def test_json_bom_error_line(self):
        source = self.folder / "bom.json"
        for newline in (b"\n", b"\r\n", b"\r"):
            source.write_bytes(b"\xef\xbb\xbf[" + newline + b"\xff]")
            self.assertEqual(check_work.json_findings(source, None, ".json")[0][2], 2)

    def test_interaction_record_round_trip_limits(self):
        path = self.folder / "record.json"
        case = {"check": "rapid", "item": {"name": "test", "steps": [{"kind": "tap"}]},
                "settings": {"observe": {}, "seed": 1, "seedApp": False, "clock": False}}
        finding = {"id": "test", "check": "profile", "checkpoints": []}
        record = check_work.interaction_artifact({}, {}, {}, [], None)
        for key, item, limit in (("profile", case, 12), ("findings", finding, 400)):
            with self.subTest(key=key):
                oversized = {**record, key: [item] * (limit + 1)}
                with self.assertRaisesRegex(check_work.CheckIncomplete, "操作記録.*上限"):
                    check_work.save_interaction_record(self.folder / f"{key}.json", oversized)
                self.assertFalse((self.folder / f"{key}.json").exists())
                record[key] = [item] * limit
        check_work.save_interaction_record(path, record)
        self.assertEqual(check_work.load_interaction_record(path), record)

    def test_interaction_record_save_failure(self):
        self.write_html("<main><h1>保存</h1></main>")
        args = [str(self.source), "--interaction-record", str(self.folder / "record.json")]
        for options in ([], ["--json"]):
            with self.subTest(options=options), patch.object(check_work, "INTERACTION_RECORD_BYTES", 1), \
                    patch.object(check_work, "browser_check", return_value={"status": "unavailable"}):
                output = StringIO()
                with redirect_stdout(output):
                    self.assertEqual(check_work.main(args + options), 2)
                self.assertIn("操作記録が保存容量の上限", output.getvalue())
                if options:
                    result = json.loads(output.getvalue())
                    self.assertEqual(result["status"], "incomplete")
                    self.assertEqual(result["verdict"], "UNVERIFIED")
                    self.assertEqual(result["interaction_counts"], {
                        "FAIL": 0, "WARNING": 0, "UNVERIFIED": len(check_work.INTERACTION_LABELS),
                    })
                else:
                    self.assertIn("判定 UNVERIFIED", output.getvalue())
                    self.assertIn("全検査の指摘 FAIL 0件、WARNING 0件", output.getvalue())
                    self.assertIn("探索制限・未確認 UNVERIFIED", output.getvalue())

    def test_invalid_interaction_checks(self):
        self.write_html("<main><h1>設定</h1></main>")
        profile = self.folder / "profile.json"
        for checks, reason in ((["rapid"], "オブジェクト"), ({"typo": [{}]}, "typo"), ({"rapid": {}}, "配列")):
            with self.subTest(checks=checks):
                profile.write_text(json.dumps({"checks": checks}), encoding="utf-8")
                result = self.cli_json("--interaction-profile", str(profile))
                self.assertEqual(result["exit_code"], 2)
                self.assertIn("checks", result["reason"])
                self.assertIn(reason, result["reason"])

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_rapid_taps_can_be_ignored_by_a_disabled_button(self):
        body = """<main><h1>連打</h1><p id="count">0</p>
<button id="add" type="button" data-lock="LOCK">点数を加算する</button></main>
<script>
const button = document.querySelector('#add');
const count = document.querySelector('#count');
button.addEventListener('click', () => {
    count.textContent = String(Number(count.textContent) + 1);
    button.disabled = button.dataset.lock === 'yes';
});
</script>"""
        profile = self.folder / "interactions.json"
        profile.write_text(json.dumps({
            "observe": {"count": {"text": "#count"}},
            "checks": {
                "rapid": [{"name": "3 taps", "steps": [{"tap": "#add", "times": 3}, {"expect": {"count": "1"}}]}],
                "persistence": None,
                "random": None,
                "state": [{"name": "missing precondition", "steps": [
                    {"require": {"count": "9"}}, {"tap": "#add"}, {"expect": {"count": "10"}},
                ]}],
            },
        }), encoding="utf-8")
        for lock, status, code in (("yes", "PASS", 0), ("no", "FAIL", 1)):
            with self.subTest(lock=lock):
                self.source.write_text(STORAGE_HTML.format(body.replace("LOCK", lock)), encoding="utf-8")
                result = self.cli_json("--interaction-profile", str(profile))
                self.require_browser(result)
                suite = result["interaction_suite"]
                self.assertEqual(result["browser"]["small_tap_targets"], 0)
                self.assertEqual(result["exit_code"], code, result)
                self.assertEqual(suite["rapid"]["status"], status)
                self.assertEqual(suite["persistence"]["status"], "SKIP")
                self.assertEqual(suite["state"]["status"], "UNVERIFIED")
                if status == "FAIL":
                    failed = suite["rapid"]["cases"][0]
                    self.assertEqual(failed["expected"], {"count": "1"})
                    self.assertEqual(failed["actual"], {"count": "3"})

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_normal_summary_and_fingerprint(self):
        self.write_html("<main><h1>正常</h1><p>検査用の本文</p></main>")
        original = self.source.read_bytes()
        process = self.cli()
        self.assertEqual(process.returncode, 0, process.stdout)
        self.assertIn("静的検査 エラー 0件、警告 0件", process.stdout)
        self.assertIn("判定 問題なし", process.stdout)
        self.assertNotIn("ベンダー script 除外", process.stdout)
        result = self.cli_json()
        self.assertNotIn("detail", result)
        self.assertNotIn("interaction_suite", result)
        self.assertNotIn("vendor_scripts", result)
        self.assertNotIn("downgraded_warnings", result["html_check"])
        self.assertNotIn("local_storage_faults_triggered", result["browser"])
        self.assertEqual(result["checks"]["storage"], "not_run")
        self.assertEqual(result["file"], {
            "size_bytes": len(original),
            "sha256_12": hashlib.sha256(original).hexdigest()[:12],
        })
        self.assertEqual(self.source.read_bytes(), original)

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_invisible_icon_samples(self):
        body = """
<main id="content"><h1>アイコン</h1></main>
<script>
const svgNS = 'http://www.w3.org/2000/svg';
const icon = CREATE_ICON;
icon.setAttribute('width', '24');
icon.setAttribute('height', '24');
const square = document.createElementNS(svgNS, 'rect');
square.setAttribute('width', '24');
square.setAttribute('height', '24');
icon.append(square);
document.getElementById('content').append(icon);
</script>"""
        broken = body.replace("CREATE_ICON", "document.createElement('svg')")
        fixed = body.replace("CREATE_ICON", "document.createElementNS(svgNS, 'svg')")
        for html, expected in ((broken, 1), (fixed, 0)):
            with self.subTest(expected=expected):
                self.write_html(html)
                result = self.cli_json("--detail")
                browser = self.require_browser(result)
                self.assertEqual(result["exit_code"], expected)
                self.assertEqual(browser["invisible_icons"], expected)
                self.assertEqual(browser["invisible_icon_types"], {
                    "svg_namespace": expected, "svg_no_geometry": 0, "img_load_failed": 0,
                })
                detail_key = "不可視アイコン SVG名前空間不正"
                if expected:
                    self.assertEqual(result["detail"][detail_key], {"count": 1, "lines": []})
                else:
                    self.assertNotIn(detail_key, result["detail"])

        self.write_html(broken)
        for options in ((), ("--detail",)):
            with self.subTest(options=options):
                process = self.cli(*options)
                self.assertEqual(process.returncode, 1)
                self.assertIn("不可視アイコン 1件（SVG名前空間不正 1件）", process.stdout)
                if options:
                    self.assertIn("不可視アイコン SVG名前空間不正 ×1", process.stdout)

    def test_icon_geometry_and_image_exclusions(self):
        self.write_html("""
<svg width="24" height="24"><path d="M 1 1"/></svg>
<svg width="24" height="24"></svg>
<svg width="24" height="24"><defs><path d="M 1 1"/></defs></svg>
<div style="display:none"><svg width="24" height="24"><path d="M 1 1"/></svg></div>
<svg width="0" height="24"><path d="M 1 1"/></svg>
<svg width="24" height="24"><line x2="10" stroke="black"/></svg>
<svg width="24" height="24"><line y2="10" stroke="black"/></svg>
<img src="missing.png" alt="読み込み失敗">
<img src="" alt="空の src">
<img alt="src なし">
<img src="data:image/png,invalid" alt="data URL の除外">
""")
        detail = {}
        browser = self.require_browser({"browser": browser_check(self.source, SHELF, None, detail)})
        self.assertEqual(browser["invisible_icons"], 2)
        self.assertEqual(browser["invisible_icon_types"], {
            "svg_namespace": 0, "svg_no_geometry": 1, "img_load_failed": 1,
        })
        self.assertEqual(detail["不可視アイコン SVG描画形状なし"], {"count": 1, "lines": []})
        self.assertEqual(detail["不可視アイコン img読み込み失敗"], {"count": 1, "lines": []})

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_overflow_and_screenshot(self):
        self.write_html("""
<div style="width: 1000px">横はみ出し</div>
<script>
if (innerWidth !== 414 || innerHeight !== 794 ||
    devicePixelRatio !== 2 || navigator.maxTouchPoints < 1) {
    throw new Error("計測条件が不正");
}
</script>
""")
        shot = self.folder / "画面.png"
        result = self.cli_json("--shot", str(shot))
        browser = result["browser"]
        if browser["status"] == "unavailable":
            self.assertEqual(result["exit_code"], 0)
            self.assertFalse(shot.exists())
            self.skipTest("Playwright 利用不可")
        self.assertEqual(result["exit_code"], 1)
        self.assertGreater(browser["overflow_px"], 0)
        self.assertEqual(browser["page_errors"], 0)
        self.assertEqual(browser["screenshot"], str(shot))
        png = shot.read_bytes()
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(struct.unpack(">II", png[16:24]), (828, 1588))

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_untappable_controls_and_scrollable_exceptions(self):
        self.write_html("""
<main>
  <h1>操作候補</h1>
  <button type="button" style="position: fixed; left: -80px; width: 60px">画面外</button>
  <a href="#destination" style="position: fixed; right: -15px; top: 10px">見切れ</a>
  <div style="position: relative; width: 50px; overflow: hidden">
    <label for="clipped">入力欄</label>
    <input id="clipped" style="display: block; margin-left: 20px; width: 90px">
  </div>
  <div style="position: relative; width: 50px; height: 55px">
    <button type="button" style="position: absolute; inset: 0">覆われる</button>
    <div style="position: absolute; inset: 0; background: white"></div>
  </div>
  <button type="button" style="position: relative"><span>子要素を押せる</span></button>
  <div style="width: 110px; overflow-x: auto">
    <div style="width: 320px">
      <button type="button" style="margin-left: 200px">横スクロール</button>
    </div>
  </div>
  <div style="height: 45px; overflow-y: scroll">
    <button type="button" style="display: block; margin-top: 85px">内側スクロール</button>
  </div>
  <details><summary>開く</summary><button type="button">閉じている内容</button></details>
  <dialog><button type="button">閉じたダイアログ</button></dialog>
  <button type="button" disabled style="position: fixed; left: -80px">無効</button>
  <button type="button" style="opacity: 0; position: fixed; left: -80px">透明</button>
  <button type="button" style="visibility: hidden; position: fixed; left: -80px">非表示</button>
  <div style="height: 1000px"></div>
  <button type="button" id="destination">ページ下部</button>
</main>""")
        original = self.source.read_bytes()
        result = self.cli_json("--detail")
        browser = self.require_browser(result)
        self.assertEqual(browser["untappable_controls"], 4)
        self.assertEqual(browser["untappable_control_details"], [
            {"index": 1, "tag": "button", "reason": "outside", "edges": ["left"]},
            {"index": 2, "tag": "a", "reason": "clipped", "edges": ["right"]},
            {"index": 3, "tag": "input", "reason": "clipped", "edges": ["right"]},
            {"index": 4, "tag": "button", "reason": "covered", "blocker": "div"},
        ])
        self.assertEqual(self.source.read_bytes(), original)

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_untappable_warning_sets_exit_without_overflow(self):
        page = HTML.format("""
<main><h1>操作</h1>
<button type="button">画面外</button>
</main>""")
        style = "<style>button { transform: translateX(-200px); }</style>"
        self.source.write_text(page.replace("</head>", style + "</head>"), encoding="utf-8")
        result = self.cli_json()
        browser = self.require_browser(result)
        self.assertEqual(browser["overflow_px"], 0)
        self.assertEqual(browser["untappable_controls"], 1)
        self.assertNotIn("untappable_control_details", browser)
        self.assertNotIn("local_storage_errors", browser)
        self.assertTrue(all(
            value == 0 for key, value in result["html_check"].items() if key != "top_warnings"
        ))
        self.assertEqual(result["exit_code"], 1)
        self.assertIn("押せない操作候補 1件", self.cli().stdout)

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_storage_faults_on_load_and_interaction(self):
        self.write_html("""
<main><h1>保存</h1><button type="button" onclick="save()">保存</button></main>
<script>
void window.localStorage;
try {
    sessionStorage.setItem('test', 'session');
} catch {
    throw new Error('sessionStorage に影響した');
}
if (localStorage.getItem('test') !== null) throw new Error('別検査の値が残っている');
localStorage.setItem('test', 'startup');
function save() {
    localStorage.setItem('test', 'click');
}
</script>""")
        original = self.source.read_bytes()
        result = self.cli_json("--detail")
        browser = self.require_browser(result)
        self.assertEqual(browser["page_errors"], 0)
        self.assertEqual(browser["interaction_errors"], 0)
        self.assertEqual(browser["local_storage_errors"], {"getter": 2, "set_item": 2})
        self.assertEqual(
            result["detail"]["localStorage 取得時エラー localStorage を取得できません"]["count"], 2,
        )
        self.assertEqual(
            result["detail"]["localStorage setItem 時エラー localStorage に保存できません"]["count"], 2,
        )
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(self.source.read_bytes(), original)

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_caught_storage_faults_and_summary(self):
        self.write_html("""
<main><h1>保存</h1></main>
<script>
try {
    window["localStorage"].setItem('test', 'test');
} catch (error) {
    if (!['SecurityError', 'QuotaExceededError'].includes(error.name)) throw error;
    console.error('保存不可');
}
</script>""")
        result = self.cli_json()
        browser = self.require_browser(result)
        self.assertEqual(browser["local_storage_errors"], {"getter": 0, "set_item": 0})
        self.assertEqual(result["exit_code"], 0)
        process = self.cli()
        self.assertEqual(process.returncode, 0)
        self.assertIn("localStorage 未捕捉エラー 取得 0件、setItem 0件", process.stdout)

        self.write_html("""
<main><h1>保存</h1></main>
<script>window["localStorage"].setItem('test', 'test');</script>""")
        result = self.cli_json()
        browser = self.require_browser(result)
        self.assertEqual(browser["page_errors"], 0)
        self.assertEqual(browser["local_storage_errors"], {"getter": 1, "set_item": 1})
        self.assertTrue(all(
            value == 0 for key, value in result["html_check"].items() if key != "top_warnings"
        ))
        self.assertEqual(result["exit_code"], 1)

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_storage_warning_downgraded_only_for_safe_sample(self):
        unsafe = STORAGE_SAMPLE.replace("if (!['SecurityError', 'QuotaExceededError'].includes(error.name)) ", "")
        for sample, errors in ((STORAGE_SAMPLE, 0), (unsafe, 1)):
            with self.subTest(errors=errors):
                self.source.write_text(STORAGE_HTML.format(sample), encoding="utf-8")
                result = self.cli_json("--detail")
                browser = self.require_browser(result)
                self.assertEqual(result["exit_code"], errors)
                self.assertEqual(result["checks"]["storage"], "ok")
                self.assertEqual(result["checks"]["storage_persistence"], "unverified")
                self.assertEqual(browser["local_storage_faults_triggered"], {"getter": True, "set_item": True})
                self.assertEqual(browser["local_storage_errors"], {"getter": errors, "set_item": errors})
                static = result["html_check"]
                self.assertEqual(static["warnings"], 0)
                self.assertEqual(static["top_warnings"], {})
                self.assertNotIn("html-check web-storage", result["detail"])
                if errors == 0:
                    self.assertEqual(static["downgraded_warnings"], {"web-storage": {
                        "count": 1, "reason": "local_storage_fault_probes_passed", "lines": [12],
                    }})
                    process = self.cli()
                    self.assertEqual(process.returncode, 0)
                    self.assertIn("web-storage を情報に降格（両障害を確認） ×1", process.stdout)
                    self.assertIn("保存・復元 未確認", process.stdout)
                    self.assertNotIn("主な原因", process.stdout)
                else:
                    self.assertNotIn("downgraded_warnings", static)
                    self.assertEqual(static["advisories"], {"web-storage": {"count": 1, "lines": [12]}})

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_storage_advisory_without_complete_fault_evidence(self):
        self.write_html("<main><h1>保存</h1><script>void localStorage;</script></main>")
        both_triggered = {"getter": True, "set_item": True}
        no_errors = {"getter": 0, "set_item": 0}
        for state, errors, triggered, omitted in (
            ("not_run", {}, {}, 0),
            ("failed", {"getter": 0, "set_item": None}, {"getter": True, "set_item": None}, 0),
            ("incomplete", no_errors, both_triggered, 0),
            ("ok", no_errors, {"getter": True, "set_item": False}, 0),
            ("ok", {"getter": 0}, both_triggered, 0),
            ("ok", no_errors, both_triggered, 1),
        ):
            with self.subTest(state=state, errors=errors, triggered=triggered, omitted=omitted):
                browser = {"status": "ok", "checks": {"storage": state},
                           "local_storage_errors": errors, "local_storage_faults_triggered": triggered,
                           "storage_interaction": {"getter": {"omitted": omitted}}}
                output = StringIO()
                with patch.object(check_work, "browser_check", return_value=browser), redirect_stdout(output):
                    exit_code = check_work.main([str(self.source), "--json"])
                self.assertEqual(exit_code, 2 if state in ("failed", "incomplete") else 0)
                result = json.loads(output.getvalue())
                self.assertEqual(result["checks"]["storage"], state)
                self.assertEqual(result["checks"]["storage_persistence"], "unverified")
                self.assertEqual(result["html_check"]["top_warnings"], {})
                self.assertEqual(result["html_check"]["advisories"], {"web-storage": {"count": 1}})
                self.assertNotIn("downgraded_warnings", result["html_check"])

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_storage_advisory_for_mixed_storage(self):
        body = STORAGE_SAMPLE + '\n<div onclick="void session&#83;torage;"></div>'
        self.source.write_text(STORAGE_HTML.format(body), encoding="utf-8")
        result = self.cli_json()
        browser = self.require_browser(result)
        self.assertEqual(browser["local_storage_errors"], {"getter": 0, "set_item": 0})
        self.assertEqual(browser["local_storage_faults_triggered"], {"getter": True, "set_item": True})
        self.assertEqual(result["html_check"]["advisories"], {"web-storage": {"count": 2}})
        self.assertNotIn("downgraded_warnings", result["html_check"])
        self.assertEqual(result["exit_code"], 0)

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_storage_advisory_for_read_only_path(self):
        self.write_html("""
<main><h1>読み込み</h1></main>
<script>
try {
    void localStorage.getItem('test');
} catch (error) {
    if (error.name !== 'SecurityError') throw error;
}
</script>""")
        result = self.cli_json()
        browser = self.require_browser(result)
        self.assertEqual(browser["local_storage_errors"], {"getter": 0, "set_item": 0})
        self.assertEqual(browser["local_storage_faults_triggered"], {"getter": True, "set_item": False})
        self.assertEqual(result["html_check"]["advisories"], {"web-storage": {"count": 1}})
        self.assertNotIn("downgraded_warnings", result["html_check"])
        self.assertEqual(result["exit_code"], 0)

    @unittest.skipUnless(HTML_CHECK and (SHELF / "web-parts" / "canvas-detail.html").is_file()
                         and (SHELF / "bin" / "embed-parts").is_file(), "Canvas 作例または embed-parts 利用不可")
    def test_unused_storage_in_canvas_example(self):
        shutil.copyfile(SHELF / "web-parts" / "canvas-detail.html", self.source)
        subprocess.run([str(SHELF / "bin" / "embed-parts"), str(self.source)],
                       check=True, capture_output=True, timeout=10)
        result = self.cli_json("--detail")
        browser = self.require_browser(result)
        self.assertEqual(browser["local_storage_faults_triggered"], {"getter": False, "set_item": False})
        self.assertEqual(browser["local_storage_errors"], {"getter": 0, "set_item": 0})
        self.assertEqual(result["html_check"]["warnings"], 0)
        advisory = result["html_check"]["advisories"]["web-storage"]
        self.assertGreater(advisory["count"], 0)
        self.assertEqual(len(advisory["lines"]), advisory["count"])
        self.assertEqual(result["checks"]["storage_persistence"], "unverified")
        self.assertEqual(result["exit_code"], 0)
        process = self.cli()
        self.assertEqual(process.returncode, 0, process.stdout)
        self.assertIn("web-storage 静的検出（参考）", process.stdout)
        self.assertIn("障害未発火 取得・setItem", process.stdout)
        self.assertIn("保存・復元 未確認", process.stdout)

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_storage_warning_downgrade_preserves_unrelated_warnings(self):
        source = STORAGE_HTML.format(STORAGE_SAMPLE).replace('<html lang="ja">', '<html>')
        self.source.write_text(source, encoding="utf-8")
        result = self.cli_json()
        self.require_browser(result)
        static = result["html_check"]
        self.assertEqual(static["warnings"], 1)
        self.assertEqual(static["top_warnings"], {"missing-lang": 1})
        self.assertEqual(static["downgraded_warnings"]["web-storage"]["count"], 1)
        self.assertEqual(result["exit_code"], 1)

    def test_local_storage_detection(self):
        for script, expected in (
            ("sessionStorage.setItem('test', 'test');", False),
            ("console.log('localStorage'); /* window.localStorage */", False),
            ("window[ /* comment */ 'localStorage' ].getItem('test');", True),
            ("const { localStorage: storage } = window;", True),
        ):
            with self.subTest(script=script):
                inline = InlineContent()
                inline.feed(f'<button onclick="{script}">保存</button>')
                self.assertEqual(uses_local_storage(inline.scripts), expected)

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_runtime_javascript_errors(self):
        long_message = "長" * 70 + "\n続き"
        self.write_html(f"""<main><h1>診断</h1><script>
console.error('診断');
console.error('診断');
console.error({json.dumps(long_message, ensure_ascii=False)});
throw new Error('停止');
</script></main>""")
        result = self.cli_json()
        self.assertEqual(result["html_check"]["errors"], 0)
        browser = result["browser"]
        if browser["status"] == "unavailable":
            self.assertEqual(result["exit_code"], 0)
            self.skipTest("Playwright 利用不可")
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(browser["console_errors"], 3)
        self.assertEqual(browser["page_errors"], 1)
        detailed = self.cli_json("--detail")
        self.assertEqual(detailed.pop("detail"), {
            "コンソールエラー 診断": {"count": 2, "lines": [9, 10]},
            "コンソールエラー " + "長" * 47 + "…": {"count": 1, "lines": [11]},
            "ページエラー 停止": {"count": 1, "lines": [12]},
        })
        self.assertEqual(detailed, result)

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_click_errors_and_dialogs(self):
        self.write_html("""
<main>
  <button type="button" hidden onclick="console.error('非表示')">非表示</button>
  <a href="#skip" onclick="console.error('リンク'); return false">リンク</a>
  <a href="#skip"><span onclick="console.error('リンク内'); return false">リンク内</span></a>
  <button type="button" disabled>無効</button>
  <button type="button" onclick="alert('通知'); confirm('確認'); prompt('入力');
      this.remove(); throw new Error('ダイアログの後')">削除</button>
  <input type="button" value="押す" onclick="console.error('入力ボタン')">
  <span onclick="setTimeout(() => console.error('短いタイマー'), 25)">操作</span>
  <form onsubmit="console.error('送信'); return false">
    <input type="submit" value="送信">
  </form>
</main>""")
        result = self.cli_json("--detail")
        browser = self.require_browser(result)
        self.assertEqual(browser["interaction_errors"], 7)
        self.assertEqual(browser["console_errors"], 0)
        self.assertEqual(browser["page_errors"], 0)
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual({
            key: value["count"] for key, value in result["detail"].items()
            if key.startswith("操作時エラー ")
        }, {
            "操作時エラー コンソールエラー 非表示": 1,
            "操作時エラー コンソールエラー リンク": 1,
            "操作時エラー コンソールエラー リンク内": 1,
            "操作時エラー ページエラー ダイアログの後": 1,
            "操作時エラー コンソールエラー 入力ボタン": 1,
            "操作時エラー コンソールエラー 短いタイマー": 1,
            "操作時エラー コンソールエラー 送信": 1,
        })
        process = self.cli("--detail")
        self.assertIn("操作時エラー 7件", process.stdout)
        self.assertIn("操作時エラー ページエラー ダイアログの後 ×1", process.stdout)

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_select_and_input_events_change_values_before_submit(self):
        self.write_html("""
<main>
  <form>
    <label>券種 <select onchange="if (this.value === 'vip') throw new Error('券種を変更')">
      <option value="standard">一般</option>
      <optgroup label="受付終了" disabled><option value="closed">終了</option></optgroup>
      <option value="vip">優先</option>
    </select></label>
    <label>名前 <input id="name" value="初期値"></label>
    <label>固定 <input readonly onchange="console.error('読み取り専用')"></label>
    <label>無効 <input disabled oninput="console.error('無効')"></label>
    <button type="submit">送信</button>
  </form>
</main>
<script>
for (const type of ['input', 'change']) {
    document.addEventListener(type, event => {
        if (event.target.id === 'name' && event.target.value !== '初期値') console.error(type);
    });
}
</script>""")
        result = self.cli_json("--detail")
        browser = self.require_browser(result)
        self.assertEqual(browser["interaction_errors"], 3)
        self.assertEqual(browser["console_errors"], 0)
        self.assertEqual(browser["page_errors"], 0)
        self.assertEqual(result["exit_code"], 1)
        for category in ("ページエラー 券種を変更", "コンソールエラー input", "コンソールエラー change"):
            self.assertEqual(result["detail"][f"操作時エラー {category}"]["count"], 1)

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_div_click_after_nested_link(self):
        self.write_html("""
<main>
  <button type="button"><a href="#signup">申し込みへ</a></button>
  <div hidden onclick="missingTierHandler()">プランを選択</div>
  <div id="signup">申し込み</div>
</main>""")
        result = self.cli_json("--detail")
        browser = self.require_browser(result)
        self.assertEqual(browser["interaction_errors"], 1)
        self.assertEqual(browser["page_errors"], 0)
        self.assertIn(
            "操作時エラー ページエラー missingTierHandler is not defined", result["detail"]
        )

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_form_error_with_required_invalid_email(self):
        for submitter in ('<button type="submit">送信</button>', ""):
            with self.subTest(submitter=submitter):
                self.write_html("""
<main>
  <form onsubmit="submitTrialForm(event)">
    <label for="email">メールアドレス</label>
    <input id="email" type="email" required value="invalid">
    %s
  </form>
</main>
<script>
function submitTrialForm(event) {
    event.preventDefault();
    document.getElementById('missing').classList.add('show');
}
</script>""" % submitter)
                result = self.cli_json("--detail")
                browser = self.require_browser(result)
                self.assertEqual(browser["interaction_errors"], 1)
                self.assertEqual(browser["page_errors"], 0)
                self.assertTrue(any(
                    key.startswith("操作時エラー ページエラー Cannot read properties of null")
                    for key in result["detail"]
                ))

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_click_stops_on_form_navigation(self):
        self.write_html("""
<main>
  <form onsubmit="console.error('遷移する送信')">
    <input type="hidden" name="next" value="1">
    <button type="submit">送信</button>
  </form>
  <button type="button" onclick="console.error('遷移後はクリックしない')">次</button>
</main>
<script>
if (location.search) console.error('遷移先の読み込みエラー');
</script>""")
        result = self.cli_json("--detail")
        browser = self.require_browser(result)
        self.assertEqual(browser["interaction_errors"], 1)
        self.assertIn("操作時エラー コンソールエラー 遷移する送信", result["detail"])

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_click_limit_sets_exit_code(self):
        self.write_html("<main><h1>操作</h1>" + "".join(
            f'<button type="button" onclick="console.error(\'操作 {index}\')">操作 {index}</button>'
            for index in range(1, 22)
        ) + "</main>")
        result = self.cli_json("--detail")
        browser = self.require_browser(result)
        self.assertEqual(browser["interaction_errors"], 20)
        self.assertIn("操作時エラー コンソールエラー 操作 20", result["detail"])
        self.assertNotIn("操作時エラー コンソールエラー 操作 21", result["detail"])
        self.assertEqual(result["exit_code"], 2)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["checks"]["interaction"], "incomplete")
        self.assertEqual(browser["interaction"], {
            "status": "incomplete", "candidates": 21, "attempted": 20,
            "performed": 20, "skipped": 0, "omitted": 1,
        })
        self.assertTrue(all(
            value == 0 for key, value in result["html_check"].items() if key != "top_warnings"
        ))
        self.assertEqual(browser.get("axe_violations", 0), 0)

    @unittest.skipUnless(NODE, "Node.js 利用不可")
    def test_skipped_controls_share_candidate_budget(self):
        self.write_html('<main><h1>操作</h1>' + '<select aria-label="固定"><option>固定</option></select>' * 210 + '</main>')
        result = browser_check(self.source, SHELF, shot=None)
        browser = self.require_browser({"browser": result})
        self.assertEqual(browser["checks"]["interaction"], "incomplete")
        self.assertEqual(browser["interaction"], {
            "status": "incomplete", "candidates": 210, "attempted": 200,
            "performed": 0, "skipped": 200, "omitted": 10,
        })

    @unittest.skipUnless(NODE, "Node.js 利用不可")
    def test_large_dom_includes_open_shadow_tree_in_budget(self):
        self.write_html("""<main><h1>DOM</h1><div id="host"></div></main>
<script>
const host = document.getElementById('host').attachShadow({mode: 'open'});
host.innerHTML = '<i></i>'.repeat(20000);
</script>""")
        result = browser_check(self.source, SHELF, shot=None)
        browser = self.require_browser({"browser": result})
        self.assertEqual(browser["checks"]["DOM"], "incomplete")
        self.assertEqual(browser["checks"]["interaction"], "not_run")
        self.assertNotIn("axe_violations", browser)

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_axe_counts_nodes_by_rule_and_sets_exit_code(self):
        page = HTML.format("<main><h1>コントラスト</h1><p>一つ目</p><p>二つ目</p></main>")
        style = "<style>p { color: #aaa; background-color: #fff; }</style>"
        self.source.write_text(page.replace("</head>", style + "</head>"), encoding="utf-8")
        result = self.cli_json("--detail")
        browser = self.require_browser(result)
        if not (SHELF / "pw" / "node_modules" / "axe-core").is_dir():
            self.skipTest("axe-core 利用不可")
        self.assertEqual(browser["axe_violations"], 2)
        self.assertEqual(browser["interaction_errors"], 0)
        self.assertEqual(result["detail"], {"axe color-contrast": {"count": 2, "lines": []}})
        self.assertEqual(result["exit_code"], 1)
        process = self.cli("--detail")
        self.assertIn("axe 違反 2件", process.stdout)
        self.assertIn("axe color-contrast ×2", process.stdout)

    @unittest.skipUnless(NODE and (SHELF / "pw" / "node_modules" / "playwright").is_dir(),
                         "Playwright 利用不可")
    def test_missing_axe_keeps_click_check(self):
        self.write_html('<button type="button" onclick="console.error(\'操作\')">操作</button>')
        shelf = self.folder / "tools"
        modules = shelf / "pw" / "node_modules"
        modules.mkdir(parents=True)
        (modules / "playwright").symlink_to(SHELF / "pw" / "node_modules" / "playwright")
        (shelf / "pw" / "browsers").symlink_to(SHELF / "pw" / "browsers")
        result = browser_check(self.source, shelf, shot=None)
        browser = self.require_browser({"browser": result})
        self.assertEqual(browser["interaction_errors"], 1)
        self.assertNotIn("axe_violations", browser)

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_static_only_warning_without_node(self):
        self.source.write_text(HTML.format("<p>警告</p>").replace(' lang="ja"', ''), encoding="utf-8")
        (self.folder / "python3").symlink_to(sys.executable)
        (self.folder / "html-check").symlink_to(HTML_CHECK)
        env = {**os.environ, "PATH": str(self.folder)}
        process = self.cli(env=env)
        self.assertEqual(process.returncode, 1, process.stdout)
        self.assertIn("Playwright 利用不可", process.stdout)
        result = self.cli_json(env=env)
        self.assertEqual(result["browser"], {"status": "unavailable"})
        self.assertEqual(result["html_check"]["top_warnings"], {"missing-lang": 1})
        self.assertNotIn("html_validate_errors", result["html_check"])
        self.assertNotIn("stylelint_errors", result["html_check"])
        self.assertNotIn("eslint_errors", result["html_check"])
        detailed = self.cli_json("--detail", env=env)
        self.assertEqual(detailed.pop("detail"), {
            "html-check missing-lang": {"count": 1, "lines": [2]},
        })
        self.assertEqual(detailed, result)
        details = self.cli("--detail", env=env)
        self.assertEqual(details.returncode, process.returncode)
        self.assertIn("主な原因 html-check missing-lang ×1（2行）", process.stdout)
        self.assertIn("html-check missing-lang ×1（2行）\n", details.stdout)
        self.assertEqual(result["checks"]["Playwright"], "unavailable")
        self.assertEqual(result["checks"]["interaction"], "not_run")

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_small_tap_targets_and_exceptions(self):
        self.write_html("""
<main><h1>操作</h1>
<button type="button" style="width:43px;height:44px" aria-label="小さい">
  <span aria-hidden="true">×</span>
</button>
<button type="button" style="width:44px;height:44px" aria-label="確保済み">○</button>
<button type="button" disabled style="width:20px;height:20px">×</button>
<button type="button" hidden>非表示</button>
<label style="display:block;width:80px;height:44px"><input type="checkbox"> 設定</label>
<p>文中の <a href="#end">リンク</a> です。</p>
<a href="#end" style="display:block;width:50px;height:20px">次へ</a>
<button type="button" style="position:fixed;left:-50px;width:20px;height:20px">×</button>
<span id="end" style="display:inline-block;width:10px;height:10px">★</span>
</main>""")
        result = self.cli_json("--detail")
        browser = self.require_browser(result)
        self.assertEqual(browser["untappable_controls"], 1)
        self.assertEqual(browser["small_tap_targets"], 2)
        self.assertEqual(browser["small_tap_target_details"], [
            {"index": 1, "tag": "button", "width": 43, "height": 44},
            {"index": 7, "tag": "a", "width": 50, "height": 20},
        ])
        self.assertEqual(result["exit_code"], 1)

    @unittest.skipUnless(HTML_CHECK and (shutil.which("magick") or shutil.which("convert")),
                         "HTML / 画像検査ツール利用不可")
    def test_batch_capture_deduplication_and_changed_region(self):
        button_style = "appearance:none;background:white;color:black;border:0;outline:none"
        body = """<main><h1>画像確認</h1>
<div id="patch" style="width:20px;height:10px;background:red"></div>
<button id="paint" type="button" style="STYLE" onclick="document.getElementById('patch').style.background='COLOR';this.blur()">更新</button>
<button id="same" type="button" style="STYLE" onclick="document.getElementById('patch').style.background='red';this.blur()">同じ</button>
</main>""".replace("STYLE", button_style)
        self.write_html(body.replace("COLOR", "red"))
        old, new = self.folder / "old", self.folder / "new"
        captures = ("--capture", "paint=#paint", "--capture", "again=#paint", "--capture", "same=#same")
        baseline = self.cli_json("--shots", str(old), *captures)
        self.require_browser(baseline)
        self.assertEqual(baseline["visual"]["status"], "ok")
        self.assertNotIn("baseline_only", baseline["visual"])
        self.assertEqual(sorted(p.name for p in old.iterdir()), ["initial.png", "shots.json"])
        self.assertEqual(baseline["visual"]["shots"][1]["duplicate_of"], "initial")

        self.write_html(body.replace("COLOR", "blue"))
        result = self.cli_json("--shots", str(new), "--baseline", str(old), *captures,
                               "--capture", "absent=#absent")
        self.assertEqual(result["exit_code"], 2)
        shots = json.loads((new / "shots.json").read_bytes())["shots"]
        initial, changed, again, same, absent = shots
        self.assertEqual((initial["status"], same["status"], absent["status"]),
                         ("unchanged", "unchanged", "failed"))
        self.assertEqual((initial["review"], same["review"]), ([], []))
        self.assertEqual(changed["status"], "changed")
        self.assertEqual(changed["box"][2:], [40, 20])
        self.assertEqual(again["duplicate_of"], "paint")
        self.assertEqual(again["review"], changed["review"])
        for name in changed["review"]:
            self.assertEqual(struct.unpack(">II", (new / name).read_bytes()[16:24]), (40, 20))

        focused = self.folder / "focused"
        focused_result = self.cli_json("--shots", str(focused), "--baseline", str(old), *captures,
                                       "--capture", "absent=#absent", "--focus-images")
        self.assertEqual(focused_result["exit_code"], 2)
        manifest = json.loads((focused / "shots.json").read_bytes())
        self.assertNotIn("review_images", result["visual"])
        self.assertEqual(manifest["review_images"], focused_result["visual"]["review_images"])
        self.assertEqual([(item["label"], item["kind"], item["image"]) for item in manifest["review_images"]], [
            ("initial", "initial", "initial.png"),
            ("paint", "changed", "paint.before.png"),
            ("paint", "changed", "paint.after.png"),
            ("absent", "failed", "absent.failure.png"),
        ])
        self.assertNotIn("image", manifest["shots"][-1])
        self.assertEqual(manifest["shots"][-1]["failure_image"], "absent.failure.png")
        self.assertEqual(struct.unpack(">II", (focused / "absent.failure.png").read_bytes()[16:24]), (828, 1588))
        for item in shots:
            if "image" in item:
                name = item["image"]
                self.assertEqual((focused / name).read_bytes(), (new / name).read_bytes())

    @unittest.skipUnless(HTML_CHECK and (shutil.which("magick") or shutil.which("convert")),
                         "HTML / 画像検査ツール利用不可")
    def test_capture_selectors_over_single_argument_limit(self):
        self.write_html('<main><h1>撮影</h1><button id="paint" type="button">更新</button></main>')
        output = self.folder / "long-selectors"
        selector = '#paint:not([data-unused="' + 'x' * 16500 + '"])'
        captures = [part for index in range(8) for part in ("--capture", f"state{index}={selector}")]
        result = self.cli_json("--shots", str(output), *captures)
        self.require_browser(result)
        self.assertEqual(result["visual"]["status"], "ok", result)
        self.assertEqual(len(result["visual"]["shots"]), 9)
        self.assertIn("initial.png", {item.name for item in output.iterdir()})
        self.assertEqual(list(self.folder.glob(".check-work-*")), [])

    @unittest.skipUnless(HTML_CHECK and (shutil.which("magick") or shutil.which("convert")),
                         "HTML / 画像検査ツール利用不可")
    def test_oversized_baseline_does_not_publish_partial_images(self):
        self.write_html("<main><h1>撮影</h1><p>比較</p></main>")
        baseline, output = self.folder / "baseline", self.folder / "output"
        baseline.mkdir()
        (baseline / "shots.json").write_text(json.dumps({
            "version": 1, "shots": [{"label": "initial", "image": "initial.png"}],
        }), encoding="utf-8")
        with (baseline / "initial.png").open("wb") as png:
            png.truncate(check_work.PNG_BYTES + 1)
        result = self.assert_incomplete("--shots", str(output), "--baseline", str(baseline))
        self.require_browser(result)
        self.assertEqual(result["visual"]["status"], "incomplete")
        self.assertFalse(output.exists())
        self.assertEqual(list(self.folder.glob(".check-work-*")), [])

    def test_oversized_input_is_incomplete(self):
        with self.source.open("wb") as source:
            source.truncate(check_work.INPUT_BYTES + 1)
        result = self.assert_incomplete()
        self.assertNotIn("browser", result)
        self.assertIn("入力が容量上限", result["reason"])

    def test_subprocess_report_budget(self):
        with patch.object(check_work, "REPORT_BYTES", 128):
            with self.assertRaises(check_work.CheckIncomplete):
                check_work.run_tool([sys.executable, "-c", "print('x' * 256)"], "fixture")
            report = self.folder / "report.json"
            report.write_text(json.dumps(["x" * 256]), encoding="utf-8")
            with self.assertRaises(check_work.CheckIncomplete):
                check_work.run_json([sys.executable, "-c", "pass"], "fixture", output_path=report)
        with self.assertRaises(check_work.CheckIncomplete):
            check_work.run_tool([sys.executable, "-c", "import time; time.sleep(10)"], "fixture",
                                timeout=0.1, browser_process=True)

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_large_browser_diagnostic_keeps_counts_in_both_outputs(self):
        self.write_html("""<main><h1>診断</h1><script>
console.error('fixture-discarded ' + 'x'.repeat(9000));
console.error('fixture-visible');
</script></main>""")
        result = self.assert_incomplete()
        self.assertEqual(self.require_browser(result)["console_errors"], 2)
        self.assertEqual(result["checks"]["diagnostics"], "incomplete")
        detailed = self.cli_json("--detail")
        self.assertIn("コンソールエラー （長いメッセージのため非表示）", detailed["detail"])
        self.assertIn("コンソールエラー fixture-visible", detailed["detail"])
        self.assertNotIn("fixture-discarded", json.dumps(detailed))

    def test_detail_budget_preserves_counts_and_compact_summary(self):
        with patch.object(check_work, "DETAIL_LINES", 3):
            for detailed in (False, True):
                with self.subTest(detailed=detailed):
                    detail = check_work.Findings(detailed)
                    for line in (10, 9, 4, 2, 3):
                        check_work.add_finding(detail, "検出", line)
                    output = StringIO()
                    with redirect_stdout(output):
                        exit_code = check_work.finish({"exit_code": 1}, detail, False, detailed)
                    self.assertEqual(detail["検出"]["count"], 5)
                    if detailed:
                        self.assertEqual(exit_code, 2)
                        self.assertIn("判定 検査未完了", output.getvalue())
                    else:
                        self.assertEqual(exit_code, 1)
                        self.assertIn("検出 ×5（2、3、4行）", output.getvalue())

    def test_lint_report_uses_fixed_globs_and_stylelint_file(self):
        executable = self.folder / "lint"
        executable.write_text(f"#!{sys.executable}\n" + dedent('''\
            import json
            from pathlib import Path
            import sys

            args = sys.argv[1:]
            output = Path(args[args.index("--output-file") + 1])
            stylelint = output.name == "stylelint-report.json"
            if args[-1] != ("inline-*.css" if stylelint else "inline-*.{js,mjs}"):
                sys.exit(3)
            files = sorted(Path.cwd().glob("inline-*.css" if stylelint else "inline-*.?js"))
            if not stylelint:
                files += sorted(Path.cwd().glob("inline-*.js"))
            if len(files) != 2:
                sys.exit(3)
            report = [{"source": str(path), "warnings": [
                {"severity": "error", "rule": "fixture", "line": 1},
            ]} if stylelint else {"filePath": str(path), "messages": [
                {"severity": 2, "ruleId": "fixture", "line": 1},
            ]} for path in files]
            output.write_text(json.dumps(report), encoding="utf-8")
            print("この標準エラーは JSON ではありません", file=sys.stderr)
            sys.exit(2 if stylelint else 1)
            '''), encoding="utf-8")
        executable.chmod(0o700)
        shelf = self.folder / "shelf"
        bins = shelf / "pw" / "node_modules" / ".bin"
        bins.mkdir(parents=True)
        for name in ("stylelint", "eslint"):
            (bins / name).symlink_to(executable)
        self.write_html("<p>検査</p>")
        sources = [check_work.InlineSource("", 12), check_work.InlineSource("", 27, module=True)]
        detail, checks = {}, {}
        with patch.object(check_work.shutil, "which", side_effect=lambda path: path if path == "node" or Path(path).exists() else None):
            self.assertEqual(check_work.optional_lint_counts(self.source, sources, shelf, detail, checks),
                             {"stylelint_errors": 2})
            self.assertEqual(check_work.eslint_count(sources, shelf, detail, checks),
                             {"eslint_errors": 2, "eslint_warnings": 0})
        self.assertEqual(checks, {"html-validate": "unavailable", "stylelint": "ok", "eslint": "ok"})
        for name in ("stylelint", "eslint"):
            self.assertEqual(sorted(detail[f"{name} fixture"]["lines"]), [12, 27])

    @unittest.skipUnless(HTML_CHECK and HTML_VALIDATE, "HTML 検査ツール利用不可")
    def test_duplicate_id(self):
        self.write_html('<p id="same">一</p><p id="same">二</p>')
        result = self.cli_json("--detail")
        self.assertEqual(result["html_check"]["html_validate_errors"], 1)
        self.assertEqual(result["detail"]["html-validate no-dup-id"], {"count": 1, "lines": [8]})
        self.assertEqual(result["exit_code"], 1)

    @unittest.skipUnless(HTML_CHECK and HTML_VALIDATE, "HTML 検査ツール利用不可")
    def test_html_validate_large_json_output(self):
        # html-validate の JSON は診断に加えて 64 KiB 超のソースを含む。
        padding = f"<p>{'x' * 80}</p>\n" * 1024
        self.write_html(padding + '<p id="same">一</p><p id="same">二</p>')
        result = self.cli_json("--detail")
        self.assertEqual(result["checks"]["html-validate"], "ok")
        self.assertEqual(result["html_check"]["html_validate_errors"], 1)
        self.assertEqual(result["detail"]["html-validate no-dup-id"], {"count": 1, "lines": [1032]})
        self.assertEqual(result["exit_code"], 1)

    @unittest.skipUnless(HTML_CHECK and STYLELINT, "CSS 検査ツール利用不可")
    def test_css_typo_and_missing_unit(self):
        for css, rule in (
            ("p { colr: red; }", "property-no-unknown"),
            ("p { width: 280; }", "declaration-property-value-no-unknown"),
            ("p { color: red; color: blue; }", "declaration-block-no-duplicate-properties"),
        ):
            with self.subTest(css=css):
                page = HTML.format("<p>CSS</p>").replace("</head>", f"<style>\n{css}\n</style></head>")
                self.source.write_text(page, encoding="utf-8")
                result = self.cli_json("--detail")
                self.assertEqual(result["html_check"]["stylelint_errors"], 1)
                self.assertEqual(result["detail"][f"stylelint {rule}"], {"count": 1, "lines": [8]})
                self.assertEqual(result["exit_code"], 1)

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_eval_warning_without_node(self):
        self.write_html("""
<script>
function calculate(input) { return eval /* comment */ (input); }
// eval(input);
const text = "eval(input)";
</script>
""")
        (self.folder / "python3").symlink_to(sys.executable)
        (self.folder / "html-check").symlink_to(HTML_CHECK)
        result = self.cli_json("--detail", env={**os.environ, "PATH": str(self.folder)})
        self.assertEqual(result["html_check"]["js_static_warnings"], 1)
        self.assertEqual(result["detail"]["JS 静的警告 eval"], {"count": 1, "lines": [10]})
        self.assertEqual(result["exit_code"], 1)

    def test_canvas_fill_text_style_scope_and_distance(self):
        cases = (
            ("same receiver with ASI and bracket notation", """
                function draw() {
                    this.ctx['fillStyle'] = '#fff'
                    this.ctx.font = '20px serif'
                    this.ctx.fillText('one', 0, 0);
                    this.ctx["fillText"]('two', 0, 20);
                }
            """, []),
            ("another receiver, comparison, and text in comments and strings", """
                let sample = "ctx.fillText('not a call')";
                let template = `ctx.fillStyle = 'not an assignment'`;
                // ctx.fillStyle = '#fff';
                other.fillStyle = '#fff';
                ctx.fillStyle === '#fff';
                ctx['fillText']('missing', 0, 0);
            """, [6]),
            ("inherit into nested blocks only", """
                ctx.fillStyle = '#fff';
                if (ready) { { ctx.fillText('inherited', 0, 0); } ctx.restore(); }
                ctx.fillText('outer', 0, 0);
                if (ready) { other.fillStyle = '#fff'; }
                other.fillText('missing', 0, 0);
            """, [5]),
            ("nested and sibling functions", """
                function first() {
                    ctx.fillStyle = '#fff';
                    const draw = () => ctx.fillText('arrow', 0, 0);
                    function nested() { ctx.fillText('nested', 0, 0); }
                }
                function second() { ctx.fillText('sibling', 0, 0); }
            """, [3, 4, 6]),
            ("conditional and background fills", """
                if (flash) { ctx.fillStyle = '#fff'; }
                ctx.fillStyle = gradient; ctx.fillRect(0, 0, 20, 20);
                if (flash)
                    ctx.fillStyle = '#fff';
                ctx.fillText('missing', 0, 0);
                ctx.fillStyle = '#fff'; ctx.restore(); ctx.fillText('restored', 0, 0);
                ctx.fillStyle = '#fff'; other.fillRect(0, 0, 20, 20); ctx.fillText('ok', 0, 0);
            """, [5, 6]),
            ("five lines is close, six is distant", """
                ctx.fillStyle = '#fff';
                // 2
                // 3
                // 4
                // 5
                ctx.fillText('near', 0, 0);
                ctx.fillText('distant', 0, 0);
            """, [7]),
        )
        for name, script, lines in cases:
            with self.subTest(name=name):
                inline = InlineContent()
                inline.feed("<script>" + dedent(script).strip() + "</script>")
                detail = {}
                self.assertEqual(js_warning_count(inline.scripts, detail), len(lines))
                if lines:
                    self.assertEqual(detail[CANVAS_TEXT_WARNING], {
                        "count": len(lines), "lines": lines,
                    })

    def test_canvas_fill_text_in_original_html(self):
        source = CLI.with_name("upload-ad516ddb.html")
        if not source.is_file():
            self.skipTest("元の HTML フィクスチャが作業ディレクトリにありません")
        inline = InlineContent()
        inline.feed(source.read_text(encoding="utf-8"))
        detail = {}
        js_warning_count(inline.scripts, detail)
        self.assertEqual(detail[CANVAS_TEXT_WARNING], {"count": 2, "lines": [173, 175]})

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_canvas_fill_text_cli_without_node(self):
        self.write_html("""<canvas id="cv"></canvas>
<script>
const ctx = document.getElementById('cv').getContext('2d');
ctx.fillText('猫', 0, 10);
ctx.fillStyle = '#fff'; ctx.fillText('指定済み', 0, 20);
</script>""")
        (self.folder / "python3").symlink_to(sys.executable)
        (self.folder / "html-check").symlink_to(HTML_CHECK)
        env = {**os.environ, "PATH": str(self.folder)}
        normal = self.cli(env=env)
        self.assertEqual(normal.returncode, 1, normal.stdout)
        self.assertIn(f"{CANVAS_TEXT_WARNING} ×1（11行）", normal.stdout)
        for options in ((), ("--detail",)):
            with self.subTest(options=options):
                result = self.cli_json(*options, env=env)
                expected = {"count": 1, "lines": [11]}
                self.assertEqual(result["html_check"]["js_static_warnings"], 1)
                self.assertEqual(result["js_canvas_fill_text"], expected)
                self.assertEqual(result["exit_code"], 1)
                if options:
                    self.assertEqual(result["detail"][CANVAS_TEXT_WARNING], expected)

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_document_write_and_secret_warnings_without_node(self):
        self.write_html("""
<script>
document /* comment */ . write ('文面');
const ACCESS_TOKEN = 'fixture-value-one';
let DB_PASSWORD = "fixture-value-two"
DB_PASSWORD = 'fixture-value-three';
const service_api_key = 'fixture-value-four';
const APP_SECRET = 'fixture-value-five';
const text = "document.write() and TOKEN = 'ignored'";
// document.write('ignored'); TOKEN = 'ignored';
void (ACCESS_TOKEN === 'ignored');
const REMOTE_TOKEN = text;
const COMPOSITE_SECRET = 'prefix' + text;
</script>
""")
        (self.folder / "python3").symlink_to(sys.executable)
        (self.folder / "html-check").symlink_to(HTML_CHECK)
        env = {**os.environ, "PATH": str(self.folder)}
        for options in ((), ("--json",)):
            with self.subTest(options=options):
                process = self.cli("--detail", *options, env=env)
                self.assertEqual(process.returncode, 1)
                self.assertNotIn("fixture-value-", process.stdout)
                if options:
                    result = json.loads(process.stdout)
                    self.assertEqual(result["html_check"]["js_static_warnings"], 6)
                    self.assertEqual(result["detail"]["JS 静的警告 document.write"], {
                        "count": 1, "lines": [10],
                    })
                    self.assertEqual(result["detail"]["JS 静的警告 秘密らしい文字列の代入"], {
                        "count": 5, "lines": [11, 12, 13, 14, 15],
                    })

    def test_secret_pattern_variants_and_line_numbers(self):
        stripe_suffix = "A1" * 12
        stripe_live = "sk_live_" + stripe_suffix
        stripe_test = "sk_test_" + stripe_suffix
        github = "ghp_" + "A1" * 18
        github_fine_grained = "github_pat_" + "Ab1_" * 20
        aws = "AKIA" + "A1" * 8
        slack_tokens = ["xox" + kind + "-12345678901-ABCD" for kind in "bp"]
        slack_webhook = "https://hooks" + ".slack.com/services/T123/B123/" + "A1" * 12
        discord_webhook = "https://discord" + ".com/api/webhooks/123456789/" + "Aa_-" * 12
        html = "\n".join((
            f'<script>const samples = ["{stripe_live}", "{stripe_test}"];',
            f'const other = "{github} {github_fine_grained} {aws}";</script>',
            f'<!-- {" ".join(slack_tokens)} -->',
            '<pre>-----BEGIN ENCRYPTED ' + 'PRIVATE KEY-----',
            '-----END ENCRYPTED ' + 'PRIVATE KEY-----</pre>',
            f'<button data-hook="{slack_webhook}">確認</button>',
            f'<script type="application/json">{{"url":"{discord_webhook}"}}</script>',
            f'<!-- prefix_{stripe_live} {aws}1 sk_test_short ghp_short github_pat_short xoxb-example -->',
            '<p>https://hooks' + '.slack.com.example.invalid/services/T1/B1/demo</p>',
            '<p>https://discord.com/api/webhooks</p>',
        ))
        group, _ = scan_secret_patterns(html)
        self.assertEqual(group, {
            "count": 10, "lines": [1, 1, 2, 2, 2, 3, 3, 4, 6, 7],
        })

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_secret_pattern_cli_without_node(self):
        value = "AKIA" + "B2" * 8
        self.write_html(f'\n<button\n  onclick="void \'{value}\'">確認</button>')
        self.source.write_bytes(self.source.read_bytes().replace(b"\n", b"\r\n"))
        original = self.source.read_bytes()
        (self.folder / "python3").symlink_to(sys.executable)
        (self.folder / "html-check").symlink_to(HTML_CHECK)
        env = {**os.environ, "PATH": str(self.folder)}
        for options in ((), ("--detail",), ("--json",), ("--json", "--detail")):
            with self.subTest(options=options):
                process = self.cli(*options, env=env)
                self.assertEqual(process.returncode, 1, process.stdout)
                self.assertNotIn(value, process.stdout)
                if "--json" in options:
                    result = json.loads(process.stdout)
                    group = {"count": 1, "lines": [10]}
                    self.assertEqual(result["js_secret_patterns"], group)
                    self.assertEqual(result["html_check"]["js_static_warnings"], 1)
                    if "--detail" in options:
                        self.assertEqual(result["detail"][SECRET_PATTERN_WARNING], group)
                else:
                    self.assertIn(f"{SECRET_PATTERN_WARNING} ×1（10行）", process.stdout)
        self.assertEqual(self.source.read_bytes(), original)

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_secret_pattern_in_browser_diagnostic_is_hidden(self):
        suffix = "Fixture1" * 4
        prefix = "sk_" + "test_"
        known_value = "AKIA" + "C3" * 8
        self.write_html(f"""<script>
console.error('診断 ' + '{prefix}' + '{suffix}');
console.error('before' + '{known_value}' + 'after');
</script>""")
        result = self.cli_json("--detail")
        browser = self.require_browser(result)
        self.assertEqual(browser["console_errors"], 2)
        self.assertEqual(result["js_secret_patterns"], {"count": 1, "lines": [10]})
        self.assertEqual(result["detail"]["コンソールエラー （シークレット形式を含むため非表示）"], {
            "count": 2, "lines": [9, 10],
        })
        self.assertNotIn(prefix, json.dumps(result))
        self.assertNotIn(suffix, json.dumps(result))
        self.assertNotIn(known_value, json.dumps(result))

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_dynamic_inner_html_and_blank_links(self):
        self.write_html("""
<a href="#one" target="_blank" rel="noreferrer">一</a>
<a href="#two" target="_BLANK" rel="external NOOPENER">二</a>
<script type="application/json">{"text":"eval(input)"}</script>
<script>
function display(element, input) {
    element.innerHTML = "prefix " +
        input;
    element["innerHTML"] = `value ${input}`;
    element.innerHTML = "fixed"
    element.innerHTML = `still fixed`;
    return element.innerHTML === input;
}
</script>
""")
        result = self.cli_json("--detail")
        self.assertEqual(result["html_check"]["js_static_warnings"], 3)
        self.assertEqual(result["detail"]["JS 静的警告 target=_blank"], {"count": 1, "lines": [9]})
        self.assertEqual(result["detail"]["JS 静的警告 innerHTML"], {"count": 2, "lines": [14, 16]})

    @unittest.skipUnless(HTML_CHECK and ESLINT, "ESLint 検査ツール利用不可")
    def test_eslint_inline_scripts_and_html_lines(self):
        self.write_html("""<script
 type="text/javascript">let assigned = false;
if (assigned = document.hidden) document.title = "予約";
</script>
<script type="module">
export const rates = { single: 8000, single: 9500 };
void missingName;
window.addEventListener("load", () => {});
</script>
<script src="data:text/javascript,">void ignoredExternalBody;</script>
<script type="application/json">{"double": 1, "double": 2}</script>
<button type="button" onclick="void ignoredHandler">予約</button>""")
        original = self.source.read_bytes()
        result = self.cli_json("--detail")
        self.assertEqual(result["html_check"]["eslint_errors"], 3)
        self.assertEqual({
            key: value for key, value in result["detail"].items()
            if key.startswith("eslint ") and key != "eslint no-unused-vars"
        }, {
            "eslint no-cond-assign": {"count": 1, "lines": [10]},
            "eslint no-dupe-keys": {"count": 1, "lines": [13]},
            "eslint no-undef": {"count": 1, "lines": [14]},
        })
        process = self.cli("--detail")
        self.assertEqual(process.returncode, 1)
        self.assertIn("eslint エラー 3件", process.stdout)
        self.assertIn("eslint no-dupe-keys ×1（13行）", process.stdout)
        self.assertEqual(self.source.read_bytes(), original)

    @unittest.skipUnless(HTML_CHECK and ESLINT, "ESLint 検査ツール利用不可")
    def test_vendor_scripts_exclude_only_marked_eslint_and_canvas_findings(self):
        marked = """<main><h1>検査</h1><canvas></canvas></main>
<script data-check-work-vendor>void (0 === NaN);</script><script
  type="module" data-check-work-vendor>
var ctx = document.querySelector('canvas').getContext('2d');
ctx.fillText('vendor', 0, 10);
</script>"""
        self.write_html(marked)
        result = self.cli_json()
        self.require_browser(result)
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(result["vendor_scripts"], {"count": 2, "lines": [9, 9]})
        for key in ("eslint_errors", "eslint_warnings", "js_static_warnings"):
            self.assertEqual(result["html_check"][key], 0)

        self.write_html(marked + """
<script>
/* eslint-disable use-isnan */
void (0 === NaN);
const ctx = document.querySelector('canvas').getContext('2d');
ctx.fillText('app', 0, 10);
</script>""")
        result = self.cli_json("--detail")
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["html_check"]["eslint_errors"], 1)
        self.assertEqual(result["detail"]["eslint use-isnan"], {"count": 1, "lines": [16]})
        self.assertEqual(result["js_canvas_fill_text"], {"count": 1, "lines": [18]})
        process = self.cli()
        self.assertIn("ベンダー script 除外（ESLint・Canvas fillText） ×2（9、9行）", process.stdout)

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_vendor_scripts_still_checked_for_secrets_and_runtime_errors(self):
        value = "AKIA" + "B2" * 8
        self.write_html(f"""<script data-check-work-vendor>
const API_KEY = '{value}';
throw new Error('vendor runtime fixture');
</script>""")
        process = self.cli("--json", "--detail")
        self.assertEqual(process.returncode, 1)
        self.assertNotIn(value, process.stdout)
        result = json.loads(process.stdout)
        self.assertEqual(result["vendor_scripts"], {"count": 1, "lines": [8]})
        self.assertEqual(result["js_secret_patterns"], {"count": 1, "lines": [9]})
        self.assertEqual(result["detail"]["JS 静的警告 秘密らしい文字列の代入"], {
            "count": 1, "lines": [9],
        })
        self.assertEqual(self.require_browser(result)["page_errors"], 1)

    @unittest.skipUnless(HTML_CHECK, "html-check 利用不可")
    def test_vendor_scripts_still_count_towards_js_token_budget(self):
        self.write_html("<script data-check-work-vendor>void 0;</script>")
        output = StringIO()
        with patch.object(check_work, "JS_TOKENS", 1), redirect_stdout(output):
            self.assertEqual(check_work.main([str(self.source)]), 2)
        self.assertIn("判定 検査未完了", output.getvalue())
        self.assertIn("ベンダー script 除外（ESLint・Canvas fillText） ×1（8行）", output.getvalue())

    @unittest.skipUnless(HTML_CHECK and ESLINT, "ESLint 検査ツール利用不可")
    def test_eslint_alone_sets_exit_code(self):
        self.write_html("<script>void (0 === NaN);</script>")
        result = self.cli_json("--detail")
        static = result["html_check"]
        self.assertEqual(static["eslint_errors"], 1)
        for key in ("errors", "warnings", "html_validate_errors", "stylelint_errors",
                    "js_static_warnings"):
            self.assertEqual(static.get(key, 0), 0, key)
        for key in ("overflow_px", "console_errors", "page_errors"):
            self.assertEqual(result["browser"].get(key, 0), 0, key)
        self.assertEqual(result["detail"]["eslint use-isnan"], {"count": 1, "lines": [8]})
        self.assertEqual(result["exit_code"], 1)

    @unittest.skipUnless(HTML_CHECK and ESLINT, "ESLint 検査ツール利用不可")
    def test_eslint_unused_variable_is_reported_as_warning(self):
        self.write_html("<script>const unused = 1;</script>")
        result = self.cli_json("--detail")
        self.assertEqual(result["html_check"]["eslint_errors"], 0)
        self.assertEqual(result["html_check"]["eslint_warnings"], 1)
        self.assertEqual(result["detail"]["eslint no-unused-vars"], {"count": 1, "lines": [8]})
        self.assertEqual(result["exit_code"], 1)

    @unittest.skipUnless(HTML_CHECK and ESLINT, "ESLint 検査ツール利用不可")
    def test_eslint_additional_rules(self):
        self.write_html("""<script>
var current = document.hidden;
current = current;
void [1, , 3];
if (current) {}
else if (current) console.log(current);
</script>""")
        result = self.cli_json("--detail")
        self.assertEqual(result["html_check"]["eslint_errors"], 4)
        self.assertEqual(result["html_check"]["eslint_warnings"], 1)
        self.assertEqual(result["exit_code"], 1)
        for line, rule in enumerate(
            ("no-var", "no-self-assign", "no-sparse-arrays", "no-empty", "no-dupe-else-if"), 9
        ):
            self.assertEqual(result["detail"][f"eslint {rule}"], {"count": 1, "lines": [line]})

    def test_detail_text_limit(self):
        for count in (30, 32):
            with self.subTest(count=count):
                detail = {
                    f"ページエラー 診断 {index}": {"count": 4, "lines": [2, 3, 5, 7]}
                    for index in range(count)
                }
                output = StringIO()
                with redirect_stdout(output):
                    emit({"exit_code": 1, "detail": detail}, as_json=False)
                summary, *lines = output.getvalue().splitlines()
                self.assertEqual(summary, "判定 問題あり")
                self.assertEqual(len(lines), 30)
                self.assertEqual(lines[0], "ページエラー 診断 0 ×4（2、3、5行）")
                expected_last = "ページエラー 診断 29 ×4（2、3、5行）" if count == 30 else "…他3種類"
                self.assertEqual(lines[-1], expected_last)

    def test_missing_input_and_unsafe_screenshot_path(self):
        self.assertEqual(self.cli_json()["exit_code"], 2)
        detailed = self.cli_json("--detail")
        self.assertEqual(detailed["exit_code"], 2)
        self.assertEqual(detailed["detail"], {})
        self.write_html("<p>保存</p>")
        original = self.source.read_bytes()
        alias = self.folder / "alias.png"
        alias.hardlink_to(self.source)
        result = self.cli_json("--shot", str(alias))
        self.assertEqual(result["exit_code"], 2)
        self.assertIn("対象 HTML", result["reason"])
        self.assertEqual(self.source.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
