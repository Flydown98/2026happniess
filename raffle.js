const stage = document.querySelector(".raffle-show");
const reels = stage.querySelector(".name-reels");
const caption = stage.querySelector(".show-result");
const roundLabel = stage.querySelector(".show-round");
const reduce = matchMedia("(prefers-reduced-motion: reduce)");
let frame;
let activeNames = [];
const suffix = stage.querySelector(".phone-suffix");
let lastKey = "";
let generation = 0;
let sound;
function chime(hz) {
    if (sound?.state !== "running") return;
    const oscillator = sound.createOscillator(), gain = sound.createGain();
    oscillator.frequency.value = hz;
    gain.gain.setValueAtTime(.09, sound.currentTime);
    gain.gain.exponentialRampToValueAtTime(.001, sound.currentTime + .38);
    oscillator.connect(gain).connect(sound.destination);
    oscillator.start(); oscillator.stop(sound.currentTime + .4);
}

function display(state) {
    const key = JSON.stringify([state.epoch, state.round, state.phase, state.name, state.passed, state.suffix, state.candidates]);
    if (lastKey === key) return;
    lastKey = key;
    const run = ++generation;
    cancelAnimationFrame(frame);
    const winning = state.phase === "winner";
    const rolling = state.phase === "rolling";
    const letters = Array.from(winning ? state.name : "행운권");
    if (rolling) activeNames = state.candidates.map(name => Array.from(name));
    if (!rolling && !winning) activeNames = [];
    const words = activeNames.length ? activeNames : [letters];
    const width = rolling ? Math.max(1, ...words.map(word => word.length)) : letters.length;
    const columns = Math.min(width, 10);
    stage.style.setProperty("--columns", columns);
    stage.style.setProperty("--rows", Math.ceil(width / columns));
    roundLabel.textContent = roundLabel.dataset.heading + " · 제 " + state.round + "회";
    caption.textContent = rolling ? "추첨 중" : winning ? "당첨자 공개 중" : "추첨을 기다려 주세요";
    suffix.textContent = "";
    stage.dataset.phase = state.phase;
    reels.replaceChildren();
    if (rolling && !activeNames.length) {
        caption.textContent = "추첨 대상이 없습니다";
        return;
    }
    const cells = Array.from({length: width}, () => {
        const cell = document.createElement("div");
        cell.className = "letter-cell";
        const strip = document.createElement("div");
        strip.className = "fast-strip";
        strip.append(document.createElement("span"), document.createElement("span"));
        cell.append(strip);
        reels.append(cell);
        return {cell, strip, landed: false};
    });
    const started = performance.now();
    let lastStep = -1;
    function animate(now) {
        if (run !== generation) return;
        const elapsed = now - started;
        const stepTime = reduce.matches ? 750 : 48;
        const position = elapsed / stepTime;
        const step = Math.floor(position);
        let spinning = false;
        for (const [index, reel] of cells.entries()) {
            if (reel.landed) continue;
            const stopAt = 850 + index * Math.min(650, 2700 / width);
            if ((!rolling && !winning) || (winning && (reduce.matches || state.elapsed + elapsed >= stopAt))) {
                const glyph = document.createElement("span");
                glyph.textContent = letters[index];
                if (winning && state.elapsed < stopAt && !reduce.matches) {
                    glyph.className = "landing-letter";
                    chime(520 + index % 6 * 95);
                }
                reel.cell.replaceChildren(glyph);
                reel.cell.classList.add("settled");
                reel.landed = true;
            } else {
                spinning = true;
                if (step !== lastStep) {
                    const current = (state.round + step) % words.length;
                    reel.strip.children[0].textContent = words[current][index] || " ";
                    reel.strip.children[1].textContent = words[(current + 1) % words.length][index] || " ";
                }
                if (!reduce.matches) reel.strip.style.transform = "translateY(-" + ((position - step) * 50) + "%)";
            }
        }
        lastStep = step;
        if (spinning) frame = requestAnimationFrame(animate);
        else if (winning) {
            suffix.textContent = state.suffix ? "(" + state.suffix + ")" : "";
            caption.textContent = (state.passed ? "부재 패스 · " : "당첨 · ") + state.name + " " + suffix.textContent;
            stage.dataset.phase = state.passed ? "passed" : "revealed";
            if (state.passed) roundLabel.textContent += " · 부재 패스";
        }
    }
    animate(started);
}
async function sync() {
    const notice = document.getElementById("stage-network");
    try {
        const response = await fetch("/admin/raffle/state?mode=" + stage.dataset.mode, {
            cache: "no-store", signal: AbortSignal.timeout(6500)
        });
        if (!response.ok || response.redirected) throw Error();
        display(await response.json());
        if (notice) notice.textContent = "";
    } catch {
        if (notice) notice.textContent = "연결 확인 중 · 로그인 상태를 확인해 주세요";
    } finally { setTimeout(sync, 550); }
}
sync();

const music = document.getElementById("raffle-audio");
let track;
document.getElementById("raffle-track")?.addEventListener("change", event => {
    if (track) URL.revokeObjectURL(track);
    const file = event.target.files[0];
    if (file) {
        track = URL.createObjectURL(file); music.src = track; music.volume = .35;
    }
});
document.getElementById("fullscreen")?.addEventListener("click", async () => {
    const request = document.documentElement.requestFullscreen?.();
    if (request) request.catch(() => {});
    if (track) music.play().catch(() => {});
    const Audio = window.AudioContext || window.webkitAudioContext;
    if (Audio) { sound ||= new Audio(); await sound.resume(); }
});
