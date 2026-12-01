// Voice Logger front end. Plain JavaScript, no build step.

const talk = document.getElementById("talk");
const statusEl = document.getElementById("status");
const undoBtn = document.getElementById("undo");
const form = document.getElementById("typed");
const textInput = document.getElementById("text");
const recentList = document.getElementById("recent");
const emptyEl = document.getElementById("empty");
const speakBox = document.getElementById("speak");

const UNDO_SECONDS = 10;
const APP_VERSION = "2026-11-30a"; // shown in debug mode, to tell which copy a phone has loaded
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
  const options = body
    ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }
    : { method: method || "GET" };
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
  try {
    const { events } = await api("/events?limit=8");
    recentList.replaceChildren(
      ...events.map((e) => {
        const li = document.createElement("li");
        const what = document.createElement("span");
        what.className = "what";
        what.textContent = e.summary;
        li.append(what);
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

async function sendLog(text) {
  text = text.trim();
  if (!text || busy) return;
  busy = true;
  hideUndo();
  setTalk("busy");
  setStatus(`“${text}”`, "heard");
  try {
    const result = await api("/log", { text });
    if (result.unsure) {
      setStatus(`Not sure I got that: ${result.summary}`, "unsure");
      speak(`Not sure I got that. ${result.summary}`);
    } else {
      setStatus(result.summary, "ok");
      speak(result.summary);
    }
    showUndo(() => api("/undo", { batch_id: result.batch_id }));
    textInput.value = "";
    refreshRecent();
  } catch (err) {
    setStatus(err.message, "error");
  } finally {
    busy = false;
    setTalk(recognition ? "idle" : "unsupported");
  }
}

async function deleteEvent(event) {
  if (busy) return;
  try {
    await api(`/events/${event.id}`, null, "DELETE");
    setStatus(`Deleted: ${event.summary}`, "ok");
    showUndo(() => api(`/events/${event.id}/restore`, {}));
    refreshRecent();
  } catch (err) {
    setStatus(err.message, "error");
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
    refreshRecent();
  } catch (err) {
    setStatus(err.message, "error");
  }
});

form.addEventListener("submit", (event) => {
  event.preventDefault();
  sendLog(textInput.value);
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
    if (!failed && finalText.trim()) sendLog(finalText);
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

if (recognition) {
  setTalk("idle");
} else {
  setTalk("unsupported");
  setStatus("This browser can't do speech recognition. Use Chrome, or type below.", "error");
}

function toggleListening() {
  trace(`tap (busy ${busy}, listening ${listening}, read-back ${speakBox.checked})`);
  if (!recognition || busy) return;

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

refreshRecent();
