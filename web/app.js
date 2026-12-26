// Voice Logger front end. Plain JavaScript, no build step.

const talk = document.getElementById("talk");
const statusEl = document.getElementById("status");
const undoBtn = document.getElementById("undo");
const form = document.getElementById("typed");
const textInput = document.getElementById("text");
const recentList = document.getElementById("recent");
const emptyEl = document.getElementById("empty");
const speakBox = document.getElementById("speak");
const sinceEl = document.getElementById("since");
const whoInput = document.getElementById("who");
const whoNames = document.getElementById("who-names");
const quickButtons = document.querySelectorAll("#quick button");

const UNDO_SECONDS = 10;
const APP_VERSION = "2026-12-26a"; // shown in debug mode, to tell which copy a phone has loaded
const IS_IOS =
  /iPhone|iPad|iPod/.test(navigator.userAgent) ||
  (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1); // iPads report as Macs
let busy = false;
let listening = false;
let undoTimer = null;
let undoAction = null; // what the Undo button does right now

// ---- small helpers -------------------------------------------------------

function setStatus(text, kind = "") {
  statusEl.textContent = text;
  statusEl.className = kind;
}

function setTalk(state) {
  talk.classList.toggle("listening", state === "listening");
  talk.classList.toggle("busy", state === "busy");
  talk.disabled = state === "busy" || state === "unsupported";
  talk.textContent = {
    idle: "Tap to talk",
    listening: "Listening… tap to stop",
    busy: "Saving…",
    unsupported: "No microphone support",
  }[state];
}

async function api(path, body, method) {
  let options = { method: method || "GET" };
  if (body instanceof Blob) {
    // A recording: sent as it is, labelled with its audio type.
    options = { method: "POST", headers: { "Content-Type": body.type }, body };
  } else if (body) {
    options = { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  }
  let response;
  try {
    response = await fetch(path, { ...options, signal: AbortSignal.timeout(45000) });
  } catch (err) {
    if (err.name === "TimeoutError") throw new Error("That took too long. Check the connection and try again.");
    throw new Error("Can't reach the logger. Check the connection and try again.");
  }
  if (response.status === 401) {
    window.location.href = "/login";
    throw new Error("Signed out. Sign in again.");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = typeof data.detail === "string" ? data.detail : "Something went wrong. Try again.";
    throw new Error(detail);
  }
  return data;
}

function speak(text) {
  if (!speakBox.checked || !("speechSynthesis" in window)) return;
  window.speechSynthesis.cancel();
  window.speechSynthesis.speak(new SpeechSynthesisUtterance(text));
}

// ---- logging, undo, recent list ------------------------------------------

async function refreshRecent() {
  refreshSinceLast();
  try {
    const { events } = await api("/events?limit=8");
    recentList.replaceChildren(
      ...events.map((e) => {
        const li = document.createElement("li");
        const what = document.createElement("span");
        what.className = "what";
        what.textContent = e.summary;
        li.append(what);
        if (e.caregiver) {
          const who = document.createElement("span");
          who.className = "who";
          who.textContent = e.caregiver;
          li.append(who);
        }
        if (e.unsure) {
          const flag = document.createElement("span");
          flag.className = "unsure";
          flag.textContent = "not sure";
          li.append(flag);
        }
        const remove = document.createElement("button");
        remove.type = "button";
        remove.textContent = "Delete";
        remove.setAttribute("aria-label", `Delete ${e.summary}`);
        remove.addEventListener("click", () => deleteEvent(e));
        li.append(remove);
        return li;
      })
    );
    emptyEl.hidden = events.length > 0;
  } catch {
    // The status line already reports connection problems on the next action.
  }
}

// ---- "since last" strip ----------------------------------------------------

const SINCE_TICK = 30 * 1000;        // redraw the "ago" times this often
const SINCE_REFETCH = 5 * 60 * 1000; // and pick up other people's logs this often
let sinceStatus = null;
let sinceOffset = 0; // server clock minus this device's clock, in ms
let sinceFetched = 0;

async function refreshSinceLast() {
  try {
    const status = await api("/since-last");
    sinceOffset = Date.parse(status.now) - Date.now();
    sinceStatus = status;
    sinceFetched = Date.now();
    drawSinceLast();
  } catch {
    // Leave the last strip up; the status line reports connection problems.
  }
}

function minutesSince(at) {
  return Math.max(0, Math.floor((Date.now() + sinceOffset - Date.parse(at)) / 60000));
}

function span(minutes) {
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ${String(minutes % 60).padStart(2, "0")}m`;
  return `${Math.floor(hours / 24)}d ${hours % 24}h`;
}

function ago(at) {
  const minutes = minutesSince(at);
  return minutes < 1 ? "just now" : `${span(minutes)} ago`;
}

function sinceItem(label, value, detail) {
  const box = document.createElement("div");
  const dt = document.createElement("dt");
  dt.textContent = label;
  const dd = document.createElement("dd");
  dd.textContent = value;
  if (detail) {
    const small = document.createElement("span");
    small.className = "detail";
    small.textContent = detail;
    dd.append(small);
  }
  box.append(dt, dd);
  return box;
}

const SIDE_WORDS = { L: "left", R: "right", both: "both" };

function capitalize(word) {
  return word ? word[0].toUpperCase() + word.slice(1) : word;
}

function drawSinceLast() {
  const s = sinceStatus;
  if (!s) return;
  const items = [];
  if (s.feed) items.push(sinceItem("Fed", ago(s.feed.at), s.feed.summary));
  // The side to start on next is the other one from the last breast feed that named a
  // side. After "both" there is no other side, so the box just says what was last.
  if (s.breast_side) {
    const last = SIDE_WORDS[s.breast_side.details.side] || s.breast_side.details.side;
    if (s.next_side) {
      items.push(sinceItem("Next side", capitalize(SIDE_WORDS[s.next_side]), `${last} last, ${ago(s.breast_side.at)}`));
    } else {
      items.push(sinceItem("Last side", capitalize(last), ago(s.breast_side.at)));
    }
  }
  if (s.sleep) {
    const since = minutesSince(s.sleep.since);
    if (s.sleep.state === "asleep") items.push(sinceItem("Asleep", span(since), `since ${s.sleep.since_clock}`));
    else if (s.sleep.state === "awake") items.push(sinceItem("Awake", span(since), `since ${s.sleep.since_clock}`));
    else items.push(sinceItem("Sleep", "no wake logged", `asleep at ${s.sleep.since_clock}`));
  }
  if (s.diaper) items.push(sinceItem("Diaper", ago(s.diaper.at), s.diaper.summary));
  if (s.pump) items.push(sinceItem("Pumped", ago(s.pump.at), s.pump.summary));
  for (const med of s.meds) items.push(sinceItem(med.details.name || "Medicine", ago(med.at), med.summary));
  sinceEl.replaceChildren(...items);
  sinceEl.hidden = items.length === 0;
}

setInterval(() => {
  if (document.hidden) return;
  if (Date.now() - sinceFetched > SINCE_REFETCH) refreshSinceLast();
  else drawSinceLast();
}, SINCE_TICK);

// A phone coming back to the page may have slept through several ticks.
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refreshSinceLast();
});

function hideUndo() {
  clearInterval(undoTimer);
  undoTimer = null;
  undoAction = null;
  undoBtn.hidden = true;
}

function showUndo(action) {
  hideUndo();
  undoAction = action;
  let left = UNDO_SECONDS;
  undoBtn.textContent = `Undo (${left})`;
  undoBtn.hidden = false;
  undoTimer = setInterval(() => {
    left -= 1;
    if (left <= 0) hideUndo();
    else undoBtn.textContent = `Undo (${left})`;
  }, 1000);
}

// source tells the server how the text was captured: "speech", "recording" or "typed".
async function sendLog(text, source) {
  text = text.trim();
  if (!text || busy) return;
  busy = true;
  hideUndo();
  setTalk("busy");
  setStatus(`“${text}”`, "heard");
  try {
    const result = await api("/log", { text, source, caregiver: caregiver() || undefined });
    // A sleep log that doesn't pair up (an asleep never ended) is saved, then flagged.
    const flags = (result.warnings || []).join(" ");
    if (result.moved) {
      // The time heard hadn't come yet, so the server moved it back. Say so plainly.
      setStatus(`That time hadn't come yet. Logged as: ${result.summary}${flags ? `. ${flags}` : ""}`, "unsure");
      speak(`Check the time. ${result.summary}. ${flags}`);
    } else if (result.unsure) {
      setStatus(`Not sure I got that: ${result.summary}${flags ? `. ${flags}` : ""}`, "unsure");
      speak(`Not sure I got that. ${result.summary}. ${flags}`);
    } else if (flags) {
      setStatus(`${result.summary}. ${flags}`, "unsure");
      speak(`${result.summary}. ${flags}`);
    } else {
      setStatus(result.summary, "ok");
      speak(result.summary);
    }
    showUndo(() => api("/undo", { batch_id: result.batch_id }));
    textInput.value = "";
    // Who is logging: set once per phone and kept there, so each entry records who made it.
function caregiver() {
  return whoInput.value.trim().replace(/\s+/g, " ").slice(0, 40);
}

async function refreshNames() {
  try {
    const { caregivers } = await api("/caregivers");
    whoNames.replaceChildren(...caregivers.map((name) => Object.assign(document.createElement("option"), { value: name })));
  } catch {}
}

try {
  whoInput.value = localStorage.getItem("caregiver") || "";
} catch {}
whoInput.addEventListener("change", () => {
  whoInput.value = caregiver();
  try {
    localStorage.setItem("caregiver", whoInput.value);
  } catch {}
});

refreshNames();
refreshRecent();
  } catch (err) {
    setStatus(err.message, "error");
  } finally {
    busy = false;
    setTalk(recognition ? "idle" : "unsupported");
  }
}

// One-tap buttons: a diaper or a sleep change, logged as of now, with no model call.
async function quickLog(kind) {
  if (busy || listening) return;
  busy = true;
  hideUndo();
  quickButtons.forEach((button) => (button.disabled = true));
  try {
    const result = await api("/quick", { kind, caregiver: caregiver() || undefined });
    const flags = (result.warnings || []).join(" ");
    const line = flags ? `${result.summary}. ${flags}` : result.summary;
    setStatus(line, flags ? "unsure" : "ok");
    speak(line);
    showUndo(() => api("/undo", { batch_id: result.batch_id }));
    refreshRecent();
  } catch (err) {
    setStatus(err.message, "error");
  } finally {
    busy = false;
    quickButtons.forEach((button) => (button.disabled = false));
  }
}

quickButtons.forEach((button) => button.addEventListener("click", () => quickLog(button.dataset.kind)));

async function deleteEvent(event) {
  if (busy) return;
  try {
    await api(`/events/${event.id}`, null, "DELETE");
    setStatus(`Deleted: ${event.summary}`, "ok");
    showUndo(() => api(`/events/${event.id}/restore`, {}));
    // Who is logging: set once per phone and kept there, so each entry records who made it.
function caregiver() {
  return whoInput.value.trim().replace(/\s+/g, " ").slice(0, 40);
}

async function refreshNames() {
  try {
    const { caregivers } = await api("/caregivers");
    whoNames.replaceChildren(...caregivers.map((name) => Object.assign(document.createElement("option"), { value: name })));
  } catch {}
}

try {
  whoInput.value = localStorage.getItem("caregiver") || "";
} catch {}
whoInput.addEventListener("change", () => {
  whoInput.value = caregiver();
  try {
    localStorage.setItem("caregiver", whoInput.value);
  } catch {}
});

refreshNames();
refreshRecent();
  } catch (err) {
    setStatus(err.message, "error");
    // Who is logging: set once per phone and kept there, so each entry records who made it.
function caregiver() {
  return whoInput.value.trim().replace(/\s+/g, " ").slice(0, 40);
}

async function refreshNames() {
  try {
    const { caregivers } = await api("/caregivers");
    whoNames.replaceChildren(...caregivers.map((name) => Object.assign(document.createElement("option"), { value: name })));
  } catch {}
}

try {
  whoInput.value = localStorage.getItem("caregiver") || "";
} catch {}
whoInput.addEventListener("change", () => {
  whoInput.value = caregiver();
  try {
    localStorage.setItem("caregiver", whoInput.value);
  } catch {}
});

refreshNames();
refreshRecent();
  }
}

undoBtn.addEventListener("click", async () => {
  const action = undoAction;
  if (!action) return;
  hideUndo();
  try {
    await action();
    setStatus("Undone.", "ok");
    speak("Undone");
    // Who is logging: set once per phone and kept there, so each entry records who made it.
function caregiver() {
  return whoInput.value.trim().replace(/\s+/g, " ").slice(0, 40);
}

async function refreshNames() {
  try {
    const { caregivers } = await api("/caregivers");
    whoNames.replaceChildren(...caregivers.map((name) => Object.assign(document.createElement("option"), { value: name })));
  } catch {}
}

try {
  whoInput.value = localStorage.getItem("caregiver") || "";
} catch {}
whoInput.addEventListener("change", () => {
  whoInput.value = caregiver();
  try {
    localStorage.setItem("caregiver", whoInput.value);
  } catch {}
});

refreshNames();
refreshRecent();
  } catch (err) {
    setStatus(err.message, "error");
  }
});

form.addEventListener("submit", (event) => {
  event.preventDefault();
  sendLog(textInput.value, "typed");
});

// ---- speech recognition ----------------------------------------------------

const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
// "recognition" says whether this browser supports speech at all. "session" is
// the one in progress. A fresh session is made for every tap, because some
// browsers refuse to start the same one twice.
let recognition = SpeechRecognition ? true : null;
let session = null;
let startTimer = null;
let stopTimer = null;

const MIC_ERRORS = {
  "not-allowed": "Microphone is blocked. Allow it in the browser's site settings, then reload.",
  "service-not-allowed": "Microphone is blocked. Allow it in the browser's site settings, then reload.",
  "audio-capture": "Couldn't use the microphone. Check nothing else is using it, or type below.",
  "no-speech": "Didn't hear anything. Tap and try again.",
  network: "Speech recognition needs an internet connection. Type below instead.",
};

// With ?debug=1 on the address, each microphone step is listed on the page, so a
// phone problem can be read off the screen.
const debugEl = document.getElementById("debug");
const DEBUG = new URLSearchParams(location.search).has("debug");
const debugStarted = Date.now();
if (DEBUG) {
  debugEl.hidden = false;
  debugEl.textContent = `page ${APP_VERSION}`;
  setTimeout(() => trace(USE_RECORDER ? "microphone: record and upload" : "microphone: browser speech recognition"), 0);
}
function trace(step) {
  if (!DEBUG) return;
  debugEl.textContent += `\n${((Date.now() - debugStarted) / 1000).toFixed(1)}s ${step}`;
}

function endSession(message, alreadyEnded = false) {
  clearTimeout(startTimer);
  clearTimeout(stopTimer);
  if (session) {
    // Detach first so a late event from the old session can't touch the page.
    session.onstart = session.onresult = session.onerror = session.onend = null;
    session.onaudiostart = session.onspeechstart = null;
    // Only cancel a session that is still running. Cancelling one that has
    // already finished can leave the next one deaf on iPhones.
    if (!alreadyEnded) {
      trace("abort");
      try {
        session.abort();
      } catch {}
    }
    session = null;
  }
  listening = false;
  if (!busy) setTalk("idle");
  if (message) setStatus(message, "error");
}

function startSession() {
  const current = new SpeechRecognition();
  current.lang = "en-US";
  current.interimResults = true;
  current.continuous = false;
  session = current;

  let finalText = "";
  let failed = false;

  current.onaudiostart = () => trace("microphone open");
  current.onspeechstart = () => trace("speech detected");

  current.onstart = () => {
    trace("started");
    clearTimeout(startTimer);
    listening = true;
    setTalk("listening");
    setStatus("");
  };

  current.onresult = (event) => {
    let heard = "";
    for (const result of event.results) heard += result[0].transcript;
    finalText = heard;
    trace(`heard ${heard.length} characters`);
    setStatus(`“${heard}”`, "heard");
  };

  current.onerror = (event) => {
    trace(`error: ${event.error}`);
    if (event.error === "aborted") return;
    failed = true;
    setStatus(MIC_ERRORS[event.error] || `The microphone had a problem (${event.error}). Type below instead.`, "error");
  };

  current.onend = () => {
    trace("ended");
    endSession(null, true);
    if (!failed && finalText.trim()) sendLog(finalText, "speech");
    else if (!failed) setStatus("Didn't hear anything. Tap and try again.", "error");
  };

  try {
    trace("start requested");
    current.start();
  } catch (err) {
    trace(`start threw ${err.name}`);
    endSession(`The microphone didn't start (${err.name}). Tap to try again.`);
    return;
  }
  // If the browser never reports that it started, don't leave the button stuck.
  startTimer = setTimeout(() => {
    if (session === current && !listening) {
      endSession("The microphone didn't start. Tap to try again, or turn off “Read back aloud”.");
    }
  }, 4000);
}

// ---- recording and uploading ---------------------------------------------
//
// iPhones only manage one speech-recognition session per page load, so there
// the page records the audio itself and the server turns it into text. The
// address can force either way for testing: ?mic=record or ?mic=browser.

const CAN_RECORD = Boolean(navigator.mediaDevices?.getUserMedia && window.MediaRecorder);
const MIC_CHOICE = new URLSearchParams(location.search).get("mic");
const USE_RECORDER =
  CAN_RECORD && (MIC_CHOICE === "record" || (MIC_CHOICE !== "browser" && (IS_IOS || !SpeechRecognition)));
if (USE_RECORDER) recognition = true;

const MAX_RECORDING_MS = 30000; // nobody's log is longer than this
const NO_SPEECH_MS = 8000; // give up if nothing is said for this long
const QUIET_MS = 1600; // a pause this long after speech means "done"

let audioContext = null;
let recording = null; // the recording in progress, if any
let starting = false;

const GET_MIC_ERRORS = {
  NotAllowedError: "Microphone is blocked. Allow it in the browser's site settings, then reload.",
  NotFoundError: "No microphone found. Type below instead.",
  NotReadableError: "Couldn't use the microphone. Check nothing else is using it, or type below.",
};

async function startRecording() {
  starting = true;
  trace("recording requested");
  // The sound meter has to be created during the tap itself or iPhones keep it switched off.
  try {
    audioContext ||= new (window.AudioContext || window.webkitAudioContext)();
    audioContext.resume();
  } catch {
    audioContext = null;
  }

  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (err) {
    starting = false;
    trace(`microphone refused: ${err.name}`);
    setStatus(GET_MIC_ERRORS[err.name] || `The microphone didn't start (${err.name}). Type below instead.`, "error");
    return;
  }

  const type = ["audio/mp4", "audio/webm"].find((t) => MediaRecorder.isTypeSupported(t));
  const current = { stream, chunks: [], discard: null, timers: [], meter: null };
  try {
    current.recorder = new MediaRecorder(stream, type ? { mimeType: type } : undefined);
  } catch (err) {
    starting = false;
    stream.getTracks().forEach((track) => track.stop());
    trace(`recorder failed: ${err.name}`);
    setStatus(`Recording didn't start (${err.name}). Type below instead.`, "error");
    return;
  }
  current.recorder.ondataavailable = (event) => {
    if (event.data.size) current.chunks.push(event.data);
  };
  current.recorder.onstop = () => finishRecording(current);
  current.recorder.start();
  recording = current;
  starting = false;
  listening = true;
  setTalk("listening");
  setStatus("");
  trace(`recording as ${current.recorder.mimeType || "default type"}`);

  current.timers.push(setTimeout(() => stopRecording("time limit"), MAX_RECORDING_MS));
  watchForSilence(current);
}

// Stop by itself once the speaker pauses, so a log takes one tap, not two.
function watchForSilence(current) {
  if (!audioContext || audioContext.state !== "running") {
    trace("no sound meter; tap again to stop");
    return;
  }
  let source, analyser;
  try {
    source = audioContext.createMediaStreamSource(current.stream);
    analyser = audioContext.createAnalyser();
    analyser.fftSize = 1024;
    source.connect(analyser);
  } catch {
    trace("no sound meter; tap again to stop");
    return;
  }
  const samples = new Uint8Array(analyser.fftSize);
  const began = Date.now();
  let floor = null; // how loud the room is with nobody talking
  let spokeAt = null;
  let quietSince = null;
  let peak = 0;

  current.meter = setInterval(() => {
    analyser.getByteTimeDomainData(samples);
    let sum = 0;
    for (const sample of samples) sum += ((sample - 128) / 128) ** 2;
    const level = Math.sqrt(sum / samples.length);
    const now = Date.now();
    peak = Math.max(peak, level);

    if (now - began < 300) {
      floor = floor === null ? level : Math.max(floor, level);
      return;
    }
    const loud = Math.max(0.02, (floor || 0) * 3);
    if (level > loud) {
      if (spokeAt === null) trace(`speech detected (level ${level.toFixed(3)})`);
      spokeAt = now;
      quietSince = null;
    } else if (spokeAt !== null) {
      quietSince ??= now;
      if (now - quietSince > QUIET_MS) stopRecording("pause");
    } else if (now - began > NO_SPEECH_MS) {
      trace(`nothing heard (peak ${peak.toFixed(3)})`);
      current.discard = "Didn't hear anything. Tap and try again.";
      stopRecording("silence");
    }
  }, 100);
  current.source = source;
}

function stopRecording(why) {
  const current = recording;
  if (!current || current.recorder.state === "inactive") return;
  trace(`stopping (${why})`);
  try {
    current.recorder.stop();
  } catch {
    finishRecording(current);
  }
}

async function finishRecording(current) {
  if (recording !== current) return;
  recording = null;
  listening = false;
  current.timers.forEach(clearTimeout);
  clearInterval(current.meter);
  try {
    current.source?.disconnect();
  } catch {}
  // Release the microphone, so the phone's "recording" indicator goes away.
  current.stream.getTracks().forEach((track) => track.stop());

  const audio = new Blob(current.chunks, { type: current.recorder.mimeType || current.chunks[0]?.type || "" });
  trace(`recorded ${Math.round(audio.size / 1024)} KB`);
  if (current.discard || !audio.size) {
    setTalk("idle");
    setStatus(current.discard || "Didn't hear anything. Tap and try again.", "error");
    return;
  }

  busy = true;
  setTalk("busy");
  setStatus("Listening back…", "heard");
  let text = "";
  try {
    ({ text } = await api("/transcribe", audio));
    trace(`transcribed ${text.length} characters`);
  } catch (err) {
    trace("transcription failed");
    setStatus(err.message, "error");
  } finally {
    busy = false;
    setTalk("idle");
  }
  if (text) sendLog(text, "recording");
}

if (recognition) {
  setTalk("idle");
} else {
  setTalk("unsupported");
  setStatus("This browser can't use the microphone here. Use Chrome, or type below.", "error");
}

function toggleListening() {
  trace(`tap (busy ${busy}, listening ${listening}, read-back ${speakBox.checked})`);
  if (!recognition || busy) return;

  if (USE_RECORDER) {
    if (starting) return;
    if (recording) return stopRecording("tap");
    window.speechSynthesis?.cancel();
    startRecording();
    return;
  }

  if (listening && session) {
    // Ask it to finish; if the browser doesn't respond, force the button free.
    const current = session;
    try {
      current.stop();
    } catch {}
    clearTimeout(stopTimer);
    stopTimer = setTimeout(() => {
      if (session === current) endSession("Didn't hear anything. Tap and try again.");
    }, 2500);
    return;
  }

  if (session) endSession(); // a session that never started; clear it and begin again

  // The read-back voice and the microphone can't share the audio on some
  // devices, so silence the voice and give it a moment to let go.
  const synth = window.speechSynthesis;
  const wasSpeaking = synth && (synth.speaking || synth.pending);
  synth?.cancel();
  // iPhones only allow the microphone to start directly from the tap itself,
  // so there the start can't be delayed.
  if (wasSpeaking && !IS_IOS) setTimeout(startSession, 300);
  else startSession();
}

talk.addEventListener("click", toggleListening);

// Space bar anywhere outside the text box also toggles the microphone.
document.addEventListener("keydown", (event) => {
  if (event.code !== "Space" || event.repeat) return;
  if (["INPUT", "BUTTON", "A"].includes(document.activeElement?.tagName)) return;
  event.preventDefault();
  toggleListening();
});

// ---- startup --------------------------------------------------------------

// The "other dates" summary form starts on the last 14 days, in this phone's own dates.
function isoDay(d) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}
const rangeForm = document.querySelector("#range form");
if (rangeForm) {
  const today = new Date();
  rangeForm.end.value = isoDay(today);
  rangeForm.start.value = isoDay(new Date(today.getFullYear(), today.getMonth(), today.getDate() - 13));
  rangeForm.addEventListener("submit", (event) => {
    if (rangeForm.end.value < rangeForm.start.value) {
      event.preventDefault();
      setStatus("The end date is before the start date.", "error");
    }
  });
}

// Read-back is on by default, except on iPhones and iPads, where the voice
// stops the microphone from working again after the first log.
speakBox.checked = !IS_IOS;
try {
  const saved = localStorage.getItem("speak");
  if (saved) speakBox.checked = saved === "on";
} catch {}
speakBox.addEventListener("change", () => {
  try {
    localStorage.setItem("speak", speakBox.checked ? "on" : "off");
  } catch {}
});

// Who is logging: set once per phone and kept there, so each entry records who made it.
function caregiver() {
  return whoInput.value.trim().replace(/\s+/g, " ").slice(0, 40);
}

async function refreshNames() {
  try {
    const { caregivers } = await api("/caregivers");
    whoNames.replaceChildren(...caregivers.map((name) => Object.assign(document.createElement("option"), { value: name })));
  } catch {}
}

try {
  whoInput.value = localStorage.getItem("caregiver") || "";
} catch {}
whoInput.addEventListener("change", () => {
  whoInput.value = caregiver();
  try {
    localStorage.setItem("caregiver", whoInput.value);
  } catch {}
});

refreshNames();
refreshRecent();
