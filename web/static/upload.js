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
        const queued = await send("confirm", {
            "X-Statement-Token": preview.token,
            "X-Statement-Proof": preview.proof,
        });
        form.reset();
        statusText.textContent = `Queued for import (${queued.reference}). Check the dashboard for processing status.`;
    } catch (error) {
        statusText.textContent = error.message;
    } finally {
        clearPreview();
        input.disabled = previewButton.disabled = confirmButton.disabled = false;
    }
});
