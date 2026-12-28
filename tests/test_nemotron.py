"""Speaker separation with Nemotron: the parts around the model, and the model itself when it is downloaded."""
import sys
import threading
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from backend import diarize, nemotron_diar as nd  # noqa: E402
from backend.merge import Turn, Word  # noqa: E402


def _probs(seconds, spans, speakers=nd.SPEAKERS):
    p = np.zeros((int(seconds * 100), speakers), np.float32)
    for a, b, s in spans:
        p[int(a * 100):int(b * 100), s] = 0.9
    return p


def test_spectrogram_in_pieces_is_the_same_as_in_one():
    x = np.random.default_rng(0).normal(0, 0.1, 16000 * 3 + 77).astype(np.float32)
    whole = nd.log_mel(x, 0, 300)
    assert whole.shape == (300, nd.MELS)
    pieces = np.concatenate([nd.log_mel(x, a, a + 100) for a in (0, 100, 200)])
    assert np.allclose(whole, pieces, atol=1e-3)


def test_turns_bridge_short_pauses_drop_noise_and_overlap():
    p = _probs(10, [(0, 2, 0), (2.3, 4, 0), (3, 5, 1), (7, 7.1, 1), (8, 9, 0)])
    assert [(round(t.start, 2), round(t.end, 2), t.speaker) for t in nd.to_turns(p)] == [(0, 4, 0), (3, 5, 1), (8, 9, 0)]


def test_words_go_to_the_likeliest_speaker_and_close_calls_are_marked():
    p = _probs(10, [(0, 2, 0), (2, 4, 1), (4, 5, 0), (5, 6, 1)], 2)
    p[500:600, 0] = 0.85  # both talk at once
    turns = nd.Turns([Turn(0, 2, 0), Turn(2, 4, 1), Turn(4, 6, 0), Turn(5, 6, 1)], p)
    words = [Word(0.5, 1, " a"), Word(2.2, 2.6, " b"), Word(4.2, 4.6, " c"), Word(5.2, 5.6, " d"), Word(12, 12.5, " e")]
    spk, sure = nd.speakers_of_words(words[:4], turns)
    assert spk == [0, 1, 0, 1]
    assert min(sure[:3]) > 0 > sure[3]
    assert nd.speakers_of_words(words[4:], turns)[1] == [1.0]  # past the end of the recording: the nearest turn, no mark


def test_voice_memory_stays_small_and_keeps_every_voice():
    rng = np.random.default_rng(1)
    m, silence = nd.VoiceMemory(), np.zeros(nd.DIM, np.float32)
    for step in range(6):
        chunk = rng.normal(size=(nd.CHUNK, nd.DIM)).astype(np.float32)
        judged = np.zeros((len(m.frames()) + nd.CHUNK, nd.SPEAKERS), np.float32)
        judged[:, 0 if step else 1] = 0.95  # speaker 1 talks only in the first chunk
        m.update(chunk, judged, silence)
        assert len(m.cache) <= nd.CACHE and len(m.fifo) <= nd.FIFO
    assert (m.probs[:, 1] > 0.5).sum() >= 10


def _turns(n, seconds=20.0):
    return [Turn(i * seconds, (i + 1) * seconds, i) for i in range(n)]


def test_a_group_bigger_than_nemotron_knows_uses_voice_prints(monkeypatch):
    monkeypatch.setattr(nd, "available", lambda: True)
    monkeypatch.setattr(diarize, "models_available", lambda: True)
    found, crowd = {"n": 8}, {"n": 12, "calls": 0}

    def by_prints(*a):
        crowd["calls"] += 1
        return _turns(crowd["n"])

    monkeypatch.setattr(nd, "separate", lambda *a: nd.Turns(_turns(found["n"]), np.zeros((1, 8))))
    monkeypatch.setattr(diarize, "_by_voice_prints", by_prints)
    run = lambda: diarize.diarize(np.zeros(16000, np.float32), lambda p: None)  # noqa: E731
    assert len(run()) == 12
    crowd["n"] = 6  # nothing gained: Nemotron's answer stays
    assert isinstance(run(), nd.Turns)
    # seven people and a cough fill the 8 places: the eighth person was written over somebody else
    crowd["n"] = 8
    monkeypatch.setattr(nd, "separate", lambda *a: nd.Turns(_turns(7) + [Turn(200, 204, 7)], np.zeros((1, 8))))
    assert len(run()) == 8 and not isinstance(run(), nd.Turns)
    monkeypatch.setattr(nd, "separate", lambda *a: nd.Turns(_turns(found["n"]), np.zeros((1, 8))))
    found["n"], crowd["calls"] = 5, 0
    assert len(run()) == 5 and crowd["calls"] == 0
    monkeypatch.setattr(nd, "available", lambda: False)  # model missing
    run()
    assert crowd["calls"] == 1


@pytest.mark.skipif(not nd.available(), reason="model not downloaded (fetch_models.py)")
def test_model_on_the_sample_recording():
    from backend import audio

    samples, _ = audio.decode(Path(__file__).resolve().parent.parent / "assets" / "speedtest.wav")
    seen = []
    turns = nd.separate(samples, seen.append)
    assert turns and {t.speaker for t in turns} == set(range(turns.probs.shape[1])) and seen[-1] == 1.0
    assert nd.separate(samples[:100], lambda p: None) == []
    stop = threading.Event()
    stop.set()
    with pytest.raises(diarize.Cancelled):
        nd.separate(samples, lambda p: None, stop)
