// Runs web/static/app.js against a fake DOM and drives the top-bar last_error
// rendering (#96). Prints one JSON line per scenario.
"use strict";
const fs = require("fs");
const vm = require("vm");

const source = fs.readFileSync(process.argv[2], "utf8");

async function run(name, stats) {
    const elements = {};
    for (const id of ["last-error", "last-error-text", "last-error-file", "files-processed", "files-success", "files-failed", "files-deferred"]) {
        elements[id] = { id, hidden: true, textContent: "", innerHTML: "", innerText: "" };
    }
    const document = {
        getElementById: (id) => elements[id],
        addEventListener() {},
        querySelectorAll: () => [],
        querySelector: () => null,
    };
    const context = {
        document, console,
        setTimeout: () => 0, setInterval: () => 0, clearInterval() {},
        fetch: async () => ({ ok: true, json: async () => stats }),
    };
    vm.createContext(context);
    vm.runInContext(source, context);
    await context.updateStats();
    console.log(JSON.stringify({
        name,
        hidden: elements["last-error"].hidden,
        text: elements["last-error-text"].textContent,
        file: elements["last-error-file"].textContent,
        innerHTML: ["last-error", "last-error-text", "last-error-file"].map((id) => elements[id].innerHTML).join(""),
    }));
}

const metrics = { processed: 1, success: 0, failed: 1 };
(async () => {
    await run("none", { metrics, last_error: "-", last_file: "-" });
    await run("idempotency", { metrics, last_error: "sure_idempotency_unsupported:probe", last_file: "ofx-1" });
    await run("connection", { metrics, last_error: "sure_api_error:connection", last_file: "-" });
    await run("needs_review", { metrics, last_error: "import_needs_review", last_file: "-" });
    await run("unknown", { metrics, last_error: "sure_api_error:500", last_file: "-" });
    await run("markup", { metrics, last_error: "<img src=x onerror=alert(1)>", last_file: "<b>f</b>" });
    await run("missing", { metrics });
})().catch((error) => {
    console.error(error);
    process.exit(1);
});
