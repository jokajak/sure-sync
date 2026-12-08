"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const source = fs.readFileSync(process.argv[2], "utf8");
const modal = { style: {}, addEventListener() {} };
const document = new EventTarget();
document.getElementById = (id) => id === "modal" ? modal : null;

vm.runInNewContext(source, {
    document,
    fetch() { assert.fail("Dismissing the account modal must not make a request"); },
});

function press(key, { composing = false, handled = false } = {}) {
    const event = Object.assign(new Event("keydown", { cancelable: true }), {
        key,
        isComposing: composing,
    });
    if (handled) event.preventDefault();
    document.dispatchEvent(event);
    return event.defaultPrevented;
}

assert.equal(press("Escape"), false, "Escape is not consumed when the modal is closed");
modal.style.display = "flex";
assert.equal(press("Enter"), false);
press("Escape", { composing: true });
press("Escape", { handled: true });
assert.equal(modal.style.display, "flex");
assert.equal(press("Escape"), true);
assert.equal(modal.style.display, "none");
assert.equal(press("Escape"), false);

// app.js is also loaded on pages without the account modal.
const dashboardDocument = Object.assign(new EventTarget(), { getElementById: () => null });
vm.runInNewContext(source, { document: dashboardDocument });
const dashboardEscape = Object.assign(new Event("keydown", { cancelable: true }), { key: "Escape" });
assert.equal(dashboardDocument.dispatchEvent(dashboardEscape), true);
