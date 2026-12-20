"use strict";

const { setTimeout: delay } = require("node:timers/promises");
const { digest, installProbe } = require("./interaction_probe.cjs");
const { seededRandom } = require("./interaction_suite.cjs");

const OBSERVE_MS = 145;
const RECHECK_MS = 120;
const MAX_DEPTH = 4;
const MAX_PATH = 12;
const MAX_STATES = 12;
const MAX_ACTIONS = 55;
const MAX_SCREENSHOTS = 36;
const CASE_MS = 5000;
const EXPLORATION_MS = 20000;
const CANVAS_ACTIONS = ["canvas-tap", "canvas-click", "canvas-drag", "canvas-swipe", "canvas-key"];
const POINTS = {
    "canvas-tap": [[0.24, 0.32]], "canvas-click": [[0.72, 0.62]],
    "canvas-drag": [[0.28, 0.65], [0.72, 0.34]], "canvas-swipe": [[0.72, 0.72], [0.3, 0.72]],
    "canvas-key": [[0.5, 0.5]], drag: [[0.5, 0.5]],
};
const AUDIO_PATH = /\.(?:mp3|wav|ogg|oga|m4a|aac|flac)(?:[?#]|$)/i;

class Unreachable extends Error {}

function routeKey(steps, stage = "screen") {
    return digest([stage, steps.map(step => [step.kind, step.target, step.waitMs])]);
}

function screenKey(frame) {
    return digest([frame.fragment, frame.panels.sort(), frame.controls.map(item => [item.target, item.fingerprint]).sort(),
        frame.canvases.filter(item => item.visible).map(item => item.target).sort(), frame.accessibility.sort()]);
}

function representatives(frame) {
    const groups = new Set();
    return frame.controls.filter(item => {
        if (item.deny || groups.has(item.group)) return false;
        groups.add(item.group);
        return true;
    });
}

function actionSignature(frame, item) {
    return JSON.stringify([item.target, item.fingerprint, item.branch ? frame.panels : []]);
}

function pixelSummary(pixels) {
    let transparent = true, black = true, white = true, uniform = true;
    const color = pixels.slice(0, 4);
    for (let index = 0; index < pixels.length; index += 4) {
        transparent &&= pixels[index + 3] < 12;
        for (let channel = 0; channel < 3; channel++) {
            black &&= pixels[index + channel] <= 12;
            white &&= pixels[index + channel] >= 243;
            uniform &&= Math.abs(pixels[index + channel] - color[channel]) <= 12;
        }
    }
    const appearance = transparent ? "transparent" : black ? "black" : white ? "white" : uniform ? "uniform" : "varied";
    return { appearance, hash: digest(pixels.map(value => value >> 3)) };
}

function screenPixels(png, canvas) {
    const [x, y, width, height] = canvas.box;
    const left = Math.max(0, x);
    const top = Math.max(0, y);
    const right = Math.min(png.width, x + width);
    const bottom = Math.min(png.height, y + height);
    if (left >= right || top >= bottom) return null;
    const pixels = [];
    for (let row = 0; row < 12; row++) {
        for (let column = 0; column < 16; column++) {
            const px = Math.floor(left + (right - left) * (column + 0.5) / 16);
            const py = Math.floor(top + (bottom - top) * (row + 0.5) / 12);
            const start = (py * png.width + px) * 4;
            pixels.push(...png.data.subarray(start, start + 4));
        }
    }
    return pixels;
}

async function graphicsEnvironment(browser) {
    let session;
    try {
        session = await browser.newBrowserCDPSession();
        const { gpu } = await session.send("SystemInfo.getInfo");
        const renderer = gpu.auxAttributes?.glRenderer || gpu.devices?.[0]?.deviceString || "";
        return {
            renderer: renderer.slice(0, 200) || null,
            software: renderer ? /swiftshader|llvmpipe|softpipe|software/i.test(renderer) : null,
            webgl: gpu.featureStatus?.webgl ?? null,
            webgl2: gpu.featureStatus?.webgl2 ?? null,
        };
    } catch {
        return { renderer: null, software: null };
    } finally {
        if (session) await session.detach().catch(() => {});
    }
}

async function pointsFor(target, fractions, viewport, requireCanvas) {
    await target.scrollIntoViewIfNeeded({ timeout: 600 });
    const box = await target.boundingBox({ timeout: 600 });
    if (!box) throw new Unreachable("操作座標なし");
    const left = Math.max(0, box.x);
    const top = Math.max(0, box.y);
    const width = Math.min(viewport.width, box.x + box.width) - left;
    const height = Math.min(viewport.height, box.y + box.height) - top;
    if (width <= 0 || height <= 0) throw new Unreachable("表示領域に到達できない");
    const points = fractions.map(([x, y]) => [Math.round(left + width * x), Math.round(top + height * y)]);
    const hit = await target.evaluate((node, { points, requireCanvas }) => {
        if (requireCanvas && node.localName !== "canvas") return false;
        return points.every(([x, y]) => {
            let hit = document.elementFromPoint(x, y);
            while (hit?.shadowRoot?.elementFromPoint(x, y) && hit.shadowRoot.elementFromPoint(x, y) !== hit) {
                hit = hit.shadowRoot.elementFromPoint(x, y);
            }
            return node.contains(hit);
        });
    }, { points, requireCanvas });
    if (!hit) throw new Unreachable("別の要素に覆われている");
    return points;
}

async function act(page, step, runtime) {
    const { isolation, changeField } = runtime;
    const target = page.locator(step.target);
    if (await target.count() !== 1) throw new Unreachable("対象が一意に見つからない");
    const policy = await isolation.check(target);
    if (policy.deny) throw new Unreachable("安全上の省略 " + policy.deny);
    const canvas = CANVAS_ACTIONS.includes(step.kind);
    const points = await pointsFor(target, POINTS[step.kind] || [[0.5, 0.5]], page.viewportSize(), canvas);
    const [start, end] = points;
    isolation.setReset(page, !canvas && policy.reset);
    switch (step.kind) {
        case "tap":
            await target.tap({ timeout: 650 });
            break;
        case "field":
            if (!await target.evaluate(changeField)) throw new Unreachable("入力値の候補なし");
            break;
        case "edit":
            await target.fill("check-work", { timeout: 650 });
            break;
        case "drag": {
            const endX = Math.min(page.viewportSize().width - 2, start[0] + 40);
            const endY = Math.min(page.viewportSize().height - 2, start[1] + 20);
            points.push([endX, endY]);
            await page.mouse.move(...start);
            await page.mouse.down();
            try { await page.mouse.move(endX, endY, { steps: 5 }); } finally { await page.mouse.up(); }
            break;
        }
        case "canvas-tap":
            await page.touchscreen.tap(...start);
            break;
        case "canvas-click":
            await page.mouse.click(...start);
            break;
        case "canvas-drag":
            await page.mouse.move(...start);
            await page.mouse.down();
            try { await page.mouse.move(...end, { steps: 5 }); } finally { await page.mouse.up(); }
            break;
        case "canvas-swipe": {
            const session = await page.context().newCDPSession(page);
            const touch = (type, point) => session.send("Input.dispatchTouchEvent", {
                type, touchPoints: point ? [{ x: point[0], y: point[1] }] : [],
            });
            try {
                await touch("touchStart", start);
                for (const fraction of [0.25, 0.5, 0.75, 1]) {
                    await touch("touchMove", start.map((value, axis) => Math.round(value + (end[axis] - value) * fraction)));
                }
            } finally {
                await touch("touchEnd").catch(() => {});
                await session.detach().catch(() => {});
            }
            break;
        }
        case "canvas-key":
            await page.touchscreen.tap(...start);
            await page.keyboard.press("ArrowRight");
            break;
        default:
            throw new Unreachable("未対応の操作");
    }
    return points;
}

class Exploration {
    constructor(browser, runtime, { seed, seedApp, replay }) {
        this.browser = browser;
        this.runtime = runtime;
        this.seed = seed;
        this.seedApp = seedApp;
        this.replay = replay;
        this.random = seededRandom(seed);
        this.checkpoints = new Map();
        this.issues = new Map();
        this.states = new Map();
        this.targets = new Map();
        this.canvases = new Map();
        this.unverified = new Set();
        this.omissions = new Map();
        this.progress = { contexts: 0, actions: 0, screenshots: 0, axe_runs: 0, blocked: 0, drawing_rechecks: 0 };
        this.deadline = performance.now() + EXPLORATION_MS;
    }

    omit(reason, required = false) {
        this.omissions.set(reason, (this.omissions.get(reason) || 0) + 1);
        if (required) this.unverified.add(reason);
    }

    finding(observation, issue) {
        const actual = String(issue.actual ?? "").slice(0, 200);
        const identity = ["page-error", "console-error"].includes(issue.code) ? actual.replace(/:\d+:\d+/g, "") : "";
        const id = digest([issue.code, issue.target, identity, issue.status]);
        if (this.issues.has(id)) {
            const existing = this.issues.get(id);
            if (existing.checkpoints.length < 8 && !existing.checkpoints.includes(observation.key)) {
                existing.checkpoints.push(observation.key);
            }
            return;
        }
        if (this.issues.size >= 120) { this.omit("異常記録の上限", true); return; }
        this.issues.set(id, { id, ...issue, actual, checkpoints: [observation.key], steps: observation.steps });
    }

    async open() {
        await this.close();
        this.context = await this.runtime.offlineContext(this.browser);
        this.progress.contexts++;
        const page = this.page = await this.runtime.newPage(this.context);
        this.errors = [];
        this.blocked = 0;
        const record = (code, target, actual, status = "FAIL") => {
            if (this.errors.length < 60) this.errors.push({ code, target, actual, status });
            else this.omit("ブラウザーイベントの上限", true);
        };
        const audio = (request, response) => {
            if (AUDIO_PATH.test(request.url())) {
                const pathname = new URL(request.url()).pathname;
                record("audio-load", pathname.slice(-120), response, "WARNING");
            }
        };
        page.on("pageerror", error => record("page-error", this.runtime.errorLine(error) ?? "document", error.message));
        page.on("console", message => {
            if (message.type() === "error" && !/^Failed to load resource:/.test(message.text())) {
                const position = message.location();
                record("console-error", position.url === this.runtime.url ? position.lineNumber + 1 : "document", message.text());
            }
        });
        page.on("requestfailed", request => audio(request, "request failed"));
        page.on("response", response => {
            if (response.status() >= 400) audio(response.request(), "HTTP " + response.status());
        });
        await page.addInitScript(installProbe);
        if (this.seedApp) await page.addInitScript(`Math.random = (${seededRandom})(${this.seed});`);
        await this.runtime.load(page, false, { waitUntil: "load", timeout: 2500 });
        await delay(OBSERVE_MS);
        this.path = [];
        this.frame = null;
        this.frame = await this.observe([], "screen", true);
        if (this.progress.drawing_rechecks < 2 && this.frame.canvases.some(canvas =>
            ["black", "white", "transparent"].includes(canvas.sample?.appearance))) {
            this.progress.drawing_rechecks++;
            await delay(RECHECK_MS);
            const next = await this.observe([], "screen", true);
            this.drawing(this.frame, next, []);
            this.frame = next;
        }
        return this.frame;
    }

    async close() {
        if (!this.context) return;
        const activity = this.page && this.runtime.isolation.activity(this.page);
        this.progress.blocked += activity?.blocked ?? 0;
        if (activity?.dependencies) this.omit("読み込めない依存リソース", true);
        await this.context.close();
        this.context = null;
    }

    async pixels(frame) {
        const view = this.page.viewportSize();
        const needsCapture = frame.canvases.filter(canvas => {
            const [x, y, width, height] = canvas.box;
            return canvas.visible && !canvas.pixels && canvas.size.every(Boolean)
                && x < view.width && y < view.height && x + width > 0 && y + height > 0;
        });
        const screenshots = new Map();
        if (needsCapture.length && this.progress.screenshots < MAX_SCREENSHOTS) {
            try {
                this.progress.screenshots++;
                const image = await this.page.screenshot({ scale: "css", timeout: 850 });
                if (this.runtime.decodePNG) {
                    const png = this.runtime.decodePNG(image);
                    for (const canvas of needsCapture) screenshots.set(canvas.target, screenPixels(png, canvas));
                } else {
                    const samples = await this.page.evaluate(async ({ png, areas }) => {
                        const bytes = Uint8Array.from(atob(png), value => value.charCodeAt(0));
                        const bitmap = await createImageBitmap(new Blob([bytes], { type: "image/png" }));
                        try {
                            const sample = new OffscreenCanvas(16, 12).getContext("2d");
                            return areas.map(([target, [x, y, width, height]]) => {
                                const left = Math.max(0, x);
                                const top = Math.max(0, y);
                                const right = Math.min(bitmap.width, x + width);
                                const bottom = Math.min(bitmap.height, y + height);
                                if (right <= left || bottom <= top) return [target, null];
                                sample.clearRect(0, 0, 16, 12);
                                sample.drawImage(bitmap, left, top, right - left, bottom - top, 0, 0, 16, 12);
                                return [target, Array.from(sample.getImageData(0, 0, 16, 12).data)];
                            });
                        } finally {
                            bitmap.close();
                        }
                    }, { png: image.toString("base64"), areas: needsCapture.map(canvas => [canvas.target, canvas.box]) });
                    for (const [target, pixels] of samples) screenshots.set(target, pixels);
                }
            } catch {
                this.omit("描画スクリーンショットを取得できない", true);
            }
        }
        for (const canvas of frame.canvases.filter(item => item.visible)) {
            const pixels = canvas.pixels || screenshots.get(canvas.target);
            if (pixels) canvas.sample = pixelSummary(pixels);
            else if (needsCapture.includes(canvas)) this.omit("描画サンプル未取得", true);
            delete canvas.pixels;
        }
    }

    remember(frame) {
        for (const item of frame.controls) {
            const known = this.targets.get(item.target);
            if (known) {
                if (!item.deny) known.deny = undefined;
            } else if (this.targets.size < 720) this.targets.set(item.target, { operated: false, deny: item.deny });
            else this.omit("DOM候補の総上限", true);
        }
        for (const item of frame.canvases) {
            if (!this.canvases.has(item.target)) {
                this.canvases.set(item.target, {
                    target: item.target, type: item.type, samples: 0, appearances: [], changes: 0,
                    actions: [], resized: false, resizeOperated: false,
                });
            }
            const canvas = this.canvases.get(item.target);
            if (item.type !== "canvas") canvas.type = item.type;
            if (item.sample) {
                canvas.samples++;
                if (!canvas.appearances.includes(item.sample.appearance)) canvas.appearances.push(item.sample.appearance);
            }
        }
    }

    async observe(steps, stage, pixels) {
        if (this.page.url().split("#")[0] !== this.runtime.url) throw new Unreachable("同一文書の外への遷移");
        const frame = await this.page.evaluate(pixels => {
            if (!window.__checkWorkProbe) return null;
            return window.__checkWorkProbe.snapshot({ pixels, inspect: true });
        }, pixels);
        if (!frame) throw new Unreachable("文書の観測ができない");
        frame.key = screenKey(frame);
        const key = routeKey(steps, stage);
        const entry = { key, screen: frame.key, steps, checks: ["runtime", "dom"] };
        if (stage.startsWith("resized")) entry.screen = this.frame?.key ?? frame.key;
        if (stage === "screen") {
            const previous = this.frame && this.states.get(this.frame.key);
            const depth = previous ? previous.depth + Number(this.frame.key !== frame.key) : 0;
            const known = this.states.get(frame.key);
            if (!known) {
                if (this.states.size >= MAX_STATES) this.omit("画面状態数の上限", true);
                else this.states.set(frame.key, { inspected: false, steps, frame, depth });
            } else if (depth < known.depth || depth === known.depth && steps.length < known.steps.length) {
                Object.assign(known, { steps, frame, depth });
            }
        }
        if (frame.capped || frame.truncated) this.omit("DOM候補またはイベント数の上限", true);
        if (frame.blocked > this.blocked) this.omit("ブラウザー内の保護操作を遮断");
        this.blocked = frame.blocked;
        if (pixels) await this.pixels(frame);
        this.remember(frame);
        for (const issue of [...this.errors.splice(0), ...frame.events]) {
            this.finding(entry, issue.code === "overflow" ? { ...issue, expected: 0 } : issue);
        }
        for (const canvas of frame.canvases.filter(canvas => canvas.visible && canvas.requested && canvas.type === "canvas")) {
            this.finding(entry, { code: "canvas-context-unavailable", target: canvas.target, status: "WARNING",
                expected: canvas.requested, actual: "コンテキストを取得できない" });
        }
        const geometry = await this.page.evaluate(this.runtime.untappableControls, { detail: true, explore: true });
        if (geometry.exceeded) this.omit("レイアウト計測の上限", true);
        else entry.checks.push("layout");
        const issues = geometry.untappable.filter(item => item.target);
        // The initial layout is covered by the ordinary checks. Record it here as replayable evidence as well.
        for (const item of issues.slice(0, 32)) {
            this.finding(entry, {
                code: "control-" + item.reason, target: item.target, status: "FAIL",
                ...(item.classHint ? { classHint: item.classHint } : {}),
                expected: "見えて操作できる", actual: [...(item.edges ?? []), item.blocker].filter(Boolean).join(",") || item.reason,
            });
        }
        if (issues.length > 32) this.omit("レイアウト異常の記録上限", true);
        const state = this.states.get(frame.key);
        const previously = state?.inspected;
        if (stage === "screen" && state && !geometry.exceeded) state.layout = true;
        if (stage === "screen" && state && !previously) {
            try {
                const violations = await this.runtime.axeViolations(this.page, true);
                state.inspected = true;
                state.axe = violations;
                this.progress.axe_runs++;
            } catch {
                this.omit("操作後axeの未完了", true);
            }
        }
        if (stage === "screen" && state?.inspected) {
            entry.checks.push("axe");
            for (const [rule, , selectors] of state.axe) {
                for (const target of selectors) {
                    this.finding(entry, { code: "axe-" + rule, target, status: "FAIL", actual: rule });
                }
            }
        }
        if (pixels && frame.canvases.some(canvas => canvas.sample)) entry.checks.push("canvas");
        if (this.checkpoints.size < 250 || this.checkpoints.has(key)) this.checkpoints.set(key, entry);
        else throw new Unreachable("観測地点の記録上限");
        return frame;
    }

    drawing(before, after, steps, stage = "screen") {
        const entry = this.checkpoints.get(routeKey(steps, stage));
        for (const old of before.canvases.filter(item => item.visible)) {
            const current = after.canvases.find(item => item.target === old.target);
            const canvas = this.canvases.get(old.target);
            if (!current?.visible) {
                if (stage.startsWith("resized")) {
                    this.finding(entry, { code: "canvas-disappeared", target: old.target,
                        status: after.canvases.some(other => other.visible) ? "WARNING" : "FAIL",
                        expected: "表示領域あり", actual: "表示領域なし" });
                } else if (!stage.startsWith("resized") && before.panels.join() === after.panels.join()
                    && !after.canvases.some(other => other.visible)) {
                    this.finding(entry, { code: "canvas-disappeared", target: old.target, status: "WARNING",
                        expected: "表示領域あり", actual: "操作後に非表示" });
                }
                continue;
            }
            if (!current.size.every(Boolean)) {
                this.finding(entry, { code: "canvas-zero-buffer", target: current.target, status: "FAIL",
                    expected: "描画バッファあり", actual: current.size.join("x") });
            }
            if (stage.startsWith("resized")) {
                if (!canvas.resized && current.sample) canvas.resized = true;
                const [x, , width] = current.box;
                if (x < -1 || x + width > this.page.viewportSize().width + 1) {
                    this.finding(entry, { code: "canvas-resize-clipped", target: current.target, status: "WARNING",
                        expected: "描画領域が画面内", actual: current.box.join(",") });
                }
            }
            if (!old.sample || !current.sample) continue;
            if (old.sample.hash !== current.sample.hash && stage === "screen") canvas.changes++;
            if (old.sample.appearance === current.sample.appearance
                && ["black", "white", "transparent"].includes(current.sample.appearance)) {
                this.finding(entry, { code: "canvas-" + current.sample.appearance, target: current.target,
                    status: "WARNING", expected: "作品固有の描画期待値", actual: current.sample.appearance });
            }
        }
    }

    async perform(input, report = true) {
        const step = { kind: input.kind, target: input.target, waitMs: input.waitMs ?? OBSERVE_MS };
        const before = this.frame;
        const steps = [...this.path, step];
        const view = this.page.viewportSize();
        try {
            if (step.kind === "resize") {
                step.viewport = { width: 320, height: view.height };
                await this.page.setViewportSize(step.viewport);
                await delay(step.waitMs);
                const resized = await this.observe(steps, "resized", true);
                this.drawing(before, resized, steps, "resized");
                for (const canvas of resized.canvases.filter(item => item.visible)) {
                    if (!before.canvases.some(old => old.target === canvas.target && old.visible)) continue;
                    try {
                        const points = await act(this.page, { kind: "canvas-tap", target: canvas.target }, this.runtime);
                        (step.resizeTaps ||= []).push({ target: canvas.target, points });
                        const status = this.canvases.get(canvas.target);
                        status.resizeOperated = true;
                        if (!status.resized) {
                            const current = await this.page.locator(canvas.target).evaluate(element =>
                                window.__checkWorkProbe.inspectCanvas(element, true));
                            await this.pixels({ canvases: [current] });
                            if (current.sample) {
                                this.remember({ controls: [], canvases: [current] });
                                status.resized = true;
                            }
                        }
                    } catch {
                        this.omit("狭幅の描画領域を操作できない", true);
                    }
                }
                if (step.resizeTaps?.length) {
                    await delay(step.waitMs);
                    this.drawing(resized, await this.observe(steps, "resized-after-input", true), steps, "resized-after-input");
                }
            } else {
                step.points = await act(this.page, step, this.runtime);
                if (CANVAS_ACTIONS.includes(step.kind)) {
                    const canvas = this.canvases.get(step.target);
                    if (canvas && !canvas.actions.includes(step.kind)) canvas.actions.push(step.kind);
                } else if (this.targets.has(step.target)) this.targets.get(step.target).operated = true;
            }
            const sampleAt = Math.min(50, Math.floor(step.waitMs / 2));
            await delay(sampleAt);
            await this.page.evaluate(() => window.__checkWorkProbe?.pulse());
            await delay(step.waitMs - sampleAt);
        } finally {
            this.runtime.isolation.setReset(this.page, false);
            if (step.kind === "resize") {
                await this.page.setViewportSize(view);
                await delay(step.waitMs);
            }
        }
        this.path = steps;
        this.frame = await this.observe(steps, "screen", true);
        if (report) this.drawing(before, this.frame, steps);
        const canvas = this.canvases.get(step.target);
        if (canvas && canvas.actions.length >= 3 && canvas.samples >= 4 && !canvas.changes) {
            const entry = this.checkpoints.get(routeKey(steps));
            this.finding(entry, { code: "canvas-unchanged", target: step.target, status: "WARNING",
                expected: "作品固有の操作応答", actual: "複数操作後も代表画素の変化なし" });
        }
        return this.frame;
    }

    async reach(path) {
        if (routeKey(this.path || []) === routeKey(path) && this.context) return;
        await this.open();
        for (const step of path) {
            const frame = await this.perform(step, false);
            if (step.screen && frame.key !== step.screen) throw new Unreachable("探索時の画面に到達できない");
        }
    }

    async explore() {
        await this.open();
        const attempted = new Set();
        const exercised = new Set();
        const canvasActions = new Set();
        const resizeAttempts = new Set();
        while (performance.now() < this.deadline && this.progress.actions < MAX_ACTIONS) {
            const jobs = [];
            for (const [screen, { steps, frame, depth }] of this.states) {
                if (depth >= MAX_DEPTH || steps.length >= MAX_PATH) continue;
                for (const canvas of frame.canvases.filter(item => item.visible)) {
                    if (!resizeAttempts.has(canvas.target)) {
                        jobs.push({ steps, frame, kind: "resize", target: canvas.target, priority: 10 });
                    }
                    for (const [index, kind] of CANVAS_ACTIONS.entries()) {
                        if (!canvasActions.has(canvas.target + kind)) {
                            jobs.push({ steps, frame, kind, target: canvas.target, priority: 9.25 - index * 0.45 });
                        }
                    }
                }
                for (const item of representatives(frame)) {
                    const key = screen + item.target;
                    const signature = actionSignature(frame, item);
                    if (attempted.has(key) || exercised.has(signature)) continue;
                    jobs.push({ steps, frame, kind: item.kind, target: item.target, key, signature, priority: item.branch ? 7.7 : 6.1 });
                }
            }
            if (!jobs.length) break;
            for (const job of jobs) {
                const item = this.targets.get(job.target);
                job.score = job.priority + (job.frame.key === this.frame?.key && this.context ? 1.3 : 0)
                    + (item && !item.operated ? 2 : 0) - job.steps.length * 0.25 + this.random() * 0.1;
            }
            const job = jobs.sort((left, right) => right.score - left.score)[0];
            if (job.key) attempted.add(job.key);
            else if (job.kind === "resize") {
                for (const canvas of job.frame.canvases.filter(item => item.visible)) resizeAttempts.add(canvas.target);
            } else canvasActions.add(job.target + job.kind);
            this.progress.actions++;
            try {
                const budget = Math.max(1, Math.min(CASE_MS, this.deadline - performance.now()));
                await this.runtime.withDeadline(async () => {
                    const reuse = this.context && this.frame.key === job.frame.key
                        && this.path.length < MAX_PATH;
                    if (!reuse) await this.reach(job.steps);
                    const current = await this.perform(job);
                    this.path.at(-1).screen = current.key;
                    if (job.signature) exercised.add(job.signature);
                }, budget);
            } catch (error) {
                const timedOut = ["DeadlineError", "TimeoutError"].includes(error.name);
                this.omit(timedOut ? "個別操作の時間上限" : error instanceof Unreachable ? error.message : "操作を実行できない",
                    timedOut || !job.key);
                await this.close();
            }
        }
        if (performance.now() >= this.deadline || this.progress.actions >= MAX_ACTIONS) this.omit("探索の時間または操作数の上限", true);
        for (const [screen, { steps, frame, depth }] of this.states) {
            if ((depth >= MAX_DEPTH || steps.length >= MAX_PATH) && representatives(frame).some(item =>
                !attempted.has(screen + item.target) && !exercised.has(actionSignature(frame, item)))) {
                this.omit("探索の深さ上限", true);
                break;
            }
        }
    }

    async reproduce() {
        const seen = new Set();
        for (const plan of [[], ...this.replay]) {
            const key = routeKey(plan);
            if (seen.has(key)) continue;
            seen.add(key);
            try {
                const budget = Math.min(CASE_MS, this.deadline - performance.now());
                if (budget <= 0) { this.omit("再実行の時間上限", true); break; }
                await this.runtime.withDeadline(async () => {
                    const prefix = this.path && plan.slice(0, this.path.length);
                    if (!this.context || routeKey(this.path) !== routeKey(prefix)) await this.open();
                    for (const step of plan.slice(this.path.length)) await this.perform(step);
                }, budget);
            } catch (error) {
                this.omit(error instanceof Unreachable ? error.message : "再実行経路を完了できない", true);
                await this.close();
            }
        }
    }

    async run() {
        const start = performance.now();
        try {
            if (this.replay) await this.reproduce();
            else await this.runtime.withDeadline(() => this.explore(), EXPLORATION_MS + 500);
        } catch (error) {
            this.omit(error instanceof Unreachable ? error.message
                : ["DeadlineError", "TimeoutError"].includes(error.name) ? "探索の時間上限" : "ブラウザー観測を完了できない", true);
        } finally {
            await this.close();
        }
        const canvas = [...this.canvases.values()];
        const checked = canvas.filter(item => item.samples > 0).length;
        if (!this.replay && canvas.some(item => item.samples && (!item.resized || !item.resizeOperated
            || item.actions.length < CANVAS_ACTIONS.length))) this.omit("描画操作またはリサイズの未完了", true);
        if (canvas.some(item => !item.samples)) this.omit("非表示または描画未取得の領域");
        const protectedCount = [...this.targets.values()].filter(item => item.deny).length;
        if (protectedCount) this.omissions.set("保護・無効・用途不明のDOM候補", protectedCount);
        const others = [...this.targets.values()].filter(item => !item.deny && !item.operated).length;
        if (others) this.omissions.set("代表選択または操作失敗によるDOM未操作", others);
        const issues = [...this.issues.values()];
        const statuses = {
            FAIL: issues.filter(item => item.status === "FAIL").length,
            WARNING: issues.filter(item => item.status === "WARNING").length,
            UNVERIFIED: this.omissions.size + Number(canvas.length > 0),
        };
        const operated = [...this.targets.values()].filter(item => item.operated).length;
        const stateChecks = [...this.states.values()].filter(state => state.inspected && state.layout).length;
        const results = {
            status: statuses.FAIL ? "FAIL" : this.unverified.size ? "UNVERIFIED"
                : statuses.WARNING ? "PASS WITH WARNINGS" : "PASS",
            required_unverified: [...this.unverified],
            counts: statuses,
            coverage: {
                dom: { operated, discovered: this.targets.size, protected: protectedCount,
                    status: !this.targets.size ? "SKIP" : operated ? "PASS" : "UNVERIFIED" },
                screens: { inspected: stateChecks, discovered: this.states.size },
                canvas: { observed: checked, discovered: canvas.length, resized: canvas.filter(item => item.resized).length,
                    operated: canvas.filter(item => item.actions.length).length,
                    status: !canvas.length ? "SKIP" : checked === canvas.length ? "PASS" : "UNVERIFIED" },
            },
            canvas, issues, omissions: Object.fromEntries(this.omissions),
            drawing_semantics: canvas.length ? "UNVERIFIED" : "SKIP",
            checkpoints: [...this.checkpoints.values()].map(({ steps, ...entry }) => entry),
            seed: this.seed, seed_app: this.seedApp, elapsed_ms: Math.round(performance.now() - start),
            ...this.progress,
        };
        if (canvas.length) results.graphics = await graphicsEnvironment(this.browser);
        return results;
    }
}

module.exports = { Exploration };
