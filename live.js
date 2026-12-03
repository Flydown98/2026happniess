const body = document.body;
let revision = body.dataset.revision;
const delay = 3500;

async function refresh() {
    try {
        if (document.hidden) return;
        const response = await fetch(location.href, {
            headers: { "If-None-Match": revision },
            cache: "no-store",
            redirect: "manual",
        });
        if (!response.ok) return;
        const page = new DOMParser().parseFromString(await response.text(), "text/html");
        for (const current of document.querySelectorAll("[data-live]")) {
            const next = page.getElementById(current.id);
            if (!next || current.innerHTML === next.innerHTML) continue;
            const active = document.activeElement;
            const inside = current.contains(active);
            const form = inside ? active.form : null;
            const link = inside && active.matches("a[href]") ? active.getAttribute("href") : null;
            const participant = form?.elements.namedItem("id")?.value;
            current.replaceWith(next);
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
        // The current page remains usable while the connection recovers.
    } finally {
        window.setTimeout(refresh, delay);
    }
}

window.setTimeout(refresh, delay);
