"""Who speaks when, with NVIDIA Nemotron 3 Diarization (ONNX, offline, CPU).

The model hears about 30 s at a time. What it learned about the voices so far travels with it in a "speaker cache"
(the most telling moments of every speaker) and a short queue of the latest frames, so a person keeps one number from
the first minute to the last. It knows up to 8 speakers, numbered in the order they first speak.

The chunking and the cache follow the reference implementation in Hugging Face Transformers
(models/nemotron3_diarization, "offline" settings), rewritten with numpy so the app does not need PyTorch.
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Callable

import numpy as np

from .merge import Turn, Word, assign_speakers

MODEL = "nemotron-3-diarization/model_quantized.onnx"  # weights are next to it, in model_quantized.onnx_data
SPEAKERS = 8

SR = 16000
HOP, WIN, N_FFT, MELS = 160, 400, 512, 128
SUB = 8                 # spectrogram frames (10 ms) per encoder frame (80 ms)
DIM = 512               # size of one encoder frame

# all in encoder frames of 80 ms: NVIDIA's recommended settings for finished recordings
CHUNK, LOOKAHEAD = 340, 40
FIFO, UPDATE = 40, 300
CACHE = 264

SILENCE_SLOTS = 1       # cache places per speaker kept for silence
SCORE_FLOOR = 0.25
LATEST_BOOST = 0.05
_BUDGET = CACHE // SPEAKERS - SILENCE_SLOTS
MIN_POSITIVE, STRONG, WEAK = int(_BUDGET * 0.5), int(_BUDGET * 0.75), int(_BUDGET * 1.5)

ACTIVE = 0.5            # probability above which somebody is speaking
MIN_GAP = 0.5           # a shorter pause does not end a turn ...
MIN_TURN = 0.3          # ... and a shorter sound is not one
HEARD = 0.1             # below this nobody was heard during a word: it goes to the nearest turn
DOUBT = 0.1             # a remark whose two likeliest speakers are closer than this is marked for checking


class Turns(list):
    """The turns, together with the probabilities they were made from (`probs`: one row per 10 ms, one column per speaker)."""

    def __init__(self, turns, probs: np.ndarray):
        super().__init__(turns)
        self.probs = probs


def model_path() -> Path:
    from . import diarize

    return diarize.models_dir() / MODEL


def available() -> bool:
    p = model_path()
    return p.exists() and p.with_name(p.name + "_data").exists()


# ---------------------------------------------------------------- spectrogram
def _mel_filters() -> np.ndarray:
    """Slaney mel filter bank, shape (257, 128)."""
    step, knee, log_step = 200.0 / 3, 1000.0, math.log(6.4) / 27

    def to_mel(f):
        return f / step if f < knee else knee / step + math.log(f / knee) / log_step

    m = np.linspace(0.0, to_mel(SR / 2), MELS + 2)
    hz = np.where(m < knee / step, m * step, knee * np.exp(log_step * (m - knee / step)))
    freqs = np.linspace(0, SR / 2, N_FFT // 2 + 1)[:, None]
    up = (freqs - hz[:-2]) / (hz[1:-1] - hz[:-2])
    down = (hz[2:] - freqs) / (hz[2:] - hz[1:-1])
    return (np.maximum(0, np.minimum(up, down)) * (2.0 / (hz[2:] - hz[:-2]))).astype(np.float32)


_FILTERS = _mel_filters()
_WINDOW = np.hanning(WIN).astype(np.float32)


def log_mel(samples: np.ndarray, first: int, last: int) -> np.ndarray:
    """Spectrogram frames first..last (exclusive) of the recording, shape (frames, 128). Only the audio
    these frames need is touched, so an hours-long recording takes no extra memory."""
    a = first * HOP - WIN // 2
    b = (last - 1) * HOP + WIN // 2
    lo, hi = max(a - 1, 0), min(b, len(samples))
    x = np.asarray(samples[lo:hi], dtype=np.float32)
    y = x.copy()
    y[1:] -= 0.97 * x[:-1]  # pre-emphasis
    if a > 0:
        y = y[1:]
    y = np.pad(y, (max(-a, 0), max(b - len(samples), 0)))
    frames = np.lib.stride_tricks.sliding_window_view(y, WIN)[::HOP] * _WINDOW
    power = np.abs(np.fft.rfft(frames, N_FFT)) ** 2
    return np.log(power.astype(np.float32) @ _FILTERS + 2.0 ** -24)


# ---------------------------------------------------------------- memory of the voices
def _boost(scores: np.ndarray, n: int, amount: float) -> None:
    top = np.argpartition(-scores, n - 1, axis=0)[:n]
    np.put_along_axis(scores, top, np.take_along_axis(scores, top, 0) + amount, 0)


def compress(embeds: np.ndarray, probs: np.ndarray, silence: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Keep the CACHE most telling frames: those where one speaker is heard clearly and alone, shared fairly
    between the speakers. They end up grouped by speaker, in time order within each."""
    n = len(probs)
    log_p = np.log(np.maximum(probs, SCORE_FLOOR))
    log_q = np.log(np.maximum(1.0 - probs, SCORE_FLOOR))
    scores = log_p - log_q + log_q.sum(1, keepdims=True) - math.log(0.5)
    speech = probs > 0.5
    scores[~speech] = -np.inf
    positive = scores > 0
    scores[~positive & speech & (positive.sum(0) >= MIN_POSITIVE)] = -np.inf
    scores[CACHE:] += LATEST_BOOST
    _boost(scores, STRONG, 2 * math.log(2))
    _boost(scores, WEAK, math.log(2))
    scores = np.concatenate([scores, np.full((SILENCE_SLOTS, SPEAKERS), np.inf, scores.dtype)])
    flat = scores.T.reshape(-1)
    top = np.argpartition(-flat, CACHE - 1)[:CACHE]
    rows = len(scores)
    top = np.sort(np.where(np.isneginf(flat[top]), rows * SPEAKERS, top))
    frame = np.where(top == rows * SPEAKERS, n, np.minimum(top % rows, n))  # n = the silence frame
    return np.concatenate([embeds, silence[None]])[frame], np.concatenate([probs, np.zeros((1, SPEAKERS), probs.dtype)])[frame]


class VoiceMemory:
    def __init__(self):
        self.cache = np.zeros((0, DIM), np.float32)
        self.probs = np.zeros((0, SPEAKERS), np.float32)
        self.fifo = np.zeros((0, DIM), np.float32)
        self.compressed = False

    def frames(self) -> np.ndarray:
        return np.concatenate([self.cache, self.fifo])

    def update(self, chunk: np.ndarray, probs: np.ndarray, silence: np.ndarray) -> None:
        """chunk: the new encoder frames (without look-ahead). probs: speaker probabilities of the cached frames
        followed by those of the chunk, as the model just judged them."""
        n = len(self.cache)
        fifo = np.concatenate([self.fifo, chunk])
        if len(fifo) > FIFO:
            pop = min(max(UPDATE, len(fifo) - FIFO), len(fifo))
            known = self.probs if self.compressed else probs[:n]
            self.cache = np.concatenate([self.cache, fifo[:pop]])
            self.probs = np.concatenate([known, probs[n:n + pop]])
            fifo = fifo[pop:]
            if len(self.cache) > CACHE:
                self.cache, self.probs = compress(self.cache, self.probs, silence)
                self.compressed = True
        self.fifo = fifo


# ---------------------------------------------------------------- running the model
def _session(threads: int):
    import onnxruntime as ort

    o = ort.SessionOptions()
    o.intra_op_num_threads = threads
    o.log_severity_level = 3
    return ort.InferenceSession(str(model_path()), o, providers=["CPUExecutionProvider"])


def probabilities(samples: np.ndarray, session, progress: Callable[[float], None] = lambda p: None,
                  cancel=None) -> np.ndarray:
    """How likely each of the 8 speakers is talking, for every 10 ms. Shape (frames, 8)."""
    total = len(samples) // HOP
    if total == 0:
        return np.zeros((0, SPEAKERS), np.float32)
    encoder_total = -(-total // SUB)
    memory = VoiceMemory()
    out = []
    for start in range(0, encoder_total, CHUNK):
        if cancel is not None and cancel.is_set():
            from .diarize import Cancelled

            raise Cancelled()
        size = min(CHUNK, encoder_total - start)
        end = min(start + size + LOOKAHEAD, encoder_total)
        mel = log_mel(samples, start * SUB, min(end * SUB, total))
        mel = np.pad(mel, ((0, (end - start) * SUB - len(mel)), (0, 0)))
        cached = memory.frames()
        n = len(cached)
        logits, embeds, silence = session.run(
            ["logits", "chunk_embeds", "silence_embeds"],
            {"input_features": mel[None], "cached_embeds": cached[None],
             "attention_mask": np.ones((1, n + end - start), np.int64)})
        p = 1.0 / (1.0 + np.exp(-np.clip(logits[0], -60, 60)))
        out.append(p[n * SUB:(n + size) * SUB])
        memory.update(embeds[0, :size], p.reshape(-1, SUB, SPEAKERS).mean(1), silence)
        progress((start + size) / encoder_total)
    return np.concatenate(out)[:total]


def to_turns(probs: np.ndarray) -> list[Turn]:
    """Speech stretches of every speaker, sorted by start time. People talking at once give overlapping turns."""
    turns = []
    sec = HOP / SR
    for s in range(probs.shape[1]):
        on = np.concatenate([[0], (probs[:, s] > ACTIVE).astype(np.int8), [0]])
        edge = np.diff(on)
        spans: list[list[float]] = []
        for a, b in zip(np.flatnonzero(edge == 1) * sec, np.flatnonzero(edge == -1) * sec):
            if spans and a - spans[-1][1] < MIN_GAP:
                spans[-1][1] = b
            else:
                spans.append([a, b])
        turns += [Turn(float(a), float(b), s) for a, b in spans if b - a >= MIN_TURN]
    return sorted(turns, key=lambda t: (t.start, t.end))


def separate(samples: np.ndarray, progress: Callable[[float], None], cancel=None, threads: int = 4) -> Turns:
    """Speakers are numbered from 0 in the order they first speak; a voice without a single real turn is left out."""
    probs = probabilities(samples, _session(threads), progress, cancel)
    turns = to_turns(probs)
    order: dict[int, int] = {}
    for t in turns:
        order.setdefault(t.speaker, len(order))
    return Turns([Turn(t.start, t.end, order[t.speaker]) for t in turns], probs[:, list(order)])


def speakers_of_words(words: list[Word], turns: Turns) -> tuple[list[int], list[float]]:
    """The likeliest speaker during every word, and how sure that is (below 0: worth checking). More exact than
    comparing the word with the turns when people talk at once or answer each other without a pause.
    The certainty is that of the whole remark (the words in a row by one speaker): the first and last word of a
    remark are always close calls, and marking them would mark half of all lines."""
    speakers = assign_speakers(words, turns)
    sure = [1.0] * len(words)
    probs = turns.probs
    if probs.shape[1] < 2:
        return speakers, sure
    for i, w in enumerate(words):
        a = int(w.start * SR / HOP)
        p = probs[a:max(int(w.end * SR / HOP), a + 1)]
        if not len(p):
            continue
        p = p.mean(0)
        if p.max() < HEARD:
            continue
        speakers[i] = int(p.argmax())
        second, first = np.partition(p, -2)[-2:]
        sure[i] = float(first - second) - DOUBT
    i = 0
    while i < len(words):
        j = i
        while j < len(words) and speakers[j] == speakers[i]:
            j += 1
        sure[i:j] = [float(np.mean(sure[i:j]))] * (j - i)
        i = j
    return speakers, sure
