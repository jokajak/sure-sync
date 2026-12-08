const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const source = fs.readFileSync(process.argv[2], "utf8");
const key = "sure-sync-theme";

function loadPage(values, storageBlocked = false) {
    const root = {
        dataset: {},
        removeAttribute(name) {
            assert.equal(name, "data-theme");
            delete this.dataset.theme;
        },
    };
    const button = new EventTarget();
    button.hidden = true;
    button.setAttribute = (name, value) => { button[name] = value; };
    const document = new EventTarget();
    document.documentElement = root;
    document.getElementById = (id) => id === "theme-toggle" ? button : null;
    const environment = { document };
    Object.defineProperty(environment, "localStorage", {
        get() {
            if (storageBlocked) throw new Error("Storage blocked");
            return values;
        },
    });
    vm.runInNewContext(source, environment);

    assert.equal(button.hidden, true);
    const initialTheme = root.dataset.theme;
    document.dispatchEvent(new Event("DOMContentLoaded"));
    assert.equal(button.hidden, false);

    return {
        initialTheme,
        get theme() { return root.dataset.theme; },
        get label() { return button["aria-label"]; },
        get title() { return button.title; },
        click() { button.dispatchEvent(new Event("click")); },
    };
}

const data = new Map();
const storage = {
    getItem: data.get.bind(data),
    setItem: data.set.bind(data),
    removeItem: data.delete.bind(data),
};

const dashboard = loadPage(storage);
assert.equal(dashboard.initialTheme, undefined);
assert.equal(dashboard.label, "Theme: System. Switch to Light.");
assert.equal(dashboard.title, dashboard.label);
dashboard.click();
assert.equal(dashboard.theme, "light");
assert.equal(dashboard.label, "Theme: Light. Switch to Dark.");
assert.equal(data.get(key), "light");

const accounts = loadPage(storage);
assert.equal(accounts.initialTheme, "light");
assert.equal(accounts.label, dashboard.label);
accounts.click();
assert.equal(accounts.theme, "dark");
assert.equal(accounts.label, "Theme: Dark. Switch to System.");
assert.equal(data.get(key), "dark");

const upload = loadPage(storage);
assert.equal(upload.initialTheme, "dark");
assert.equal(upload.label, accounts.label);
upload.click();
assert.equal(upload.theme, undefined);
assert.equal(upload.label, "Theme: System. Switch to Light.");
assert.equal(data.has(key), false);

data.set(key, "unexpected");
assert.equal(loadPage(storage).initialTheme, undefined);
assert.equal(loadPage(storage).label, "Theme: System. Switch to Light.");

const blocked = loadPage(storage, true);
assert.equal(blocked.label, "Theme: System. Switch to Light.");
blocked.click();
assert.equal(blocked.theme, "light");
assert.equal(loadPage(storage, true).label, "Theme: System. Switch to Light.");
