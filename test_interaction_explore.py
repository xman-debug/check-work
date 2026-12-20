import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import check_work


CLI = Path(__file__).resolve().with_name("check_work.py")
HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Interaction fixture</title>
<style>
button, input, select, summary, [role="tab"], [contenteditable] { min-height: 44px; }
canvas { width: 260px; height: 150px; touch-action: none; display: block; }
</style>
</head>
<body><main><h1>Interaction fixture</h1>BODY</main>SCRIPT</body>
</html>
"""


class InteractionExplorationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.page = self.directory / "fixture.html"
        self.record = self.directory / "record.json"

    def write(self, body, script):
        self.page.write_text(HTML.replace("BODY", body).replace(
            "SCRIPT", f"<script>{script}</script>" if script else "",
        ), encoding="utf-8")

    def check(self, *flags):
        process = subprocess.run([sys.executable, "-B", str(CLI), str(self.page), *flags, "--json"],
                                 capture_output=True, text=True, timeout=105)
        self.assertEqual(process.stderr, "")
        result = json.loads(process.stdout)
        if result.get("browser", {}).get("status") == "unavailable":
            self.skipTest("Playwright 利用不可")
        self.assertEqual(result.get("browser", {}).get("status"), "ok", result)
        self.assertEqual(process.returncode, result["exit_code"])
        return result

    def test_anchor_resolution(self):
        parser = check_work.InlineContent(check_links=True)
        parser.feed("""
            <nav><a href="#chapter">valid</a><a href="#%E7%AB%A0">unicode</a>
            <a href="./fixture.html#legacy">legacy</a><a href="#TOP">top</a><a href="#">empty</a>
            <a href="#missing">missing</a><a href="#missing">duplicate</a><a href="#/route">router</a>
            <a href="#:~:text=phrase">text</a><a href="#bad%DF">encoding</a><a href="#raw%DF">raw</a>
            <a href="other.html#id">external document</a></nav>
            <section id="chapter"></section><p id="章"></p><p id="raw%DF"></p><a name="legacy"></a>
            <template><p id="missing"></p><a href="#inside-template">ignored</a></template>
        """)
        report = parser.anchors("file:///test/fixture.html")
        self.assertEqual(report["counts"], {"PASS": 6, "FAIL": 2, "UNVERIFIED": 3})
        self.assertEqual(len(report["missing"]), 1)

    def test_dom_after_actions_transient_axe_anchor_and_comparison(self):
        body = """
<button type="button" id="open">Open settings</button>
<section id="settings" hidden><h2>Settings</h2><p id="result">Ready</p>
<button id="more" type="button">Advanced settings</button><p id="spacer">Example</p>
<a href="#missing">Jump to section</a></section><p id="found">Reference</p>
"""
        script = """
const settings = document.querySelector('#settings');
const result = document.querySelector('#result');
document.querySelector('#open').addEventListener('click', () => {
    settings.hidden = false;
});
document.querySelector('#more').addEventListener('click', () => {
    setTimeout(() => { result.textContent = 'NaN'; }, 25);
    setTimeout(() => { result.textContent = 'Ready'; }, 75);
    document.querySelector('#spacer').style.width = '1000px';
    const button = document.createElement('button');
    button.type = 'button';
    settings.append(button);
});
"""
        self.write(body, script)
        original = self.page.read_bytes()
        buggy = self.check("--interaction-record", str(self.record))
        self.assertEqual(self.page.read_bytes(), original)
        self.assertEqual(buggy["verdict"], "FAIL")
        self.assertGreaterEqual(buggy["exploration"]["coverage"]["dom"]["operated"], 2)
        self.assertGreaterEqual(buggy["exploration"]["coverage"]["screens"]["inspected"], 2)
        codes = {issue["code"] for issue in buggy["exploration"]["issues"]}
        self.assertTrue({"invalid-number", "overflow", "axe-button-name"} <= codes, codes)
        self.assertEqual(buggy["anchors"]["missing"][0]["target"], "missing")
        replay = self.check("--interaction-replay", str(self.record))
        self.assertGreaterEqual(replay["interaction_comparison"]["counts"]["continuing"], 4)
        self.write(body.replace('id="found"', 'id="missing"') + '<a href="#new" hidden>New broken link</a>', script.replace("'NaN'", "'Ready'").replace("'1000px'", "'100px'"))
        fixed = self.check("--interaction-replay", str(self.record))
        self.assertGreaterEqual(fixed["interaction_comparison"]["counts"]["resolved"], 3)
        self.assertGreaterEqual(fixed["interaction_comparison"]["counts"]["continuing"], 1)
        self.assertEqual(fixed["interaction_comparison"]["counts"]["new"], 1)
        self.write(body, script.replace("settings.hidden = false;", "return;"))
        unreachable = self.check("--interaction-replay", str(self.record))
        self.assertGreaterEqual(unreachable["interaction_comparison"]["counts"]["unverified"], 3)

    def test_canvas_actions_pixels_resize_and_webgl_loss(self):
        drawing = """<canvas id="drawing" width="260" height="150" role="img" aria-label="Drawing"></canvas>"""
        self.write(drawing, """
const canvas = document.querySelector('#drawing');
const draw = canvas.getContext('2d');
let color = 0;
function paint() {
    draw.fillStyle = color++ % 2 ? '#a32d68' : '#295e92';
    draw.fillRect(0, 0, canvas.width, canvas.height);
    draw.fillStyle = '#ebc975';
    draw.fillRect(60, 30, 100, 70);
}
paint();
canvas.addEventListener('pointerdown', paint);
canvas.addEventListener('touchmove', paint);
window.addEventListener('keydown', paint);
""")
        valid = self.check("--interactions")
        self.assertEqual(valid["verdict"], "PASS", valid)
        canvas = valid["exploration"]["canvas"][0]
        self.assertEqual(canvas["type"], "2d")
        self.assertEqual(len(canvas["actions"]), 5)
        self.assertGreater(canvas["changes"], 0)
        self.assertTrue(canvas["resized"] and canvas["resizeOperated"])
        self.assertEqual(valid["exploration"]["drawing_semantics"], "UNVERIFIED")

        self.write(drawing + """
<canvas id="black" width="260" height="150" role="img" aria-label="Black"></canvas>
<canvas id="white" width="260" height="150" role="img" aria-label="White"></canvas>
<canvas id="gl" width="260" height="150" role="img" aria-label="3D"></canvas>
""", """
const empty = document.querySelector('#drawing');
empty.getContext('2d');
empty.addEventListener('click', () => {
    throw new Error('drawing action fixture');
});
const black = document.querySelector('#black').getContext('2d');
black.fillRect(0, 0, 260, 150);
const white = document.querySelector('#white').getContext('2d');
white.fillStyle = '#fff';
white.fillRect(0, 0, 260, 150);
const canvas = document.querySelector('#gl');
const gl = canvas.getContext('webgl2') || canvas.getContext('webgl');
if (gl) {
    gl.clearColor(0.2, 0.4, 0.6, 1);
    gl.clear(gl.COLOR_BUFFER_BIT);
    const extension = gl.getExtension('WEBGL_lose_context');
    canvas.addEventListener('pointerdown', () => extension.loseContext(), { once: true });
}
window.addEventListener('resize', () => { empty.style.display = innerWidth < 350 ? 'none' : 'block'; });
""")
        broken = self.check("--interaction-record", str(self.record))
        self.assertEqual(broken["verdict"], "FAIL")
        codes = {issue["code"] for issue in broken["exploration"]["issues"]}
        self.assertTrue({"page-error", "canvas-black", "canvas-white", "canvas-transparent", "canvas-unchanged"} <= codes, codes)
        self.assertEqual(broken["exploration"]["coverage"]["canvas"]["observed"], 4)
        gl = next(item for item in broken["exploration"]["canvas"] if item["target"] == "#gl")
        self.assertIn(gl["type"], ("webgl", "webgl2"), broken["exploration"].get("graphics"))
        self.assertIn("webgl-context-lost", codes)
        self.assertIn("canvas-disappeared", codes)
        artifact = json.loads(self.record.read_bytes())
        self.assertTrue(any(step.get("points") and step["kind"].startswith("canvas-")
                            for path in artifact["auto"] for step in path))
        replay = self.check("--interaction-replay", str(self.record))
        self.assertGreaterEqual(replay["interaction_comparison"]["counts"]["continuing"], 4)

    def test_audio_context_and_resource_failures(self):
        self.write('<button id="audio" type="button">Play audio</button>', """
document.querySelector('#audio').addEventListener('click', async () => {
    const context = new AudioContext();
    await context.close();
    await context.resume().catch(() => {});
    const audio = new Audio('missing-audio.wav');
    audio.load();
});
""")
        result = self.check("--interactions")
        issues = result["exploration"]["issues"]
        self.assertTrue({"audio-load", "audio-resume"} <= {issue["code"] for issue in issues}, issues)
        self.assertTrue(all(issue["status"] == "WARNING" for issue in issues if issue["code"].startswith("audio-")))
        self.assertGreaterEqual(result["interaction_counts"]["WARNING"], 2)

    def test_static_canvas_warning_exits_success(self):
        self.write('<canvas id="drawing" width="260" height="150" role="img" aria-label="Drawing"></canvas>', """
const draw = document.querySelector('canvas').getContext('2d');
draw.fillStyle = '#bb789a';
draw.fillRect(0, 0, 100, 100);
""")
        result = self.check("--interactions")
        self.assertEqual((result["exit_code"], result["verdict"]), (0, "PASS WITH WARNINGS"), result)
        self.assertEqual([issue["code"] for issue in result["exploration"]["issues"]], ["canvas-unchanged"])

    def test_isolated_auto_and_replay_and_profile_reset(self):
        self.write("""
<button id="reset" type="button">Reset</button><button id="check" type="button">Check storage</button>
<button id="logout" type="button">Log out</button><input type="file" aria-label="Pick file">
<form action="other.html"><button id="submit" type="submit">Submit</button></form>
<a id="download" href="other.html" download>Download example</a><p id="state">initial</p>
""", """
const state = document.querySelector('#state');
if (localStorage.getItem('seed') !== null) throw new Error('state leaked between cases');
document.querySelector('#reset').addEventListener('click', () => {
    if (window.confirm('Reset this local state?')) {
        state.textContent = 'reset done';
        localStorage.setItem('seed', 'dry run');
    }
});
const unexpected = () => { throw new Error('protected control ran'); };
document.querySelector('#logout').addEventListener('click', unexpected);
document.querySelector('#submit').addEventListener('click', unexpected);
document.querySelector('#download').addEventListener('click', unexpected);
document.querySelector('input').addEventListener('click', unexpected);
document.querySelector('#check').addEventListener('click', () => {
    window.open('other.html');
    fetch('http://127.0.0.1:9/check-work').then(unexpected, () => {});
    fetch('other.html').then(unexpected, () => {});
    throw new Error('replay marker');
});
""")
        profile = self.directory / "profile.json"
        profile.write_text(json.dumps({
            "observe": {"state": {"text": "#state"}},
            "checks": {
                "state": [
                    {"name": "isolated reset", "steps": [{"tap": "#reset"}, {"expect": {"state": "reset done"}}]},
                    {"name": "protected download", "steps": [{"tap": "#download"}, {"expect": {"state": "initial"}}]},
                ],
                "random": None,
            },
        }), encoding="utf-8")
        result = self.check("--interaction-profile", str(profile), "--interaction-record", str(self.record))
        self.assertEqual([case["status"] for case in result["interaction_suite"]["state"]["cases"]],
                         ["PASS", "UNVERIFIED"], result)
        self.assertGreaterEqual(result["exploration"]["coverage"]["dom"]["protected"], 4)
        self.assertGreaterEqual(result["exploration"]["blocked"], 2)
        messages = [issue["actual"] for issue in result["exploration"]["issues"] if issue["code"] == "page-error"]
        self.assertEqual(messages, ["replay marker"])
        replay = self.check("--interaction-replay", str(self.record))
        messages = [issue["actual"] for issue in replay["exploration"]["issues"] if issue["code"] == "page-error"]
        self.assertEqual(messages, ["replay marker"])
        self.assertGreaterEqual(replay["exploration"]["blocked"], 2)

    def test_comparison_reason_order(self):
        a = dict(key="a", screen="1", checks=["dom"])
        b = dict(a, key="b")
        for keys in (["a", "b"], ["b", "a"]):
            old = dict(findings=[dict(id="x", check="dom", checkpoints=keys)], checkpoints=[a, b])
            for source, current, reason in (
                ([], [a], "insufficient_record"),
                ([a, b], [], "checkpoint_missing"),
                ([a, b], [dict(a, screen="2")], "screen_changed"),
                ([a, b], [dict(a, screen="2"), dict(b, checks=[])], "check_not_completed"),
                ([a, b], [dict(a, checks=[]), b], None),
            ):
                result = check_work.compare_interactions(dict(old, checkpoints=source),
                                                         dict(findings=[], checkpoints=current))
                self.assertEqual(result["counts"]["resolved"], int(reason is None))
                self.assertEqual([x["reason"] for x in result["unverified"]], [reason] if reason else [])

    def test_profile_fill_and_replay(self):
        body = '<textarea id="memo" aria-label="memo"></textarea><input id="title" value="old" aria-label="title">'
        self.write(body, "")
        profile = self.directory / "profile.json"
        value = "春の海\n月"
        secret = "ghp_" + "A" * 25
        steps = [{"fill": "#memo", "value": value}, {"expect": {"note": value}},
                 {"reload": True}, {"expect": {"note": value}}]
        profile.write_text(json.dumps({
            "observe": {"note": {"value": "#memo"}, "title": {"value": "#title"}},
            "checks": {"random": None, "persistence": [{"name": "memo", "steps": steps}],
                       "state": [{"name": "clear", "steps": [{"fill": "#title", "value": ""},
                                                             {"expect": {"title": ""}}]},
                                 {"name": "hidden", "steps": [{"fill": "#title", "value": secret},
                                                              {"expect": {"title": "other"}}]}]},
        }))
        result = self.check("--interaction-profile", profile, "--interaction-record", self.record)
        suite = result["interaction_suite"]
        self.assertEqual(suite["persistence"]["status"], "FAIL", suite)
        self.assertEqual(suite["persistence"]["cases"][0]["executed"], steps)
        self.assertEqual([x["status"] for x in suite["state"]["cases"]], ["PASS", "FAIL"])
        self.assertNotIn(secret, self.record.read_text() + json.dumps(result))
        self.write(body, """const box = document.querySelector('#memo');
box.value = localStorage.getItem('memo') || '';
box.oninput = () => localStorage.setItem('memo', box.value);""")
        replay = self.check("--interaction-replay", self.record)
        self.assertEqual(replay["checks"]["storage_persistence"], "pass", replay["interaction_suite"])
        self.assertEqual(replay["interaction_suite"]["state"]["status"], "UNVERIFIED")
        self.assertEqual(replay["interaction_comparison"]["counts"]["unverified"], 1)

    def test_fill_refuses_unsafe_or_ambiguous_fields(self):
        self.write('<input type="password" id="pwd"><input disabled id="off"><textarea readonly id="ro"></textarea>'
                   '<input data-external-action id="external"><input type="number" id="num">', "")
        profile = self.directory / "profile.json"
        cases = [{"name": target, "steps": [{"fill": target, "value": "12"}, {"expect": {"n": 4}}]}
                 for target in ("input", "#pwd", "#off", "#ro", "#external", "#num")]
        profile.write_text(json.dumps({"observe": {"n": {"count": "input"}},
                                       "checks": {"state": cases, "random": None}}))
        result = self.check("--interaction-profile", profile)
        self.assertEqual([c["status"] for c in result["interaction_suite"]["state"]["cases"]],
                         ["UNVERIFIED"] * len(cases))
