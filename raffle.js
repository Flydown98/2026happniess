const stage = document.querySelector(".raffle-show");
const reels = stage.querySelector(".name-reels");
const caption = stage.querySelector(".show-result");
const roundLabel = stage.querySelector(".show-round");
const reduce = matchMedia("(prefers-reduced-motion: reduce)");
const alphabet = Array.from("행복지킴이최정김박신윤서현영은준환예민서진수빈훈");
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
    const key = JSON.stringify([state.epoch, state.round, state.phase, state.name, state.passed, state.suffix]);
    if (lastKey === key) return;
    lastKey = key;
    const run = ++generation;
    const winning = state.phase === "winner";
    const letters = Array.from(winning ? state.name : "행운권");
    const delay = Math.min(650, 2700 / letters.length);
    roundLabel.textContent = "제 " + state.round + " 회";
    caption.textContent = winning ? "당첨자 공개" : state.phase === "rolling" ? "추첨 중" : "추첨을 기다려 주세요";
    stage.dataset.phase = state.phase;
    reels.style.setProperty("--columns", Math.min(letters.length, 10));
    const oldCells = Array.from(reels.children);
    for (const [index, letter] of letters.entries()) {
        const cell = oldCells[index] || document.createElement("div");
        if (!cell.parentNode) reels.append(cell);
        cell.className = "letter-cell";
        function settle(animate = false) {
            const glyph = document.createElement("span");
            glyph.textContent = letter;
            if (animate) glyph.className = "landing-letter";
            cell.replaceChildren(glyph);
            cell.classList.add("settled");
        }
        const remaining = 850 + delay * index - state.elapsed;
        if (state.phase === "idle" || (winning && (remaining <= 0 || reduce.matches))) {
            settle(); continue;
        }
        if (!cell.querySelector(".letter-strip")) {
            const strip = document.createElement("div");
            strip.className = "letter-strip";
            strip.style.animationDuration = (600 + (index % 4) * 67) + "ms";
            for (let j = 0; j <= 6; j++) {
                const symbol = document.createElement("span");
                symbol.textContent = alphabet[(index * 5 + (j % 6) * 3 + state.round) % alphabet.length];
                strip.append(symbol);
            }
            cell.replaceChildren(strip);
        }
        if (winning) setTimeout(() => {
            if (generation !== run) return;
            settle(true); chime(520 + index % 6 * 95);
        }, remaining);
    }
    oldCells.slice(letters.length).forEach(cell => cell.remove());
    if (winning) {
        setTimeout(() => {
            if (generation !== run) return;
            caption.textContent = (state.passed ? "부재 패스 · " : "당첨 · ") + state.name +
                (state.suffix ? " (" + state.suffix + ")" : "");
            stage.dataset.phase = state.passed ? "passed" : "revealed";
        }, reduce.matches ? 0 : Math.max(0, 1000 + delay * (letters.length - 1) - state.elapsed));
    }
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
