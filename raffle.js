let audioContext;
let rollTimer;
let phase = "idle";
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

function tone(hz, length, volume) {
    if (audioContext?.state !== "running") return;
    const oscillator = audioContext.createOscillator();
    const gain = audioContext.createGain();
    const now = audioContext.currentTime;
    oscillator.frequency.value = hz;
    gain.gain.setValueAtTime(0.001, now);
    gain.gain.exponentialRampToValueAtTime(volume, now + 0.01);
    gain.gain.exponentialRampToValueAtTime(0.001, now + length);
    oscillator.connect(gain).connect(audioContext.destination);
    oscillator.start(now);
    oscillator.stop(now + length);
}

document.addEventListener("submit", async event => {
    const form = event.target;
    if (!form.closest(".draw-stage")) return;
    event.preventDefault();
    const stage = form.closest(".draw-stage");
    const name = stage.querySelector(".draw-name");
    const caption = stage.querySelector(".draw-caption");
    const button = form.querySelector("button");
    const names = Array.from(stage.querySelectorAll("option"), option => option.textContent);
    let index = Math.floor(Math.random() * names.length);
    function tick() {
        if (!reducedMotion.matches) name.textContent = names[index++ % names.length];
    }
    if (phase === "idle") {
        if (!names.length) return;
        try {
            audioContext ||= new (window.AudioContext || window.webkitAudioContext)();
            audioContext.resume().catch(() => {});
        } catch { /* The visual draw also works without audio. */ }
        document.body.setAttribute("data-drawing", "");
        phase = "rolling";
        stage.classList.add("rolling");
        name.textContent = "추첨 중";
        caption.textContent = "멈추기를 눌러 주세요";
        button.textContent = "멈추기";
        rollTimer = setInterval(() => { tick(); tone(460 + (index % 5) * 65, .065, .045); }, 100);
        return;
    }
    if (phase !== "rolling") return;
    phase = "stopping";
    clearInterval(rollTimer);
    stage.classList.remove("rolling");
    button.disabled = true;
    button.textContent = "당첨자 확인 중";
    caption.textContent = "잠시 후 공개됩니다";
    try {
        const request = fetch(form.action, {
            method: "POST", body: new URLSearchParams(new FormData(form)),
            signal: window.AbortSignal?.timeout?.(15000),
        });
        const countdown = async () => {
            for (const [i, delay] of [250, 450, 700].entries()) {
                tick();
                tone([659, 784, 988][i], .24, .15);
                await wait(delay);
            }
        };
        const [response] = await Promise.all([request, countdown()]);
        if (!response.ok || !response.redirected) throw new Error("draw");
        location.replace(response.url);
    } catch {
        stage.classList.remove("rolling");
        name.textContent = "결과 확인 필요";
        caption.textContent = "연결 후 추첨 기록을 확인하세요.";
        button.textContent = "결과 다시 열기";
        button.disabled = false;
        button.type = "button";
        button.onclick = () => location.assign("/admin/raffle");
    }
});
