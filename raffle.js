let audioContext;
let rollTimer;
let phase = "idle";
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

function tone(hz, length, volume, wave = "sine") {
    if (audioContext?.state !== "running") return;
    const oscillator = audioContext.createOscillator();
    const gain = audioContext.createGain();
    const now = audioContext.currentTime;
    oscillator.type = wave;
    oscillator.frequency.value = hz;
    gain.gain.setValueAtTime(0.001, now);
    gain.gain.exponentialRampToValueAtTime(volume, now + 0.01);
    gain.gain.exponentialRampToValueAtTime(0.001, now + length);
    oscillator.connect(gain).connect(audioContext.destination);
    oscillator.start(now);
    oscillator.stop(now + length);
}

const music = document.getElementById("raffle-audio");
let trackUrl;
document.getElementById("raffle-track")?.addEventListener("change", event => {
    if (trackUrl) URL.revokeObjectURL(trackUrl);
    const file = event.target.files[0];
    if (!file) {
        music.removeAttribute("src");
        music.load();
        music.hidden = true;
        return;
    }
    trackUrl = URL.createObjectURL(file);
    music.src = trackUrl;
    music.volume = .35;
    music.hidden = false;
});

async function submitRound(form, submitter) {
    const fields = new FormData(form);
    if (submitter?.name) fields.set(submitter.name, submitter.value);
    const response = await fetch(form.action, {
        method: "POST", body: new URLSearchParams(fields),
        signal: window.AbortSignal?.timeout?.(15000),
    });
    if (!response.ok || !response.redirected) throw Error("draw");
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    const panel = page.getElementById("live-raffle");
    if (!panel) throw Error("session");
    return {panel, url: response.url};
}

function reveal(result) {
    document.getElementById("live-raffle").replaceWith(result.panel);
    history.replaceState(null, "", result.url);
    phase = "idle";
    document.body.removeAttribute("data-drawing");
}

document.addEventListener("submit", async event => {
    const form = event.target;
    if (!form.closest("#live-raffle")) return;
    event.preventDefault();
    const stage = form.closest(".draw-stage");
    if (!stage) {
        if (phase !== "idle") return;
        phase = "saving";
        document.body.setAttribute("data-drawing", "");
        try { reveal(await submitRound(form, event.submitter)); }
        catch { location.reload(); }
        return;
    }
    const name = stage.querySelector(".draw-name");
    const caption = stage.querySelector(".draw-caption");
    const button = form.querySelector("button");
    const reels = [...stage.querySelectorAll(".slot")];
    const names = Array.from(stage.querySelectorAll("option"), option => option.textContent);
    function tick() {
        if (!reducedMotion.matches) name.textContent = names[Math.floor(Math.random() * names.length)];
        for (const reel of reels) {
            if (!reel.classList.contains("landed") && !reducedMotion.matches)
                reel.firstElementChild.textContent = Math.floor(Math.random() * 10);
        }
    }
    if (phase === "idle") {
        if (!names.length) return;
        try {
            audioContext ||= new (window.AudioContext || window.webkitAudioContext)();
            audioContext.resume().catch(() => {});
        } catch { /* Visuals also run without audio. */ }
        if (trackUrl && music.paused) music.play().catch(() => {});
        document.body.setAttribute("data-drawing", "");
        phase = "rolling";
        stage.classList.add("rolling");
        name.textContent = "추첨 중";
        caption.textContent = "멈추기를 눌러 주세요";
        button.textContent = "멈추기";
        let beat = 0;
        rollTimer = setInterval(() => {
            tick();
            tone(beat++ % 4 ? 125 : 85, .07, .14, "triangle");
            if (beat % 2 === 0) tone(620, .035, .035);
        }, 115);
        return;
    }
    if (phase !== "rolling") return;
    phase = "stopping";
    clearInterval(rollTimer);
    button.disabled = true;
    button.textContent = "당첨자 확인 중";
    caption.textContent = "잠시 후 공개됩니다";
    const land = async () => {
        for (const [index, reel] of reels.entries()) {
            for (let step = 0; step < 3; step++) {
                tick();
                await wait(95 + index * 70);
            }
            reel.classList.add("landed");
            reel.firstElementChild.textContent = "7";
            tone([659, 784, 988][index], .31, .15);
        }
        await wait(450);
    };
    try {
        const [result] = await Promise.all([submitRound(form), land()]);
        reveal(result);
        if (new URL(result.url).searchParams.get("result") === "drawn") {
            result.panel.querySelector(".draw-stage").classList.add("jackpot");
            [784, 988, 1175, 1568].forEach((hz, i) => setTimeout(() => tone(hz, .34, .095), i * 100));
        }
    } catch {
        stage.classList.remove("rolling");
        name.textContent = "결과 확인 필요";
        caption.textContent = "연결 후 추첨 기록을 확인하세요.";
        button.textContent = "결과 다시 열기";
        button.disabled = false;
        button.type = "button";
        button.onclick = () => location.reload();
    }
});
