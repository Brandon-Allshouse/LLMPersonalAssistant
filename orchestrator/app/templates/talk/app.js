// Alfred talk page. Records one request at a time in the browser, sends it to
// /talk/ask, plays the spoken reply. No third-party code; text is only ever set
// with textContent (never innerHTML), so nothing in a reply can inject markup.
"use strict";

const MAX_RECORD_MS = 15000;       // same cap as the laptop listener
const START_TIMEOUT_MS = 6000;     // give up if nobody speaks
const SILENCE_END_MS = 1100;       // this much quiet ends a request
const MAX_BUBBLES = 40;

const $ = (id) => document.getElementById(id);
let stream = null, ctx = null, analyser = null, recorder = null, chunks = [];
let state = "idle", cancelled = false, timers = [], player = null;

function setState(s, label) {
  state = s;
  document.body.dataset.state = s;
  $("state").textContent = label || {
    idle: "Tap to talk", listening: "Listening… (tap to send now)", thinking: "Thinking…",
    speaking: "Speaking… (tap to stop)",
  }[s];
}

function bubble(who, text) {
  const p = document.createElement("p");
  p.className = "bubble " + who;
  p.textContent = text;                       // text only: safe against markup in replies
  const log = $("log");
  log.appendChild(p);
  while (log.querySelectorAll(".bubble").length > MAX_BUBBLES) log.querySelector(".bubble").remove();
  p.scrollIntoView({ behavior: "smooth", block: "end" });
}

async function ensureAudio() {
  // Created inside a tap, so phones allow both the mic and playback afterwards.
  if (!ctx) ctx = new (window.AudioContext || window.webkitAudioContext)();
  if (ctx.state === "suspended") await ctx.resume();
  if (!stream) {
    stream = await navigator.mediaDevices.getUserMedia(
      { audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
    analyser = ctx.createAnalyser();
    analyser.fftSize = 1024;
    ctx.createMediaStreamSource(stream).connect(analyser);
  }
}

function mimeType() {
  for (const t of ["audio/webm;codecs=opus", "audio/ogg;codecs=opus", "audio/mp4"]) {
    if (window.MediaRecorder && MediaRecorder.isTypeSupported(t)) return t;
  }
  return "";
}

function clearTimers() { timers.forEach(clearTimeout); timers.forEach(clearInterval); timers = []; }

function level() {
  const buf = new Float32Array(analyser.fftSize);
  analyser.getFloatTimeDomainData(buf);
  let sum = 0;
  for (const v of buf) sum += v * v;
  return Math.sqrt(sum / buf.length);
}

async function listen() {
  await ensureAudio();
  chunks = [];
  cancelled = false;
  const type = mimeType();
  recorder = new MediaRecorder(stream, type ? { mimeType: type } : {});
  recorder.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
  recorder.onstop = send;
  recorder.start();
  setState("listening");

  // Silence detection: learn the room's noise for 300 ms, then wait for speech and its end.
  const started = Date.now();
  let floor = 0, samples = 0, heard = false, quietSince = 0;
  timers.push(setInterval(() => {
    const rms = level(), t = Date.now() - started;
    if (t < 300) { floor += rms; samples += 1; return; }
    const threshold = Math.max(0.012, (floor / Math.max(samples, 1)) * 2.5);
    if (rms > threshold) { heard = true; quietSince = 0; }
    else if (heard) { quietSince = quietSince || Date.now(); if (Date.now() - quietSince > SILENCE_END_MS) stop(); }
    else if (t > START_TIMEOUT_MS) { cancelled = true; stop(); }
  }, 100));
  timers.push(setTimeout(stop, MAX_RECORD_MS));
}

function stop() {
  clearTimers();
  if (recorder && recorder.state === "recording") recorder.stop();
}

async function send() {
  if (cancelled || !chunks.length) { setState("idle", "Didn't hear anything. Tap to talk"); return; }
  setState("thinking");
  const blob = new Blob(chunks, { type: recorder.mimeType || "application/octet-stream" });
  let res;
  try {
    // The custom header is what stops other websites from posting here (no CORS is ever allowed).
    const r = await fetch("/talk/ask", { method: "POST", body: blob, credentials: "same-origin",
      headers: { "Content-Type": blob.type, "X-Alfred-Talk": "1" } });
    if (r.status === 401) { location.href = "/status/login?next=/talk"; return; }
    if (r.status === 429) throw new Error("still answering the last request");
    if (!r.ok) throw new Error("HTTP " + r.status);
    res = await r.json();
  } catch (err) {
    bubble("error", "Couldn't reach Alfred (" + err.message + "). Check your connection and try again.");
    setState("idle");
    return;
  }
  bubble("you", res.heard || "(unclear)");
  bubble("alfred", res.reply + (res.details_in_discord ? "\n(The details are in Discord.)" : ""));
  if (res.audio_wav_b64) {
    try { await speak(res.audio_wav_b64); }
    catch (err) { player = null; bubble("error", "Couldn't play the reply (" + err.message + ")."); }
  }
  if (state !== "speaking-stopped" && (res.follow_up || ($("handsfree").checked && res.heard))) {
    await listen();                            // Alfred asked something, or hands-free: answer without tapping
  } else {
    setState("idle");
  }
}

async function speak(b64) {
  setState("speaking");
  const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
  const buffer = await ctx.decodeAudioData(bytes.buffer);
  await new Promise((done) => {
    player = ctx.createBufferSource();
    player.buffer = buffer;
    player.connect(ctx.destination);
    player.onended = done;
    player.start();
  });
  player = null;
}

$("talk").addEventListener("click", async () => {
  try {
    if (state === "idle" || state === "speaking-stopped") await listen();
    else if (state === "listening") stop();
    else if (state === "speaking" && player) { setState("speaking-stopped", "Tap to talk"); player.stop(); }
  } catch (err) {
    bubble("error", err.name === "NotAllowedError"
      ? "Microphone permission was refused. Allow it for this site in your browser settings."
      : "Couldn't start the microphone (" + err.message + ").");
    setState("idle");
  }
});

if (!navigator.mediaDevices || !window.MediaRecorder) {
  bubble("error", "This browser can't record audio here. Open the page over https (Tailscale) or on localhost.");
}
setState("idle");
