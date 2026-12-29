"""The shortcuts that keep the app light must never show old data. Synthetic data only."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend import asr, pipeline, semantic, store  # noqa: E402


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SESDEFTERI_HOME", str(tmp_path))
    restart()
    return tmp_path


def restart():
    """What is left after closing and opening the app: only the files."""
    store._summaries.clear()
    store._texts.clear()
    store._cache_home = None


def make_job(name, text):
    jid = store.create_job(name)
    seg = {"id": 0, "speaker": 0, "start": 0, "end": 2, "text_original": text, "text_edited": text, "words": []}
    store.update_job(jid, status="done", speakers={"0": "Ayşe"}, segments=[seg])
    return jid


def count_reads(monkeypatch):
    reads, original = [], Path.read_text

    def read_text(self, *a, **k):
        if self.name == "transcript.json":
            reads.append(self.parent.name)
        return original(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", read_text)
    return reads


def test_restart_reads_only_changed_recordings(monkeypatch):
    a, b = make_job("a.wav", "bütçe"), make_job("b.wav", "takvim")
    before = store.list_jobs()
    store.set_star(b, True)
    restart()
    reads = count_reads(monkeypatch)
    after = {j["id"]: j for j in store.list_jobs()}
    assert reads == [b]
    assert after[b]["starred"] is True
    assert after[a] == next(j for j in before if j["id"] == a)


@pytest.mark.parametrize("content", ["", "{", "[]", '{"version": 1, "jobs": {"x": 5}}', '{"version": 0, "jobs": {}}'])
def test_broken_list_cache_is_rebuilt(home, content):
    jid = make_job("a.wav", "bütçe")
    (home / "list_cache.json").write_text(content, "utf-8")
    restart()
    assert [j["id"] for j in store.list_jobs()] == [jid]
    assert json.loads((home / "list_cache.json").read_text("utf-8"))["jobs"].keys() == {jid}


def test_repeated_search_reads_nothing_but_follows_changes(monkeypatch):
    a, b = make_job("a.wav", "Bütçe toplantısı"), make_job("b.wav", "takvim")
    first = store.list_jobs("bütçe")
    reads = count_reads(monkeypatch)
    assert store.list_jobs("bütçe") == first and [j["id"] for j in first] == [a]
    assert first[0]["matches"][0]["speaker"] == "Ayşe" and first[0]["count"] == 1
    assert reads == []
    store.save_edits(b, {0: "bütçe takvimi"})
    assert {j["id"] for j in store.list_jobs("bütçe")} == {a, b}
    store.rename_job(a, "plan")
    assert [j["id"] for j in store.list_jobs("plan")] == [a]
    store.delete_job(a)
    assert [j["id"] for j in store.list_jobs("bütçe")] == [b]
    assert "matches" not in store.list_jobs()[0]  # a search leaves nothing behind in the plain list


def test_interrupted_analysis_is_still_found_at_start():
    jid = make_job("a.wav", "bütçe")
    store.update_job(jid, analysis={"state": "running", "kind": "summary"})
    store.list_jobs()
    restart()
    store.mark_interrupted()
    assert store.read_transcript(jid)["analysis"] == {"state": "cancelled", "kind": "summary"}


def test_idle_speech_model_is_dropped_but_not_during_work(monkeypatch):
    monkeypatch.setattr(asr, "_engine", object())
    monkeypatch.setitem(pipeline._current, "id", "job")
    asr._release_idle()
    assert asr._engine is not None
    monkeypatch.setitem(pipeline._current, "id", None)
    asr._release_idle()
    assert asr._engine is None
    asr._idle.cancel()


def test_search_model_is_loaded_only_for_new_text_and_dropped_when_idle(monkeypatch):
    jid = make_job("a.wav", "")
    monkeypatch.setattr(semantic, "get_embedder", lambda: pytest.fail("nothing to embed"))
    semantic.index_job(jid)
    model = semantic.Embedder.__new__(semantic.Embedder)
    monkeypatch.setattr(semantic, "_embedder", model)
    now = semantic.time.monotonic()
    monkeypatch.setattr(semantic, "_embedder_used", now)
    assert semantic.release_idle_embedder() is False
    monkeypatch.setattr(semantic, "_embedder_used", now - semantic.EMBEDDER_IDLE - 1)
    assert semantic.release_idle_embedder() is True and semantic._embedder is None
