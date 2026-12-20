"use strict";

const fs = require("node:fs/promises");
const path = require("node:path");
const { fileURLToPath } = require("node:url");

const ASSETS = {
    ".css": "text/css", ".js": "text/javascript", ".mjs": "text/javascript",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".svg": "image/svg+xml", ".webp": "image/webp", ".avif": "image/avif", ".ico": "image/x-icon",
    ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf", ".otf": "font/otf",
    ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".wav": "audio/wav", ".m4a": "audio/mp4",
    ".aac": "audio/aac", ".flac": "audio/flac", ".webm": "video/webm", ".mp4": "video/mp4",
    ".json": "application/json", ".gltf": "model/gltf+json", ".glb": "model/gltf-binary",
    ".bin": "application/octet-stream", ".wasm": "application/wasm",
};
const MAX_ASSET_BYTES = 16 * 1024 * 1024;
const MAX_CONTEXT_BYTES = 48 * 1024 * 1024;

function installPolicy() {
    if (window !== window.top) return;
    const initial = location.href.split("#")[0];
    const externalAction = /\b(?:log[ -]?out|sign[ -]?out|buy|purchase|checkout|pay|send|submit|upload|download|share)\b|ログアウト|ログオフ|購入|決済|送信|投稿|アップロード|ダウンロード|注文確定/i;
    const resetAction = /\breset\b|初期化|リセット/i;
    let blocked = 0;
    const guards = new WeakSet();
    function classify(node) {
        if (!(node instanceof Element)) return {};
        const action = node.closest("a[href],area[href],button,input,summary,[role],[onclick],[draggable],[contenteditable]");
        const anchor = node.closest("a[href],area[href]") || action?.querySelector("a[href],area[href]");
        const control = node.closest("label")?.control || node.closest("button,input") || action;
        const hints = control ? [
            control.id, control.getAttribute("name"), control.getAttribute("data-action"),
            control.getAttribute("aria-label"), control.getAttribute("title"),
            control.matches("input:is([type=button],[type=submit],[type=reset])") ? control.value : "",
            control.matches("button,[role=button],[role=menuitem]") ? control.textContent?.trim().slice(0, 100) : "",
        ].filter(Boolean).join(" ").replace(/([a-z])([A-Z])/g, "$1-$2").replaceAll("_", "-") : "";
        if (node.closest("[inert], [aria-disabled=true]") || control?.matches(":disabled")) return { deny: "disabled" };
        if (anchor) {
            const href = anchor.href?.baseVal ?? anchor.href;
            let target;
            try { target = new URL(href, document.baseURI); } catch {}
            const frame = (anchor.getAttribute("target") || document.querySelector("base[target]")?.getAttribute("target")
                || "").toLowerCase();
            if (anchor.hasAttribute("download") || !target || target.href.split("#")[0] !== initial
                || !href.includes("#") || !["", "_self"].includes(frame)) {
                return { deny: "navigation-or-download" };
            }
        }
        if (control?.matches("input[type=file], [command], [commandfor]")) return { deny: "file-or-unknown-command" };
        if (control?.form && control.matches("button,input") && ["submit", "image"].includes(control.type)) {
            return { deny: "form-submit" };
        }
        if (externalAction.test(hints) || node.closest("[data-external-action]")) return { deny: "external-action" };
        return { reset: control?.type === "reset" || resetAction.test(hints) };
    }

    const stop = event => {
        if (event.type !== "submit") {
            const policy = classify(event.composedPath().find(target => target instanceof Element));
            if (!policy.deny || policy.deny === "disabled") return;
        }
        blocked++;
        event.preventDefault();
        event.stopImmediatePropagation();
    };
    function guard(root) {
        if (guards.has(root)) return;
        guards.add(root);
        for (const name of ["submit", "click", "auxclick", "pointerdown", "pointerup", "touchstart", "touchend", "dragstart"]) {
            root.addEventListener(name, stop, { capture: true, passive: false });
        }
    }
    guard(window);
    const click = HTMLElement.prototype.click;
    HTMLElement.prototype.click = function () {
        const { deny } = classify(this);
        if (deny && deny !== "disabled") { blocked++; return; }
        return click.apply(this, arguments);
    };
    const attachShadow = Element.prototype.attachShadow;
    Element.prototype.attachShadow = function (options) {
        const root = attachShadow.call(this, options);
        guard(root);
        return root;
    };
    for (const key of ["submit", "requestSubmit"]) {
        HTMLFormElement.prototype[key] = function () { blocked++; };
    }
    window.open = () => { blocked++; return null; };
    for (const key of ["showOpenFilePicker", "showSaveFilePicker", "showDirectoryPicker"]) {
        if (typeof window[key] === "function") {
            window[key] = () => {
                blocked++;
                return Promise.reject(new DOMException("File picker blocked", "AbortError"));
            };
        }
    }
    if (HTMLInputElement.prototype.showPicker) {
        const showPicker = HTMLInputElement.prototype.showPicker;
        HTMLInputElement.prototype.showPicker = function () {
            if (this.type === "file") { blocked++; return; }
            return showPicker.apply(this, arguments);
        };
    }
    Object.defineProperty(window, "__checkWorkPolicy", {
        value: Object.freeze({ classify, blocked: () => blocked }),
    });
}

function createIsolation(fileUrl) {
    const source = fileURLToPath(fileUrl);
    const root = path.dirname(source);
    const entry = new URL(encodeURIComponent(path.basename(source)), "https://check-work.invalid/");
    const loads = new WeakMap();
    const resets = new WeakMap();
    const activity = new WeakMap();

    async function configure(context) {
        const stats = { blocked: 0, dependencies: 0 };
        activity.set(context, stats);
        let bytes = 0;
        let requests = 0;
        await context.addInitScript(installPolicy);
        await context.route("**/*", async route => {
            const request = route.request();
            try {
                const requested = new URL(request.url());
                if (request.method() !== "GET" || requested.origin !== entry.origin) throw new Error();
                if (request.isNavigationRequest()) {
                    const frame = request.frame();
                    if (requested.pathname !== entry.pathname || frame !== loads.get(context)) throw new Error();
                    loads.delete(context);
                    await route.fulfill({ path: source, contentType: "text/html; charset=utf-8", headers: {
                        "content-security-policy": "form-action 'none'; frame-src 'none'; object-src 'none'",
                        "x-content-type-options": "nosniff",
                    } });
                    return;
                }
                if (++requests > 128) throw new Error();
                const parts = requested.pathname.split("/").slice(1).map(decodeURIComponent);
                if (parts.some(part => !part || part.startsWith(".") || /[\\/\x00]/.test(part))) throw new Error();
                const candidate = path.join(root, ...parts);
                const mime = ASSETS[path.extname(candidate).toLowerCase()];
                if (!mime || !["script", "stylesheet", "image", "font", "media", "fetch", "xhr", "other"]
                    .includes(request.resourceType())) throw new Error();
                const resolved = await fs.realpath(candidate);
                if (resolved !== candidate || !resolved.startsWith(root + path.sep)) throw new Error();
                const file = await fs.stat(resolved);
                if (!file.isFile() || file.size > MAX_ASSET_BYTES || bytes + file.size > MAX_CONTEXT_BYTES) throw new Error();
                bytes += file.size;
                await route.fulfill({ path: resolved, contentType: mime, headers: { "x-content-type-options": "nosniff" } });
            } catch {
                stats.blocked++;
                if (!request.isNavigationRequest() && ["script", "stylesheet", "font", "image", "media"]
                    .includes(request.resourceType())) stats.dependencies++;
                await route.abort().catch(() => {});
            }
        });
    }

    async function load(page, reload, options) {
        const context = page.context();
        loads.set(context, page.mainFrame());
        try {
            return reload ? await page.reload(options) : await page.goto(entry.href, options);
        } finally {
            loads.delete(context);
        }
    }

    function initialize(page) {
        page.on("popup", popup => popup.close().catch(() => {}));
        page.on("filechooser", () => {});
        page.on("download", download => download.cancel().catch(() => {}));
        page.on("dialog", dialog => {
            const message = dialog.message();
            const reset = resets.get(page) && dialog.type() === "confirm"
                && /\breset\b|リセット|初期化/i.test(message)
                && !/\bsend\b|\bsubmit\b|\bpurchase\b|log.?out|送信|購入|ログアウト/i.test(message);
            void (reset ? dialog.accept() : dialog.dismiss()).catch(() => {});
        });
    }

    async function check(target) {
        return target.evaluate(element => {
            const policy = window.__checkWorkPolicy;
            return policy && window === window.top ? policy.classify(element) : { deny: "frame" };
        }, undefined, { timeout: 600 });
    }

    return {
        url: entry.href, configure, load, initialize, check,
        setReset: (page, allowed) => resets.set(page, allowed),
        activity: page => activity.get(page.context()),
    };
}

module.exports = { createIsolation };
