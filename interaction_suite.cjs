"use strict";

const { setTimeout: delay } = require("node:timers/promises");

const CHECKS = ["rapid", "reset", "switch", "lifecycle", "persistence", "random", "state"];
const OPERATIONS = ["tap", "fill", "wait", "reload", "random", "require", "expect", "mark", "same"];
const READERS = ["text", "value", "count", "visible", "state"];
const CASE_MS = 5000;
const SUITE_MS = 20000;
const MAX_RANDOM = 16;
const RANDOM_TARGETS = 'button:not([type=submit], [type=reset], form button:not([type=button])), input[type=button]';

class ObservationError extends Error {}

function isObject(value) {
    return value !== null && typeof value === "object" && !Array.isArray(value);
}

function integer(value, min, max) {
    return Number.isInteger(value) && value >= min && value <= max;
}

function shortString(value, max = 160) {
    return typeof value === "string" && value.length > 0 && value.length <= max && !/[\x00-\x1f]/.test(value);
}

function scalar(value) {
    return value === null || typeof value === "boolean" || Number.isFinite(value)
        || (typeof value === "string" && value.length <= 256);
}

function validate(condition, message) {
    if (!condition) throw new Error(message);
}

function onlyKeys(object, fields) {
    return isObject(object) && Object.keys(object).every(key => fields.includes(key));
}

function validateStep(step, observed, marks, selectorLimit = 160) {
    validate(isObject(step), "steps には操作オブジェクトを指定してください。");
    const operations = Object.keys(step).filter(key => OPERATIONS.includes(key));
    validate(operations.length === 1, "各 step に操作を1種類指定してください。");
    const [op] = operations;
    const value = step[op];
    const extras = { fill: ["value"], tap: ["times"], same: ["fields"], random: ["within"] };
    validate(onlyKeys(step, [op, ...(extras[op] || [])]), `step ${op} の項目が不正です。`);
    if (op === "tap") validate(shortString(value, selectorLimit) && integer(step.times ?? 1, 1, 8), "tap または times が不正です。");
    if (op === "fill") validate(shortString(value, selectorLimit) && typeof step.value === "string"
        && step.value.length <= 256 && !/[\x00-\x09\x0b-\x1f\x7f]/.test(step.value),
    "fill にはセレクターと256文字以内の value が必要です。");
    if (op === "wait") validate(integer(value, 1, 2500), "wait は 1〜2500ms です。");
    if (op === "random") validate(integer(value, 1, MAX_RANDOM)
        && (step.within === undefined || shortString(step.within)), `random は 1〜${MAX_RANDOM}回、within はセレクターです。`);
    if (op === "reload") validate(value === true, "reload は true を指定してください。");
    if (op === "require" || op === "expect") {
        validate(isObject(value) && Object.keys(value).length > 0
            && Object.entries(value).every(([field, expected]) => Object.hasOwn(observed, field) && scalar(expected)),
        `${op} に observe の観測名と値を指定してください。`);
    }
    if (op === "mark") {
        validate(shortString(value, 40) && !marks.has(value) && Object.keys(observed).length > 0,
            "mark には重複しない名前と observe が必要です。");
        marks.add(value);
    }
    if (op === "same") {
        validate(marks.has(value) && (step.fields === undefined || (Array.isArray(step.fields)
            && step.fields.length > 0 && step.fields.length <= 20
            && step.fields.every(field => Object.hasOwn(observed, field)))),
        "same には先行する mark と有効な観測名が必要です。");
    }
    return op;
}

function readProfile(profile) {
    validate(onlyKeys(profile, ["seed", "clock", "seedApp", "observe", "sequences", "checks"]), "最上位の項目が不正です。");
    const { seed = 1, clock = false, seedApp = false, observe = {}, sequences = {}, checks = {} } = profile;
    validate(integer(seed, 1, 0xffffffff), "seed は 1〜4294967295 の整数です。");
    validate(typeof clock === "boolean" && typeof seedApp === "boolean", "clock と seedApp は真偽値です。");
    validate(isObject(observe) && Object.keys(observe).length <= 20, "observe は最大20件です。");
    for (const [name, reader] of Object.entries(observe)) {
        validate(shortString(name, 48) && onlyKeys(reader, READERS) && Object.keys(reader).length === 1,
            "observe には観測名と観測方法を1種類指定してください。");
        const [[kind, target]] = Object.entries(reader);
        validate(kind === "state"
            ? Array.isArray(target) && target.length > 1 && target.length <= 8
                && target.every(part => shortString(part, 48) && !["__proto__", "constructor", "prototype"].includes(part))
            : shortString(target), "observe の観測対象が不正です。");
    }
    validate(isObject(sequences) && Object.keys(sequences).length <= 8, "sequences は最大8件です。");
    for (const [name, steps] of Object.entries(sequences)) {
        validate(shortString(name, 40) && Array.isArray(steps) && integer(steps.length, 1, 64),
            "sequences の名前または手順が不正です。");
        for (const step of steps) {
            validate(["tap", "fill", "wait"].includes(validateStep(step, observe, new Set())),
                "sequences の操作は tap、fill、wait のみです。");
        }
    }
    validate(onlyKeys(checks, CHECKS), "checks の項目名が不正です。");
    let count = 0;
    for (const [key, cases] of Object.entries(checks)) {
        if (cases === null) continue;
        validate(Array.isArray(cases) && cases.length > 0 && (count += cases.length) <= 10,
            "checks には合計10件までのケース、または null を指定してください。");
        const names = new Set();
        for (const item of cases) {
            validate(onlyKeys(item, ["name", "steps"]) && shortString(item.name, 70) && !names.has(item.name)
                && Array.isArray(item.steps) && integer(item.steps.length, 2, 64),
            `checks.${key} のケース名または steps が不正です。`);
            names.add(item.name);
            item.steps = item.steps.flatMap(step => {
                if (!isObject(step) || !Object.hasOwn(step, "use")) return [step];
                validate(onlyKeys(step, ["use"]) && shortString(step.use, 40) && Object.hasOwn(sequences, step.use),
                    "use には sequences にある名前を指定してください。");
                return sequences[step.use];
            });
            validate(item.steps.length <= 64, "展開後の steps は1ケース最大64件です。");
            const marks = new Set();
            const operations = item.steps.map(step => validateStep(step, observe, marks));
            const lastAction = operations.findLastIndex(op => op === "tap" || op === "fill" || op === "random");
            const lastCheck = Math.max(operations.lastIndexOf("expect"), operations.lastIndexOf("same"));
            validate(lastAction !== -1 && lastCheck > lastAction,
                `checks.${key} には操作後の expect または same が必要です。`);
            if (key === "rapid") validate(item.steps.some(step => step.times > 1), "rapid には times が必要です。");
            if (key === "persistence") validate(operations.lastIndexOf("reload") > lastAction
                && operations.lastIndexOf("reload") < lastCheck,
            "persistence には reload と再読込後の比較が必要です。");
            if (key === "random") validate(operations.includes("random"), "random のケースには random 操作が必要です。");
        }
    }
    return { seed, clock, seedApp, observe, checks };
}

function seededRandom(seed) {
    return () => {
        seed ^= seed << 13;
        seed ^= seed >>> 17;
        seed ^= seed << 5;
        return (seed >>> 0) / 0x100000000;
    };
}

async function observations(page, readers) {
    const values = await page.evaluate(entries => entries.map(([name, reader]) => {
        const [[kind, target]] = Object.entries(reader);
        try {
            if (kind === "state") {
                const value = target.reduce((object, key) => object?.[key], window);
                if (value === null || ["boolean", "number", "string"].includes(typeof value)) return [name, value];
                return [name];
            }
            const nodes = document.querySelectorAll(target);
            if (kind === "count") return [name, nodes.length];
            if (kind === "visible" && nodes.length === 0) return [name, false];
            if (nodes.length !== 1) return [name];
            const [node] = nodes;
            if (kind === "visible") return [name, node.checkVisibility({ visibilityProperty: true })
                && node.getBoundingClientRect().width > 0 && node.getBoundingClientRect().height > 0];
            return [name, kind === "text" ? node.textContent.trim().slice(0, 257) : node.value];
        } catch {
            return [name];
        }
    }), Object.entries(readers));
    for (const [name, value] of values) {
        if (!scalar(value)) throw new ObservationError(`観測値を取得できません（${name}）`);
    }
    return Object.fromEntries(values);
}

function describe(step) {
    if (step.tap) return `${step.tap} をタップ${step.times > 1 ? ` ×${step.times}` : ""}`;
    if (step.fill) return `${step.fill} に入力`;
    if (step.wait) return `${step.wait}ms 待機`;
    if (step.reload) return "再読込";
    if (step.mark) return `記録 ${step.mark}`;
    if (step.same) return `比較 ${step.same}`;
    if (step.require) return "前提を確認";
    return "期待値を確認";
}

async function randomTaps(page, step, random, trace, executed, coordinates, isolation) {
    let performed = 0;
    const deadline = performance.now() + 3500;
    const initial = new URL(page.url());
    const scope = step.within ? page.locator(step.within) : page;
    const targets = scope.locator(`:is(${RANDOM_TARGETS}):not([form], a *):enabled:visible`);
    for (let attempt = 0; attempt < step.random && performance.now() < deadline; attempt++) {
        const count = Math.min(await targets.count(), 200);
        if (count === 0) break;
        const index = Math.floor(random() * count);
        const target = await targets.nth(index).elementHandle({ timeout: 350 });
        try {
            const safe = await isolation.check(target);
            if (safe.deny) continue;
            const selector = await target.evaluate(node => window.__checkWorkProbe.selector(node));
            const label = await target.evaluate(node => (node.id || node.getAttribute("aria-label") || node.textContent)
                .trim().replace(/\s+/g, " ").slice(0, 70));
            trace.push(`候補 ${index + 1} ${label} をタップ`);
            try {
                const box = await target.boundingBox();
                await target.tap({ timeout: 350 });
                if (selector) executed.push({ tap: selector });
                performed++;
                if (box && selector) {
                    const point = [Math.round(box.x + box.width / 2), Math.round(box.y + box.height / 2)];
                    coordinates.push({ target: selector, points: [point] });
                    trace[trace.length - 1] += ` (${point.join(", ")})`;
                }
            } catch (error) {
                if (error.name !== "TimeoutError" && !/not attached/.test(error.message)) throw error;
                trace[trace.length - 1] += "（到達せず）";
            }
            const current = new URL(page.url());
            if (current.pathname !== initial.pathname || current.protocol !== initial.protocol
                || current.host !== initial.host) throw new ObservationError("ページが遷移しました");
        } finally {
            await target.dispose();
        }
    }
    if (performance.now() >= deadline && performed < step.random) {
        throw new ObservationError("ランダム操作の時間上限に到達");
    }
    return performed;
}

async function fill(page, selector, value, isolation) {
    // 検査後に同じセレクターの別要素へ入力しないよう、対象を固定する。
    const target = await page.locator(selector).elementHandle({ timeout: 800 });
    try {
        const safe = await isolation.check(target);
        if (safe.deny) throw new ObservationError("安全上の省略 " + safe.deny);
        await target.tap({ trial: true, timeout: 800 });
        const allowed = await target.evaluate((node, multiline) =>
            node.matches('textarea, input:not([type]), input[type="text" i]')
            && (!multiline || node instanceof HTMLTextAreaElement)
            && !node.matches(':disabled, [readonly], [aria-readonly=true]')
            && !node.closest('[inert], [aria-disabled=true]'), value.includes("\n"));
        if (!allowed) throw new ObservationError("入力可能なテキスト欄ではありません");
        await target.fill(value, { timeout: 800 });
    } finally {
        await target.dispose();
    }
}

async function tap(page, selector, times, isolation, coordinates) {
    const target = page.locator(selector);
    const safe = await isolation.check(target);
    if (safe.deny) throw new ObservationError("安全上の省略 " + safe.deny);
    isolation.setReset(page, safe.reset);
    await target.tap({ trial: true, timeout: 800 });
    const box = await target.boundingBox({ timeout: 800 });
    if (!box) throw new ObservationError("タップの座標を取得できません");
    const point = [box.x + box.width / 2, box.y + box.height / 2];
    coordinates.push({ target: selector, points: [point.map(Math.round)], times });
    if (times === 1) {
        await target.tap({ timeout: 800 });
        return;
    }
    // 最初の操作で無効化や再描画が起きても、同じ位置への追加のタップを届ける。
    for (let index = 0; index < times; index++) {
        await page.touchscreen.tap(...point);
    }
}

async function runCase(browser, item, settings, runtime, budget) {
    const { url, offlineContext, newPage, withDeadline, load, isolation } = runtime;
    const { installProbe, digest } = require("./interaction_probe.cjs");
    const { seed, clock, seedApp, observe } = settings;
    const steps = [];
    const executed = [];
    const coordinates = [];
    const result = { name: item.name, seed, steps, executed, coordinates,
        program_id: item.programId ?? digest([item.steps, settings.observe, seed, clock, seedApp]) };
    const epoch = item.epoch ?? Date.now();
    if (clock) result.epoch = epoch;
    const snapshots = new Map();
    const random = seededRandom(seed);
    let context;
    let uncaught;
    try {
        context = await offlineContext(browser);
        return await withDeadline(async () => {
            const page = await newPage(context);
            await page.addInitScript(installProbe);
            page.on("pageerror", error => { uncaught ??= error.message.slice(0, 160); });
            if (seedApp) await page.addInitScript(`Math.random = (${seededRandom})(${seed});`);
            if (clock) {
                const time = epoch;
                await page.clock.install({ time });
                await page.clock.pauseAt(time + 1000);
            }
            const wait = clock ? ms => page.clock.runFor(ms) : delay;
            await load(page, false, 2000);
            for (const step of item.steps) {
                if (uncaught !== undefined) break;
                if (step.random) {
                    const performed = await randomTaps(page, step, random, steps, executed, coordinates, isolation);
                    if (uncaught !== undefined) break;
                    if (!performed) {
                        return { ...result, status: item.automatic && steps.length === 0 ? "SKIP" : "UNVERIFIED",
                            expected: "操作可能なボタン", actual: "タップ成功なし" };
                    }
                    continue;
                }
                steps.push(describe(step));
                executed.push(step);
                if (step.tap) {
                    try { await tap(page, step.tap, step.times ?? 1, isolation, coordinates); }
                    finally { isolation.setReset(page, false); }
                } else if (step.fill) {
                    await fill(page, step.fill, step.value, isolation);
                } else if (step.wait) {
                    await wait(step.wait);
                } else if (step.reload) {
                    await load(page, true, 2000);
                } else if (step.mark) {
                    snapshots.set(step.mark, await observations(page, observe));
                } else {
                    const expected = step.require || step.expect || snapshots.get(step.same);
                    const fields = step.fields || Object.keys(expected);
                    const actual = await observations(page, Object.fromEntries(fields.map(field => [field, observe[field]])));
                    for (const field of fields) {
                        if (actual[field] === expected[field]) continue;
                        return { ...result, status: step.require ? "UNVERIFIED" : "FAIL",
                            expected: { [field]: expected[field] }, actual: { [field]: actual[field] } };
                    }
                }
                if (page.url().split("#")[0] !== url) throw new ObservationError("ページが遷移しました");
            }
            // 失敗記録には失敗した時点までの手順しか含まれない。
            if (executed.some(step => step.fill) && uncaught === undefined) {
                const lastAction = executed.findLastIndex(step => step.fill || step.tap || step.random);
                const reload = executed.findLastIndex(step => step.reload);
                const compare = executed.findLastIndex(step => step.expect || step.same);
                if (compare <= lastAction || (settings.persistence && !(lastAction < reload && reload < compare))) {
                    throw new ObservationError("入力後の比較手順が不足しています");
                }
            }
            if (uncaught === undefined) return { ...result, status: "PASS" };
            return { ...result, status: "FAIL", expected: "未捕捉例外なし", actual: uncaught };
        }, budget);
    } catch (error) {
        if (uncaught !== undefined) return { ...result, status: "FAIL", expected: "未捕捉例外なし", actual: uncaught };
        const actual = error instanceof ObservationError ? error.message
            : ["TimeoutError", "DeadlineError"].includes(error.name) ? "操作または検査が時間切れ"
                : "操作対象・初期化・画面遷移を確認できませんでした";
        return { ...result, status: "UNVERIFIED", expected: "指定の操作と観測が可能", actual };
    } finally {
        if (context) await context.close();
    }
}

function createSuite(profile, runtime, replay) {
    const settings = readProfile(profile);
    if (replay) {
        for (const { check, item, settings } of replay) {
            validate(CHECKS.includes(check) && shortString(item.name, 70)
                && integer(item.steps.length, 1, 160)
                && (item.epoch === undefined || integer(item.epoch, 0, 8640000000000000)), "再実行ケースが不正です。");
            readProfile({ seed: settings.seed, clock: settings.clock, seedApp: settings.seedApp, observe: settings.observe });
            const marks = new Set();
            for (const step of item.steps) validateStep(step, settings.observe, marks, 400);
        }
    }
    const autoRandom = [{ name: "表示中のボタン", automatic: true, steps: [{ random: 12 }, { wait: 350 }] }];
    return async browser => {
        const deadline = performance.now() + SUITE_MS;
        const results = {};
        for (const check of CHECKS) {
            const recorded = replay?.filter(item => item.check === check);
            const cases = replay ? (recorded.length ? recorded.map(item => item.item) : null)
                : Object.hasOwn(settings.checks, check) ? settings.checks[check]
                    : check === "random" ? autoRandom : undefined;
            if (!cases) {
                results[check] = cases === null ? { status: "SKIP", reason: "設定で対象機能なし" }
                    : { status: "UNVERIFIED", reason: "操作手順と期待値が未指定" };
                continue;
            }
            const completed = [];
            for (const [index, item] of cases.entries()) {
                const budget = Math.min(CASE_MS, Math.floor(deadline - performance.now()));
                const options = recorded ? recorded[index].settings : settings;
                if (recorded && JSON.stringify([item.steps, options.observe]).includes("（シークレット形式を含むため非表示）")) {
                    completed.push({ name: item.name, seed: options.seed, program_id: item.programId,
                        status: "UNVERIFIED", expected: "操作経路の再現", actual: "伏字を含むため再実行できません" });
                    continue;
                }
                completed.push(budget > 0 ? await runCase(browser, item,
                    { ...options, persistence: check === "persistence" }, runtime, budget)
                    : { name: item.name, seed: settings.seed, status: "UNVERIFIED",
                        expected: "検査実行", actual: "全体の時間上限に到達" });
            }
            const status = ["FAIL", "UNVERIFIED", "PASS", "SKIP"].find(state => completed.some(item => item.status === state));
            results[check] = { status, cases: completed };
        }
        return results;
    };
}

module.exports = { createSuite, seededRandom };
