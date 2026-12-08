const form = document.querySelector("#statement-form");
const input = document.querySelector("#statement-file");
const previewButton = document.querySelector("#preview-statement");
const confirmButton = document.querySelector("#confirm-statement");
const statusText = document.querySelector("#statement-status");
let preview;
const selection = form.dataset.accountId ? {
    "X-Statement-Account": form.dataset.accountId,
    "X-Statement-Binding": form.dataset.bindingTag,
} : {};
const formats = form.dataset.accountId ? ["ofx", "qfx"] : ["csv", "ofx", "qfx"];

async function send(operation, headers, body) {
    const response = await fetch(`/api/statement-upload/${operation}`, {
        method: "POST",
        mode: "same-origin",
        headers: { "X-Sure-Sync-Upload": operation, ...selection, ...headers },
        body,
    });
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.detail || "Request failed. Please try again.");
    return result;
}

// Plain explanations for the fixed failure codes the worker records as
// last_error. Unknown codes are shown as-is (they are a closed, sanitized
// grammar); the text is only ever assigned through textContent.
const failureText = {
    "sure_idempotency_unsupported:probe": "Sure could not confirm duplicate-safe imports, so nothing was sent. "
        + "The file was moved to needs-review; upload it again once resolved.",
    "sure_api_error:connection": "Sure could not be reached. Nothing was lost; upload the file again later.",
    "import_needs_review": "The import finished, but some rows need review.",
};
const POLL_MS = 3000;
const POLL_LIMIT = 40;

async function readStats() {
    const response = await fetch("/api/stats", { mode: "same-origin", cache: "no-store" });
    if (!response.ok) throw new Error("stats unavailable");
    return response.json();
}

// /api/stats holds one global, latest-only last_error, so an outcome only
// belongs to this upload once metrics.processed has moved past the value read
// just before confirming. Another file finishing meanwhile can still be
// reported; the dashboard and logs stay the source of truth.
function watchImport(baseline, reference) {
    let attempts = 0;
    const poll = async () => {
        attempts += 1;
        try {
            const stats = await readStats();
            const processed = (stats.metrics || {}).processed;
            if (Number.isInteger(processed) && processed > baseline) {
                const code = typeof stats.last_error === "string" ? stats.last_error : "-";
                statusText.textContent = code === "-"
                    ? `Import finished (${reference}).`
                    : `Import did not complete (${reference}): ${failureText[code] || code}`;
                return;
            }
        } catch (error) {
            // Best effort: keep waiting; the queued message stays accurate.
        }
        if (attempts < POLL_LIMIT) setTimeout(poll, POLL_MS);
        else statusText.textContent += " Still waiting for the import to finish; check the dashboard.";
    };
    setTimeout(poll, POLL_MS);
}

function clearPreview() {
    preview = undefined;
    confirmButton.hidden = true;
}

input.addEventListener("change", () => {
    clearPreview();
    statusText.textContent = "";
});

form.addEventListener("submit", async (event) => {
    event.preventDefault();
    clearPreview();
    const file = input.files[0];
    if (!file) return;
    const format = file.name.split(".").pop().toLowerCase();
    if (!formats.includes(format) || file.size > 16 * 1024 * 1024) {
        statusText.textContent = `Choose a ${formats.join(", ").toUpperCase()} file up to 16 MiB.`;
        return;
    }
    input.disabled = previewButton.disabled = true;
    statusText.textContent = "Checking the statement…";
    try {
        preview = await send("preview", {
            "Content-Type": "application/octet-stream",
            "X-Statement-Format": format,
        }, file);
        statusText.textContent = `${preview.account}: ${preview.new} new, ${preview.matched} matched, ${preview.needs_review} need review.`
            + (preview.exact_replay ? " This exact file was already reconciled." : "");
        confirmButton.hidden = false;
    } catch (error) {
        statusText.textContent = error.message;
    } finally {
        input.disabled = previewButton.disabled = false;
    }
});

confirmButton.addEventListener("click", async () => {
    if (!preview) return;
    input.disabled = previewButton.disabled = confirmButton.disabled = true;
    try {
        let baseline;
        try {
            const processed = ((await readStats()).metrics || {}).processed;
            if (Number.isInteger(processed)) baseline = processed;
        } catch (error) {
            baseline = undefined;
        }
        const queued = await send("confirm", {
            "X-Statement-Token": preview.token,
            "X-Statement-Proof": preview.proof,
        });
        form.reset();
        statusText.textContent = `Queued for import (${queued.reference}). Queued does not mean imported yet; `
            + "the result will appear here, and the dashboard shows processing status.";
        if (baseline !== undefined) watchImport(baseline, queued.reference);
    } catch (error) {
        statusText.textContent = error.message;
    } finally {
        clearPreview();
        input.disabled = previewButton.disabled = confirmButton.disabled = false;
    }
});
