(() => {
    const key = "sure-sync-theme";
    const root = document.documentElement;

    function readPreference() {
        try {
            const saved = localStorage.getItem(key);
            return saved === "light" || saved === "dark" ? saved : "system";
        } catch {
            // Browser storage may be disabled. System is always available.
            return "system";
        }
    }

    function apply(preference) {
        if (preference === "system") {
            root.removeAttribute("data-theme");
        } else {
            root.dataset.theme = preference;
        }
    }

    // Run before the stylesheet/first paint. System mode is handled live by CSS.
    let preference = readPreference();
    apply(preference);

    document.addEventListener("DOMContentLoaded", () => {
        const picker = document.getElementById("theme-picker");
        const select = document.getElementById("theme-choice");
        if (!picker || !select) return;

        select.value = preference;
        picker.hidden = false;
        select.addEventListener("change", () => {
            preference = select.value;
            apply(preference);
            try {
                if (preference === "system") {
                    localStorage.removeItem(key);
                } else {
                    localStorage.setItem(key, preference);
                }
            } catch {
                // The current page still honors the selection.
            }
        });
    });
})();
