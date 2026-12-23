"""Offline tests for the household's own words in the speech-to-text prompt. Names are made up."""

from types import SimpleNamespace
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from api import db
from api.config import Settings
from api.main import create_app
from api.schema import ExtractedEvent
from api.transcribe import HINT, MAX_WORDS, hint, household_words, transcribe

TZ = ZoneInfo("America/New_York")
AUDIO = b"\x00" * 5000


class FakeClient:
    """Stands in for the OpenAI SDK; remembers the prompt and returns `reply`."""

    def __init__(self, reply="fed four ounces"):
        self.reply, self.prompt = reply, None
        self.audio = SimpleNamespace(transcriptions=SimpleNamespace(create=self.create))

    def create(self, *, prompt, **_):
        self.prompt = prompt
        return SimpleNamespace(text=self.reply)


def test_hint_lists_the_households_words():
    assert hint() == HINT
    assert hint(["Juniper", " gripe   water "]) == f"{HINT} Names: Juniper, gripe water."
    assert household_words(["Juniper", "TYLENOL"], ["juniper", "Tylenol", "", "Vitamin D"]) == [
        "Juniper", "TYLENOL", "Vitamin D"]
    assert len(household_words([f"word{i}" for i in range(50)])) == MAX_WORDS
    assert household_words(["x" * 100]) == ["x" * 40]


def test_transcribe_sends_the_words_and_drops_an_echo():
    client = FakeClient()
    assert transcribe(AUDIO, "audio/mp4", provider="openai", words=["Juniper"], client=client) == "fed four ounces"
    assert client.prompt.endswith("Names: Juniper.")
    # On silence the model can echo its prompt; that is not something said.
    for echo in (f"{HINT} Names: Juniper.", "Names: Juniper", HINT):
        assert transcribe(AUDIO, "audio/mp4", provider="openai", words=["Juniper"], client=FakeClient(echo)) == ""


def test_recordings_listen_for_configured_and_logged_names(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    settings = Settings(host="127.0.0.1", port=8000, db_path=tmp_path / "events.db", app_token="", tz=TZ,
                        provider="openrouter", model="test", effort="low", transcribe_words=("Juniper", "Tylenol"))
    db.init(settings.db_path)

    def med(name, at, batch):
        e = ExtractedEvent(type="med", at=at, confidence=1, med_name=name, dose_text="1 ml")
        return db.insert_batch(settings.db_path, batch, [e], name, TZ)[0]

    med("tylenol", "2026-11-20T02:00:00-05:00", "a")
    med("Gripe water", "2026-11-22T02:00:00-05:00", "b")
    gone = med("Mylicon", "2026-11-23T02:00:00-05:00", "c")
    db.set_deleted(settings.db_path, gone["id"], True)  # a deleted entry teaches nothing
    assert db.medicine_names(settings.db_path) == ["Gripe water", "tylenol"]

    seen = {}

    def fake_transcriber(audio, content_type, *, provider, words=()):
        seen["words"] = words
        return "gave gripe water"

    client = TestClient(create_app(settings, transcriber=fake_transcriber))
    assert client.post("/transcribe", content=AUDIO, headers={"Content-Type": "audio/mp4"}).status_code == 200
    # Configured words come first; a logged medicine that repeats one (any case) is not added twice.
    assert seen["words"] == ["Juniper", "Tylenol", "Gripe water"]


def test_transcribe_words_setting(monkeypatch):
    from api.config import load_settings

    monkeypatch.setenv("TRANSCRIBE_WORDS", " Juniper ,, Vitamin D ,")
    assert load_settings().transcribe_words == ("Juniper", "Vitamin D")
    monkeypatch.delenv("TRANSCRIBE_WORDS")
    assert load_settings().transcribe_words == ()
