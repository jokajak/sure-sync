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
    const picker = { hidden: true };
    const select = new EventTarget();
    const document = new EventTarget();
    document.documentElement = root;
    document.getElementById = (id) => ({
        "theme-picker": picker,
        "theme-choice": select,
    })[id];
    const environment = { document };
    Object.defineProperty(environment, "localStorage", {
        get() {
            if (storageBlocked) throw new Error("Storage blocked");
            return values;
        },
    });
    vm.runInNewContext(source, environment);

    assert.equal(picker.hidden, true);
    const initialTheme = root.dataset.theme;
    document.dispatchEvent(new Event("DOMContentLoaded"));
    assert.equal(picker.hidden, false);

    return {
        initialTheme,
        get theme() { return root.dataset.theme; },
        get selected() { return select.value; },
        choose(value) {
            select.value = value;
            select.dispatchEvent(new Event("change"));
        },
    };
}

const data = new Map();
const storage = {
    getItem: data.get.bind(data),
    setItem: data.set.bind(data),
    removeItem: data.delete.bind(data),
};

const dashboard = loadPage(storage);
assert.equal(dashboard.selected, "system");
assert.equal(dashboard.initialTheme, undefined);
dashboard.choose("dark");
assert.equal(dashboard.theme, "dark");
assert.equal(data.get(key), "dark");

const accounts = loadPage(storage);
assert.equal(accounts.initialTheme, "dark");
assert.equal(accounts.selected, "dark");
accounts.choose("light");
assert.equal(accounts.theme, "light");

const upload = loadPage(storage);
assert.equal(upload.initialTheme, "light");
assert.equal(upload.selected, "light");
upload.choose("system");
assert.equal(upload.theme, undefined);
assert.equal(data.has(key), false);
assert.equal(loadPage(storage).selected, "system");

data.set(key, "unexpected");
assert.equal(loadPage(storage).initialTheme, undefined);
assert.equal(loadPage(storage).selected, "system");

const blocked = loadPage(storage, true);
assert.equal(blocked.selected, "system");
blocked.choose("dark");
assert.equal(blocked.theme, "dark");
assert.equal(loadPage(storage, true).selected, "system");
