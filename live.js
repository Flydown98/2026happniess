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
            current.replaceWith(next);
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

window.setTimeout(refresh, delay);
