// Runs web/static/app.js against a fake DOM and fetch, and drives the account
// delete flow (#78, #81). Prints one JSON line per scenario.
"use strict";
const fs = require("fs");
const vm = require("vm");

const source = fs.readFileSync(process.argv[2], "utf8");

function element(id) {
    const listeners = {};
    return {
        id,
        style: {},
        classList: { added: [], add(name) { this.added.push(name); } },
        addEventListener(type, fn) { listeners[type] = fn; },
        dispatch(type, event) { if (listeners[type]) listeners[type].call(this, event); },
        removed: false,
        remove() { this.removed = true; },
    };
}

async function run(name, respond, act) {
    const elements = {};
    const document = {
        getElementById(id) { return (elements[id] = elements[id] || element(id)); },
        addEventListener() {},
        querySelectorAll() { return []; },
        querySelector() { return null; },
    };
    const row = element("row");
    const button = { closest: (selector) => (selector === ".account-row" ? row : null) };
    const requests = [];
    const alerts = [];
    const timers = [];
    const context = {
        document,
        console,
        encodeURIComponent,
        alert: (message) => alerts.push(message),
        setTimeout: (fn) => timers.push(fn),
        setInterval: () => 0,
        clearInterval: () => {},
        fetch: async (url, options) => {
            requests.push({ url, options });
            return respond();
        },
    };
    vm.createContext(context);
    vm.runInContext(source, context);
    await act(context, button, elements);
    timers.forEach((fn) => fn());
    console.log(JSON.stringify({
        name,
        requests: requests.map((r) => ({ url: r.url, method: r.options.method, redirect: r.options.redirect })),
        alerts: alerts.length,
        rowRemoved: row.removed,
        modal: elements.deleteModal && elements.deleteModal.style.display,
    }));
}

function json(body, init = {}) {
    return () => ({
        ok: init.ok !== undefined ? init.ok : true,
        status: init.status || 200,
        redirected: !!init.redirected,
        type: init.type || "basic",
        json: async () => (typeof body === "function" ? body() : body),
    });
}

const confirm = async (ctx, button) => {
    ctx.openDeleteModal("7", button);
    await ctx.confirmDelete();
};

(async () => {
    await run("cancel_button", json({ success: true }), async (ctx, button) => {
        ctx.openDeleteModal("7", button);
        ctx.closeDeleteModal();
        await ctx.confirmDelete();
    });
    await run("cancel_overlay", json({ success: true }), async (ctx, button, elements) => {
        ctx.openDeleteModal("7", button);
        const overlay = elements.deleteModal;
        overlay.dispatch("click", { target: overlay });
        await ctx.confirmDelete();
    });
    await run("success_true", json({ success: true }), confirm);
    await run("success_false", json({ success: false }), confirm);
    await run("success_truthy_string", json({ success: "true" }), confirm);
    await run("body_null", json(null), confirm);
    await run("body_malformed", json(() => { throw new SyntaxError("bad json"); }), confirm);
    await run("http_500", json({ success: true }, { ok: false, status: 500 }), confirm);
    await run("redirect_manual", json({ success: true }, { ok: false, status: 0, type: "opaqueredirect" }), confirm);
    await run("redirect_followed", json({ success: true }, { redirected: true }), confirm);
    await run("network_failure", () => { throw new TypeError("Failed to fetch"); }, confirm);
})().catch((error) => {
    console.error(error);
    process.exit(1);
});
