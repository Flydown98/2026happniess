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
const music = document.getElementById("raffle-audio");
const fullscreen = document.getElementById("fullscreen");
const localScore = document.getElementById("local-score");
const notice = document.getElementById("stage-network");
const beats = [3850, 4500, 5150];
const drumHits = [];
for (let at = .05; at < 3.69; at += .115 - .019 * at) drumHits.push(at * 1000);
let sound, clip, source, audioStart, timeline, audioError = "";

function playScore() {
    if (localScore && !localScore.checked) return;
    if (!timeline || !clip || sound.state !== "running" || source) return;
    const elapsed = (performance.now() - timeline.origin) / 1000;
    if (elapsed >= clip.duration) return;
    source = sound.createBufferSource();
    source.buffer = clip;
    source.connect(sound.destination);
    audioStart = sound.currentTime - elapsed;
    source.start(Math.max(audioStart, sound.currentTime), Math.max(0, elapsed));
    if (music) {
        music.volume = .07;
        source.onended = () => { music.volume = .35; };
    }
}

function clock() {
    if (source && sound.state === "running") {
        const stamp = sound.getOutputTimestamp?.();
        const seconds = stamp?.performanceTime > 0
            ? stamp.contextTime + (performance.now() - stamp.performanceTime) / 1000
            : sound.currentTime;
        return (seconds - audioStart) * 1000;
    }
    return timeline ? performance.now() - timeline.origin : Infinity;
}

function align(state, latency) {
    const id = state.start ? [state.epoch, state.round, state.start].join("/") : "";
    if ((timeline?.id || "") === id) return;
    if (source) {
        source.onended = null;
        source.stop();
        source = null;
        if (music) music.volume = .35;
    }
    activeNames = [];
    timeline = id ? {id, origin: performance.now() + state.start - state.serverTime - latency} : null;
    playScore();
}

function stopBeat(index, width) {
    // Always finish on the third bell; group adjacent letters in longer names.
    return beats[width < 3 ? 3 - width + index : Math.floor(index * 3 / width)];
}

function display(state) {
    const key = JSON.stringify([state.epoch, state.round, state.start, state.phase, state.name, state.passed, state.suffix, state.candidates]);
    if (lastKey === key) return;
    lastKey = key;
    const run = ++generation;
    cancelAnimationFrame(frame);
    const winning = state.phase === "winner";
    const rolling = state.phase === "rolling";
    const letters = Array.from(winning ? state.name : "행운권");
    if (rolling) activeNames = state.candidates.map(name => Array.from(name));
    if (!rolling && !winning) activeNames = [];
    // Never use the winner as the spinning strip after a reload or a slow poll.
    const symbols = ["✦", "◆", "★"];
    const words = activeNames.length ? activeNames : symbols;
    const width = rolling ? Math.max(1, ...words.map(word => word.length)) : letters.length;
    const columns = Math.min(width, 10);
    stage.style.setProperty("--columns", columns);
    stage.style.setProperty("--rows", Math.ceil(width / columns));
    roundLabel.textContent = roundLabel.dataset.heading + " · 제 " + state.round + "회";
    caption.textContent = rolling ? "추첨 중" : winning ? "당첨자 공개 중" : "추첨을 기다려 주세요";
    suffix.textContent = "";
    stage.classList.remove("fanfare");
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
    let lastHit = -1;
    let lastStep = -1;
    function animate() {
        if (run !== generation) return;
        const elapsed = clock();
        const progress = Number.isFinite(elapsed) ? Math.max(0, elapsed) : 0;
        if (!reduce.matches && progress < beats[0]) {
            while (lastHit + 1 < drumHits.length && drumHits[lastHit + 1] <= progress) lastHit++;
            const pulse = lastHit < 0 ? 0 : Math.exp(-(progress - drumHits[lastHit]) / 36);
            reels.style.transform = "scale(" + (1 + .018 * pulse) + ")";
        } else reels.style.transform = "";
        const position = reduce.matches ? progress / 750 :
            progress / 58 + Math.min(progress, 3700) ** 2 / 720000;

        const step = elapsed < 0 ? -2 : Math.floor(position);
        let spinning = false;
        for (const [index, reel] of cells.entries()) {
            if (reel.landed) continue;
            const stopAt = stopBeat(index, width);
            if ((!rolling && !winning) || (winning && elapsed >= stopAt)) {
                const glyph = document.createElement("span");
                glyph.textContent = letters[index];
                if (winning && elapsed - stopAt < 100 && !reduce.matches) {
                    glyph.className = "landing-letter";
                    reel.cell.classList.add("settled");
                }
                reel.cell.replaceChildren(glyph);
                reel.landed = true;
            } else {
                spinning = true;
                if (step !== lastStep) {
                    for (let slot = 0; slot < 2; slot++) {
                        const cursor = state.round + Math.max(step, 0) + slot;
                        const letter = words[cursor % words.length][index];
                        const mask = elapsed < 0 || !activeNames.length || (winning && letter === letters[index]);
                        reel.strip.children[slot].textContent = mask ? symbols[(cursor + index) % 3] : letter || " ";
                    }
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
            if (!state.passed && elapsed - beats[2] < 120) stage.classList.add("fanfare");
            if (state.passed) roundLabel.textContent += " · 부재 패스";
        }
    }
    animate();
}
async function sync() {
    const sent = performance.now();
    try {
        const response = await fetch("/admin/raffle/state?mode=" + stage.dataset.mode, {
            cache: "no-store", signal: AbortSignal.timeout(6500)
        });
        if (!response.ok || response.redirected) throw Error();
        const state = await response.json();
        align(state, (performance.now() - sent) / 2);
        display(state);
        if (notice) notice.textContent = audioError;
    } catch {
        if (notice) notice.textContent = "연결 확인 중 · 로그인 상태를 확인해 주세요";
    } finally { setTimeout(sync, stage.dataset.phase === "rolling" ? 180 : 420); }
}
sync();

let track;
document.getElementById("raffle-track")?.addEventListener("change", event => {
    if (track) URL.revokeObjectURL(track);
    const file = event.target.files[0];
    if (file) {
        track = URL.createObjectURL(file); music.src = track; music.volume = .35;
    }
});
fullscreen?.addEventListener("click", () => {
    const request = document.documentElement.requestFullscreen?.();
    if (request) request.catch(() => {});
    if (track) music.play().catch(() => {});
    enableScore();
});

async function enableScore() {
    try {
        const Audio = window.AudioContext || window.webkitAudioContext;
        sound ||= new Audio();
        await sound.resume();
        if (!clip) {
            const response = await fetch("/raffle-drum.mp3");
            if (!response.ok) throw Error();
            clip = await sound.decodeAudioData(await response.arrayBuffer());
        }
        audioError = "";
        if (fullscreen) fullscreen.textContent = "전체화면 · 소리 켜짐";
        playScore();
    } catch {
        audioError = "효과음 준비 실패 · 소리를 다시 켜 주세요.";
        if (localScore) localScore.checked = false;
        notice.textContent = audioError;
    }
}

if (localScore) {
    const consoleView = document.getElementById("raffle-console");
    const expand = document.getElementById("local-fullscreen");
    expand.hidden = !document.fullscreenEnabled;
    document.getElementById("leave-console").addEventListener("click", () => document.exitFullscreen());
    expand.addEventListener("click", () => {
        if (localScore.checked) enableScore();
        consoleView.requestFullscreen().catch(() => {});
    });
    localScore.addEventListener("change", () => {
        if (localScore.checked) enableScore();
        else {
            source?.stop();
            source = null;
            audioError = "";
        }
    });
    // Keep the audio context and fullscreen alive across draws.
    consoleView.addEventListener("submit", async event => {
        const button = event.submitter;
        if (button?.value !== "auto") return;
        event.preventDefault();
        if (button.disabled) return;
        const data = new URLSearchParams(new FormData(event.target));
        data.set("operation", "auto");
        button.disabled = true;
        button.textContent = "추첨 준비 중…";
        if (localScore.checked) enableScore();
        try {
            const response = await fetch(event.target.action, {
                method: "POST", body: data, signal: AbortSignal.timeout(10000)
            });
            if (new URL(response.url).pathname === "/admin/login") {
                location.assign("/admin/login");
                return;
            }
            if (!response.ok) throw Error();
            const result = new URL(response.url).searchParams.get("result");
            if (result !== "rolling") location.replace(response.url);
        } catch {
            // Reload state without repeating a possibly committed draw.
            location.reload();
        }
    });
}
