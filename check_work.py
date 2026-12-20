#!/usr/bin/env python3
"""ファイル形式に応じた検査結果を短く報告する。"""

import argparse
import ast
from bisect import insort
from collections import Counter
from contextlib import ExitStack
import csv
from dataclasses import dataclass
import hashlib
from html import unescape
from html.parser import HTMLParser
from io import StringIO
import json
import os
from pathlib import Path
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import warnings
from urllib.parse import unquote, urljoin, urlsplit
from xml.parsers import expat


INPUT_BYTES = 8 * 1024 * 1024
REPORT_BYTES = 16 * 1024 * 1024
REPORT_ITEMS = 200_000
PNG_BYTES = 8 * 1024 * 1024
MANIFEST_BYTES = 64 * 1024
INLINE_BLOCKS = 10_000
JS_TOKENS = 200_000
DETAIL_GROUPS = 2_000
DETAIL_LINES = 2_000
DETAIL_TOTAL_LINES = 20_000
VENDOR_SCRIPT_ATTRIBUTE = "data-check-work-vendor"
WEB_STORAGE_WARNING = "web-storage"
STORAGE_FAULTS = ("getter", "set_item")
INTERACTION_PROFILE_BYTES = 32 * 1024
INTERACTION_RECORD_BYTES = 512 * 1024
INTERACTION_LABELS = {
    "rapid": "連打",
    "reset": "処理中のリセット",
    "switch": "処理中の画面切替",
    "lifecycle": "開始・終了・再開",
    "persistence": "保存・再読込",
    "random": "ランダム操作",
    "state": "操作前後の比較",
}

ICON_ISSUES = {
    "svg_namespace": "SVG名前空間不正",
    "svg_no_geometry": "SVG描画形状なし",
    "img_load_failed": "img読み込み失敗",
}


BROWSER_CHECK = r"""
const [shelf, fileUrl] = process.argv.slice(1);
const fs = require("node:fs");
const path = require("node:path");
const { setTimeout: delay } = require("node:timers/promises");
const { shot, detail, usesStorage, captures, focusImages, staging, interactionSuite } = fileUrl === "svg"
    ? {} : JSON.parse(fs.readFileSync(0, "utf8"));
const isolation = interactionSuite
    ? require(path.join(interactionSuite.directory, "interaction_isolation.cjs")).createIsolation(fileUrl) : null;
const url = isolation?.url || fileUrl;

function load(page, reload = false, timeout = 5000) {
    const options = { waitUntil: "load", timeout };
    return isolation ? isolation.load(page, reload, options)
        : reload ? page.reload(options) : page.goto(url, options);
}
const DOM_ELEMENTS = 20000;
const CONTROL_CANDIDATES = 200;
const CONTROL_ACTIONS = 20;
const DIAGNOSTIC_CHARS = 256000;
const DIAGNOSTIC_ITEMS = 2000;

class DeadlineError extends Error {}

async function withDeadline(task, milliseconds) {
    const timer = new AbortController();
    try {
        return await Promise.race([
            task(),
            delay(milliseconds, undefined, { signal: timer.signal }).then(() => {
                throw new DeadlineError("検査が制限時間を超えました");
            }),
        ]);
    } finally {
        timer.abort();
    }
}

async function domWithinBudget(page) {
    return withDeadline(() => page.evaluate(limit => {
        const walkers = [document.createTreeWalker(document, NodeFilter.SHOW_ELEMENT)];
        let count = 0;
        while (walkers.length) {
            const element = walkers.at(-1).nextNode();
            if (!element) {
                walkers.pop();
                continue;
            }
            if (++count > limit) return false;
            if (element.shadowRoot) {
                walkers.push(document.createTreeWalker(element.shadowRoot, NodeFilter.SHOW_ELEMENT));
            }
        }
        return true;
    }, DOM_ELEMENTS), 2000);
}

function collectDiagnostics() {
    const findings = [];
    let chars = 0;
    let count = 0;
    let exceeded = false;
    return {
        findings,
        get exceeded() { return exceeded; },
        add(category, message, line) {
            // Python で全文を伏字にしてから短縮する。枠に入らない文字列は送らない。
            if (message.length > 8192) {
                message = "（長いメッセージのため非表示）";
                exceeded = true;
            }
            chars += category.length + message.length;
            count++;
            if (chars > DIAGNOSTIC_CHARS || count > DIAGNOSTIC_ITEMS) {
                exceeded = true;
                return;
            }
            if (detail) findings.push([category, message, line]);
        },
    };
}

async function axeViolations(page, targets = false) {
    const axe = require(shelf + "/node_modules/axe-core");
    return withDeadline(async () => {
        if (!await page.evaluate(() => typeof window.axe?.run === "function")) await page.evaluate(axe.source);
        return page.evaluate(async targets => {
            const { violations } = await window.axe.run({ resultTypes: ["violations"] });
            return violations.map(rule => [rule.id, rule.nodes.length, ...(targets === true || (targets === "contrast" && rule.id === "color-contrast")
                ? [rule.nodes.slice(0, targets === true ? 24 : 3).map(node =>
                    (node.target ?? []).flat(3).join(" >> ").slice(0, 320))]
                : [])]);
        }, targets);
    }, 3000);
}

async function exerciseControls(page, setCounting) {
    const submitters = "button:not([type=button], [type=reset]), input:is([type=submit], [type=image])";
    // 最初の候補を固定し、DOM が変わっても別の要素にすり替わらないようにする。
    const fields = page.locator(
        `select:enabled:visible,
         input:enabled:not([readonly], [type=button], [type=submit],
                           [type=reset], [type=image], [type=file]):visible`
    );
    const clickable = page.locator(
        `[onclick], form, ${submitters},
         :is(button, input[type=button]):not(a, a *, :has(a)):visible`
    );
    const mainFrame = page.mainFrame();
    let navigated = false;
    page.on("framenavigated", frame => {
        if (frame === mainFrame) {
            navigated = true;
            setCounting(false);
        }
    });
    page.on("request", request => {
        if (!request.isNavigationRequest()) return;
        try {
            // 外部への送信が遮断された場合も、遷移の開始を検出する。
            if (request.frame() === mainFrame) navigated = true;
        } catch {
            // フレームの作成より先に発行されるリクエストもある。
        }
    });
    const stats = { candidates: 0, attempted: 0, performed: 0, skipped: 0, omitted: 0 };
    let status = "ok";
    try {
        await withDeadline(async () => {
            const snapshot = await page.evaluateHandle(() => ({}));
            try {
                const groups = [["fields", fields, changeField], ["clicks", clickable, clickControl]];
                for (const [key, locator] of groups) {
                    const limit = Math.max(0, CONTROL_CANDIDATES - stats.candidates);
                    stats.candidates += await locator.evaluateAll((nodes, { snapshot, key, limit }) => {
                        snapshot[key] = nodes.slice(0, limit);
                        return nodes.length;
                    }, { snapshot, key, limit });
                }
                setCounting(true);
                // フォーム送信がページを離れる前に値の変更を試す。
                for (const [key, , activate] of groups) {
                    const count = await snapshot.evaluate((groups, key) => groups[key].length, key);
                    for (let index = 0; index < count; index++) {
                        if (navigated || page.isClosed() || stats.performed >= CONTROL_ACTIONS) return;
                        const target = await snapshot.evaluateHandle((groups, [key, index]) => groups[key][index], [key, index]);
                        try {
                            stats.attempted++;
                            if (isolation) {
                                const safe = await isolation.check(target);
                                const form = key === "clicks" && await target.evaluate(node => node.localName === "form");
                                if (safe.deny || form) {
                                    stats.skipped++;
                                    continue;
                                }
                            }
                            let performed = await target.evaluate(activate, submitters);
                            if (performed === null && !navigated && !page.isClosed()) {
                                try {
                                    await target.asElement().click({ timeout: 400 });
                                    performed = true;
                                } catch (error) {
                                    if (error.name !== "TimeoutError" && !navigated && !page.isClosed()) throw error;
                                    // 操作できない要素はスキップとして数える。
                                    performed = false;
                                }
                            }
                            if (performed) {
                                stats.performed++;
                                if (!navigated) await delay(100);
                            } else {
                                stats.skipped++;
                            }
                        } finally {
                            await target.dispose().catch(() => {});
                        }
                    }
                    if (navigated || page.isClosed()) return;
                }
            } finally {
                await snapshot.dispose().catch(() => {});
            }
        }, 5000);
    } catch (error) {
        if (error instanceof DeadlineError) {
            status = "incomplete";
            await page.context().close();
        } else if (!navigated) {
            status = "failed";
        }
    }
    stats.omitted = stats.candidates - stats.attempted;
    if (status === "ok" && !navigated && stats.omitted) status = "incomplete";
    return { status, ...stats };
}

function clickControl(element, submitters) {
    if (!element.isConnected || element.matches(":disabled")) return false;
    const isSubmitter = element.matches(submitters) && element.form;
    const click = () => element.dispatchEvent(new MouseEvent("click", {
        bubbles: true, cancelable: true, composed: true,
    }));
    if (element.matches("form")) {
        let hasSubmitter = false;
        const controls = Object.getOwnPropertyDescriptor(HTMLFormElement.prototype, "elements").get.call(element);
        for (const submitter of controls) {
            if (submitter.matches(submitters)) {
                hasSubmitter = true;
                break;
            }
        }
        // input[type=image] はフォームの elements コレクションに含まれない。
        if (!hasSubmitter) {
            for (const image of document.querySelectorAll('input[type="image"]')) {
                if (image.form === element) {
                    hasSubmitter = true;
                    break;
                }
            }
        }
        const hasClick = element.hasAttribute("onclick");
        if (hasClick && !click()) return true;
        if (!hasSubmitter && element.isConnected) {
            withoutValidation(element, "novalidate", () => {
                HTMLFormElement.prototype.requestSubmit.call(element);
            });
            return true;
        }
        return hasClick;
    } else if (isSubmitter) {
        withoutValidation(element, "formnovalidate", click);
    } else if (element.hasAttribute("onclick")) {
        click();
    } else {
        if (element.closest("a") || element.querySelector("a")) return false;
        return null;
    }
    return true;

    function withoutValidation(control, attribute, action) {
        const alreadySet = control.hasAttribute(attribute);
        if (!alreadySet) control.setAttribute(attribute, "");
        try {
            action();
        } finally {
            if (!alreadySet) control.removeAttribute(attribute);
        }
    }
}

function changeField(element) {
    if (!element.isConnected || element.matches(":disabled, input[readonly]")) return false;
    const select = element instanceof HTMLSelectElement;
    if (select) {
        let first, next;
        for (const option of element.options) {
            if (option.matches(":disabled")) continue;
            first ??= option;
            if (!option.selected) {
                next = option;
                break;
            }
        }
        if (next) next.selected = true;
        else if (element.multiple && first) first.selected = false;
        else return false;
    } else if (element.type === "checkbox" || element.type === "radio") {
        if (element.type === "radio" && element.checked) return false;
        element.checked = !element.checked;
    } else {
        const sampleValues = {
            color: ["#336699", "#663399"], date: ["2026-01-02", "2026-01-03"],
            "datetime-local": ["2026-01-02T12:00", "2026-01-03T12:00"],
            month: ["2026-01", "2026-02"], week: ["2026-W01", "2026-W02"],
            time: ["12:00", "13:00"], number: ["1", "2"],
            range: [element.min || "0", element.max || "100"],
            email: [element.value ? `${element.value}x` : "check-work@example.invalid", ""],
            url: ["https://example.invalid/check-work", ""],
        };
        const original = element.value;
        for (const candidate of sampleValues[element.type] || [`${original}x`, ""]) {
            element.value = candidate;
            if (element.value !== original) break;
        }
        if (element.value === original) return false;
    }
    if (!select) element.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
    element.dispatchEvent(new Event("change", { bubbles: true }));
    return true;
}

function untappableControls(options) {
    const detail = typeof options === "object" ? options.detail : options;
    const explore = typeof options === "object" && options.explore;
    const selector = "button, a[href], input:not([type=hidden]), select, textarea, summary"
        + (explore ? ", [role=button], [role=tab], [role=menuitem], [role=checkbox], [role=switch], [contenteditable=true], [draggable=true]" : "");
    const root = document.scrollingElement;
    const styles = new Map();
    const style = node => {
        if (!styles.has(node)) styles.set(node, getComputedStyle(node));
        return styles.get(node);
    };
    const canScroll = overflow => ["auto", "scroll", "overlay", "visible"].includes(overflow);
    // ルートが visible の場合、body の overflow がビューポートへ伝播する。
    const html = document.documentElement;
    const viewport = document.compatMode === "BackCompat" ? document.body : html;
    const viewportStyle = style(html).overflowX === "visible" &&
        style(html).overflowY === "visible" && document.body ? style(document.body) : style(html);
    const findings = { untappable: [], small: [], untappableCount: 0, smallCount: 0, exceeded: false };
    const deadline = performance.now() + 2000;
    const minTargetSize = 44;
    const largeEnough = rect => rect.width >= minTargetSize && rect.height >= minTargetSize;

    function recordSmallTarget(element, index) {
        const rects = Array.from(element.getClientRects()).filter(rect => rect.width && rect.height);
        if (!rects.length || rects.some(largeEnough)) return;
        // 文中リンクと、十分な大きさのラベルでも操作できる入力欄は除外する。
        if (element.matches("a") && style(element).display === "inline" && element.textContent.trim() &&
            Array.from(element.parentNode.childNodes).some(node =>
                node.nodeType === Node.TEXT_NODE && node.textContent.trim())) return;
        if (Array.from(element.labels || []).some(label =>
            label.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true }) &&
            style(label).pointerEvents !== "none" &&
            Array.from(label.getClientRects()).some(largeEnough))) return;
        const rect = rects.reduce((largest, candidate) =>
            candidate.width * candidate.height > largest.width * largest.height ? candidate : largest);
        findings.smallCount++;
        if (detail) findings.small.push({
            index: index + 1, tag: element.localName,
            width: Math.round(rect.width * 100) / 100, height: Math.round(rect.height * 100) / 100,
        });
    }

    const modal = explore && [...document.querySelectorAll("dialog:modal, [role=dialog][aria-modal=true]")].findLast(
        node => node.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true }));
    for (const [index, element] of document.querySelectorAll(selector).entries()) {
        if (index >= 2000 || performance.now() >= deadline) {
            findings.exceeded = true;
            break;
        }
        if (element.matches(":disabled") || (modal && !modal.contains(element)) ||
            (explore && window.__checkWorkPolicy.classify(element).deny) ||
            element.closest("[inert], dialog:not([open])") ||
            !element.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) continue;
        const ancestors = [];
        let closedDetails = false;
        for (let child = element, parent = child.parentElement; parent;
             child = parent, parent = child.parentElement) {
            if (parent.matches("details:not([open])") && child !== parent.querySelector(":scope > summary")) {
                closedDetails = true;
                break;
            }
            ancestors.push(parent);
        }
        if (closedDetails || !element.getClientRects().length) continue;

        // 絶対配置や固定配置は、包含ブロックより内側の overflow で切られない。
        const clips = [];
        let containingBlock = null;
        let outsideFlow = false;
        for (const node of [element, ...ancestors]) {
            if (node === containingBlock) outsideFlow = false;
            const css = style(node);
            if (node !== element && !outsideFlow && node !== root && node !== html &&
                css !== viewportStyle && !["inline", "contents"].includes(css.display) &&
                (css.overflowX !== "visible" || css.overflowY !== "visible")) {
                clips.push(node);
            }
            if (!outsideFlow && ["absolute", "fixed"].includes(css.position)) {
                outsideFlow = true;
                containingBlock = node.offsetParent;
            }
        }

        function inspectPosition() {
            const bounds = {
                left: 0, top: 0, right: viewport.clientWidth, bottom: viewport.clientHeight,
            };
            for (const clip of clips) {
                const css = style(clip);
                const rect = clip.getBoundingClientRect();
                const scaleX = rect.width / (clip.offsetWidth || rect.width || 1);
                const scaleY = rect.height / (clip.offsetHeight || rect.height || 1);
                const x = rect.left + clip.clientLeft * scaleX;
                const y = rect.top + clip.clientTop * scaleY;
                if (css.overflowX !== "visible") {
                    bounds.left = Math.max(bounds.left, x);
                    bounds.right = Math.min(bounds.right, x + clip.clientWidth * scaleX);
                }
                if (css.overflowY !== "visible") {
                    bounds.top = Math.max(bounds.top, y);
                    bounds.bottom = Math.min(bounds.bottom, y + clip.clientHeight * scaleY);
                }
            }
            const rects = Array.from(element.getClientRects()).filter(rect => rect.width && rect.height);
            if (!rects.length) return null;
            const edges = new Set();
            let reachable = false;
            let visible = false;
            let blocker = null;
            for (const rect of rects) {
                for (const edge of ["left", "top", "right", "bottom"]) {
                    const direction = edge === "left" || edge === "top" ? 1 : -1;
                    if ((bounds[edge] - rect[edge]) * direction > 0.5) edges.add(edge);
                }
                const left = Math.max(rect.left, bounds.left);
                const top = Math.max(rect.top, bounds.top);
                const width = Math.min(rect.right, bounds.right) - left;
                const height = Math.min(rect.bottom, bounds.bottom) - top;
                if (width <= 0 || height <= 0) continue;
                visible = true;
                if (reachable) continue;
                for (const y of [0.5, 0.2, 0.8]) {
                    for (const x of [0.5, 0.2, 0.8]) {
                        const hit = document.elementFromPoint(left + width * x, top + height * y);
                        const label = hit?.closest("label");
                        if (element.contains(hit) || label?.control === element) {
                            reachable = true;
                            break;
                        }
                        blocker ??= hit?.localName;
                    }
                    if (reachable) break;
                }
            }
            if (edges.size) return { reason: visible ? "clipped" : "outside", edges: [...edges] };
            return reachable ? null : { reason: "covered", blocker: blocker ?? null };
        }

        let finding = inspectPosition();
        if (!finding) {
            recordSmallTarget(element, index);
            continue;
        }
        const scrolls = [...new Set([...ancestors, root])].filter(Boolean).map(node => ({
            node, left: node.scrollLeft, top: node.scrollTop,
            css: node === root ? viewportStyle : style(node),
        }));
        const scrollTo = (node, left, top) => {
            if (node.scrollLeft === left && node.scrollTop === top) return;
            node.scrollTo({ left, top, behavior: "instant" });
        };
        try {
            for (const alignment of ["nearest", "center"]) {
                element.scrollIntoView({ block: alignment, inline: alignment, behavior: "instant" });
                // scrollIntoView は overflow:hidden の軸も動かすため、その軸だけ戻す。
                for (const { node, left, top, css } of scrolls) {
                    scrollTo(node, canScroll(css.overflowX) ? node.scrollLeft : left,
                        canScroll(css.overflowY) ? node.scrollTop : top);
                }
                const afterScroll = inspectPosition();
                if (!afterScroll) {
                    finding = null;
                    recordSmallTarget(element, index);
                    break;
                }
                if (finding.reason === "outside" ||
                    (finding.reason === "clipped" && afterScroll.reason === "covered")) {
                    finding = afterScroll;
                }
            }
        } finally {
            for (const { node, left, top } of scrolls) scrollTo(node, left, top);
        }
        if (finding) {
            findings.untappableCount++;
            if (detail) findings.untappable.push({ index: index + 1, tag: element.localName,
                ...(explore ? { target: window.__checkWorkProbe.selector(element),
                    classHint: element.classList[0]?.slice(0, 60) } : {}), ...finding });
        }
    }
    return findings;
}

function invisibleIcons() {
    const svgNamespace = "http://www.w3.org/2000/svg";
    const shapes = "path, rect, circle, ellipse, line, polyline, polygon, text, use, image, foreignObject";
    const definitions = "defs, symbol, clipPath, mask, marker, pattern";
    const counts = { svg_namespace: 0, svg_no_geometry: 0, img_load_failed: 0 };
    for (const svg of document.querySelectorAll("*|svg")) {
        if (svg.namespaceURI !== svgNamespace) {
            counts.svg_namespace++;
            continue;
        }
        if (!svg.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) continue;
        const { width, height } = svg.getBoundingClientRect();
        if (width <= 0 || height <= 0) continue;
        // 空のプレースホルダーや定義専用 SVG は描画を意図していない。
        let hasShape = false;
        for (const shape of svg.querySelectorAll(shapes)) {
            if (shape.namespaceURI === svgNamespace && !shape.closest(definitions)) {
                hasShape = true;
                break;
            }
        }
        if (!hasShape) continue;
        try {
            const box = svg.getBBox();
            // 水平線や垂直線は片方の寸法が 0 でも描画できる。
            if (box.width === 0 && box.height === 0) counts.svg_no_geometry++;
        } catch {
            counts.svg_no_geometry++;
        }
    }
    for (const img of document.querySelectorAll("img")) {
        if (!(img instanceof HTMLImageElement) || !img.complete || img.naturalWidth !== 0) continue;
        const src = img.currentSrc || img.getAttribute("src")?.trim();
        if (src && !/^data:/i.test(src)) counts.img_load_failed++;
    }
    return counts;
}

async function offlineContext(browser, javaScriptEnabled = true) {
    const context = await browser.newContext({
        viewport: { width: 414, height: 794 },
        deviceScaleFactor: 2,
        hasTouch: true,
        offline: true,
        serviceWorkers: "block",
        acceptDownloads: false,
        javaScriptEnabled,
    });
    if (isolation) await isolation.configure(context);
    else await context.route(/^(https?|ftp):/i, route => route.abort());
    await context.routeWebSocket(/.*/, socket => socket.close());
    return context;
}

async function newPage(context) {
    const page = await context.newPage();
    if (isolation) isolation.initialize(page);
    else page.on("dialog", dialog => dialog.dismiss().catch(() => {}));
    return page;
}

async function capture(page, filename) {
    await page.screenshot({ path: filename, type: "png", timeout: 5000 });
}

async function captureState(browser, label, selector) {
    let context, page;
    let stage = "load";
    const png = `${label}.png`;
    try {
        context = await offlineContext(browser);
        page = await newPage(context);
        await load(page);
        stage = "click";
        const target = page.locator(selector);
        if (isolation && (await isolation.check(target)).deny) return { label, reason: "安全上の省略" };
        await target.click({ timeout: 3000 });
        if (page.url().split("#")[0] !== url) return { label, reason: "画面遷移" };
        stage = "capture";
        await capture(page, path.join(staging, png));
        return { label, png };
    } catch (error) {
        const failure = { label, reason: "操作または撮影に失敗" };
        if (stage !== "click" && error.name === "TimeoutError") {
            failure.reason = "読み込みまたは撮影が制限時間を超過";
            failure.incomplete = true;
        }
        if (focusImages && page?.url().split("#")[0] === url) {
            try {
                failure.png = `${label}.failure.png`;
                await capture(page, path.join(staging, failure.png));
            } catch {
                delete failure.png;
            }
        }
        return failure;
    } finally {
        if (context) await context.close();
    }
}

async function storageErrors(browser, fault) {
    const context = await offlineContext(browser);
    const diagnostics = collectDiagnostics();
    try {
        const page = await newPage(context);
        let count = 0;
        let counting = true;
        let triggered = false;
        await page.exposeBinding("__checkWorkStorageFault", ({ frame }) => {
            if (counting && frame === page.mainFrame()) triggered = true;
        });
        await page.addInitScript(mode => {
            const reportFault = window.__checkWorkStorageFault;
            const localStorageProperty = Object.getOwnPropertyDescriptor(window, "localStorage");
            if (mode === "getter") {
                Object.defineProperty(window, "localStorage", {
                    ...localStorageProperty,
                    get() {
                        void reportFault?.();
                        throw new DOMException("localStorage を取得できません", "SecurityError");
                    },
                });
            } else {
                const original = Object.getOwnPropertyDescriptor(Storage.prototype, "setItem");
                Object.defineProperty(Storage.prototype, "setItem", {
                    ...original,
                    value: function setItem(key, value) {
                        let storage;
                        try {
                            storage = localStorageProperty.get.call(window);
                        } catch {
                            return original.value.apply(this, arguments);
                        }
                        if (this === storage) {
                            void reportFault?.();
                            throw new DOMException("localStorage に保存できません", "QuotaExceededError");
                        }
                        return original.value.apply(this, arguments);
                    },
                });
            }
        }, fault);
        const category = fault === "getter" ? "localStorage 取得時エラー" : "localStorage setItem 時エラー";
        page.on("pageerror", error => {
            if (!counting) return;
            count++;
            diagnostics.add(category, error.message, detail ? errorLine(error) : null);
        });
        await load(page);
        await delay(100);
        const interaction = await domWithinBudget(page)
            ? await exerciseControls(page, active => { counting = active; })
            : { status: "incomplete" };
        return { count, triggered, interaction, findings: diagnostics.findings, exceeded: diagnostics.exceeded };
    } finally {
        await context.close();
    }
}

function errorLine(error) {
    const position = (error.stack || "").split("\n").slice(1)
        .filter(frame => !frame.includes("(eval at "))
        .map(frame => frame.split(url + ":", 2)[1])
        .find(Boolean);
    const line = position?.match(/^(\d+):\d+/)?.[1];
    return line ? Number(line) : null;
}

async function inspectSvg(browser) {
    const context = await offlineContext(browser, false);
    const page = await newPage(context);
    const data = fs.readFileSync(0).toString("base64");
    const decoded = await withDeadline(() => page.evaluate(async source => {
        const image = new Image();
        image.src = "data:image/svg+xml;base64," + source;
        try {
            await image.decode();
            return true;
        } catch {
            return false;
        }
    }, data), 5000);
    return { status: "ok", decoded };
}

async function inspect() {
    let suite;
    if (interactionSuite) {
        const { createSuite } = require(path.join(interactionSuite.directory, "interaction_suite.cjs"));
        try {
            suite = createSuite(interactionSuite.profile, { withDeadline, offlineContext, newPage, url, load, isolation },
                interactionSuite.replay?.profile);
        } catch (error) {
            return { status: "profile_error", reason: error.message };
        }
    }
    let browser;
    try {
        const { chromium } = require(shelf + "/node_modules/playwright");
        browser = await chromium.launch({
            timeout: 5000,
            args: [
                // 解決できないプロキシを指定し、直接接続への迂回も防ぐ。
                "--proxy-server=http://offline.invalid:9",
                "--proxy-bypass-list=<-loopback>",
                "--host-resolver-rules=MAP * ~NOTFOUND",
                "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            ],
        });
    } catch (error) {
        if (error.code === "MODULE_NOT_FOUND" || /Executable doesn't exist/.test(error.message)) {
            return { status: "unavailable" };
        }
        return { status: "check_error" };
    }

    try {
        if (url === "svg") return await inspectSvg(browser);
        const context = await offlineContext(browser);
        const page = await newPage(context);
        let interacting = false;
        const counts = { console_errors: 0, page_errors: 0, interaction_errors: 0 };
        const diagnostics = collectDiagnostics();
        function recordError(key, category, message, line) {
            if (interacting) {
                counts.interaction_errors++;
                category = `操作時エラー ${category}`;
            } else {
                counts[key]++;
            }
            diagnostics.add(category, message, line);
        }
        page.on("console", message => {
            if (message.type() !== "error") return;
            const location = detail || isolation ? message.location() : {};
            if (isolation && /^Failed to load resource:/.test(message.text())
                && /\.(?:mp3|wav|ogg|oga|m4a|aac|flac)(?:[?#]|$)/i.test(location.url || "")) return;
            const line = location.url === url ? location.lineNumber + 1 : null;
            recordError("console_errors", "コンソールエラー", message.text(), line);
        });
        page.on("pageerror", error => {
            recordError("page_errors", "ページエラー", error.message, detail ? errorLine(error) : null);
        });
        await load(page);
        const overflow = await page.evaluate(() => (
            (document.scrollingElement || document.documentElement).scrollWidth
            - window.innerWidth
        ));
        const result = { status: "ok", overflow_px: overflow };
        const checks = result.checks = { axe: "not_run", interaction: "not_run", storage: "not_run" };
        if (shot || captures) {
            result.viewport_css_px = page.viewportSize();
            try {
                await capture(page, shot || path.join(staging, "initial.png"));
                if (captures) result.captures = [{ label: "initial", png: "initial.png" }];
            } catch (error) {
                const timedOut = error.name === "TimeoutError";
                if (shot) return { status: timedOut ? "incomplete" : "screenshot_error" };
                result.captures = [{ label: "initial", reason: timedOut ? "撮影が制限時間を超過" : "撮影に失敗" }];
                if (timedOut) checks.screenshot = "incomplete";
            }
        }
        let domOk = false;
        try {
            domOk = await domWithinBudget(page);
            if (!domOk) checks.DOM = "incomplete";
        } catch (error) {
            if (!(error instanceof DeadlineError)) throw error;
            checks.DOM = "incomplete";
            await context.close();
        }
        if (domOk) {
            try {
                result.invisible_icon_types = await withDeadline(() => page.evaluate(invisibleIcons), 3000);
                result.invisible_icons = Object.values(result.invisible_icon_types).reduce((a, b) => a + b, 0);
                const controls = await withDeadline(() => page.evaluate(untappableControls, detail), 3500);
                result.untappable_controls = controls.untappableCount;
                result.small_tap_targets = controls.smallCount;
                if (controls.exceeded) checks.DOM = "incomplete";
                if (detail) await addGeometryDetails(controls);
            } catch (error) {
                if (!(error instanceof DeadlineError)) throw error;
                checks.DOM = "incomplete";
                await context.close();
                domOk = false;
            }
        }
        async function addGeometryDetails(controls) {
            if (controls.untappable.length) result.untappable_control_details = controls.untappable;
            if (controls.small.length) result.small_tap_target_details = controls.small;
            for (const control of controls.untappable) {
                diagnostics.findings.push(["押せない操作候補", `<${control.tag}> 操作候補 ${control.index}`, null]);
            }
            if (controls.small.length) {
                const first = controls.small[0];
                diagnostics.findings.push(["小さいタップ対象", `<${first.tag}> 操作候補 ${first.index} ${first.width}×${first.height}px`, null]);
            }
            if (overflow > 0) {
                const culprit = await withDeadline(() => page.evaluate(() => {
                    for (const element of document.querySelectorAll("body, body *")) {
                        if (element.getBoundingClientRect().right > window.innerWidth) {
                            return `<${element.localName}> の右端が画面外`;
                        }
                    }
                    return "文書全体";
                }), 2000);
                diagnostics.findings.push(["横はみ出し", culprit, null]);
            }
        }
        if (domOk) {
            try {
                const violations = await axeViolations(page, "contrast");
                result.axe_violations = violations.reduce((total, [, count]) => total + count, 0);
                result.axe_rules = violations;
                checks.axe = "ok";
            } catch (error) {
                if (error instanceof DeadlineError) {
                    checks.axe = "incomplete";
                    await context.close();
                    domOk = false;
                } else {
                    checks.axe = error.code === "MODULE_NOT_FOUND" ? "unavailable" : "failed";
                }
            }
        }
        if (domOk && !isolation) {
            const interaction = await exerciseControls(page, active => { interacting = active; });
            checks.interaction = interaction.status;
            if (interaction.candidates || interaction.status !== "ok") result.interaction = interaction;
        }
        await context.close();
        if (domOk && !isolation) result.interaction_errors = counts.interaction_errors;
        result.console_errors = counts.console_errors;
        result.page_errors = counts.page_errors;
        if (usesStorage && !interactionSuite?.replay) {
            const faults = ["getter", "set_item"];
            let probes;
            if (isolation) {
                probes = [];
                for (const fault of faults) probes.push((await Promise.allSettled([storageErrors(browser, fault)]))[0]);
            } else {
                probes = await Promise.allSettled(faults.map(fault => storageErrors(browser, fault)));
            }
            const states = probes.map(probe => probe.status === "fulfilled" ? probe.value.interaction.status
                : probe.reason instanceof DeadlineError || probe.reason?.name === "TimeoutError" ? "incomplete" : "failed");
            checks.storage = states.includes("incomplete") ? "incomplete" : states.includes("failed") ? "failed" : "ok";
            result.local_storage_errors = Object.fromEntries(faults.map((fault, index) => [
                fault, probes[index].status === "fulfilled" ? probes[index].value.count : null,
            ]));
            result.local_storage_faults_triggered = Object.fromEntries(faults.map((fault, index) => [
                fault, probes[index].status === "fulfilled" ? probes[index].value.triggered : null,
            ]));
            for (const probe of probes) {
                if (probe.status === "fulfilled") {
                    if (probe.value.exceeded) checks.diagnostics = "incomplete";
                    for (const finding of probe.value.findings) diagnostics.findings.push(finding);
                }
            }
            if (checks.storage === "incomplete" || probes.some(probe => probe.value?.interaction.omitted > 0)) {
                result.storage_interaction = Object.fromEntries(faults.map((fault, index) => [
                    fault, probes[index].value?.interaction || { status: states[index] },
                ]));
            }
        }
        if (captures) {
            for (const [label, selector] of captures) {
                const captured = await captureState(browser, label, selector);
                if (captured.incomplete) checks.screenshot = "incomplete";
                result.captures.push(captured);
            }
        }
        if (suite) {
            const { Exploration } = require(path.join(interactionSuite.directory, "interaction_explore.cjs"));
            let decodePNG;
            try {
                const { PNG } = require(shelf + "/node_modules/playwright-core/lib/utilsBundle.js");
                decodePNG = PNG.sync.read;
            } catch {}
            const exploration = new Exploration(browser, {
                isolation, offlineContext, newPage, load: (page, reload, options) => isolation.load(page, reload, options),
                url, decodePNG, errorLine, axeViolations, untappableControls, changeField, withDeadline,
            }, {
                seed: interactionSuite.replay?.seed ?? interactionSuite.profile.seed ?? 1,
                seedApp: interactionSuite.replay?.seed_app ?? interactionSuite.profile.seedApp ?? false,
                replay: interactionSuite.replay?.auto,
            });
            result.exploration = await exploration.run();
            result.interaction_errors = result.exploration.issues.filter(issue =>
                issue.steps.length && ["page-error", "console-error"].includes(issue.code)).length;
            result.interaction_suite = await suite(browser);
            checks.interaction = result.exploration.required_unverified.length ? "unverified" : "ok";
        }
        if (detail) result.findings = diagnostics.findings;
        if (diagnostics.exceeded) checks.diagnostics = "incomplete";
        return result;
    } finally {
        await browser.close();
    }
}

inspect().then(
    result => process.stdout.write(JSON.stringify(result)),
    error => process.stdout.write(JSON.stringify({ status:
        error instanceof DeadlineError || error.name === "TimeoutError" ? "incomplete" : "check_error" })),
);
"""


class CheckError(Exception):
    status = "failed"


class CheckUnavailable(CheckError):
    status = "unavailable"


class CheckIncomplete(CheckError):
    status = "incomplete"


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise CheckError(f"引数が不正です（{message}）")


def bounded_read(source, limit, name):
    if os.fstat(source.fileno()).st_size > limit:
        raise CheckIncomplete(f"{name} が容量上限（{limit:,}バイト）を超えました。")
    data = source.read(limit + 1)
    if len(data) > limit:
        raise CheckIncomplete(f"{name} が容量上限（{limit:,}バイト）を超えました。")
    return data


def run_tool(command, name, *, env=None, allowed=(0,), cwd=None, source=None, source_path=None,
             capture_stdout=True, capture_stderr=False, timeout=20, browser_process=False):
    try:
        with ExitStack() as stack:
            def stream(capture):
                return stack.enter_context(tempfile.TemporaryFile(dir=Path.cwd())) if capture else subprocess.DEVNULL

            stdout, stderr = stream(capture_stdout), stream(capture_stderr)
            stdin = stack.enter_context(source_path.open("rb")) if source_path is not None else None
            if browser_process and os.name == "posix":
                with subprocess.Popen(
                    command, stdin=subprocess.PIPE if source is not None else stdin,
                    stdout=stdout, stderr=stderr, cwd=cwd, env=env, start_new_session=True,
                ) as child:
                    try:
                        child.communicate(input=source, timeout=timeout)
                    except subprocess.TimeoutExpired:
                        # Playwright の SIGTERM ハンドラーにブラウザーを閉じる時間を与える。
                        try:
                            child.terminate()
                            try:
                                child.wait(timeout=2)
                            except subprocess.TimeoutExpired:
                                pass
                            # 親が先に終了しても同じグループの子孫が残り得る。
                            os.killpg(child.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        raise
                process = subprocess.CompletedProcess(command, child.returncode)
            else:
                process = subprocess.run(
                    command, stdin=stdin, stdout=stdout, stderr=stderr,
                    cwd=cwd, input=source, env=env, timeout=timeout, check=False,
                )
            for key, output in (("stdout", stdout), ("stderr", stderr)):
                if output != subprocess.DEVNULL:
                    output.seek(0)
                    setattr(process, key, bounded_read(output, REPORT_BYTES, f"{name} の {key}"))
    except subprocess.TimeoutExpired:
        raise CheckIncomplete(f"{name} が制限時間内に完了しませんでした。") from None
    except OSError as error:
        raise CheckError(f"{name} を実行できません（{error.strerror}）。") from None

    if process.returncode not in allowed:
        raise CheckError(f"{name} が異常終了しました（終了コード {process.returncode}）。")
    return process


def run_json(command, name, *, output_path=None, **options):
    process = run_tool(command, name, capture_stdout=output_path is None, **options)
    try:
        if output_path is not None:
            with output_path.open("rb") as report:
                data = json.loads(bounded_read(report, REPORT_BYTES, f"{name} の JSON"))
            # html-validate は診断のない stdin を結果配列から省く。
            if name == "html-validate" and data == [] and process.returncode == 0 and "--stdin" in command:
                return [{"filePath": "/dev/stdin", "messages": [], "errorCount": 0}]
            return data
        return json.loads(process.stdout)
    except (OSError, ValueError, RecursionError):
        raise CheckError(f"{name} の JSON を読み取れません。") from None


def file_info(path, limit=None):
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as source:
        if limit is not None and os.fstat(source.fileno()).st_size > limit:
            raise CheckIncomplete(f"入力が容量上限（{limit:,}バイト）を超えました。")
        for block in iter(lambda: source.read(65536), b""):
            size += len(block)
            if limit is not None and size > limit:
                raise CheckIncomplete(f"入力が容量上限（{limit:,}バイト）を超えました。")
            digest.update(block)
    return {"size_bytes": size, "sha256_12": digest.hexdigest()[:12]}


class Findings(dict):
    def __init__(self, detailed):
        super().__init__()
        self.detailed = detailed
        self.exceeded = False
        self.line_count = 0
        self.summary_only = False
        self.selection_rules = Counter()
        self.brief = False
        self.truncated = False


def add_finding(detail, kind, line=None):
    if detail is None:
        return
    limited = isinstance(detail, Findings)
    if limited and detail.summary_only and kind != CANVAS_TEXT_WARNING:
        return
    group = detail.get(kind)
    if group is None:
        if limited and len(detail) >= DETAIL_GROUPS and not (
                detail.brief and not detail.detailed and kind == CANVAS_TEXT_WARNING):
            if detail.brief and not detail.detailed:
                # 通常 JSON で収集しない内訳の省略は終了値に影響させない。
                detail.truncated = True
                return
            detail.exceeded = True
            return
        group = detail[kind] = {"count": 0, "lines": []}
    group["count"] += 1
    if type(line) is int and line > 0:
        lines = group["lines"]
        if not limited:
            lines.append(line)
        elif detail.detailed or kind == CANVAS_TEXT_WARNING:
            if len(lines) < DETAIL_LINES and detail.line_count < DETAIL_TOTAL_LINES:
                lines.append(line)
                detail.line_count += 1
            else:
                detail.exceeded = True
        elif len(lines) < 3 or line < lines[-1]:
            insort(lines, line)
            del lines[3:]


def html_check(path, shelf, detail=None):
    preferred = shelf / "bin" / "html-check"
    executable = shutil.which(str(preferred)) or shutil.which("html-check")
    if not executable:
        raise CheckUnavailable("html-check が見つかりません。")
    data = run_json([executable, str(path), "--json"], "html-check", allowed=(0, 1))
    try:
        summary = data["summary"]
        files = data["files"]
        errors = summary["errors"]
        warnings = summary["warnings"]
        if len(files) != 1 or any(
            type(count) is not int or count < 0 for count in (errors, warnings)
        ):
            raise ValueError
        warning_codes = Counter()
        for item in files[0]["findings"]:
            if item["level"] == "warning":
                code = item["code"]
                warning_codes[code] += 1
                add_finding(detail, f"html-check {code}", item.get("line"))
            elif item["level"] == "error":
                add_finding(detail, f"html-check エラー {item['code']}", item.get("line"))
    except (KeyError, TypeError, ValueError):
        raise CheckError("html-check の JSON に必要な検査結果がありません。") from None
    return {
        "errors": errors,
        "warnings": warnings,
        "top_warnings": dict(warning_codes.most_common(3)),
    }, warning_codes


def storage_fault_probes_passed(browser, checks):
    if (browser["status"] != "ok" or checks["storage"] != "ok"
            or any(run.get("omitted") for run in browser.get("storage_interaction", {}).values())):
        return False
    errors = browser.get("local_storage_errors", {})
    triggered = browser.get("local_storage_faults_triggered", {})
    return all(type(errors.get(fault)) is int and errors[fault] == 0 and triggered.get(fault) is True
               for fault in STORAGE_FAULTS)


def report_storage_warning(static, warning_codes, browser, checks, detail, *, local_only):
    count = warning_codes.pop(WEB_STORAGE_WARNING)
    static["warnings"] -= count
    static["top_warnings"] = dict(warning_codes.most_common(3))
    info = {"count": count}
    group = detail.pop(f"html-check {WEB_STORAGE_WARNING}", None)
    if group and detail.detailed:
        info["lines"] = sorted(group["lines"])
    if local_only and storage_fault_probes_passed(browser, checks):
        info["reason"] = "local_storage_fault_probes_passed"
        static["downgraded_warnings"] = {WEB_STORAGE_WARNING: info}
    else:
        static["advisories"] = {WEB_STORAGE_WARNING: info}


@dataclass
class InlineSource:
    text: str
    line: int
    attribute: bool = False
    module: bool = False
    vendor_line: int = 0

    def html_line(self, relative_line):
        if type(relative_line) is not int or relative_line < 1:
            return None
        return self.line if self.attribute else self.line + relative_line - 1


class InlineContent(HTMLParser):
    def __init__(self, detail=None, *, check_links=False):
        super().__init__()
        self.detail = detail
        self.scripts = []
        self.styles = []
        self.unsafe_links = 0
        self.has_script_src = False
        self.content = None
        self.module = False
        self.vendor_line = 0
        self.check_links = check_links
        self.anchor_names = set()
        self.anchor_links = []
        self.anchor_base = None
        self.anchor_capped = False
        self.in_template = 0

    def add_source(self, sources, source):
        if len(self.scripts) + len(self.styles) >= INLINE_BLOCKS:
            raise CheckIncomplete(f"インライン CSS と JS が上限（{INLINE_BLOCKS:,}ブロック）を超えました。")
        sources.append(source)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        line, _ = self.getpos()
        if self.check_links:
            if tag == "template":
                self.in_template += 1
            elif not self.in_template:
                self.collect_anchor(tag, attrs, line)
        if tag in ("a", "area") and "href" in attrs:
            target = (attrs.get("target") or "").lower()
            rel = (attrs.get("rel") or "").lower().split()
            if target == "_blank" and "noopener" not in rel:
                self.unsafe_links += 1
                add_finding(self.detail, "JS 静的警告 target=_blank", line)
        for name, value in attrs.items():
            if value and name.startswith("on"):
                self.add_source(self.scripts, InlineSource(value, line, attribute=True))
        if attrs.get("style"):
            self.add_source(self.styles, InlineSource(f"a {{ {attrs['style']} }}", line, attribute=True))
        if tag == "style":
            self.content = self.styles
        if tag == "script" and "src" in attrs:
            self.has_script_src = True
        if tag == "script" and "src" not in attrs:
            script_type = (attrs.get("type") or "").split(";", 1)[0].strip().lower()
            if (not script_type or script_type == "module"
                    or script_type.endswith(("/javascript", "/ecmascript"))):
                self.content = self.scripts
                self.module = script_type == "module"
                self.vendor_line = line if VENDOR_SCRIPT_ATTRIBUTE in attrs else 0

    def collect_anchor(self, tag, attrs, line):
        if tag == "base" and "href" in attrs and self.anchor_base is None:
            self.anchor_base = attrs["href"] or ""
        for name in (attrs.get("id"), attrs.get("name") if tag == "a" else None):
            if name:
                if len(self.anchor_names) >= 20000:
                    self.anchor_capped = True
                else:
                    self.anchor_names.add(name)
        href = attrs.get("href")
        if tag in ("a", "area") and href and "#" in href:
            if len(self.anchor_links) >= 5000 or len(href) > 2048:
                self.anchor_capped = True
            else:
                self.anchor_links.append((href.strip(), line))

    def anchors(self, source):
        try:
            base = urljoin(source, self.anchor_base or "")
        except ValueError:
            return {"status": "UNVERIFIED", "counts": {"UNVERIFIED": len(self.anchor_links)},
                    "capped": self.anchor_capped, "missing": []}
        origin = urlsplit(source)
        counts = Counter()
        missing = {}
        for href, line in self.anchor_links:
            try:
                target = urlsplit(urljoin(base, href))
                if (target.scheme, target.netloc, unquote(target.path), target.query) != (
                    origin.scheme, origin.netloc, unquote(origin.path), origin.query,
                ):
                    continue
                if target.fragment in self.anchor_names:
                    counts["PASS"] += 1
                    continue
                if re.search(r"%(?![\da-fA-F]{2})", target.fragment):
                    raise ValueError()
                fragment = unquote(target.fragment, errors="strict")
            except ValueError:
                counts["UNVERIFIED"] += 1
                continue
            if fragment in self.anchor_names or not fragment or fragment.lower() == "top":
                counts["PASS"] += 1
            elif fragment.startswith(("/", "!")) or ":~:" in fragment:
                counts["UNVERIFIED"] += 1
            else:
                counts["FAIL"] += 1
                if fragment in missing:
                    if len(missing[fragment]) < 5:
                        missing[fragment].append(line)
                elif len(missing) < 120:
                    missing[fragment] = [line]
                else:
                    self.anchor_capped = True
        status = ("FAIL" if counts["FAIL"] else "UNVERIFIED" if self.anchor_capped or counts["UNVERIFIED"]
                  else "PASS" if counts["PASS"] else "SKIP")
        return {"status": status, "counts": dict(counts), "capped": self.anchor_capped,
                "missing": [{"target": fragment, "lines": lines} for fragment, lines in missing.items()]}

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag == "template" and self.in_template:
            self.in_template -= 1
        if tag in ("style", "script"):
            self.content = None
            self.module = False
            self.vendor_line = 0

    def handle_data(self, data):
        if self.content is not None:
            line, _ = self.getpos()
            self.add_source(self.content, InlineSource(
                data, line, module=self.module, vendor_line=self.vendor_line,
            ))


JS_TOKEN = re.compile(
    r"(?P<comment>//[^\r\n]*|/\*[\s\S]*?\*/)"
    r"""|(?P<string>"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*')"""
    r"|(?P<template>`(?:\\[\s\S]|[^`\\])*`)"
    r"|(?:\d[\w.]*|\.\d+)"
    r"|(?P<name>[\w$]+)"
    r"|===?|=>|\+=|[^\s]"
)
JS_LITERAL_NAMES = {"true", "false", "null"}
JS_CONTINUATION = {"+", "?", ":", "(", "[", "{", "."}
JS_TEMPLATE_PART = re.compile(r"\\[\s\S]|(?P<interpolation>\$\{)")
JS_SECRET_NAME = re.compile(r"TOKEN|SECRET|API_KEY|PASSWORD", re.IGNORECASE)
SECRET_PATTERN_WARNING = "JS 静的警告 シークレット形式"
CANVAS_TEXT_RULE = "Canvas fillText の fillStyle 未指定"
CANVAS_TEXT_WARNING = f"JS 静的警告 {CANVAS_TEXT_RULE}"
CANVAS_STYLE_LOOKBACK_LINES = 5
CANVAS_STYLE_BOUNDARIES = {"fill", "fillRect", "reset", "restore"}
CANVAS_MEMBERS = CANVAS_STYLE_BOUNDARIES | {"fillStyle", "fillText"}
JS_DELIMITERS = {"(": ")", "[": "]", "{": "}"}
JS_CONTROL_HEADERS = {"if", "for", "while", "with", "switch", "catch"}
# 形式によるヒューリスティック。マッチの文字列は検査結果に保持しない。
SECRET_PATTERN = re.compile(
    r"(?<![\w-])(?:"
    r"sk_(?:live|test)_[A-Za-z0-9]{16,}(?![\w-])"
    r"|ghp_[A-Za-z0-9]{20,}(?![\w-])"
    r"|github_pat_[A-Za-z0-9_]{20,}(?![\w-])"
    r"|AKIA[A-Z0-9]{16}(?![\w-])"
    r"|xox[bp]-[A-Za-z0-9-]{12,}(?![\w-])"
    r")"
    r"|-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"
    r"|(?i:https://hooks\.slack\.com)/(?:services|triggers)/[A-Za-z0-9_-]+/"
    r"[A-Za-z0-9_-]+/[A-Za-z0-9_-]+"
    r"|(?i:https://(?:(?:canary|ptb)\.)?discord(?:app)?\.com)/api/"
    r"(?:v[0-9]+/)?webhooks/[0-9]+/[A-Za-z0-9_-]+"
)


def scan_secret_patterns(html):
    lines = []
    values = set()
    line = 1
    previous = 0
    for match in SECRET_PATTERN.finditer(html):
        if len(lines) >= DETAIL_TOTAL_LINES:
            raise CheckIncomplete("シークレット形式の検出件数が上限を超えました。")
        line += html.count("\n", previous, match.start())
        lines.append(line)
        values.add(match[0])
        previous = match.start()
    return {"count": len(lines), "lines": lines}, values


def safe_diagnostic(message, detected_values=()):
    if SECRET_PATTERN.search(message) or any(value in message for value in detected_values):
        return "（シークレット形式を含むため非表示）"
    return message


def dynamic_rhs(source, tokens, start):
    depth = 0
    for index in range(start, len(tokens)):
        token = tokens[index]
        value = token[0]
        if depth == 0 and value in (";", ",", ")", "]", "}"):
            return False
        if index > start and depth == 0:
            previous = tokens[index - 1]
            gap = source[previous.end():token.start()]
            if ("\n" in gap or "\r" in gap) and not JS_CONTINUATION.intersection((previous[0], value)):
                return False
        if token.lastgroup == "name" and value not in JS_LITERAL_NAMES:
            return True
        if token.lastgroup == "template" and any(
            part.lastgroup == "interpolation" for part in JS_TEMPLATE_PART.finditer(value)
        ):
            return True
        if value in ("(", "[", "{"):
            depth += 1
        elif value in (")", "]", "}"):
            depth -= 1
    return False


def canvas_member(tokens, index):
    if not index or index + 2 >= len(tokens):
        return None
    receiver_end = index - 1
    if tokens[receiver_end].lastgroup != "name":
        return None
    property_token = tokens[index + 1]
    name = property_token[0]
    following = index + 2
    if tokens[index][0] == "[":
        if property_token.lastgroup != "string" or tokens[following][0] != "]":
            return None
        name = name[1:-1]
        following += 1
    if name not in CANVAS_MEMBERS or following >= len(tokens):
        return None
    start = receiver_end
    while start >= 2 and tokens[start - 1][0] == "." and tokens[start - 2].lastgroup == "name":
        start -= 2
    if start and tokens[start - 1][0] in {".", "#"}:
        return None
    receiver = tuple(token[0] for token in tokens[start:receiver_end + 1])
    return receiver, name, start, following


def canvas_style_statement(source, tokens, start, control_ends):
    if start == 0:
        return True
    previous = tokens[start - 1]
    if previous[0] in {";", "{", "}"}:
        return True
    # ASI で区切られた代入も認める。波括弧のない制御文の本体は除く。
    return (
        start - 1 not in control_ends
        and previous[0] not in {"else", "do", "yield", "await", "throw"}
        and (previous.lastgroup in {"name", "string", "template"}
             or previous[0] in {")", "]"} or previous[0][0].isdigit())
        and "\n" in source[previous.end():tokens[start].start()]
    )


def canvas_text_findings(source, tokens):
    # 内側のブロックや式での代入を、外側の描画の根拠にしない。
    scopes = [("", False, {})]
    control_ends = set()
    line = 1
    offset = 0
    for index, token in enumerate(tokens):
        line += source.count("\n", offset, token.start())
        offset = token.start()
        value = token[0]
        closing, control_header, styles = scopes[-1]
        member = canvas_member(tokens, index) if value in {".", "["} else None
        if member:
            receiver, name, start, following = member
            operator = tokens[following][0]
            member_offset = tokens[index + 1].start()
            member_line = line + source.count("\n", offset, member_offset)
            if (name == "fillStyle" and operator == "="
                    and canvas_style_statement(source, tokens, start, control_ends)):
                styles[receiver] = member_line
            elif operator == "(":
                if name in CANVAS_STYLE_BOUNDARIES:
                    styles.pop(receiver, None)
                elif name == "fillText" and (
                    receiver not in styles
                    or member_line - styles[receiver] > CANVAS_STYLE_LOOKBACK_LINES
                ):
                    yield CANVAS_TEXT_RULE, member_offset
        if value in JS_DELIMITERS:
            control = value == "(" and index > 0 and tokens[index - 1][0] in JS_CONTROL_HEADERS
            # 文ブロックには外側の状態を引き継ぐ。関数本体と式は独立させる。
            previous = tokens[index - 1][0] if index else ""
            block = value == "{" and (index - 1 in control_ends or previous not in {")", "=>"})
            scopes.append((JS_DELIMITERS[value], control, styles.copy() if block else {}))
        elif value == closing:
            scopes.pop()
            if control_header:
                control_ends.add(index)
        elif value == "=>" and index + 1 < len(tokens) and tokens[index + 1][0] != "{":
            styles.clear()


def js_findings(source, *, check_canvas=True):
    tokens = []
    for token in JS_TOKEN.finditer(source):
        if token.lastgroup == "comment":
            continue
        if len(tokens) >= JS_TOKENS:
            raise CheckIncomplete(f"JS 静的検査が上限（ブロックあたり {JS_TOKENS:,}トークン）を超えました。")
        tokens.append(token)
    if check_canvas:
        yield from canvas_text_findings(source, tokens)
    for index in range(len(tokens) - 1):
        token = tokens[index]
        if token[0] == "eval" and tokens[index + 1][0] == "(":
            if index == 0 or tokens[index - 1][0] != "function":
                yield "eval", token.start()
        if (token[0] == "document"
                and [part[0] for part in tokens[index + 1:index + 4]] == [".", "write", "("]):
            yield "document.write", token.start()
        if (token.lastgroup == "name" and JS_SECRET_NAME.search(token[0])
                and (index == 0 or tokens[index - 1][0] != ".")
                and tokens[index + 1][0] == "=" and index + 2 < len(tokens)):
            literal = tokens[index + 2]
            if (literal.lastgroup == "string"
                    and ends_literal_assignment(source, literal, tokens[index + 3:index + 4])):
                yield "秘密らしい文字列の代入", token.start()
        if (token[0] == "innerHTML" and tokens[index + 1][0] == "="
                and index > 0 and tokens[index - 1][0] == "."):
            if dynamic_rhs(source, tokens, index + 2):
                yield "innerHTML", token.start()
        if (token[0] in ('"innerHTML"', "'innerHTML'") and index > 0
                and tokens[index - 1][0] == "[" and tokens[index + 1][0] == "]"
                and index + 2 < len(tokens) and tokens[index + 2][0] == "="):
            if dynamic_rhs(source, tokens, index + 3):
                yield "innerHTML", token.start()


def ends_literal_assignment(source, literal, following):
    if not following:
        return True
    next_token = following[0]
    if next_token[0] in (";", ",", ")", "]", "}"):
        return True
    gap = source[literal.end():next_token.start()]
    return ("\n" in gap and next_token.lastgroup == "name"
            and next_token[0] not in ("in", "instanceof"))


def js_warning_count(scripts, detail):
    count = 0
    for script in scripts:
        relative_line = 1
        previous = 0
        findings = js_findings(script.text, check_canvas=not script.vendor_line)
        for rule, offset in sorted(findings, key=lambda finding: finding[1]):
            count += 1
            if detail is not None:
                relative_line += script.text.count("\n", previous, offset)
                previous = offset
                add_finding(detail, f"JS 静的警告 {rule}", script.html_line(relative_line))
    return count


def optional_lint(name, executable, directory, config, args, **options):
    try:
        config_path = directory / f"{name}.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        report_name = f"{name}-report.json"
        formatter = ["--formatter", f"json={report_name}"] if name == "html-validate" else [
            "--formatter", "json", "--output-file", report_name,
        ]
        return run_json(
            [executable, "--config", str(config_path), *formatter, *args],
            name, cwd=directory, output_path=directory / report_name, **options,
        )
    except CheckIncomplete:
        raise
    except (CheckError, OSError):
        return None


STYLELINT_CONFIG = {"rules": {
    "property-no-unknown": True,
    "declaration-property-value-no-unknown": True,
    "declaration-block-no-duplicate-properties": True,
}}


def valid_lint_report(report, name, paths):
    if not isinstance(report, list) or len(report) != len(paths):
        return False
    css = name == "stylelint"
    remaining = set(paths)
    for item in report:
        if not isinstance(item, dict):
            return False
        path = item.get("source" if css else "filePath")
        if not isinstance(path, str) or path not in remaining:
            return False
        remaining.remove(path)
        if css and (item.get("ignored") or item.get("invalidOptionWarnings")):
            return False
        messages = item.get("warnings" if css else "messages")
        if not isinstance(messages, list):
            return False
        for message in messages:
            if not isinstance(message, dict):
                return False
            if message.get("line") is not None and type(message["line"]) is not int:
                return False
            severity = message.get("severity")
            if css:
                if severity not in ("error", "warning") or not isinstance(message.get("rule"), str):
                    return False
            else:
                if type(severity) is not int or severity not in (1, 2):
                    return False
                if not isinstance(message.get("ruleId"), str) and not (
                    name == "eslint" and "ruleId" in message and message["ruleId"] is None
                    and message.get("fatal") and isinstance(message.get("message"), str)
                ):
                    return False
        if name == "html-validate" and (type(item.get("errorCount")) is not int
                or item["errorCount"] != sum(m["severity"] == 2 for m in messages)):
            return False
    return True


def optional_lint_counts(html_path, styles, shelf, detail, checks):
    bins = shelf / "pw" / "node_modules" / ".bin"
    html_validate = shutil.which(str(bins / "html-validate")) or shutil.which("html-validate")
    stylelint = shutil.which(str(bins / "stylelint")) or shutil.which("stylelint")
    node = shutil.which("node")
    checks["html-validate"] = "failed" if node and html_validate else "unavailable"
    checks["stylelint"] = "failed" if node and stylelint else "unavailable"
    if not node or not (html_validate or stylelint):
        return {}

    counts = {}
    try:
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
            directory = Path(temp)
            if html_validate:
                # ソースを含む大きな JSON は stdout のパイプで途切れることがある。
                try:
                    report = optional_lint(
                        "html-validate", html_validate, directory,
                        {"root": True, "extends": ["html-validate:recommended"]},
                        ["--stdin"], source_path=html_path, allowed=(0, 1),
                    )
                except CheckIncomplete:
                    checks["html-validate"] = "incomplete"
                    report = None
                if valid_lint_report(report, "html-validate", {"/dev/stdin"}):
                    checks["html-validate"] = "ok"
                    counts["html_validate_errors"] = sum(item["errorCount"] for item in report)
                    if detail is not None:
                        for item in report:
                            for message in item.get("messages", []):
                                if message.get("severity") == 2:
                                    rule = message.get("ruleId") or "ルールなし"
                                    if isinstance(detail, Findings) and rule in HTML_HINTS:
                                        detail.selection_rules[rule] += 1
                                    add_finding(detail, f"html-validate {rule}", message.get("line"))
                del report
            if stylelint:
                css_files = {}
                for index, css in enumerate(styles or [InlineSource("", 1)]):
                    path = directory / f"inline-{index}.css"
                    path.write_text(css.text, encoding="utf-8")
                    css_files[str(path)] = css
                try:
                    report = optional_lint(
                        "stylelint", stylelint, directory, STYLELINT_CONFIG,
                        ["--ignore-disables", "inline-*.css"], allowed=(0, 2),
                    )
                except CheckIncomplete:
                    checks["stylelint"] = "incomplete"
                    report = None
                if valid_lint_report(report, "stylelint", css_files):
                    checks["stylelint"] = "ok"
                    count = 0
                    for item in report:
                        css = css_files.get(item.get("source"))
                        for warning in item["warnings"]:
                            if warning["severity"] == "error":
                                count += 1
                                rule = warning.get("rule") or "ルールなし"
                                line = css.html_line(warning.get("line")) if css else None
                                add_finding(detail, f"stylelint {rule}", line)
                    counts["stylelint_errors"] = count
    except OSError:
        pass
    return counts


def eslint_config(executable, inline):
    rules = dict.fromkeys((
        "no-cond-assign", "no-dupe-keys", "use-isnan", "valid-typeof",
        "no-unreachable", "no-fallthrough", "no-undef", "no-constant-condition", "eqeqeq",
        "no-dupe-else-if", "no-self-assign", "no-sparse-arrays", "no-empty",
    ), "error")
    rules.update(dict.fromkeys(("no-unused-vars", "no-var"), "warn"))
    # ESLint と同じ場所からグローバル定義を解決する。
    package_path = json.dumps(str(Path(executable).resolve().parent))
    globals_js = "globals.browser" if inline else "{ ...globals.browser, ...globals.nodeBuiltin }"
    js_mode = '{ files: ["**/*.js"], languageOptions: { sourceType: "script" } },' if inline else """
    { files: ["**/*.js", "**/*.cjs"], languageOptions: { globals: globals.commonjs } },
"""
    return f"""
const globals = require(require.resolve("globals", {{ paths: [{package_path}] }}));
module.exports = [
    {{ languageOptions: {{ globals: {globals_js} }}, rules: {json.dumps(rules)} }},
    {js_mode}
];
"""


def eslint_report(executable, directory, files, *, inline=False, source_path=None):
    config_path = directory / "eslint.config.cjs"
    config_path.write_text(eslint_config(executable, inline), encoding="utf-8")
    return run_json(
        [executable, "--config", str(config_path), "--no-config-lookup",
         "--no-inline-config", "--format", "json", "--output-file", "eslint-report.json", *files],
        "eslint", cwd=directory, source_path=source_path, allowed=(0, 1),
        output_path=directory / "eslint-report.json",
    )


def eslint_count(scripts, shelf, detail, checks):
    executable = (shutil.which(str(shelf / "pw" / "node_modules" / ".bin" / "eslint"))
                  or shutil.which("eslint"))
    if not executable or not shutil.which("node"):
        checks["eslint"] = "unavailable"
        return {}
    checks["eslint"] = "failed"

    try:
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
            directory = Path(temp)
            files = {}
            blocks = [script for script in scripts if not script.attribute and not script.vendor_line]
            for index, script in enumerate(blocks or [InlineSource("", 1)]):
                extension = "mjs" if script.module else "js"
                path = directory / f"inline-{index}.{extension}"
                path.write_text(script.text, encoding="utf-8")
                files[str(path)] = script
            report = eslint_report(executable, directory, ["inline-*.{js,mjs}"], inline=True)
    except CheckIncomplete:
        checks["eslint"] = "incomplete"
        return {}
    except (CheckError, OSError):
        return {}

    if not valid_lint_report(report, "eslint", files):
        return {}
    errors = 0
    warnings = 0
    for item in report:
        script = files[item["filePath"]]
        for message in item["messages"]:
            if message["severity"] == 2:
                errors += 1
            else:
                warnings += 1
            rule = message["ruleId"] or "構文エラー"
            add_finding(detail, f"eslint {rule}", script.html_line(message.get("line")))
    checks["eslint"] = "ok"
    return {"eslint_errors": errors, "eslint_warnings": warnings}


# テンプレートの本文を飛ばし、補間式の中では通常の字句走査に戻る。
TEMPLATE_BOUNDARY = re.compile(r"\\[\s\S]|\${|`")


def storage_tokens(text):
    pos = 0
    braces = []
    while match := JS_TOKEN.search(text, pos):
        pos = match.end()
        if match.lastgroup == "comment":
            continue
        token = match[0]
        if token.startswith("`") and token != "`localStorage`":
            pos = match.start() + 1
        elif token == "}" and braces and not braces[-1]:
            braces.pop()
        else:
            if braces and token in ("{", "}"):
                braces[-1] += 1 if token == "{" else -1
            yield token
            continue
        yield "`"
        for boundary in TEMPLATE_BOUNDARY.finditer(text, pos):
            if boundary[0] in ("`", "${"):
                pos = boundary.end()
                if boundary[0] == "${":
                    braces.append(0)
                break
        else:
            return


def uses_local_storage(scripts):
    for source in scripts:
        if "localStorage" not in source.text:
            continue
        previous = before_previous = ""
        for token in storage_tokens(source.text):
            if token == "localStorage":
                return True
            if token == "]" and before_previous == "[" and previous in (
                '"localStorage"', "'localStorage'", "`localStorage`",
            ):
                return True
            before_previous, previous = previous, token
    return False


def browser_check(path, shelf, shot, detail=None, *, detected_values=(), uses_storage=False,
                  captures=None, detailed=False, focus_images=False, staging=None, interaction_profile=None,
                  interaction_replay=None):
    try:
        with ExitStack() as stack:
            temp_shot = None
            if shot:
                # 保存先と同じファイルシステムで、完成した PNG だけを置き換える。
                directory = stack.enter_context(tempfile.TemporaryDirectory(dir=shot.parent))
                temp_shot = Path(directory).resolve() / "shot.png"
            options = {
                "shot": str(temp_shot) if temp_shot else None,
                "detail": detail is not None and not getattr(detail, "summary_only", False),
                "usesStorage": uses_storage,
                "captures": captures,
                "focusImages": focus_images,
                "staging": str(staging) if staging else None,
            }
            if interaction_profile is not None:
                options["interactionSuite"] = {
                    "directory": str(Path(__file__).resolve().parent),
                    "profile": interaction_profile,
                    "replay": interaction_replay,
                }
            result = run_browser(
                shelf, path.resolve().as_uri(), source=json.dumps(options).encode("utf-8"),
                timeout=(55 if uses_storage else 35) + (19 if focus_images else 14) * len(captures or ())
                + (46 if interaction_profile is not None else 0),
            )
            if result["status"] == "ok" and temp_shot:
                width, height = png_dimensions(temp_shot)
                temp_shot.replace(shot)
                result["screenshot"] = safe_diagnostic(str(shot), detected_values)
                result["screenshot_png_px"] = {"width": width, "height": height}
    except CheckUnavailable:
        return {"status": "unavailable"}
    except OSError as error:
        raise CheckError(f"スクリーンショットを保存できません（{error.strerror}）。") from None
    if result["status"] == "incomplete":
        raise CheckIncomplete("Playwright が制限時間内に完了しませんでした。")
    if result["status"] == "screenshot_error":
        raise CheckError("Playwright でスクリーンショットを撮影できません。")
    if result["status"] == "profile_error":
        raise CheckError(f"操作設定が不正です。{result['reason']}")
    if result["status"] not in ("ok", "unavailable"):
        raise CheckError("Playwright で HTML の読み込みまたは計測ができません。")
    for category, message, line in result.pop("findings", []):
        prefix = " ".join(safe_diagnostic(message, detected_values).split())
        if len(prefix) > 48:
            prefix = prefix[:47] + "…"
        add_finding(detail, f"{category} {prefix or '（メッセージなし）'}", line)
    for rule, count, *examples in result.pop("axe_rules", []):
        if isinstance(detail, Findings) and rule in AXE_STRUCTURE:
            detail.selection_rules[rule] += count
        if rule == "color-contrast" and examples:
            targets = []
            for raw in examples[0][:3]:
                safe = safe_diagnostic(raw, detected_values)
                clean = " ".join("".join(c if c.isprintable() else " " for c in safe).split())
                if clean:
                    targets.append(clean if len(clean) <= 80 else clean[:79] + "…")
            if targets:
                result["contrast_targets"] = targets
        if detail is not None and not getattr(detail, "summary_only", False):
            detail[f"axe {rule}"] = {"count": count, "lines": []}
    if detail is not None:
        for kind, count in result.get("invisible_icon_types", {}).items():
            if count:
                detail[f"不可視アイコン {ICON_ISSUES[kind]}"] = {"count": count, "lines": []}
    if not detailed:
        result.pop("untappable_control_details", None)
        result.pop("small_tap_target_details", None)

    return result


def load_interaction_profile(path):
    if path is None:
        return {}
    if not path.is_file():
        raise CheckError("操作設定には通常の JSON ファイルを指定してください。")
    with path.open("rb") as stream:
        data = bounded_read(stream, INTERACTION_PROFILE_BYTES, "操作設定")
    try:
        profile = json.loads(data.decode("utf-8-sig"), parse_constant=reject_json_constant)
        json.dumps(profile, allow_nan=False)
    except (ValueError, RecursionError):
        raise CheckError("操作設定を JSON として読み取れません。") from None
    if not isinstance(profile, dict):
        raise CheckError("操作設定の最上位には JSON オブジェクトを指定してください。")
    checks = profile.get("checks", {})
    if not isinstance(checks, dict):
        raise CheckError("操作設定の checks には JSON オブジェクトを指定してください。")
    for key, cases in checks.items():
        if key not in INTERACTION_LABELS:
            raise CheckError(f"操作設定の checks に不明な検査名があります（{key!r}）。")
        if cases is not None and (not isinstance(cases, list) or not cases):
            raise CheckError(f"操作設定の checks.{key} には空でない配列または null を指定してください。")
    return profile


def redact_interaction(value, detected_values):
    if isinstance(value, str):
        return safe_diagnostic(value, detected_values)
    if isinstance(value, list):
        return [redact_interaction(item, detected_values) for item in value]
    if isinstance(value, dict):
        return {key: redact_interaction(item, detected_values) for key, item in value.items()}
    return value


def interaction_results(browser, detected_values):
    suite = browser.pop("interaction_suite", None)
    if suite is None:
        return {key: {"status": "UNVERIFIED", "reason": "ブラウザー検査を実行できませんでした"}
                for key in INTERACTION_LABELS}
    return redact_interaction(suite, detected_values)


def load_interaction_record(path):
    if not path.is_file():
        raise CheckError("操作記録には通常の JSON ファイルを指定してください。")
    with path.open("rb") as stream:
        data = bounded_read(stream, INTERACTION_RECORD_BYTES, "操作記録")
    return parse_interaction_record(data)


def parse_interaction_record(data, *, saving=False):
    try:
        record = json.loads(data, parse_constant=reject_json_constant)
        json.dumps(record, allow_nan=False)  # 1e999 などのオーバーフローも拒否
        if not isinstance(record, dict) or record.get("version") != 1:
            raise ValueError()
        if type(record["seed"]) is not int or not 1 <= record["seed"] <= 0xffffffff:
            raise ValueError()
        if type(record["seed_app"]) is not bool:
            raise ValueError()
        operations = {"tap", "field", "edit", "drag", "resize",
                      "canvas-tap", "canvas-click", "canvas-drag", "canvas-swipe", "canvas-key"}
        for key, limit in (("auto", 120), ("profile", 12), ("findings", 400), ("checkpoints", 1000)):
            if not isinstance(record[key], list):
                raise ValueError()
            if len(record[key]) > limit:
                if saving:
                    raise CheckIncomplete(f"操作記録の {key} が上限（{limit}件）を超えたため保存できません。")
                raise ValueError()
        for plan in record["auto"]:
            if not isinstance(plan, list) or len(plan) > 16:
                raise ValueError()
            for step in plan:
                if step["kind"] not in operations or not isinstance(step["target"], str) or not 0 < len(step["target"]) <= 400:
                    raise ValueError()
                if type(step["waitMs"]) is not int or not 50 <= step["waitMs"] <= 1000:
                    raise ValueError()
        for finding in record["findings"]:
            if not isinstance(finding, dict):
                raise ValueError()
            if any(field in finding and not isinstance(finding[field], str) for field in ("code", "status")):
                raise ValueError()
            # 実行時エラーの対象にはソースの行番号も保存される。
            target = finding.get("target", "")
            if not isinstance(target, str) and not (
                finding.get("code") in ("page-error", "console-error") and type(target) is int and target > 0
            ):
                raise ValueError()
            if (not isinstance(finding["id"], str) or not isinstance(finding["checkpoints"], list)
                    or not all(isinstance(key, str) for key in finding["checkpoints"])):
                raise ValueError()
            if finding["check"] not in ("anchor", "runtime", "dom", "layout", "axe", "canvas", "profile"):
                raise ValueError()
        for checkpoint in record["checkpoints"]:
            if not isinstance(checkpoint["key"], str) or not isinstance(checkpoint["screen"], str):
                raise ValueError()
            if not isinstance(checkpoint["checks"], list):
                raise ValueError()
        for case in record["profile"]:
            if case["check"] not in INTERACTION_LABELS or not isinstance(case["item"]["name"], str):
                raise ValueError()
            if not isinstance(case["item"]["steps"], list) or not 1 <= len(case["item"]["steps"]) <= 160:
                raise ValueError()
            if not isinstance(case["settings"]["observe"], dict) or len(case["settings"]["observe"]) > 20:
                raise ValueError()
            for field in ("clock", "seedApp"):
                if type(case["settings"][field]) is not bool:
                    raise ValueError()
            if type(case["settings"]["seed"]) is not int or not 1 <= case["settings"]["seed"] <= 0xffffffff:
                raise ValueError()
    except (ValueError, TypeError, KeyError, RecursionError):
        if saving:
            raise CheckIncomplete("操作記録が読み込み可能な形式または上限に収まらないため保存できません。") from None
        raise CheckError("操作記録の形式が不正です。") from None
    return record


def interaction_artifact(exploration, suite, profile, anchors, replay):
    findings = []
    checkpoints = list(exploration.get("checkpoints", []))
    plans = {}
    for issue in exploration.get("issues", []):
        code = issue["code"]
        check = ("axe" if code.startswith("axe-") else "layout" if code.startswith("control-")
                 else "canvas" if code.startswith(("canvas-", "webgl-"))
                 else "runtime" if code.startswith(("audio-", "page-", "console-")) else "dom")
        findings.append({**issue, "check": check})
        plan = issue["steps"]
        plans.setdefault(json.dumps(plan, sort_keys=True), plan)
    if anchors:
        complete = not anchors["capped"] and not anchors["counts"].get("UNVERIFIED")
        checkpoints.append({"key": "anchor", "screen": "source", "checks": ["anchor"] if complete else []})
        findings.extend({
            "id": "anchor:" + item["target"], "code": "missing-anchor", "target": item["target"],
            "check": "anchor", "status": "FAIL", "checkpoints": ["anchor"], "lines": item["lines"],
        } for item in anchors["missing"])
    replay_profiles = {(case["check"], case["item"]["name"]): case for case in (replay or {}).get("profile", [])}
    profiles = []
    for check, group in suite.items():
        for case in group.get("cases", []):
            checkpoint = "profile:" + check + ":" + case["name"]
            completed = case["status"] in ("PASS", "FAIL")
            checkpoints.append({"key": checkpoint, "screen": case.get("program_id", ""), "checks": ["profile"] if completed else []})
            if case["status"] != "FAIL":
                continue
            findings.append({
                "id": checkpoint, "code": "profile-expectation", "target": case["name"],
                "check": "profile", "status": "FAIL", "checkpoints": [checkpoint],
                "expected": case.get("expected"), "actual": case.get("actual"),
            })
            steps = case.get("executed")
            if steps:
                old = replay_profiles.get((check, case["name"]))
                settings = old["settings"] if old else {
                    "observe": profile.get("observe", {}), "seed": case["seed"],
                    "seedApp": profile.get("seedApp", False), "clock": profile.get("clock", False),
                }
                item = {"name": case["name"], "steps": steps, "programId": case.get("program_id", "")}
                if "epoch" in case:
                    item["epoch"] = case["epoch"]
                profiles.append({"check": check, "item": item, "settings": settings,
                                 "coordinates": case.get("coordinates", [])})
    return {
        "version": 1, "seed": exploration.get("seed", 1), "seed_app": exploration.get("seed_app", False),
        "auto": list(plans.values()), "profile": profiles, "findings": findings, "checkpoints": checkpoints,
    }


def compare_interactions(previous, current):
    def available(record):
        return {item["key"]: item for item in record["checkpoints"]}

    def missing_reason(issue):
        known = set(issue["checkpoints"]).intersection(was)
        if not known:
            return "insufficient_record"
        shared = known.intersection(now)
        if not shared:
            return "checkpoint_missing"
        same = [now[key] for key in shared if was[key]["screen"] == now[key]["screen"]]
        if not same:
            return "screen_changed"
        if not any(issue["check"] in item["checks"] for item in same):
            return "check_not_completed"
        return None

    old = {item["id"]: item for item in previous["findings"]}
    new = {item["id"]: item for item in current["findings"]}
    was, now = available(previous), available(current)
    groups = {"new": [], "resolved": [], "continuing": [], "unverified": []}
    for key in sorted(old.keys() | new.keys()):
        issue = new.get(key) or old[key]
        item = {field: issue.get(field) for field in ("id", "code", "target", "status")}
        if key in new:
            state = "continuing" if key in old else "new"
        elif reason := missing_reason(issue):
            state = "unverified"
            item["reason"] = reason
        else:
            state = "resolved"
        groups[state].append(item)
    return {**groups, "counts": {key: len(values) for key, values in groups.items()}}


def save_interaction_record(path, artifact):
    data = (json.dumps(artifact, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    if len(data) > INTERACTION_RECORD_BYTES:
        raise CheckIncomplete("操作記録が保存容量の上限を超えました。")
    parse_interaction_record(data, saving=True)
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".check-work-") as folder:
        partial = Path(folder) / "interactions.json"
        partial.write_bytes(data)
        os.link(partial, path)



def run_browser(shelf, *args, **options):
    pw = shelf / "pw"
    node = shutil.which("node")
    if not node or not (pw / "node_modules" / "playwright").is_dir():
        raise CheckUnavailable("Playwright または Node.js が見つかりません。")
    return run_json(
        [node, "-e", BROWSER_CHECK, str(pw), *args], "Playwright",
        env={**os.environ,
             "PLAYWRIGHT_BROWSERS_PATH": os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or str(pw / "browsers")},
        browser_process=True, **options,
    )


def tool_executable(shelf, name):
    for directory in (shelf / "pw" / "node_modules" / ".bin", shelf / "bin"):
        executable = shutil.which(str(directory / name))
        if executable:
            return executable
    executable = shutil.which(name)
    if not executable:
        raise CheckUnavailable(f"{name} が見つかりません。")
    return executable


def python_findings(path, shelf, suffix):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", DeprecationWarning)
            tree = ast.parse(path.read_bytes(), filename=str(path))
            # AST の生成だけでは検出されない return などのスコープ違反も検査する。
            compile(tree, str(path), "exec")
    except SyntaxError as error:
        return [("error", error.msg, error.lineno)]
    return []


class JSONConstantError(ValueError):
    pass


def reject_json_constant(value):
    raise JSONConstantError(value)


JSON_TOKENS = re.compile(r'"(?:[^"\\]|\\.)*"|(?P<constant>NaN|-?Infinity)')


def json_findings(path, shelf, suffix):
    data = path.read_bytes()
    try:
        source = data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        # 数値の大きさは構文に影響しない。
        json.loads(source, parse_int=str, parse_float=str, parse_constant=reject_json_constant)
    except UnicodeDecodeError as error:
        prefix = error.object[:error.start].replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        line = prefix.count(b"\n") + 1
        return [("error", "UTF-8 の文字コードが不正です", line)]
    except json.JSONDecodeError as error:
        return [("error", error.msg, error.lineno)]
    except JSONConstantError as error:
        token = next(match for match in JSON_TOKENS.finditer(source) if match["constant"])
        return [("error", f"{error} は JSON の数値ではありません", source.count("\n", 0, token.start()) + 1)]
    return []


SVG_ROOT = "http://www.w3.org/2000/svg}svg"


def svg_xml_findings(path, shelf, suffix):
    parser = expat.ParserCreate(namespace_separator="}")
    root = None

    def start_element(name, attributes):
        nonlocal root
        if root is None:
            root = name, parser.CurrentLineNumber

    parser.StartElementHandler = start_element
    try:
        with path.open("rb") as source:
            parser.ParseFile(source)
    except expat.ExpatError as error:
        return [("error", expat.ErrorString(error.code), error.lineno)]
    except (LookupError, ValueError):
        return [("error", "XML の文字コードを解釈できません", max(1, parser.CurrentLineNumber))]
    if root[0] != SVG_ROOT:
        return [("error", "ルート要素に SVG 名前空間の svg が必要です", root[1])]
    return []


def svg_browser_findings(path, shelf, suffix):
    result = run_browser(shelf, "svg", source_path=path)
    if result["status"] == "incomplete":
        raise CheckIncomplete("Playwright が制限時間内に完了しませんでした。")
    if result["status"] == "unavailable":
        raise CheckUnavailable("Playwright の Chromium が見つかりません。")
    if result["status"] != "ok":
        raise CheckError("Chromium で SVG の検査を完了できません。")
    return [] if result["decoded"] else [("error", "SVG を画像として読み込めません", None)]


def node_findings(path, shelf, suffix):
    node = tool_executable(shelf, "node")
    # NODE_OPTIONS の事前読み込みや別の検査モードを無効にする。
    env = {key: value for key, value in os.environ.items() if key not in ("NODE_OPTIONS", "NODE_COMPILE_CACHE")}
    if path.suffix != suffix:
        module_mode = "module" if suffix == ".mjs" else "commonjs" if suffix == ".cjs" else None
        command = [node, "--check", *([f"--input-type={module_mode}"] if module_mode else []), "-"]
        source = path.read_bytes()
        cwd = path.parent
    else:
        command, source, cwd = [node, "--check", str(path)], None, None
    process = run_tool(command, "Node.js", cwd=cwd, source=source, env=env,
                       allowed=(0, 1), capture_stderr=True)
    if not process.returncode:
        return []
    stderr = process.stderr.decode("utf-8", errors="replace")
    diagnosis = re.search(r"^SyntaxError: (.+)$", stderr, re.MULTILINE)
    if diagnosis is None:
        raise CheckError("Node.js が対象の構文検査を完了できません。")
    location = re.search(r":(\d+)$", stderr.splitlines()[0])
    return [("error", diagnosis[1], int(location[1]) if location else None)]


def eslint_findings(path, shelf, suffix):
    executable = tool_executable(shelf, "eslint")
    tool_executable(shelf, "node")
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
        report = eslint_report(
            executable, Path(temp), ["--stdin", "--stdin-filename", f"source{suffix}"],
            source_path=path,
        )
    if not valid_lint_report(report, "eslint", {str(Path(temp) / f"source{suffix}")}):
        raise CheckError("ESLint の検査結果を読み取れません。")
    findings = []
    for item in report[0]["messages"]:
        rule = item["ruleId"]
        if not rule and not item.get("fatal"):
            raise CheckError("ESLint が対象ファイルを検査できません。")
        findings.append(("error" if item["severity"] == 2 else "warning",
                         rule or item["message"], item.get("line")))
    return findings


def stylelint_findings(path, shelf, suffix):
    executable = tool_executable(shelf, "stylelint")
    tool_executable(shelf, "node")
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
        report = optional_lint(
            "stylelint", executable, Path(temp), STYLELINT_CONFIG,
            ["--ignore-disables", "--stdin", "--stdin-filename", "source.css"],
            source_path=path, allowed=(0, 2),
        )
    if not valid_lint_report(report, "stylelint", {str(Path(temp) / "source.css")}):
        raise CheckError("Stylelint が内蔵ルールで検査を完了できません。")
    return [("error" if item["severity"] == "error" else "warning",
             item["rule"], item.get("line")) for item in report[0]["warnings"]]


def shell_findings(path, shelf, suffix):
    executable = tool_executable(shelf, "shellcheck")
    dialect = {".bash": "bash", ".dash": "dash", ".ksh": "ksh"}.get(suffix)
    options = [f"--shell={dialect}"] if dialect else []
    report = run_json(
        [executable, "--norc", "--format=json", *options, "--", str(path)],
        "ShellCheck", env={key: value for key, value in os.environ.items() if key != "SHELLCHECK_OPTS"},
        allowed=(0, 1),
    )
    if not isinstance(report, list):
        raise CheckError("ShellCheck の検査結果を読み取れません。")
    return [("error" if item["level"] == "error" else "warning",
             f"SC{item['code']} {item['message']}", item.get("line")) for item in report]


TS_DIAGNOSTIC = re.compile(r"(?:(.+)\((\d+),\d+\): )?error (TS\d+): (.+)")


def project_config(path):
    workspace = Path.cwd()
    for directory in path.parents:
        config = directory / "tsconfig.json"
        if config.is_file():
            return config
        if directory == workspace:
            break
    raise CheckUnavailable("対象の tsconfig.json が見つかりません。")


def typescript_findings(path, shelf, suffix):
    executable = tool_executable(shelf, "tsc")
    config = project_config(path)
    directory = config.parent
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
        process = run_tool(
            [executable, "--project", str(config), "--noEmit", "--noCheck", "false",
             "--watch", "false", "--incremental", "--tsBuildInfoFile", str(Path(temp) / "check.tsbuildinfo"),
             "--pretty", "false", "--listFiles"],
            "tsc", cwd=directory, allowed=(0, 1, 2), capture_stderr=True, timeout=35,
        )
    findings = []
    included = False
    for row in (process.stdout + b"\n" + process.stderr).decode("utf-8", errors="replace").splitlines():
        match = TS_DIAGNOSTIC.fullmatch(row)
        if not match:
            if row == str(path) or (row.startswith("/") and Path(row).name == path.name
                                    and Path(row).resolve() == path):
                included = True
            continue
        filename, line, code, message = match.groups()
        location = (directory / filename) if filename else None
        configuration = location is None or location.suffix.lower() == ".json"
        label = "" if location is None or location.resolve() == path else f"（{os.path.relpath(location)}）"
        findings.append(("configuration" if configuration else "error",
                         f"{code} {message}{label}", int(line) if line else None))
    if process.returncode and not findings:
        raise CheckError("tsc の検査結果を読み取れません。")
    if not included and not any(severity == "configuration" for severity, _, _ in findings):
        findings.append(("configuration", "対象ファイルが tsconfig.json の検査対象に含まれていません", None))
    return findings


GLB_HEADER = "GLB ヘッダー"
GLB_VALIDATE = "glTF Transform validate"
GLB_INSPECT = "glTF Transform inspect"
MEDIA_FINDING_CHECKS = (GLB_HEADER, GLB_VALIDATE, "EPUBCheck", "Ace")


def gltf_csv(path, shelf, action, name, *, allowed=(0,)):
    executable = tool_executable(shelf, "gltf-transform")
    process = run_tool(
        [executable, action, str(path), "--format", "csv"], name,
        allowed=allowed, timeout=60,
    )
    try:
        rows = list(csv.reader(StringIO(process.stdout.decode("utf-8"), newline=""), strict=True))
    except (UnicodeDecodeError, csv.Error):
        raise CheckError(f"{name} の CSV を読み取れません。") from None
    return process.returncode, rows


def glb_header_findings(path, shelf, suffix):
    with path.open("rb") as source:
        if source.read(4) != b"glTF":
            return [("error", "GLB の識別子がありません", None)]
    return []


def glb_validate_findings(path, shelf, suffix):
    status, rows = gltf_csv(path, shelf, "validate", GLB_VALIDATE, allowed=(0, 1))
    header = ["code", "message", "severity", "pointer"]
    try:
        start = rows.index(header) + 1
    except ValueError:
        raise CheckError(f"{GLB_VALIDATE} の検査結果を読み取れません。") from None
    levels = {"0": "error", "1": "warning", "2": "info", "3": "hint"}
    findings = []
    for row in rows[start:]:
        # CSV に続く CLI 自身の終了メッセージは検査結果に含まれない。
        if not row or row == ["error: Validation detected errors."]:
            continue
        if (not 3 <= len(row) <= 4 or row[2] not in levels
                or not re.fullmatch(r"[A-Z0-9_]+", row[0])):
            raise CheckError(f"{GLB_VALIDATE} の検査結果を読み取れません。")
        if row[2] in ("0", "1"):
            findings.append((levels[row[2]], row[0], None))
    if status and not any(level == "error" for level, _, _ in findings):
        raise CheckError(f"{GLB_VALIDATE} が異常終了しました（終了コード {status}）。")
    return findings


def glb_inspect_findings(path, shelf, suffix):
    _, rows = gltf_csv(path, shelf, "inspect", GLB_INSPECT)
    sections = {
        " MESHES": ("vertices", "No meshes found."),
        " TEXTURES": ("resolution", "No textures found."),
    }
    seen = set()
    findings = []
    for index, row in enumerate(rows):
        if len(row) != 1 or row[0] not in sections:
            continue
        section = row[0]
        column, empty = sections[section]
        seen.add(section)
        header = rows[index + 2] if index + 2 < len(rows) else []
        if header == [empty]:
            continue
        if header[:1] != ["#"] or column not in header:
            raise CheckError(f"{GLB_INSPECT} の検査結果を読み取れません。")
        column_index = header.index(column)
        for entry in rows[index + 3:]:
            if not entry:
                break
            if len(entry) != len(header) or not re.fullmatch(r"[0-9]+", entry[0]):
                raise CheckError(f"{GLB_INSPECT} の検査結果を読み取れません。")
            value = entry[column_index]
            if column == "vertices" and value.isdecimal() and int(value) >= 100_000:
                findings.append(("suggestion", "頂点数が10万以上のメッシュの簡略化を検討", None))
            if column == "resolution" and re.fullmatch(r"[0-9]+x[0-9]+", value):
                if max(map(int, value.split("x"))) >= 2048:
                    findings.append(("suggestion", "長辺が2048px以上のテクスチャの縮小・圧縮を検討", None))
    if seen != sections.keys():
        raise CheckError(f"{GLB_INSPECT} の検査結果を読み取れません。")
    return findings


def epubcheck_findings(path, shelf, suffix):
    executable = tool_executable(shelf, "epubcheck")
    process = run_tool(
        [executable, str(path), "--quiet", "--json", "-"], "EPUBCheck",
        allowed=(0, 1), capture_stderr=True, timeout=60,
    )
    levels = {"FATAL": "error", "ERROR": "error", "WARNING": "warning"}
    findings = []
    try:
        report = json.loads(process.stdout)
        messages = report["messages"]
        if not isinstance(report["checker"], dict) or not isinstance(messages, list):
            raise ValueError
        for item in messages:
            level = levels.get(item["severity"])
            if level is None:
                continue
            code = item["ID"]
            locations = item["locations"]
            extra = item.get("additionalLocations", 0)
            if (not isinstance(code, str) or not isinstance(locations, list)
                    or any(not isinstance(location, dict) for location in locations)
                    or type(extra) is not int or extra < 0):
                raise ValueError
            if code == "RSC-016" and re.search(rb"^\s+at \S+\(", process.stderr, re.MULTILINE):
                raise CheckError("EPUBCheck の処理中に例外が発生しました。")
            extra = extra or int(not locations)
            if len(findings) + len(locations) + extra > REPORT_ITEMS:
                raise CheckIncomplete("EPUBCheck の診断件数が上限を超えました。")
            findings.extend((level, code, location.get("line")) for location in locations)
            findings.extend([(level, code, None)] * extra)
    except (KeyError, TypeError, ValueError):
        raise CheckError("EPUBCheck の検査結果を読み取れません。") from None
    if process.returncode and not any(level == "error" for level, _, _ in findings):
        raise CheckError("EPUBCheck が異常終了しました（終了コード 1）。")
    return findings


def ace_executable(shelf, env):
    explicit_browser = env.get("PUPPETEER_EXECUTABLE_PATH")
    if explicit_browser or (sys.platform.startswith("linux") and not env.get("DISPLAY")):
        try:
            executable = tool_executable(shelf, "ace-puppeteer")
        except CheckUnavailable:
            return tool_executable(shelf, "ace")
        playwright = shelf / "pw" / "node_modules" / "playwright"
        node = shutil.which("node")
        if not explicit_browser and node and playwright.is_dir():
            browser = run_json(
                [node, "-e", "console.log(JSON.stringify(require(process.argv[1]).chromium.executablePath()))",
                 str(playwright)],
                "Ace 用 Chromium",
                env=dict(env, PLAYWRIGHT_BROWSERS_PATH=env.get("PLAYWRIGHT_BROWSERS_PATH")
                         or str(shelf / "pw" / "browsers")),
            )
            if isinstance(browser, str) and shutil.which(browser):
                env["PUPPETEER_EXECUTABLE_PATH"] = browser
        return executable
    return tool_executable(shelf, "ace")


def ace_findings(path, shelf, suffix):
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
        directory = Path(temp)
        output = directory / "report"
        env = dict(os.environ, XDG_CONFIG_HOME=str(directory / "config"),
                   XDG_CACHE_HOME=str(directory / "cache"), XDG_DATA_HOME=str(directory / "data"),
                   XDG_STATE_HOME=str(directory / "state"))
        run_tool(
            [ace_executable(shelf, env), "--silent", "--outdir", str(output),
             "--tempdir", str(directory), str(path)],
            "Ace", cwd=directory, env=env, timeout=120,
        )
        try:
            with (output / "report.json").open("rb") as source:
                report = json.loads(bounded_read(source, REPORT_BYTES, "Ace の JSON"))
            documents = report["assertions"]
            if not isinstance(documents, list):
                raise ValueError
            findings = []
            for document in documents:
                assertions = document["assertions"]
                if not isinstance(assertions, list):
                    raise ValueError
                for assertion in assertions:
                    if assertion["earl:result"]["earl:outcome"] == "fail":
                        rule = assertion["earl:test"]["dct:title"]
                        if not isinstance(rule, str) or not rule:
                            raise ValueError
                        findings.append(("warning", rule, None))
        except (OSError, KeyError, TypeError, ValueError):
            raise CheckError("Ace の検査結果を読み取れません。") from None
    return findings


FILE_CHECKS = {}
for extensions, checks in (
    ((".py", ".pyw"), (("Python", python_findings),)),
    ((".json",), (("JSON", json_findings),)),
    ((".svg",), (("XML", svg_xml_findings), ("Playwright", svg_browser_findings))),
    ((".js", ".mjs", ".cjs"), (("Node.js", node_findings), ("ESLint", eslint_findings))),
    ((".css",), (("Stylelint", stylelint_findings),)),
    ((".ts", ".tsx", ".mts", ".cts"), (("tsc", typescript_findings),)),
    ((".sh", ".bash", ".dash", ".ksh"), (("ShellCheck", shell_findings),)),
    ((".glb",), ((GLB_HEADER, glb_header_findings), (GLB_VALIDATE, glb_validate_findings),
                 (GLB_INSPECT, glb_inspect_findings))),
    ((".epub",), (("EPUBCheck", epubcheck_findings), ("Ace", ace_findings))),
):
    FILE_CHECKS.update(dict.fromkeys(extensions, checks))


def check_file(path, shelf, suffix, result, detail):
    checks = result["checks"] = {}
    summary = result["file_check"] = {"errors": 0, "warnings": 0}
    reasons = []
    syntax_lines = set()
    for name, verify in FILE_CHECKS[suffix]:
        if name == "Playwright" and checks["XML"] != "ok":
            checks[name] = "not_run"
            continue
        if name in (GLB_VALIDATE, GLB_INSPECT, "Ace") and summary["errors"]:
            checks[name] = "not_run"
            continue
        try:
            findings = verify(path, shelf, suffix)
        except CheckError as error:
            checks[name] = error.status
            reasons.append(str(error))
            continue
        except (KeyError, TypeError):
            checks[name] = "failed"
            reasons.append(f"{name} の検査結果を読み取れません。")
            continue
        checks[name] = "ok"
        for severity, message, line in findings:
            if severity == "suggestion":
                suggestions = result.setdefault("suggestions", {})
                suggestions[message] = suggestions.get(message, 0) + 1
                continue
            if name == "Node.js":
                syntax_lines.add(line)
            if name == "ESLint" and message.startswith("Parsing error:") and line in syntax_lines:
                continue
            if severity == "configuration":
                checks[name] = "unavailable"
                message = f"プロジェクト設定 {message}"
            cause = safe_diagnostic(" ".join(message.split()))
            add_finding(detail, f"{name} {cause[:119]}…" if len(cause) > 120 else f"{name} {cause}", line)
            summary["warnings" if severity == "warning" else "errors"] += 1
        if (name == "XML" or name in MEDIA_FINDING_CHECKS) and findings:
            checks[name] = "issues"
        if checks[name] == "unavailable":
            reasons.append(f"{name} のプロジェクト設定を確認してください。")
    result["exit_code"] = 2 if reasons else int(any(summary.values()))
    if "incomplete" in checks.values():
        result["status"] = "incomplete"
    if reasons:
        result["reason"] = " ".join(reasons)


SHOT_LABEL = re.compile(r"[A-Za-z0-9_-]{1,40}\Z")
CHECK_LABELS = {"not_run": "未実行", "unavailable": "利用不可", "failed": "失敗", "incomplete": "未完了"}


def capture_arg(value):
    label, separator, selector = value.partition("=")
    if not separator or not SHOT_LABEL.fullmatch(label) or not selector.strip():
        raise argparse.ArgumentTypeError("撮影は LABEL=SELECTOR で指定してください。")
    return label, selector


def visual_path(path):
    resolved = path.resolve()
    if not resolved.is_relative_to(Path.cwd()) or path.is_symlink():
        raise CheckError("画像のパスは作業ディレクトリ内を指定してください。")
    return resolved


def image_command(command, png, *options):
    source = {"source": png} if isinstance(png, bytes) else {"source_path": png}
    return run_tool([command, "png:-", *options], "ImageMagick", **source, timeout=10).stdout


def png_dimensions(png):
    if isinstance(png, bytes):
        if len(png) > PNG_BYTES:
            raise CheckIncomplete(f"PNG が容量上限（{PNG_BYTES:,}バイト）を超えました。")
        return png_header_dimensions(png[:24])
    with png.open("rb") as source:
        if os.fstat(source.fileno()).st_size > PNG_BYTES:
            raise CheckIncomplete(f"PNG が容量上限（{PNG_BYTES:,}バイト）を超えました。")
        header = source.read(24)
    return png_header_dimensions(header)


def png_header_dimensions(header):
    if len(header) < 24 or header[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR":
        raise CheckError("比較画像を PNG として読み取れません。")
    width, height = struct.unpack(">II", header[16:24])
    if width > 828 or height > 1588:
        raise CheckIncomplete("比較画像の寸法が撮影範囲を超えています。")
    if not width or not height:
        raise CheckError("比較画像の寸法が不正です。")
    return width, height


def image_pixels(command, png):
    width, height = png_dimensions(png)
    pixels = image_command(command, png, "-colorspace", "sRGB", "-depth", "8", "rgba:-")
    if len(pixels) != width * height * 4:
        raise CheckError("比較画像のピクセルを読み取れません。")
    return width, height, pixels


def difference_box(current, baseline, width, height):
    left, top, right, bottom = width, height, -1, -1
    stride = width * 4
    for y in range(height):
        start = y * stride
        row, old_row = current[start:start + stride], baseline[start:start + stride]
        if row == old_row:
            continue
        top, bottom = min(top, y), y
        first = next(x // 4 for x, (a, b) in enumerate(zip(row, old_row)) if a != b)
        last = width - 1 - next(
            x // 4 for x, (a, b) in enumerate(zip(reversed(row), reversed(old_row))) if a != b
        )
        left, right = min(left, first), max(right, last)
    return left, top, right - left + 1, bottom - top + 1


def baseline_images(directory):
    if directory is None:
        return {}
    try:
        manifest = visual_path(directory / "shots.json")
        with manifest.open("rb") as source:
            data = json.loads(bounded_read(source, MANIFEST_BYTES, "比較元の shots.json"))
        if type(data["version"]) is not int or data["version"] != 1 or not isinstance(data["shots"], list):
            raise ValueError
        images, labels = {}, set()
        for item in data["shots"]:
            label = item["label"]
            if not SHOT_LABEL.fullmatch(label) or label in labels:
                raise ValueError
            labels.add(label)
            if item.get("status") == "failed":
                if "image" in item or not isinstance(item.get("reason"), str):
                    raise ValueError
                continue
            if item.get("status", "captured") not in ("captured", "new", "changed", "unchanged", "resized"):
                raise ValueError
            name = item["image"]
            if not isinstance(name, str) or not name.endswith(".png") or not SHOT_LABEL.fullmatch(name[:-4]):
                raise ValueError
            images[label] = name
        return images
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise CheckError("比較元の shots.json を読み取れません。") from None


def focused_review(shots):
    selected = {}

    def add(item, name, kind):
        selected.setdefault(name, {"image": name, "label": item["label"], "kind": kind})

    initial = next((item for item in shots if item["label"] == "initial" and "image" in item), None)
    if initial:
        add(initial, initial["image"], "initial")
    for item in shots:
        if item["status"] in ("changed", "new", "resized", "captured"):
            for name in item["review"]:
                add(item, name, item["status"])
    for item in shots:
        if "failure_image" in item:
            add(item, item["failure_image"], "failed")
    return list(selected.values())


def save_captures(captures, output, baseline, staging, *, viewport_css_px, focus_images=False):
    command = shutil.which("magick") or shutil.which("convert")
    if not command:
        raise CheckUnavailable("画像比較に必要な ImageMagick が利用できません。")
    previous = baseline_images(baseline)
    ready = staging / "shots"
    ready.mkdir()
    shots, unique = [], {}
    reviewed = set()
    review_pairs = {}
    last_key = old_pixels = None
    for capture in captures:
        label = capture["label"]
        item = {"label": label, "review": []}
        shots.append(item)
        if "reason" in capture:
            item.update(status="failed", reason=capture["reason"])
            if focus_images and "png" in capture:
                name = f"{label}.failure.png"
                png = staging / capture["png"]
                width, height = png_dimensions(png)
                png.replace(ready / name)
                item["failure_image"] = name
                item["png_px"] = {"width": width, "height": height}
            continue
        png = staging / capture["png"]
        width, height, pixels = image_pixels(command, png)
        item["png_px"] = {"width": width, "height": height}
        digest = (width, height, hashlib.sha256(pixels).digest())
        name = f"{label}.png"
        original = unique.setdefault(digest, label)
        if original == label:
            png = png.replace(ready / name)
        item["image"] = f"{original}.png"
        if original != label:
            item["duplicate_of"] = original

        old_name = previous.get(label)
        if old_name is None:
            item["status"] = "new" if baseline else "captured"
            if item["image"] not in reviewed:
                item["review"] = [item["image"]]
                reviewed.add(item["image"])
            continue
        old_path = visual_path(baseline / old_name)
        # 照合・デコード・切り出しには同じ読み取り結果を使う。
        with old_path.open("rb") as source:
            old_png = bounded_read(source, PNG_BYTES, "PNG")
        old_width, old_height = png_dimensions(old_png)
        old_key = (old_width, old_height, hashlib.sha256(old_png).digest())
        if old_key != last_key:
            old_pixels = image_pixels(command, old_png)[2]
            last_key = old_key
        if (width, height) != (old_width, old_height):
            item["status"] = "resized"
            if item["image"] not in reviewed:
                item["review"] = [item["image"]]
                reviewed.add(item["image"])
        elif pixels == old_pixels:
            item["status"] = "unchanged"
        else:
            x, y, w, h = difference_box(pixels, old_pixels, width, height)
            key = (digest, hashlib.sha256(old_pixels).digest())
            pair = review_pairs.get(key)
            if pair is None:
                geometry = f"{w}x{h}+{x}+{y}"
                pair = review_pairs[key] = [f"{label}.before.png", f"{label}.after.png"]
                for filename, source in zip(pair, (old_png, png)):
                    (ready / filename).write_bytes(
                        image_command(command, source, "+repage", "-crop", geometry, "+repage", "png:-")
                    )
            item.update(status="changed", box=[x, y, w, h], review=pair)

    manifest = {"version": 1, "viewport_css_px": viewport_css_px, "shots": shots}
    review = {}
    requested = {item["label"] for item in shots}
    omitted = [label for label in previous if label not in requested]
    if omitted:
        review["baseline_only"] = omitted
    if focus_images:
        review["review_images"] = focused_review(shots)
    manifest.update(review)
    (ready / "shots.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                      encoding="utf-8")
    output.mkdir()
    reserved = output.stat()
    try:
        ready.replace(output)
    except OSError:
        try:
            if os.path.samestat(reserved, output.lstat()):
                output.rmdir()
        except OSError:
            pass  # 内容が増えた場合などは残し、元の失敗を報告する。
        raise
    return {
        "status": "failed" if any(item["status"] == "failed" for item in shots) else "ok",
        "manifest": str((output / "shots.json").relative_to(Path.cwd())),
        "viewport_css_px": viewport_css_px,
        "shots": shots,
        **review,
    }


AXE_STRUCTURE = {"landmark-one-main", "page-has-heading-one", "region"}
HTML_HINTS = {"no-implicit-button-type", "no-inline-style"}


def applicable_checks(result):
    for name, state in result.get("checks", {}).items():
        if name == "storage" and state == "not_run" and result.get("storage_applicable") is False:
            continue
        yield name, state


def selection_summary(result, detail):
    """既定のHTML検査を比較する参考値。判定や診断保持上限には使わない。"""
    static = result.get("html_check", {})
    browser = result.get("browser", {})
    rules = detail.selection_rules
    structure = sum(rules[k] for k in AXE_STRUCTURE)
    implicit = rules["no-implicit-button-type"]
    inline = rules["no-inline-style"]
    summary = {"axe_structure": structure, "implicit_button": implicit, "inline_style": inline,
               "penalty": None}
    if result["exit_code"] == 2 or any(
        state != "ok" for name, state in applicable_checks(result) if name != "storage_persistence"
    ):
        return summary
    runtime = sum(browser.get(k, 0) for k in (
        "console_errors", "page_errors", "interaction_errors", "untappable_controls", "invisible_icons"
    )) + int(browser.get("overflow_px", 0) > 0) + sum(browser.get("local_storage_errors", {}).values())
    errors = (static["errors"] + static.get("stylelint_errors", 0) + static.get("eslint_errors", 0)
              + static.get("html_validate_errors", 0) - implicit - inline
              + browser.get("axe_violations", 0) - structure + browser.get("small_tap_targets", 0))
    warnings = static["warnings"] + static.get("eslint_warnings", 0) + static.get("js_static_warnings", 0)
    summary["penalty"] = 20 * runtime + 10 * errors + 5 * warnings + 2 * implicit + inline + structure
    return summary


def finding_text(kind, group):
    lines = "、".join(map(str, group["lines"][:3]))
    location = f"（{lines}行）" if lines else ""
    return f"{kind} ×{group['count']}{location}"


def finding_priority(item):
    kind = item[0]
    if kind in (SECRET_PATTERN_WARNING, CANVAS_TEXT_WARNING):
        return 0
    if kind.startswith(("html-check エラー ", "ページエラー ", "操作時エラー ",
                        "コンソールエラー ", "localStorage ", "横はみ出し ")):
        return 1
    if kind == "axe color-contrast":
        return 2
    if (kind.removeprefix("axe ") in AXE_STRUCTURE
            or kind.removeprefix("html-validate ") in HTML_HINTS):
        return 4
    return 3


def dimension_text(size):
    return f"{size['width']}×{size['height']}"


def interaction_summary(findings, exploration, suite, anchors):
    # 記録用の識別子や経路には触れず、伏字処理済みの対象だけを抜粋する。
    groups = {}
    for item in findings:
        status, code = item["status"], item["code"]
        if status not in ("FAIL", "WARNING"):
            continue
        group = groups.setdefault((status, code), {
            "status": status, "code": code, "count": 0, "targets": [],
        })
        group["count"] += 1
        target = item["target"]
        if item.get("classHint"):
            target = f"{target} (.{item['classHint']})"
        if len(group["targets"]) < 3 and target not in group["targets"]:
            group["targets"].append(target)
    priority = ("control-covered", "page-error", "console-error", "interaction-error")
    return {
        "findings": sorted(groups.values(), key=lambda g: (
            g["status"] != "FAIL", g["code"] not in priority, g["code"].startswith("axe-"),
        )),
        "coverage": exploration.get("coverage"),
        "limits": {
            "omissions": exploration.get("omissions", {}),
            "required_unverified": exploration.get("required_unverified", []),
            "drawing_semantics": exploration.get("drawing_semantics"),
            "unverified_checks": [key for key, group in suite.items() if group["status"] == "UNVERIFIED"],
            "unverified_anchors": anchors["counts"].get("UNVERIFIED", 0),
            "anchors_capped": anchors["capped"],
        },
    }


def emit(result, as_json):
    # ページ由来の単独サロゲートは UTF-8 に書き出せる形にする。
    def print(message):
        sys.stdout.write(message.encode("utf-8", "backslashreplace").decode("utf-8") + "\n")

    if as_json:
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return
    for group in result.get("interaction_summary", {}).get("findings", []):
        targets = [" ".join(str(t).split()) for t in group["targets"]]
        examples = "、".join(t if len(t) <= 100 else t[:60] + "…" + t[-36:] for t in targets)
        print(f"操作指摘 {group['status']} {group['code']} {group['count']}件　{examples}")
    if "file" in result:
        info = result["file"]
        print(f"ファイル {info['size_bytes']} バイト、SHA-256 {info['sha256_12']}")
    if "file_check" in result:
        counts = result["file_check"]
        print(f"検査 エラー {counts['errors']}件、警告 {counts['warnings']}件")
    if result.get("suggestions"):
        suggestions = "、".join(f"{message}（{count}件）" for message, count in result["suggestions"].items())
        print(f"最適化候補 {suggestions}")
    vendor_scripts = result.get("vendor_scripts")
    vendor_summary = ""
    if vendor_scripts:
        vendor_summary = finding_text("ベンダー script 除外（ESLint・Canvas fillText）", vendor_scripts)
    if "html_check" in result:
        static = result["html_check"]
        print(f"静的検査 エラー {static['errors']}件、警告 {static['warnings']}件")
        if static["top_warnings"]:
            groups = "、".join(f"{code} {n}件" for code, n in static["top_warnings"].items())
            print(f"主な警告 {groups}")
        additional = "、".join(
            f"{label} {static[key]}件"
            for key, label in (
                ("html_validate_errors", "html-validate エラー"),
                ("stylelint_errors", "stylelint エラー"),
                ("eslint_errors", "eslint エラー"),
                ("eslint_warnings", "eslint 警告"),
                ("js_static_warnings", "JS 静的警告"),
            )
            if key in static
        )
        if additional or vendor_summary:
            print("、".join(filter(None, (additional, vendor_summary))))
    elif vendor_summary:
        print(vendor_summary)
    if "browser" in result:
        browser = result["browser"]
        if browser["status"] == "unavailable":
            print("Playwright 利用不可。静的検査を実施しました。")
        elif browser["status"] == "ok":
            print(
                f"Chromium 横はみ出し {browser['overflow_px']}px、"
                f"コンソールエラー {browser['console_errors']}件、"
                f"ページエラー {browser['page_errors']}件"
            )
            additional = "、".join(
                f"{label} {browser[key]}件"
                for key, label in (
                    ("interaction_errors", "操作時エラー"),
                    ("axe_violations", "axe 違反"),
                    ("untappable_controls", "押せない操作候補"),
                    ("small_tap_targets", "小さいタップ対象"),
                )
                if key in browser
            )
            if "invisible_icons" in browser:
                types = "、".join(f"{ICON_ISSUES[kind]} {count}件"
                                 for kind, count in browser["invisible_icon_types"].items() if count)
                additional += ("、" if additional else "") + f"不可視アイコン {browser['invisible_icons']}件"
                if types:
                    additional += f"（{types}）"
            interaction = browser.get("interaction", {})
            if interaction.get("status") == "incomplete":
                progress = (f"操作 試行 {interaction['attempted']}件、成功 {interaction['performed']}件、"
                            f"スキップ {interaction['skipped']}件、省略 {interaction['omitted']}件")
                additional += ("、" if additional else "") + progress
            if additional:
                print(additional)
            if "screenshot" in browser:
                viewport = dimension_text(browser["viewport_css_px"])
                png = dimension_text(browser["screenshot_png_px"])
                print(f"スクリーンショット保存済み（ビューポート {viewport} CSS px、PNG {png} px）")
    if "storage_persistence" in result.get("checks", {}):
        parts = []
        storage = result.get("browser", {}).get("local_storage_errors")
        if storage is not None:
            getter, set_item = ("未検査" if storage[key] is None else f"{storage[key]}件"
                                for key in STORAGE_FAULTS)
            parts.append(f"localStorage 未捕捉エラー 取得 {getter}、setItem {set_item}")
            triggered = result["browser"]["local_storage_faults_triggered"]
            untriggered = [label for key, label in zip(STORAGE_FAULTS, ("取得", "setItem"))
                           if triggered[key] is False]
            if untriggered:
                parts.append(f"障害未発火 {'・'.join(untriggered)}")
        static = result.get("html_check", {})
        for field, label in (("downgraded_warnings", " を情報に降格（両障害を確認）"),
                             ("advisories", " 静的検出（参考）")):
            if WEB_STORAGE_WARNING in static.get(field, {}):
                info = static[field][WEB_STORAGE_WARNING]
                parts.append(finding_text(WEB_STORAGE_WARNING + label, {**info, "lines": info.get("lines", [])}))
        persistence = result.get("interaction_suite", {}).get("persistence", {}).get("status")
        parts.append("保存・復元 " + (persistence if persistence in ("PASS", "FAIL") else "未確認"))
        print("、".join(parts))
    if "interaction_suite" in result:
        suite = result["interaction_suite"]
        print("操作検査 " + "、".join(f"{label} {suite[key]['status']}"
                                       for key, label in INTERACTION_LABELS.items()))
        for key, label in INTERACTION_LABELS.items():
            cases = suite[key].get("cases", [])
            for case in cases:
                if case["status"] != "FAIL" and not ("detail" in result and case["status"] == "UNVERIFIED"):
                    continue
                trace = case.get("steps", [])
                steps = ("… → " if len(trace) > 7 else "") + " → ".join(trace[-7:])
                print(f"{label} {case['name']}（seed {case['seed']}） {steps or '読込'}"
                      f"。期待 {json.dumps(case['expected'], ensure_ascii=False)}"
                      f"、実測 {json.dumps(case['actual'], ensure_ascii=False)}")
    if "exploration" in result:
        exploration = result["exploration"]
        coverage = exploration.get("coverage")
        anchors = result["anchors"]
        counts = result["interaction_counts"]
        print(f"全検査の指摘 FAIL {counts['FAIL']}件、WARNING {counts['WARNING']}件")
        scope = "自動探索 未実行"
        if coverage:
            dom, screens, canvas = (coverage[key] for key in ("dom", "screens", "canvas"))
            scope = (f"発見範囲 DOM {dom['operated']}/{dom['discovered']}、画面 {screens['inspected']}/{screens['discovered']}、"
                     f"Canvas {canvas['observed']}/{canvas['discovered']}")
        print(f"{scope}、アンカー {anchors['counts'].get('FAIL', 0)}件欠落")
        reasons = exploration.get("required_unverified") or list(exploration.get("omissions", {}))
        print(f"探索制限・未確認 UNVERIFIED {counts['UNVERIFIED']}件" +
              ("　" + "、".join(reasons[:3]) if reasons else ""))
        if exploration.get("graphics", {}).get("software"):
            print("描画環境 ソフトウェア描画。描画の遅延には実行環境の影響があり得ます。")
        if anchors["missing"]:
            anchor = anchors["missing"][0]
            print(f"参照先なし #{' '.join(anchor['target'].split())[:120]}（{anchor['lines'][0]}行）")
    if "interaction_comparison" in result:
        counts = result["interaction_comparison"]["counts"]
        print(f"比較 新規 {counts['new']}件、解消 {counts['resolved']}件、継続 {counts['continuing']}件、"
              f"未確認 {counts['unverified']}件")
    incomplete = [f"{name} {CHECK_LABELS[state]}" for name, state in applicable_checks(result)
                  if state in CHECK_LABELS and (name != "Playwright" or state != "unavailable")]
    incomplete.extend(f"{name} 問題あり" for name in MEDIA_FINDING_CHECKS
                      if result.get("checks", {}).get(name) == "issues")
    if result.get("storage_applicable") is False:
        incomplete.append("storage 対象外（静的検出なし）")
    if incomplete:
        print("検査状況 " + "、".join(incomplete))
    if "visual" in result:
        visual = result["visual"]
        if "manifest" in visual:
            counts = Counter(item["status"] for item in visual["shots"])
            labels = {"captured": "撮影", "new": "新規", "unchanged": "差分なし",
                      "changed": "差分あり", "resized": "寸法変更", "failed": "失敗"}
            summary = "、".join(f"{labels[state]} {count}件" for state, count in counts.items())
            duplicates = sum("duplicate_of" in item for item in visual["shots"])
            review = (len(visual["review_images"]) if "review_images" in visual else
                      len({name for item in visual["shots"] for name in item["review"]}))
            failed = "、".join(item["label"] for item in visual["shots"] if item["status"] == "failed")
            viewport = dimension_text(visual["viewport_css_px"])
            sizes = dict.fromkeys(dimension_text(item["png_px"]) for item in visual["shots"] if "png_px" in item)
            png = "、".join(f"{size} px" for size in sizes) or "なし"
            omitted = visual.get("baseline_only", [])
            if omitted:
                summary += f"、前回のみ {len(omitted)}件（{'、'.join(omitted[:3])}）"
            print(f"画像 {summary}、重複 {duplicates}件、確認画像 {review}枚 {visual['manifest']}"
                  + f"（ビューポート {viewport} CSS px、PNG {png}）"
                  + (f"（失敗 {failed}）" if failed else ""))
        else:
            print(f"画像 {CHECK_LABELS[visual['status']]}" +
                  (f"。{visual['reason']}" if "reason" in visual else ""))
    status = ("検査未完了" if result.get("status") == "incomplete"
              else {0: "問題なし", 1: "問題あり", 2: "実行不能"}[result["exit_code"]])
    message = f"判定 {result.get('verdict', status)}"
    if "reason" in result:
        message += f"。{' '.join(result['reason'].splitlines())}"
    if "selection" in result:
        rank = result["selection"]
        value = rank["penalty"]
        message += "｜選別 " + ("評価保留" if value is None else f"減点 {value}（小さい順）")
        if rank["axe_structure"]:
            message += f"、axe のうち構造 {rank['axe_structure']}件"
        if rank["implicit_button"] or rank["inline_style"]:
            message += f"、HTML のうち type 省略 {rank['implicit_button']}件・inline style {rank['inline_style']}件"
    targets = result.get("browser", {}).get("contrast_targets")
    if targets:
        message += "｜color-contrast 例 " + "、".join(targets)
    print(message)
    detail = result.get("detail")
    if detail is None and result.get("findings"):
        groups = sorted(result["findings"].items(), key=finding_priority)
        summary = "、".join(finding_text(kind, group) for kind, group in groups[:3])
        print(f"主な原因 {summary}" + (f"、他{len(groups) - 3}種類" if len(groups) > 3 else ""))
        return
    if detail is None:
        detail = {}
        for field, kind in (("js_secret_patterns", SECRET_PATTERN_WARNING),
                            ("js_canvas_fill_text", CANVAS_TEXT_WARNING)):
            if field in result:
                detail[kind] = result[field]
    limit = 29 if len(detail) > 30 else 30
    groups = sorted(detail.items(), key=lambda item: (
        item[0] != SECRET_PATTERN_WARNING,
        item[0] != CANVAS_TEXT_WARNING,
        not item[0].startswith("不可視アイコン "),
        not item[0].startswith(("操作時エラー ", "axe ")),
    ))
    for kind, group in groups[:limit]:
        lines = "、".join(map(str, group["lines"][:3]))
        location = f"（{lines}行）" if lines else ""
        print(f"{kind} ×{group['count']}{location}")
    if len(detail) > limit:
        print(f"…他{len(detail) - limit}種類")


def brief_result(result, detail):
    code = result["exit_code"]
    checks = result.get("checks", {})
    unfinished = [name for name, status in applicable_checks(result)
                  if status in CHECK_LABELS or (status == "unverified" and name != "storage_persistence")]
    summary = {key: result[key] for key in ("exit_code", "status", "reason", "interaction_summary", "interaction_counts",
                                            "interaction_record", "file_check", "selection", "storage_applicable") if key in result}
    summary["verdict"] = result.get("verdict", ("PASS", "FAIL", "UNVERIFIED")[code])
    summary["storage_persistence"] = checks.get("storage_persistence", "unverified")
    if "suggestions" in result:
        summary["suggestions"] = sum(result["suggestions"].values())
    for section in ("html_check", "browser"):
        if section in result:
            summary[section] = {k: v for k, v in result[section].items()
                                if type(v) is int or k in ("status", "local_storage_errors", "screenshot", "contrast_targets")}
    visual = result.get("visual", {})
    if visual:
        if visual["status"] != "ok":
            unfinished.append("visual")
        summary["visual"] = {k: visual[k] for k in ("manifest", "status", "reason") if k in visual}
        if "baseline_only" in visual:
            summary["visual"]["baseline_only_count"] = len(visual["baseline_only"])
        summary["visual"]["counts"] = Counter(item["status"] for item in visual.get("shots", []))
    if "interaction_comparison" in result:
        summary["interaction_comparison"] = result["interaction_comparison"]["counts"]
    # 経路の要約は判定済みの診断予算・内訳を書き換えない。
    causes = Findings(False)
    causes.brief = True
    causes.update(detail)
    for name, check in result.get("interaction_suite", {}).items():
        if check["status"] == "UNVERIFIED":
            unfinished.append(name)
        for case in check.get("cases", []):
            if case["status"] == "FAIL":
                add_finding(causes, f"操作検査 {name} {case['name']}")
    for issue in result.get("exploration", {}).get("issues", []):
        line = issue.get("target") if issue["code"] in ("page-error", "console-error") else None
        add_finding(causes, "操作検査 " + issue["code"], line)
    anchors = result.get("anchors", {})
    if anchors.get("capped") or anchors.get("counts", {}).get("UNVERIFIED"):
        unfinished.append("anchors")
    for anchor in anchors.get("missing", []):
        for line in anchor["lines"]:
            add_finding(causes, "リンク先なし " + anchor["target"][:120], line)
    if detail.exceeded and "diagnostics" not in unfinished:
        unfinished.append("diagnostics")
    summary["incomplete_checks"] = unfinished
    groups = sorted(causes.items(), key=finding_priority)
    summary["findings"] = {
        kind: {"count": group["count"], "lines": group["lines"][:3],
               "omitted_lines": max(0, group["count"] - 3) if group["lines"] else 0}
        for kind, group in groups[:3]
    }
    summary["omitted_groups"] = max(0, len(groups) - 3)
    if detail.truncated or detail.exceeded or causes.truncated:
        summary["truncated"] = True
    summary["next"] = ("検査環境・設定と reason を確認" if code == 2 else
                       "主な原因と --json --detail を確認" if groups or code else
                       "未確認の操作手順を確認" if summary["verdict"] == "UNVERIFIED" else
                       "必要な実機確認へ")
    return summary


def finish(result, detail, as_json, detailed):
    if detail.exceeded:
        result.update(exit_code=2, status="incomplete")
        if "verdict" in result and result["verdict"] != "FAIL":
            result["verdict"] = "UNVERIFIED"
        reason = result.get("reason", "")
        result["reason"] = " ".join(filter(None, (reason, "診断内訳が保持上限を超えました。")))
    if "html_check" in result and "anchors" not in result:
        result["selection"] = selection_summary(result, detail)
    for group in detail.values():
        if detail.detailed or group is result.get("js_canvas_fill_text"):
            group["lines"].sort()
    if detailed:
        result["detail"] = detail
    elif not as_json or "file_check" in result:
        result["findings"] = detail
    if as_json and not detail.brief and "interaction_summary" in result:
        result = {"interaction_summary": result["interaction_summary"], **result}
    emit(brief_result(result, detail) if detail.brief else result, as_json)
    return result["exit_code"]


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    parser = ArgumentParser(prog="check-work", description="ファイル形式に応じた検査結果を短く表示します。",
                            allow_abbrev=False)
    parser.add_argument("file", type=Path, metavar="FILE")
    parser.add_argument("--json", action="store_true", help="1 行の JSON を出力")
    parser.add_argument("--brief", action="store_true", help="--json の結果を要約")
    parser.add_argument("--detail", action="store_true", help="検査結果の種類別内訳を出力")
    view = parser.add_mutually_exclusive_group()
    view.add_argument("--shot", type=Path, metavar="OUT.png", help="PNG を保存")
    view.add_argument("--shots", type=Path, metavar="DIR", help="初期画面と操作後を新規ディレクトリに保存")
    parser.add_argument("--capture", action="append", type=capture_arg, default=[], metavar="LABEL=SELECTOR",
                        help="指定した要素をクリックした後の画面を追加（繰り返し可）")
    parser.add_argument("--baseline", type=Path, metavar="DIR", help="前回の --shots 出力と比較")
    parser.add_argument("--focus-images", action="store_true", help="--shots に確認画像の優先順を追加")
    parser.add_argument("--interactions", action="store_true", help="HTML の自動操作検査を追加")
    parser.add_argument("--interaction-profile", type=Path, metavar="FILE.json",
                        help="操作手順と期待値を指定して自動操作検査を追加")
    parser.add_argument("--interaction-record", type=Path, metavar="FILE.json", help="操作と比較用の検査範囲を新規保存")
    parser.add_argument("--interaction-replay", type=Path, metavar="FILE.json", help="保存した失敗経路を再実行")
    parser.add_argument("--interaction-compare", type=Path, metavar="FILE.json", help="保存した検査結果と比較")
    result = {}
    detected_values = ()
    as_json = "--json" in argv
    detailed = "--detail" in argv
    detail = Findings(detailed)

    try:
        args = parser.parse_args(argv)
        as_json = args.json
        detailed = args.detail
        if args.brief and not as_json:
            raise CheckError("--brief には --json が必要です。")
        detail.brief = args.brief
        path = args.file.resolve()
        if not path.is_file():
            raise CheckError("対象ファイルが見つからないか、通常のファイルではありません。")
        suffix = path.suffix.lower()
        run_interactions = bool(args.interactions or args.interaction_profile or args.interaction_record
                                or args.interaction_replay or args.interaction_compare)
        shelf = Path(os.environ.get("CHECK_WORK_TOOLS_DIR") or Path(__file__).resolve().parent).expanduser()
        if suffix not in (".html", ".htm"):
            if suffix not in FILE_CHECKS:
                raise CheckUnavailable(f"未対応の拡張子です（{suffix or '拡張子なし'}）。")
            if args.shot or args.shots or args.capture or args.baseline or args.focus_images:
                raise CheckError("画像出力オプションは HTML 専用です。")
            if run_interactions:
                raise CheckError("操作検査オプションは HTML 専用です。")
            detail.detailed = detailed or as_json
            result["file"] = file_info(path, None if suffix in (".epub", ".glb") else INPUT_BYTES)
            check_file(path, shelf, suffix, result, detail)
            return finish(result, detail, as_json, detailed)
        interaction_profile = load_interaction_profile(args.interaction_profile) if run_interactions else None
        replay = load_interaction_record(args.interaction_replay) if args.interaction_replay else None
        compare = load_interaction_record(args.interaction_compare) if args.interaction_compare else replay
        record_path = args.interaction_record
        if record_path and (record_path.exists() or record_path.is_symlink() or not record_path.parent.is_dir()):
            raise CheckError("--interaction-record には親が存在する新規ファイルを指定してください。")
        if args.shot and (
            args.shot.resolve() == path or (args.shot.exists() and args.shot.samefile(path))
        ):
            raise CheckError("スクリーンショットの保存先に対象 HTML は指定できません。")
        if args.shot:
            for source in (args.interaction_profile, args.interaction_compare, args.interaction_replay, record_path):
                if source and (args.shot.resolve() == source.resolve()
                               or args.shot.exists() and source.exists() and args.shot.samefile(source)):
                    raise CheckError("スクリーンショットの保存先に操作設定・操作記録は指定できません。")
        if (args.capture or args.baseline or args.focus_images) and not args.shots:
            raise CheckError("--capture、--baseline、--focus-images には --shots が必要です。")
        labels = {label for label, _ in args.capture}
        if len(args.capture) > 8 or len(labels) != len(args.capture) or "initial" in labels:
            raise CheckError("撮影ラベルは initial を除く重複のない名前で、最大8件です。")
        output = visual_path(args.shots) if args.shots else None
        baseline = visual_path(args.baseline) if args.baseline else None
        if output and (output.exists() or not output.parent.is_dir()):
            raise CheckError("--shots には、親が存在する新規ディレクトリを指定してください。")
        result["file"] = file_info(path, INPUT_BYTES)
        detail.summary_only = as_json and not detailed and not args.brief
        checks = result["checks"] = dict.fromkeys(
            ("html-check", "html-validate", "stylelint", "eslint", "Playwright", "axe", "interaction", "storage"),
            "not_run",
        )
        required_error = None
        warning_codes = Counter()
        try:
            static, warning_codes = html_check(path, shelf, detail)
            result["html_check"] = static
            checks["html-check"] = "ok"
        except CheckError as error:
            checks["html-check"] = error.status
            required_error = str(error)
            static = {"errors": 0, "warnings": 0, "top_warnings": {}}
        inline = InlineContent(detail, check_links=run_interactions)
        with path.open(encoding="utf-8-sig", errors="replace") as source:
            html = source.read(INPUT_BYTES + 1)
        if len(html) > INPUT_BYTES:
            raise CheckIncomplete(f"入力が容量上限（{INPUT_BYTES:,}バイト）を超えました。")
        inline.feed(html)
        inline.close()
        has_storage_warning = bool(warning_codes[WEB_STORAGE_WARNING])
        # html-check は localStorage と sessionStorage に同じ警告コードを使う。
        # sessionStorage が含まれる場合、localStorage の障害注入結果を静的検出全体には適用しない。
        local_only_warning = has_storage_warning and "sessionStorage" not in unescape(html)
        vendor_lines = [script.vendor_line for script in inline.scripts if script.vendor_line]
        if vendor_lines:
            result["vendor_scripts"] = {"count": len(vendor_lines), "lines": vendor_lines}
        secrets, detected_values = scan_secret_patterns(html)
        del html
        if secrets["count"]:
            result["js_secret_patterns"] = secrets
            detail[SECRET_PATTERN_WARNING] = secrets
        additional = {"js_static_warnings": (
            inline.unsafe_links + js_warning_count(inline.scripts, detail) + secrets["count"]
        )}
        additional.update(eslint_count(inline.scripts, shelf, detail, checks))
        additional.update(optional_lint_counts(path, inline.styles, shelf, detail, checks))
        if CANVAS_TEXT_WARNING in detail:
            result["js_canvas_fill_text"] = detail[CANVAS_TEXT_WARNING]
        static.update(additional)
        uses_storage = uses_local_storage(inline.scripts)
        if has_storage_warning or uses_storage:
            result["storage_applicable"] = True
            checks["storage_persistence"] = "unverified"
        elif checks["html-check"] == "ok" and not inline.has_script_src:
            result["storage_applicable"] = False
        if run_interactions:
            result["anchors"] = redact_interaction(inline.anchors(path.as_uri()), detected_values)
        del inline
        with ExitStack() as stack:
            staging = None
            if output:
                staging = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=output.parent, prefix=".check-work-")))
            try:
                browser = result["browser"] = browser_check(
                    path, shelf, args.shot, detail, detected_values=detected_values, uses_storage=uses_storage,
                    captures=args.capture if output else None, detailed=detailed, focus_images=args.focus_images,
                    staging=staging,
                    **({"interaction_profile": interaction_profile, "interaction_replay": replay} if run_interactions else {}),
                )
            except CheckError as error:
                browser = result["browser"] = {"status": error.status}
                required_error = required_error or str(error)
            checks["Playwright"] = browser["status"]
            checks.update(browser.pop("checks", {}))
            if checks["storage"] != "not_run":
                result["storage_applicable"] = True
            if run_interactions:
                result["exploration"] = redact_interaction(browser.pop("exploration", {}), detected_values)
                suite = result["interaction_suite"] = interaction_results(browser, detected_values)
                persistence_status = suite["persistence"]["status"]
                if persistence_status in ("PASS", "FAIL"):
                    checks["storage_persistence"] = persistence_status.lower()
            if output:
                captured = browser.pop("captures", None)
                viewport = browser.pop("viewport_css_px", None)
                if captured is None:
                    result["visual"] = {"status": "not_run"}
                else:
                    try:
                        result["visual"] = save_captures(
                            captured, output, baseline, staging, viewport_css_px=viewport,
                            focus_images=args.focus_images,
                        )
                    except (CheckError, OSError) as error:
                        status = error.status if isinstance(error, CheckError) else "failed"
                        result["visual"] = {"status": status, "reason": safe_diagnostic(str(error), detected_values)}
                if args.brief and "manifest" in result["visual"]:
                    result["visual"]["manifest"] = safe_diagnostic(result["visual"]["manifest"], detected_values)
                if result["visual"]["status"] != "ok":
                    required_error = required_error or "要求した画像検査が完了していません。"
                if result["visual"]["status"] == "incomplete":
                    result["status"] = "incomplete"
        if has_storage_warning:
            report_storage_warning(static, warning_codes, browser, checks, detail, local_only=local_only_warning)
        result["exit_code"] = int(
            bool(static["errors"] or static["warnings"] or any(additional.values()))
            or browser.get("overflow_px", 0) > 0
            or any(browser.get(key, 0) for key in (
                "console_errors", "page_errors", "interaction_errors", "axe_violations",
                "untappable_controls", "invisible_icons", "small_tap_targets",
            ))
            or any(browser.get("local_storage_errors", {}).values())
            or any(check["status"] == "FAIL" for check in result.get("interaction_suite", {}).values())
        )
        if run_interactions:
            exploration = result["exploration"]
            anchors = result["anchors"]
            artifact = interaction_artifact(exploration, suite, interaction_profile, anchors, replay)
            result["interaction_summary"] = interaction_summary(artifact["findings"], exploration, suite, anchors)
            if compare is not None:
                result["interaction_comparison"] = redact_interaction(
                    compare_interactions(compare, artifact), detected_values,
                )
            counts = Counter(item["status"] for item in artifact["findings"])
            counts["FAIL"] += static["errors"] + sum(static.get(key, 0) for key in (
                "html_validate_errors", "stylelint_errors", "eslint_errors",
            ))
            counts["WARNING"] += static["warnings"] + static.get("eslint_warnings", 0) + static["js_static_warnings"]
            initial = next(iter(exploration.get("checkpoints", [])), {}).get("key")
            initial_codes = Counter(item["code"] for item in exploration.get("issues", [])
                                    if initial in item["checkpoints"])
            counts["FAIL"] += sum(max(0, observed - repeated) for observed, repeated in (
                (int(browser.get("overflow_px", 0) > 0), initial_codes["overflow"]),
                (browser.get("page_errors", 0), initial_codes["page-error"]),
                (browser.get("console_errors", 0), initial_codes["console-error"]),
                (browser.get("axe_violations", 0), sum(count for code, count in initial_codes.items()
                                                     if code.startswith("axe-"))),
                (browser.get("untappable_controls", 0), sum(count for code, count in initial_codes.items()
                                                          if code.startswith("control-"))),
                (browser.get("invisible_icons", 0) + browser.get("small_tap_targets", 0), 0),
                (sum(value or 0 for value in browser.get("local_storage_errors", {}).values()), 0),
            ))
            counts["UNVERIFIED"] = (exploration.get("counts", {}).get("UNVERIFIED", 0)
                                    + sum(item["status"] == "UNVERIFIED" for item in suite.values())
                                    + anchors["counts"].get("UNVERIFIED", 0))
            result["interaction_counts"] = {key: counts[key] for key in ("FAIL", "WARNING", "UNVERIFIED")}
            profile_unfinished = any(suite[key]["status"] == "UNVERIFIED"
                                     for key, cases in interaction_profile.get("checks", {}).items() if cases)
            unfinished = (not exploration or bool(exploration.get("required_unverified")) or anchors["capped"]
                          or profile_unfinished or required_error
                          or any(state in ("failed", "incomplete") for state in checks.values())
                          or replay is not None and result["interaction_comparison"]["counts"]["unverified"])
            result["verdict"] = ("FAIL" if counts["FAIL"] else "UNVERIFIED" if unfinished
                                 else "PASS WITH WARNINGS" if counts["WARNING"] else "PASS")
            result["exit_code"] = int(bool(counts["FAIL"]))
            if record_path:
                save_interaction_record(record_path, redact_interaction(artifact, detected_values))
                if args.brief:
                    result["interaction_record"] = safe_diagnostic(str(record_path), detected_values)
        failed_checks = [name for name, state in checks.items() if state in ("failed", "incomplete")]
        if any(checks[name] == "incomplete" for name in failed_checks):
            result["status"] = "incomplete"
        if browser["status"] == "unavailable" and (args.shot or result["exit_code"] == 0):
            required_error = required_error or "Playwright のブラウザー検査を実行できません。"
        if required_error or failed_checks:
            result.update(exit_code=2, reason=safe_diagnostic(
                required_error or f"検査を完了できません（{'、'.join(failed_checks)}）。", detected_values,
            ))
    except CheckError as error:
        result.update(exit_code=2, reason=safe_diagnostic(str(error), detected_values))
        if error.status == "incomplete":
            result["status"] = "incomplete"
    except (OSError, RuntimeError) as error:
        reason = f"パスまたはファイルを処理できません（{error}）。"
        result.update(exit_code=2, reason=safe_diagnostic(reason, detected_values))
    return finish(result, detail, as_json, detailed)


if __name__ == "__main__":
    sys.exit(main())
