(() => {
    const key = "sure-sync-theme";
    const root = document.documentElement;
    const modes = ["system", "light", "dark"];
    const labels = { system: "System", light: "Light", dark: "Dark" };
    const nextMode = (mode) => modes[(modes.indexOf(mode) + 1) % modes.length];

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
        const button = document.getElementById("theme-toggle");
        if (!button) return;

        function labelButton() {
            const label = `Theme: ${labels[preference]}. Switch to ${labels[nextMode(preference)]}.`;
            button.setAttribute("aria-label", label);
            button.title = label;
        }

        labelButton();
        button.hidden = false;
        button.addEventListener("click", () => {
            preference = nextMode(preference);
            apply(preference);
            labelButton();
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
