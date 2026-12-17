const body = document.body;
let revision = body.dataset.revision;
const monitor = document.getElementById("checkin-monitor");
const delay = monitor || document.getElementById("live-raffle") ? 1000 : 3500;
const note = document.getElementById("connection-note");
function showConnection(message) {
    if (monitor) document.getElementById("monitor-network").textContent = message;
    note.textContent = message;
    note.hidden = !!monitor || !message;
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
            if (next.id === "live-ticket-log") filterTicketLog();
            if (next.id === "checkin-feed") announceCheckins(next);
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
const pickVisible = document.getElementById("pick-visible");
if (pickVisible && location.hash === "#book-tickets") picker.closest("details").open = true;
function updateRecipients() {
    if (!picker) return;
    const compact = value => value.replace(/[\s-]/g, "").toLowerCase();
    const query = compact(picker.querySelector("input[type=search]").value);
    const selected = [];
    let repeats = 0;
    const includeSent = picker.querySelector("#include-sent")?.checked;
    for (const box of picker.querySelectorAll("[name=recipient]")) {
        const label = box.closest("label");
        const alreadySent = box.dataset.repeat === "1";
        if (alreadySent && !includeSent) box.checked = false;
        label.hidden = (alreadySent && !includeSent) || !compact(label.textContent).includes(query);
        if (box.checked) {
            selected.push(label.textContent.trim());
            if (alreadySent) repeats++;
        }
    }
    if (pickVisible) {
        const visible = [...picker.querySelectorAll("label:not([hidden]) [name=recipient]")];
        const checked = visible.filter(box => box.checked).length;
        const empty = document.getElementById("ticket-empty");
        if (empty) empty.hidden = !!visible.length;
        pickVisible.disabled = !visible.length;
        pickVisible.checked = !!checked && checked === visible.length;
        pickVisible.indeterminate = !!checked && checked < visible.length;
    }
    picker.querySelector("output").textContent = pickVisible
        ? "선택 " + selected.length + "명 · 기존 발송·예약자 " + repeats + "명 포함"
        : "선택 " + selected.length + "명  " + selected.join(", ");
    for (const button of picker.querySelectorAll("button")) button.disabled = !selected.length;
}
picker?.addEventListener("input", event => {
    if (event.target === pickVisible) {
        for (const box of picker.querySelectorAll("label:not([hidden]) [name=recipient]")) box.checked = pickVisible.checked;
    }
    if (event.target.name !== "confirm" && event.target.type !== "search") picker.elements.confirm.checked = false;
    updateRecipients();
});
updateRecipients();
if (pickVisible) picker.addEventListener("submit", event => {
    if (!picker.elements.confirm.checked) {
        event.preventDefault();
        picker.elements.confirm.reportValidity();
        return;
    }
    const when = event.submitter?.value === "now" ? "지금" :
        picker.elements.day.value + " " + picker.elements.clock.value + " (한국시간)";
    const count = picker.querySelector("output").textContent;
    if (!window.confirm(count + "\n" + when + " 참가권을 발송할까요? 기존 예약은 유지되며 회차별로 비용이 발생합니다.")) {
        event.preventDefault();
    }
});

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

let announceCheckins;
if (monitor) {
    const toggle = document.getElementById("checkin-sound");
    const speech = document.getElementById("checkin-speech");
    const preview = document.getElementById("checkin-preview");
    const message = document.getElementById("sound-note");
    const fullscreen = document.getElementById("checkin-fullscreen");
    const synth = window.speechSynthesis;
    let voice, audio, enabled = false, busy = false;
    let latest = Number(monitor.querySelector("[data-seq]")?.dataset.seq || 0);
    const queue = [];

    function describe() {
        const status = enabled ? "새 접수마다 띵동 소리가 납니다." : "소리가 꺼져 있습니다.";
        const mode = !voice ? "기기에 설치된 한국어 음성을 찾지 못해 효과음만 지원합니다." :
            speech.checked ? "접수 안내 문구가 스피커로 재생됩니다." : "이름 안내를 선택하면 소리로도 이름을 확인할 수 있습니다.";
        message.textContent = status + " " + mode + " 이 창을 화면에 띄워 두세요.";
    }
    const choice = document.getElementById("voice-choice");
    const rate = document.getElementById("voice-rate");
    const pitch = document.getElementById("voice-pitch");
    const phrase = document.getElementById("voice-text");
    const testVoice = document.getElementById("voice-test");
    const preferenceKey = "checkin-voice-v1";
    let preferred = "";
    try {
        const saved = JSON.parse(localStorage.getItem(preferenceKey)) || {};
        preferred = saved.voice || "";
        phrase.value = saved.text || phrase.defaultValue;
        rate.value = saved.rate || "1";
        pitch.value = saved.pitch || "1";
    } catch {
        rate.value = pitch.value = "1";
    }
    function saveVoice() {
        try {
            localStorage.setItem(preferenceKey, JSON.stringify({
                voice: preferred, text: phrase.value.trim(), rate: rate.value, pitch: pitch.value
            }));
        } catch {
            message.textContent = "브라우저 저장 공간을 사용할 수 없어 이번 창에서만 설정이 적용됩니다.";
        }
    }
    function loadVoices() {
        const local = (synth?.getVoices() || []).filter(v => v.localService && /^ko($|[-_])/i.test(v.lang));
        const key = v => v.voiceURI || v.name || v.lang;
        voice = local.find(v => key(v) === preferred) || local.find(v => v.default) || local[0];
        choice.replaceChildren(...local.map(v => new Option(v.name || v.lang, key(v))));
        if (voice) choice.value = key(voice);
        else choice.add(new Option("설치된 한국어 음성 없음", ""));
        speech.disabled = choice.disabled = testVoice.disabled = !voice;
        if (!voice) speech.checked = false;
        describe();
    }
    choice.addEventListener("change", () => {
        preferred = choice.value;
        loadVoices();
        saveVoice();
    });
    for (const field of [rate, pitch, phrase]) field.addEventListener("input", saveVoice);
    document.getElementById("voice-reset").addEventListener("click", () => {
        preferred = "";
        rate.value = pitch.value = "1";
        phrase.value = phrase.defaultValue;
        loadVoices();
        saveVoice();
    });
    testVoice.addEventListener("click", () => activate(true, true));
    synth?.addEventListener("voiceschanged", loadVoices);
    loadVoices();
    speech.addEventListener("change", () => {
        if (speech.checked && !enabled) activate(false);
        if (!speech.checked) synth?.cancel();
        describe();
    });

    function dingDong() {
        for (const [pitch, offset] of [[784, 0], [523.25, .22]]) {
            const start = audio.currentTime + offset;
            const tone = audio.createOscillator();
            const volume = audio.createGain();
            tone.frequency.value = pitch;
            volume.gain.setValueAtTime(0, start);
            volume.gain.linearRampToValueAtTime(.19, start + .012);
            volume.gain.exponentialRampToValueAtTime(.0001, start + .65);
            tone.connect(volume).connect(audio.destination);
            tone.start(start);
            tone.stop(start + .7);
        }
    }
    function say(name) {
        return new Promise(resolve => {
            const text = (phrase.value.trim() || phrase.defaultValue).replaceAll("{이름}", () => name);
            const line = new SpeechSynthesisUtterance(text);
            line.rate = Number(rate.value);
            line.pitch = Number(pitch.value);
            line.lang = "ko-KR";
            line.voice = voice;
            const timeout = setTimeout(() => { synth.cancel(); resolve(); }, 25000);
            line.onend = line.onerror = event => {
                clearTimeout(timeout);
                if (event.type === "error" && event.error !== "canceled" && event.error !== "interrupted") {
                    message.textContent = "음성 재생 실패 · 미리 듣기로 기기 음성을 확인해 주세요.";
                }
                resolve();
            };
            synth.speak(line);
        });
    }
    async function playQueue() {
        if (busy) return;
        busy = true;
        try {
            while (queue.length) {
                const item = queue.shift();
                if (!item.preview && !enabled) continue;
                if (audio.state !== "running") await audio.resume();
                dingDong();
                await new Promise(done => setTimeout(done, 560));
                if (voice && (item.voiceTest || (speech.checked && (enabled || item.preview)))) await say(item.name);
            }
        } catch {
            message.textContent = "소리가 재생되지 않습니다. 기기에서 미리 듣기를 눌러 확인하세요.";
        } finally { busy = false; }
    }
    async function activate(test, voiceTest = false) {
        try {
            const Audio = window.AudioContext || window.webkitAudioContext;
            audio ||= new Audio();
            await audio.resume();
            if (!test) {
                enabled = true;
                toggle.textContent = "🔔 소리 끄기";
                toggle.setAttribute("aria-pressed", "true");
            }
            describe();
            if (test) queue.push({name: "홍길동", preview: true, voiceTest});
            else dingDong();
            playQueue();
        } catch {
            message.textContent = "이 브라우저에서 소리를 켤 수 없습니다. 기기 설정을 확인해 주세요.";
        }
    }
    toggle.addEventListener("click", () => {
        if (!enabled) return activate(false);
        enabled = false;
        speech.checked = false;
        queue.length = 0;
        synth?.cancel();
        toggle.textContent = "🔔 소리 켜기";
        toggle.setAttribute("aria-pressed", "false");
        describe();
    });
    preview.addEventListener("click", () => activate(true));
    announceCheckins = feed => {
        for (const entry of [...feed.querySelectorAll("[data-seq]")].reverse()) {
            const seq = Number(entry.dataset.seq);
            if (seq <= latest) continue;
            latest = seq;
            if (enabled && entry.dataset.action === "arrive") {
                queue.push({name: entry.querySelector("strong").textContent});
            }
        }
        playQueue();
    };
    fullscreen.hidden = !document.fullscreenEnabled;
    fullscreen.addEventListener("click", async () => {
        if (document.fullscreenElement) await document.exitFullscreen();
        else await monitor.requestFullscreen();
    });
    document.addEventListener("fullscreenchange", () => {
        fullscreen.textContent = document.fullscreenElement ? "전체화면 종료" : "전체화면";
    });
}

const logSearch = document.getElementById("ticket-log-search");
function filterTicketLog() {
    const query = logSearch.value.trim().toLowerCase();
    let count = 0;
    for (const list of document.querySelectorAll(".ticket-log .reminder-history")) {
        let found = false;
        for (const row of list.querySelectorAll("li")) {
            row.hidden = !row.querySelector("b").textContent.toLowerCase().includes(query);
            if (!row.hidden) {
                count++;
                found = true;
            }
        }
        list.parentElement.hidden = !found;
        if (query && found) list.open = true;
        // A group action would also affect people hidden by the filter.
        const cancelAll = list.nextElementSibling;
        if (cancelAll) cancelAll.hidden = !!query;
    }
    const output = document.getElementById("log-match-count");
    output.hidden = !query;
    output.textContent = "검색 결과 " + count + "건 · 묶음 취소는 검색을 지우면 표시됩니다.";
}
logSearch?.addEventListener("input", filterTicketLog);
