"use strict";

const { createHash } = require("node:crypto");

function digest(value) {
    return createHash("sha256").update(JSON.stringify(value)).digest("hex").slice(0, 20);
}

function installProbe() {
    const targetSelector = [
        "button", "a[href]", "area[href]", "input:not([type=hidden])", "select", "textarea", "summary",
        '[contenteditable]:not([contenteditable=false])', '[draggable=true]', "[onclick]", "[popover]",
        '[role~=button]', '[role~=link]', '[role~=tab]', '[role~=menuitem]', '[role~=menuitemcheckbox]',
        '[role~=menuitemradio]', '[role~=checkbox]', '[role~=radio]', '[role~=switch]', '[role~=combobox]',
        '[role~=option]', '[role~=slider]', '[role~=spinbutton]', '[role~=treeitem]', '[role~=textbox]',
    ].join(",");
    const panelSelector = "main, dialog, [role=dialog], [role=alertdialog], [role=tabpanel], "
        + "[role=menu], [role=listbox], [popover], section[id], [hidden][id], h1, h2";
    const roots = new Set([document]);
    const canvasTypes = new WeakMap();
    const requestedContexts = new WeakMap();
    const trackedGL = new WeakSet();
    const sampleCanvas = document.createElement("canvas");
    sampleCanvas.width = 16;
    sampleCanvas.height = 12;
    const sampleContext = sampleCanvas.getContext("2d", { willReadFrequently: true });
    let events = [];
    let truncated = false;

    function selector(node) {
        const parts = [];
        let length = 0;
        for (let element = node; element?.nodeType === 1;) {
            const root = element.getRootNode();
            const id = element.id && element.id.length <= 80 && "#" + CSS.escape(element.id);
            if (id && root.querySelectorAll(id).length === 1) {
                parts.unshift(id);
                length += id.length;
                element = root.host;
                if (element) parts.unshift(" >> css=");
            } else {
                const tag = CSS.escape(element.localName);
                let index = 1;
                for (let prev = element.previousElementSibling; prev; prev = prev.previousElementSibling) {
                    if (prev.localName === element.localName) index++;
                }
                const part = tag + ":nth-of-type(" + index + ")";
                parts.unshift(part);
                length += part.length;
                element = element.parentElement;
                if (element) parts.unshift(" > ");
                else if (root.host) {
                    parts.unshift(" >> css=");
                    element = root.host;
                }
            }
            if (length > 320) return null;
        }
        return parts.join("");
    }

    function add(code, node, actual, status = "FAIL") {
        if (events.length >= 64) { truncated = true; return; }
        const element = node?.nodeType === 1 ? node : node?.parentElement;
        events.push({ code, target: element ? selector(element) : "document", actual, status });
    }

    function visible(node) {
        const box = node.getBoundingClientRect();
        return box.width > 0 && box.height > 0
            && node.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true, contentVisibilityAuto: false });
    }

    function badText(node, text, transient = false) {
        if (!text || !node || node.closest("pre,code,kbd,samp,script,style,template,noscript,[aria-hidden=true]")) return;
        const match = text.slice(0, 2048).match(/(?<![\p{L}\p{N}_])(?:[-+]?Infinity|NaN)(?![\p{L}\p{N}_])/u);
        if (match && (transient ? node.isConnected && visible(node) : visible(node))) {
            add("invalid-number", node, match[0]);
        }
    }

    function inspectText(root, parent, transient, limit) {
        if (root.nodeType === Node.TEXT_NODE) {
            badText(parent, root.data, transient);
            return;
        }
        if (root.nodeType !== Node.ELEMENT_NODE) return;
        const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
        for (let index = 0, node; index < limit && (node = walker.nextNode()); index++) {
            badText(transient ? parent : node.parentElement, node.data, transient);
        }
    }

    const observer = new MutationObserver(records => {
        if (records.length > 240) truncated = true;
        for (const item of records.slice(0, 240)) {
            if (item.type === "characterData") {
                badText(item.target.parentElement, item.oldValue, true);
                badText(item.target.parentElement, item.target.data);
                continue;
            }
            for (const node of Array.from(item.addedNodes).slice(0, 16)) {
                inspectText(node, item.target, false, 24);
            }
            for (const node of Array.from(item.removedNodes).slice(0, 16)) {
                inspectText(node, item.target, true, 24);
            }
        }
    });
    const observe = root => observer.observe(root, {
        subtree: true, childList: true, characterData: true, characterDataOldValue: true,
    });
    const attachShadow = Element.prototype.attachShadow;
    Element.prototype.attachShadow = function (options) {
        const root = attachShadow.call(this, options);
        if (options.mode === "open" && roots.size < 40) {
            roots.add(root);
            observe(root);
        }
        return root;
    };
    document.addEventListener("DOMContentLoaded", () => {
        observe(document);
        // Declarative Shadow DOM does not call attachShadow.
        const walker = document.createTreeWalker(document, NodeFilter.SHOW_ELEMENT);
        for (let index = 0, node; index < 20000 && (node = walker.nextNode()) && roots.size < 40; index++) {
            if (node.shadowRoot && !roots.has(node.shadowRoot)) {
                roots.add(node.shadowRoot);
                observe(node.shadowRoot);
            }
        }
    }, { once: true });

    const nativeContext = HTMLCanvasElement.prototype.getContext;
    HTMLCanvasElement.prototype.getContext = function (type) {
        if (typeof type === "string" && /webgl/.test(type)) requestedContexts.set(this, type);
        let context;
        try {
            context = nativeContext.apply(this, arguments);
        } catch (error) {
            add("canvas-context", this, error.name, "WARNING");
            throw error;
        }
        if (context && typeof type === "string") {
            canvasTypes.set(this, type);
            if (/webgl/.test(type) && !trackedGL.has(this)) {
                trackedGL.add(this);
                this.addEventListener("webglcontextlost", () => add("webgl-context-lost", this, "webglcontextlost"));
            }
        }
        return context;
    };
    const transfer = HTMLCanvasElement.prototype.transferControlToOffscreen;
    if (transfer) HTMLCanvasElement.prototype.transferControlToOffscreen = function () {
        const result = transfer.apply(this, arguments);
        canvasTypes.set(this, "offscreen");
        return result;
    };
    window.addEventListener("webglcontextlost", event => {
        if (!trackedGL.has(event.target)) add("webgl-context-lost", event.target, "webglcontextlost");
    }, true);

    for (const key of ["AudioContext", "webkitAudioContext"]) {
        const Audio = window[key];
        if (!Audio) continue;
        const resume = Audio.prototype.resume;
        if (typeof resume === "function" && !Audio.prototype.__checkWorkResume) {
            Object.defineProperty(Audio.prototype, "__checkWorkResume", { value: true });
            Audio.prototype.resume = function () {
                try {
                    const result = resume.apply(this, arguments);
                    void result.catch(error => add("audio-resume", null, error.name, "WARNING"));
                    return result;
                } catch (error) {
                    add("audio-resume", null, error.name, "WARNING");
                    throw error;
                }
            };
        }
        window[key] = new Proxy(Audio, {
            construct(target, args, newTarget) {
                try {
                    return Reflect.construct(target, args, newTarget);
                } catch (error) {
                    add("audio-context", null, error.name, "WARNING");
                    throw error;
                }
            },
        });
    }
    window.addEventListener("error", event => {
        if (event.target?.matches?.("audio, audio source")) add("audio-load", event.target, "media error", "WARNING");
    }, true);

    function focusIssue(node) {
        const modal = Array.from(document.querySelectorAll('dialog:modal,[role=dialog][aria-modal=true]'))
            .filter(visible).at(-1);
        if (node instanceof Element && node !== document.body
            && (node.closest("[inert],[aria-hidden=true]") || !visible(node))) return "hidden-focus";
        if (modal && node && !modal.contains(node)) return "modal-focus-escape";
        return null;
    }
    window.addEventListener("focusin", event => {
        const issue = focusIssue(event.target);
        if (issue) add(issue, event.target, "focusin");
    }, true);

    function targetType(element) {
        if (element.matches('input:not([type=button],[type=reset],[type=submit],[type=image],[type=file]),select')) return "field";
        if (element.matches('textarea,[contenteditable]:not([contenteditable=false])')) return "edit";
        if (element.matches("[draggable=true]")) return "drag";
        return "tap";
    }

    function descriptor(element) {
        const target = selector(element);
        if (!target) return null;
        const policy = window.__checkWorkPolicy.classify(element);
        const role = element.getAttribute("role") || "";
        const kind = targetType(element);
        let deny = policy.deny;
        if (!deny && !element.matches("a,area,button,input,select,textarea,summary,[role],[draggable=true],[contenteditable]")) {
            deny = "unknown-action";
        }
        const text = (element.getAttribute("aria-label") || element.getAttribute("title")
            || (kind === "tap" ? element.textContent?.trim().slice(0, 80) : "") || "").slice(0, 80);
        const landmark = element.closest(panelSelector);
        const toggles = ["aria-expanded", "aria-selected", "aria-pressed", "aria-checked", "aria-controls", "popovertarget"]
            .map(attr => element.getAttribute(attr));
        const type = element.localName + ":" + (element.type || "") + ":" + role;
        const fingerprint = [type, ...toggles, Boolean(text), Boolean(element.getAttribute("aria-labelledby")),
            Boolean(element.checked), Boolean(element.parentElement?.open)].join("|");
        const branch = role === "tab" || role.includes("menuitem") || element.localName === "summary" || toggles.some(Boolean);
        const group = JSON.stringify([kind, type, text.replace(/\d+/g, "#"), landmark ? selector(landmark) : null,
            policy.reset, branch ? toggles.slice(-2) : []]);
        return { target, kind, fingerprint, group, branch, reset: Boolean(policy.reset), deny };
    }

    function inspectCanvas(element, pixels) {
        const box = element.getBoundingClientRect();
        const canvas = {
            target: selector(element),
            type: canvasTypes.get(element) || "canvas",
            requested: requestedContexts.get(element),
            visible: visible(element),
            size: [element.width, element.height],
            box: [box.x, box.y, box.width, box.height].map(value => Math.round(value * 10) / 10),
        };
        if (canvas.visible && pixels && element.width && element.height && !["webgl", "webgl2", "experimental-webgl"].includes(canvas.type) && sampleContext) {
            try {
                sampleContext.clearRect(0, 0, 16, 12);
                sampleContext.drawImage(element, 0, 0, 16, 12);
                canvas.pixels = Array.from(sampleContext.getImageData(0, 0, 16, 12).data);
            } catch {
                // A tainted source also taints the sampler until its buffer is recreated.
                sampleCanvas.width = 16;
            }
        }
        return canvas;
    }

    function pulse() {
        const overflow = Math.max(0, (document.scrollingElement || document.documentElement).scrollWidth - innerWidth);
        if (overflow) add("overflow", null, overflow);
        const focus = document.activeElement;
        const issue = focusIssue(focus);
        if (issue) add(issue, focus, "activeElement");
    }

    function snapshot({ pixels, inspect }) {
        const controls = [];
        const canvases = [];
        const panels = [];
        const accessibility = [];
        let capped = false;
        for (const root of roots) {
            if (root.host && !root.host.isConnected) continue;
            const nodes = root.querySelectorAll(targetSelector + "," + panelSelector + ",canvas,img,[aria-invalid],[role=alert]");
            for (const node of nodes) {
                if (node.localName === "canvas") {
                    if (canvases.length >= 10) { capped = true; continue; }
                    const canvas = inspectCanvas(node, pixels);
                    if (canvas.target) canvases.push(canvas);
                    else capped = true;
                } else if (visible(node)) {
                    if (node.matches("img,[aria-invalid],[role=alert]")) {
                        if (accessibility.length >= 240) capped = true;
                        else accessibility.push([selector(node), node.getAttribute("aria-invalid"), node.hasAttribute("alt")].join("|"));
                    }
                    if (node.matches(targetSelector)) {
                        if (controls.length >= 240) { capped = true; continue; }
                        const item = descriptor(node);
                        if (item) controls.push(item);
                        else capped = true;
                    }
                    if (node.matches(panelSelector)) {
                        if (panels.length >= 120) { capped = true; continue; }
                        const target = selector(node);
                        if (target) panels.push(target);
                        else capped = true;
                    }
                }
            }
        }
        if (inspect) {
            const walker = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_TEXT);
            for (let index = 0, node; (node = walker.nextNode()); index++) {
                if (index === 2500) { capped = true; break; }
                badText(node.parentElement, node.data);
            }
            pulse();
        }
        const result = {
            controls, canvases, panels, accessibility, capped,
            fragment: location.hash.slice(0, 160),
            blocked: window.__checkWorkPolicy.blocked(),
            events, truncated,
        };
        truncated = false;
        events = [];
        return result;
    }
    Object.defineProperty(window, "__checkWorkProbe", { value: Object.freeze({ snapshot, selector, pulse, inspectCanvas }) });
}

module.exports = { digest, installProbe };
