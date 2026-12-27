/* Display status only; all forecast calculations remain on the server. */
(() => {
    const form = document.getElementById("forecast-assumptions-form");
    const state = document.getElementById("forecast-summary-state");
    if (!form || !state) return;
    const fields = [...form.querySelectorAll('input:not([type=hidden]):not([type=checkbox]):not([type=submit])')];
    const initial = fields.map(field => field.value);
    const original = state.innerHTML;
    const update = () => {
        const edited = fields.some((field, index) => field.value !== initial[index]);
        if (edited) {
            if (!state.dataset.edited) {
                const label = document.createElement("span");
                label.className = "forecast-state";
                label.textContent = "Unsaved Changes";
                const note = document.createElement("span");
                note.textContent = "Summary will recalculate when saved.";
                state.replaceChildren(label, note);
                state.dataset.edited = "true";
            }
        } else if (state.dataset.edited) {
            state.innerHTML = original;
            delete state.dataset.edited;
        }
    };
    form.addEventListener("input", update);
    form.addEventListener("change", update);
})();
