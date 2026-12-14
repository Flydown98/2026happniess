const body = document.body;
let revision = body.dataset.revision;
const delay = 3500;
const note = document.getElementById("connection-note");
function showConnection(message) {
    note.textContent = message;
    note.hidden = !message;
}

async function refresh() {
    try {
        if (document.hidden || body.hasAttribute("data-drawing")) return;
        const response = await fetch(location.href, {
            headers: { "If-None-Match": revision },
            cache: "no-store",
            redirect: "manual",
            signal: window.AbortSignal?.timeout?.(12000),
        });
        if (response.type === "opaqueredirect" && body.classList.contains("dashboard")) {
            location.assign("/admin/login");
            return;
        }
        if (response.status === 404 && body.classList.contains("ticket")) {
            location.reload();
            return;
        }
        if (response.status === 304) {
            showConnection("");
            return;
        }
        if (!response.ok) throw new Error("refresh");
        showConnection("");
        const page = new DOMParser().parseFromString(await response.text(), "text/html");
        if (body.hasAttribute("data-drawing")) return;
        for (const current of document.querySelectorAll("[data-live]")) {
            const next = page.getElementById(current.id);
            if (!next) continue;
            for (const entry of current.querySelectorAll("details[open][id]")) {
                const updated = page.getElementById(entry.id);
                if (updated) updated.open = true;
            }
            if (current.innerHTML === next.innerHTML) continue;
            const active = document.activeElement;
            const inside = current.contains(active);
            const form = inside ? active.form : null;
            const link = inside && active.matches("a[href]") ? active.getAttribute("href") : null;
            const participant = form?.elements.namedItem("id")?.value;
            const summaryId = inside && active.matches("summary") ? active.parentElement.id : null;
            if (current.id === "live-recipients") {
                const selected = new Set(new FormData(picker).getAll("recipient"));
                for (const box of next.querySelectorAll("input")) box.checked = selected.has(box.value);
                picker.elements.confirm.checked = false;
            }
            current.replaceWith(next);
            if (next.id === "live-recipients") updateRecipients();
            if (summaryId) document.getElementById(summaryId)?.querySelector("summary")?.focus({ preventScroll: true });
            if (link) {
                const replacement = Array.from(next.querySelectorAll("a[href]"))
                    .find(anchor => anchor.getAttribute("href") === link);
                replacement?.focus({ preventScroll: true });
            } else if (form) {
                for (const replacement of next.querySelectorAll("form")) {
                    if (replacement.getAttribute("action") === form.getAttribute("action") &&
                        replacement.elements.namedItem("id")?.value === participant) {
                        replacement.querySelector("button")?.focus({ preventScroll: true });
                        break;
                    }
                }
            }
        }
        revision = page.body.dataset.revision || revision;
        if (body.classList.contains("ticket")) document.title = page.title;
    } catch (error) {
        showConnection("자동 갱신이 중단되었습니다. 연결이 복구되면 최신 상태를 표시합니다.");
    } finally {
        window.setTimeout(refresh, delay);
    }
}

if (revision) window.setTimeout(refresh, delay);

const picker = document.getElementById("selected-reminder");
function updateRecipients() {
    if (!picker) return;
    const compact = value => value.replace(/[\s-]/g, "").toLowerCase();
    const query = compact(picker.querySelector("input[type=search]").value);
    const selected = [];
    for (const box of picker.querySelectorAll("[name=recipient]")) {
        const label = box.closest("label");
        label.hidden = !compact(label.textContent).includes(query);
        if (box.checked) selected.push(label.textContent.trim());
    }
    picker.querySelector("output").textContent = "선택 " + selected.length + "명  " + selected.join(", ");
    picker.querySelector("button").disabled = !selected.length;
}
picker?.addEventListener("input", event => {
    if (event.target.name === "recipient") picker.elements.confirm.checked = false;
    updateRecipients();
});
updateRecipients();

// Delegate to the ticket because live updates replace the participant forms.
document.addEventListener("submit", event => {
    if (!event.target.matches(".ticket-actions") || event.submitter?.value !== "arrive") return;
    const dialog = event.target.nextElementSibling;
    if (!dialog?.showModal) return;
    dialog.showModal();
    event.preventDefault();
});
document.addEventListener("click", event => {
    const cancel = event.target.closest("dialog .staff-prompt a");
    if (!cancel) return;
    event.preventDefault();
    cancel.closest("dialog").close();
});
