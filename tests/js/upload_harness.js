// Runs web/static/upload.js against a fake DOM and fetch and drives the
// confirm flow plus the import outcome polling (#96). One JSON line per scenario.
"use strict";
const fs = require("fs");
const vm = require("vm");

const source = fs.readFileSync(process.argv[2], "utf8");

function element() {
    const listeners = {};
    return {
        dataset: {}, files: [], hidden: true, disabled: false, textContent: "", innerHTML: "",
        addEventListener(type, fn) { listeners[type] = fn; },
        reset() {},
        async dispatch(type, event) { if (listeners[type]) await listeners[type].call(this, event || {}); },
    };
}

const reply = (body, ok = true) => ({ ok, json: async () => body });

async function run(name, statsSequence) {
    const els = {};
    for (const id of ["#statement-form", "#statement-file", "#preview-statement", "#confirm-statement", "#statement-status"]) els[id] = element();
    const document = { querySelector: (id) => els[id] };
    const timers = [];
    let statsCalls = 0;
    const urls = [];
    const context = {
        document, console, Error, Number, Promise,
        setTimeout: (fn) => timers.push(fn),
        fetch: async (url) => {
            urls.push(url);
            if (url === "/api/stats") {
                const next = statsSequence[Math.min(statsCalls++, statsSequence.length - 1)];
                if (next === "error") throw new TypeError("Failed to fetch");
                return reply(next);
            }
            return reply({ reference: "ref-1" });
        },
    };
    vm.createContext(context);
    vm.runInContext(source, context);
    // Pretend a preview already happened, then confirm.
    els["#statement-file"].files = [{ name: "a.ofx", size: 10 }];
    context.document.querySelector("#statement-form");
    els["#statement-form"].dataset = {};
    // Preview response also goes through fetch; supply a preview shape.
    const origFetch = context.fetch;
    context.fetch = async (url, options) => {
        if (url === "/api/statement-upload/preview") {
            return reply({ token: "t", proof: "p", account: "A", new: 1, matched: 0, needs_review: 0 });
        }
        return origFetch(url, options);
    };
    await els["#statement-form"].dispatch("submit", { preventDefault() {} });
    statsCalls = 0;
    await els["#confirm-statement"].dispatch("click");
    const afterConfirm = els["#statement-status"].textContent;
    let polls = 0;
    while (timers.length && polls < 60) {
        polls += 1;
        await timers.shift()();
    }
    console.log(JSON.stringify({
        name, afterConfirm, final: els["#statement-status"].textContent,
        innerHTML: els["#statement-status"].innerHTML, polls,
    }));
}

const stats = (processed, last_error) => ({ metrics: { processed }, last_error });

(async () => {
    await run("idempotency", [stats(5, "-"), stats(5, "sure_idempotency_unsupported:probe"), stats(6, "sure_idempotency_unsupported:probe")]);
    await run("stale_error_ignored", [stats(5, "sure_api_error:connection"), stats(5, "sure_api_error:connection"), stats(6, "-")]);
    await run("connection", [stats(1, "-"), stats(2, "sure_api_error:connection")]);
    await run("needs_review", [stats(1, "-"), stats(2, "import_needs_review")]);
    await run("unknown_code", [stats(1, "-"), stats(2, "sure_api_error:500")]);
    await run("success", [stats(1, "-"), stats(2, "-")]);
    await run("never_finishes", [stats(1, "-")]);
    await run("baseline_unavailable", ["error"]);
})().catch((error) => {
    console.error(error);
    process.exit(1);
});
