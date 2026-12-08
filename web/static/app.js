const pollingInterval = 3000
let editingAccountId = null;

// Plain explanations for the fixed last_error codes. Mirrors
// web/import_display.py (a test keeps them in sync). Unknown codes are shown
// as-is; text is only ever assigned through textContent.
const failureText = {
    "sure_idempotency_unsupported:probe": "Sure could not confirm duplicate-safe imports, so nothing was sent. "
        + "The file was moved to needs-review; upload it again once resolved.",
    "sure_api_error:connection": "Sure could not be reached. Nothing was lost; upload the file again later.",
    "import_needs_review": "Some rows need review before they can be sent.",
};

function renderLastError(stats) {
    const box = document.getElementById('last-error');
    if (!box) return;
    const code = typeof stats.last_error === 'string' ? stats.last_error : '-';
    if (code === '-' || code === '') {
        box.hidden = true;
        return;
    }
    const file = typeof stats.last_file === 'string' ? stats.last_file : '-';
    document.getElementById('last-error-text').textContent = failureText[code] || code;
    document.getElementById('last-error-file').textContent = file === '-' ? '' : `(${file})`;
    box.hidden = false;
}

async function updateStats() {
    try {
        const response = await fetch('/api/stats');
        
        if (!response.ok)
            throw new Error(`HTTP error! status: ${response.status}`);
        
        const stats = await response.json();
        document.getElementById('files-processed').innerText = stats.metrics.processed || 0
        document.getElementById('files-success').innerText = stats.metrics.success || 0
        document.getElementById('files-failed').innerText = stats.metrics.failed || 0
        document.getElementById('files-deferred').innerText = stats.deferred || 0
        renderLastError(stats)
    } catch (error) {
    } finally {
        setTimeout(updateStats, pollingInterval);
    }
}

async function saveAccount() {
    const form = document.getElementById('accountForm');
    const formData = new FormData(form);

    const data = Object.fromEntries(formData.entries());

    const isEditing = editingAccountId !== null;

    const response = await fetch(
        isEditing
            ? `/api/accounts/${editingAccountId}`
            : '/api/accounts',
        {
            method: isEditing ? 'PUT' : 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify(data)
        }
    );

    if (response.ok) {
        closeModal();
        location.reload();
    } else {
        alert(
            isEditing
                ? "Failed to update account."
                : "Failed to save account."
        );
    }
}

document.addEventListener('DOMContentLoaded', () => {
    updateStats();
    populateSureAccountNames();
    loadAccountSync();

    setInterval(loadAccountSync, pollingInterval);
});

function openModal() {
    editingAccountId = null;
    document.getElementById("modal").style.display = "flex";
    document.querySelector(".modal-header").innerText = "Add Account";
    document.getElementById("accountForm").reset();
    populateSureAccounts();
}

function closeModal() {
    document.getElementById("modal").style.display = "none";
}

// Delete confirmation modal (#78). The row is only removed after the server
// confirms the delete, never when the user cancels or the request fails.
let pendingDelete = null;

function openDeleteModal(id, btn) {
    pendingDelete = { id, btn };
    document.getElementById("deleteModal").style.display = "flex";
}

function closeDeleteModal() {
    pendingDelete = null;
    document.getElementById("deleteModal").style.display = "none";
}

async function confirmDelete() {
    if (!pendingDelete) return;
    const { id, btn } = pendingDelete;
    closeDeleteModal();
    if (await deleteAccount(id)) deleteRow(btn);
}

// Resolve true only when the server confirms the delete: a 2xx response that
// was not redirected, whose JSON body is exactly {"success": true}. The route
// answers 200 with {"success": false} when nothing was deleted (#81).
async function deleteAccount(id) {
    let confirmed = false;
    try {
        const response = await fetch(`/api/accounts/${encodeURIComponent(id)}`, {
            method: 'DELETE',
            redirect: 'manual'
        });
        if (response.ok && !response.redirected && response.type !== 'opaqueredirect') {
            const body = await response.json();
            confirmed = body !== null && typeof body === 'object' && body.success === true;
        }
    } catch (error) {
        confirmed = false;
    }
    if (!confirmed) alert("Failed to delete account.");
    return confirmed;
}

// Delete with animation
function deleteRow(btn) {
    const row = btn.closest(".account-row");

    row.classList.add("deleting");

    setTimeout(() => {
        row.remove();
    }, 250);
}

// click outside modal closes it
var modal = document.getElementById("modal");
if(modal) {
    modal.addEventListener("click", function(e) {
        if (e.target === this) closeModal();
    });
}

var deleteModal = document.getElementById("deleteModal");
if (deleteModal) {
    deleteModal.addEventListener("click", function(e) {
        if (e.target === this) closeDeleteModal();
    });
}

async function editAccount(id) {
    const response = await fetch(`/api/accounts/${id}`);

    if (!response.ok) {
        alert("Failed to load account.");
        return;
    }

    const account = await response.json();

    editingAccountId = id;

    const form = document.getElementById("accountForm");
    populateSureAccounts(account.sure_account_id);
    form.bank_name.value = account.bank_name || "";
    form.bank_id.value = account.bank_id || "";
    form.account_name.value = account.account_name || "";
    form.account_id.value = account.account_id || "";
    form.notes.value = account.notes || "";

    document.querySelector(".modal-header").innerText = "Edit Account";
    document.getElementById("modal").style.display = "flex";
}

function populateSureAccounts(selectedId = null) {
    const select = document.querySelector('[name="sure_account_id"]');

    select.innerHTML = `
        <option value="" disabled selected hidden>
            Mapped Sure Account
        </option>
    `;

    allSureAccounts.forEach(account => {
        const isMapped = mappedSureAccountIds.includes(String(account.id));

        if (!isMapped || String(account.id) === String(selectedId)) {
            const option = document.createElement("option");

            option.value = account.id;

            option.textContent = account.label;

            select.appendChild(option);
        }
    });

    if (selectedId) {
        select.value = String(selectedId);
    }
}

let syncMap = {};

async function loadAccountSync() {
    try {
        const res = await fetch('/api/accounts-sync');

        if (!res.ok) throw new Error('Failed to load account sync');

        const data = await res.json();

        syncMap = Object.fromEntries(
            data.map(a => [String(a.account_id), a.last_synced_at])
        );

        renderSyncTimes();
    } catch (err) {
        console.error('account sync error', err);
    }
}

function populateSureAccountNames() {
    document
        .querySelectorAll(".sure-account-name")
        .forEach(el => {
            const id = String(el.dataset.sureAccountId);

            const account = allSureAccounts.find(
                a => String(a.id) === id
            );

            if (account) {
                el.textContent = account.label;
            } else {
                el.remove();
            }
        });
}

function parseUTC(utcString) {
    if (!utcString) return null;
    const cleaned = utcString.replace(/\.(\d{3})\d+/, '.$1');
    return new Date(cleaned + "Z");
}

function formatLastSync(utcString) {
    if (!utcString) return "Never";

    const utcDate = parseUTC(utcString);
    const now = new Date();

    const diffMs = now - utcDate;
    const diffSec = Math.floor(diffMs / 1000);
    const diffMin = Math.floor(diffSec / 60);
    const diffHr = Math.floor(diffMin / 60);
    const diffDay = Math.floor(diffHr / 24);

    if (diffSec < 60) {
        return `${diffSec}s ago`;
    }

    if (diffMin < 60) {
        return `${diffMin}m ago`;
    }

    if (diffHr < 24) {
        return `${diffHr}h ago`;
    }

    if (diffDay === 1) {
        return "Yesterday";
    }

    return utcDate.toLocaleDateString(undefined, {
        weekday: 'long',
        year: 'numeric',
        month: 'long',
        day: 'numeric'
    });
}

function renderSyncTimes() {
    document.querySelectorAll("[data-account-id]").forEach(el => {
        const id = String(el.dataset.accountId);
        const utc = syncMap[id];

        el.textContent = formatLastSync(utc);
    });
}