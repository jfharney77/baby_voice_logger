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
    response = await fetch(path, options);
  } catch {
    throw new Error("Can't reach the logger. Is it still running?");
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

// ---- speech recognition (desktop Chrome) ---------------------------------

const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
let recognition = null;

const MIC_ERRORS = {
  "not-allowed": "Microphone is blocked. Click the lock icon in the address bar and allow it.",
  "service-not-allowed": "Microphone is blocked. Click the lock icon in the address bar and allow it.",
  "audio-capture": "No microphone found. Plug one in or type below.",
  "no-speech": "Didn't hear anything. Tap and try again.",
  network: "Speech recognition needs an internet connection. Type below instead.",
};

if (SpeechRecognition) {
  recognition = new SpeechRecognition();
  recognition.lang = "en-US";
  recognition.interimResults = true;
  recognition.continuous = false;

  let finalText = "";
  let failed = false;

  recognition.onstart = () => {
    listening = true;
    finalText = "";
    failed = false;
    setTalk("listening");
    setStatus("");
  };

  recognition.onresult = (event) => {
    let heard = "";
    for (const result of event.results) heard += result[0].transcript;
    finalText = heard;
    setStatus(`“${heard}”`, "heard");
  };

  recognition.onerror = (event) => {
    if (event.error === "aborted") return;
    failed = true;
    setStatus(MIC_ERRORS[event.error] || "The microphone had a problem. Type below instead.", "error");
  };

  recognition.onend = () => {
    listening = false;
    setTalk("idle");
    if (!failed && finalText.trim()) sendLog(finalText);
    else if (!failed) setStatus("Didn't hear anything. Tap and try again.", "error");
  };

  setTalk("idle");
} else {
  setTalk("unsupported");
  setStatus("This browser can't do speech recognition. Use Chrome, or type below.", "error");
}

function toggleListening() {
  if (!recognition || busy) return;
  if (listening) {
    recognition.stop();
  } else {
    window.speechSynthesis?.cancel();
    try {
      recognition.start();
    } catch {
      // start() throws if a session is already starting; ignore.
    }
  }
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

try {
  speakBox.checked = localStorage.getItem("speak") !== "off";
} catch {}
speakBox.addEventListener("change", () => {
  try {
    localStorage.setItem("speak", speakBox.checked ? "on" : "off");
  } catch {}
});

refreshRecent();
