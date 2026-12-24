"""Everything the window can ask the backend for (window.pywebview.api.<method>).

There is no HTTP server: the page calls these methods directly through pywebview's
JS<->Python bridge, and files are read from disk by path. Every method returns plain
JSON-able data; raising an exception rejects the JS promise with its message.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

from . import asr, autostart, denoise, disk, export, store, tray, updater, version
from . import pipeline
from .watcher import Watcher
from .pipeline import run_job
from .llm_api import LlmApi
from .search_api import SearchApi
from .system_api import SystemApi

EXPORT_TYPES = {
    "docx": "Word document (*.docx)",
    "pdf": "PDF (*.pdf)",
    "txt": "Text file (*.txt)",
    "md": "Markdown (*.md)",
    "srt": "Subtitles (*.srt)",
    "json": "JSON (*.json)",
}
MEDIA_EXT = "*.mp3;*.wav;*.m4a;*.mp4;*.ogg;*.opus;*.flac;*.aac;*.webm;*.mkv;*.mov;*.wma;*.amr;*.3gp"
MEDIA_SUFFIXES = {"." + e.split(".")[-1] for e in MEDIA_EXT.split(";")}
MEDIA_TYPES = (f"Audio and video ({MEDIA_EXT})", "All files (*.*)")


def _safe_name(s: str, limit: int = 80) -> str:
    """Text that is safe inside a Windows file name."""
    s = "".join("_" if c in '<>:"/\\|?*' or ord(c) < 32 else c for c in s).strip(" .")
    return (s[:limit].strip(" .")) or "kayit"


class SkipFile(ValueError):
    """A file that cannot be processed. code lets the page show the message in its own language."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _first(result) -> str | None:
    if not result:
        return None
    return result if isinstance(result, str) else result[0]


def _write(path: Path, data: str | bytes) -> None:
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(data, encoding="utf-8")


def _job(job_id: str) -> dict:
    try:
        return store.read_transcript(job_id)
    except (FileNotFoundError, ValueError):
        raise ValueError("job not found") from None


ZOOM_MIN, ZOOM_MAX = 0.7, 2.0


def clamp_zoom(z) -> float:
    try:
        return round(min(ZOOM_MAX, max(ZOOM_MIN, float(z))), 2)
    except (TypeError, ValueError):
        return 1.0


def ui_zoom() -> float:
    return clamp_zoom(asr.get_settings().get("ui_zoom", 1.0))


def _drop_recording_folder(source_path: str | None) -> None:
    """Delete a recording made in the app (its raw folder) once its job is finished with its own audio.mp3.
    Only a folder directly under recordings/ is ever removed: never a file the user added."""
    from . import meeting_recorder

    if not source_path:
        return
    try:
        folder = Path(source_path).parent.resolve()
        if folder.parent == meeting_recorder.recordings_dir().resolve():
            meeting_recorder.done(folder)
    except OSError:
        pass


class Api(SystemApi, LlmApi, SearchApi):
    """Methods starting with "_" are not exposed to the page."""

    def __init__(self, window_getter=None):
        self._get_window = window_getter
        self._tray = None
        self._detector = None
        self._quitting = False
        self._watcher = Watcher(self.start_jobs)
        if self._watcher.config()["enabled"]:
            self._watcher.start()

    def _window(self):
        if self._get_window:
            return self._get_window()
        import webview

        return webview.windows[0]

    # ---------------- recordings ----------------
    def list_jobs(self, q: str = "") -> list[dict]:
        return store.list_jobs(q or "")

    def get_job(self, job_id: str) -> dict:
        return _job(job_id)

    def delete_job(self, job_id: str) -> dict:
        _job(job_id)
        store.delete_job(job_id)
        return {"ok": True}

    def pause_job(self, job_id: str) -> dict:
        """Stop a running or queued job after its current step; finished parts are kept (resume_job continues)."""
        job = _job(job_id)
        if job["status"] not in ("running", "queued"):
            raise ValueError("this recording is not being processed")
        pipeline.request_stop(job_id, "pause")
        return {"ok": True}

    def cancel_job(self, job_id: str) -> dict:
        """Stop a job and delete it. A paused job (nothing running) is deleted directly."""
        job = _job(job_id)
        if job["status"] in ("running", "queued"):
            pipeline.request_stop(job_id, "cancel")
            if job["status"] == "queued":  # nothing is running for it yet: it disappears at once
                store.delete_job(job_id)
        else:
            store.delete_job(job_id)
        return {"ok": True}

    def rename_job(self, job_id: str, name: str) -> dict:
        _job(job_id)
        return store.rename_job(job_id, name)

    # ---------------- star, tags, bulk actions (recordings list) ----------------
    def set_job_star(self, job_id: str, starred: bool) -> dict:
        _job(job_id)
        store.set_star(job_id, bool(starred))
        return {"ok": True}

    def set_job_tags(self, job_id: str, tags: list) -> dict:
        _job(job_id)
        clean = store.clean_tags(tags)
        store.update_job(job_id, tags=clean)
        return {"ok": True, "tags": clean}

    def list_tags(self) -> list[str]:
        """Every tag in use, for the tag filter and the edit suggestions."""
        return store.list_tags()

    def delete_jobs(self, ids: list) -> dict:
        """Bulk delete from the recordings list (the page asked confirm() already)."""
        deleted = store.delete_jobs(ids)
        return {"ok": True, "deleted": len(deleted)}

    def export_jobs(self, ids: list, fmt: str = "docx", lang: str = "en") -> dict:
        """Several recordings into one folder, picked once. Each job's edited transcript as one file.
        Returns {"paths": [...]} or {"cancelled": True}."""
        import webview

        if fmt not in EXPORT_TYPES:
            return {"error": "bad format"}
        jobs = [_job(str(i)) for i in ids or []]
        if not jobs:
            raise ValueError("no recordings chosen")
        folder = _first(self._window().create_file_dialog(webview.FileDialog.FOLDER, directory=self._last_dir()))
        if not folder:
            return {"cancelled": True}
        out = []
        for data in jobs:
            stem = _safe_name(Path(data["filename"]).stem)
            target, n = Path(folder) / f"{stem}.{fmt}", 2
            while target.exists():  # two recordings can have the same name
                target = Path(folder) / f"{stem} ({n}).{fmt}"
                n += 1
            _write(target, export.render(data, "edited", fmt, lang))
            out.append(str(target))
        self._remember_dir("export_dir", str(folder))
        return {"paths": out}

    def start_job(self, path: str) -> dict:
        """Start transcribing a file that is on disk (drag & drop or file picker).
        The job takes the next place in the line: files are processed one at a time, first come first served."""
        src = Path(path)
        if src.is_dir():
            raise SkipFile("folder", f'"{src.name}" is a folder, not an audio or video file. Pick the files inside it.')
        if not src.is_file():
            raise SkipFile("missing", f'"{src.name}" was not found.')
        if src.suffix.lower() not in MEDIA_SUFFIXES:
            raise SkipFile("not_media", f'"{src.name}" is not an audio or video file, skipped.')
        space = disk.check()
        if space["state"] == "full":
            raise SkipFile("disk_full", "There is not enough free disk space to process this file.")
        job_id = store.create_job(src.name)  # a new folder per job: the same file twice gives two separate jobs
        store.update_job(job_id, source_path=str(src))
        pipeline.enqueue(job_id)  # here, not in the thread: the thread start order is not reliable
        threading.Thread(target=run_job, args=(job_id, src), kwargs={"keep_source": True},
                         daemon=True).start()
        out = {"id": job_id, "filename": src.name}
        if space["state"] == "low":
            out["warning"] = {"code": "disk_low", "free": space["free"]}
        return out

    def start_jobs(self, paths: list) -> list:
        """Start several files in the given order. A file that cannot be used does not stop the others:
        it comes back as {"skipped": True, "filename", "code", "error"}."""
        out = []
        for p in paths or []:
            try:
                out.append(self.start_job(str(p)))
            except Exception as e:
                out.append({"skipped": True, "filename": Path(str(p)).name,
                            "code": getattr(e, "code", "error"), "error": str(e)})
        return out

    def get_queue(self) -> dict:
        """The recording that is processed now and the ones waiting, in the order they will run."""
        def entry(i):
            try:
                return {"id": i, "filename": store.read_transcript(i)["filename"]}
            except (OSError, ValueError):
                return None  # removed meanwhile

        cur = pipeline._current["id"]
        running = entry(cur) if cur else None
        ask = None
        if running:  # the running recording waits for the noise-cleanup choice
            try:
                ask = store.read_transcript(cur).get("noise_ask")
            except (OSError, ValueError):
                ask = None
        return {"running": running, "ask": {"id": cur, "filename": running["filename"], **ask} if ask and running else None,
                "queued": [e for e in map(entry, pipeline.queue_ids()) if e]}

    def answer_noise(self, job_id: str, use_cleaned: bool, dont_ask: bool = False) -> dict:
        """The popup's answer: use the cleaned or the original audio for this recording."""
        return {"ok": pipeline.answer_noise(job_id, bool(use_cleaned), bool(dont_ask))}

    def reset_denoise_threshold(self) -> dict:
        denoise.reset_learning()
        return self.get_settings()

    def resume_job(self, job_id: str) -> dict:
        """Continue a job that was interrupted (app closed while it was running)."""
        job = _job(job_id)
        if job["status"] not in ("interrupted", "error", "paused"):
            raise ValueError("this recording is not interrupted or paused")
        if not (store.job_path(job_id) / "audio.mp3").exists():
            raise ValueError("the audio of this recording is missing - add the file again")
        store.update_job(job_id, status="queued", stage="queued", error=None)
        pipeline.enqueue(job_id)  # a resumed recording goes to the end of the line

        def run():
            run_job(job_id, None, resume=True)
            if job.get("recorded"):  # a recording made in the app: its raw folder is no longer needed either
                _drop_recording_folder(job.get("source_path"))
        threading.Thread(target=run, daemon=True).start()
        return {"id": job_id, "filename": job["filename"]}

    def pick_and_start(self) -> list:
        """Native "Open" dialog (several files allowed), then start them all in the chosen order.
        Returns a list (empty when the dialog was cancelled)."""
        import webview

        res = self._window().create_file_dialog(
            webview.FileDialog.OPEN, directory=self._last_dir("open_dir"), allow_multiple=True, file_types=MEDIA_TYPES)
        paths = [res] if isinstance(res, str) else list(res or [])
        if not paths:
            return []
        self._remember_dir("open_dir", str(Path(paths[0]).parent))
        return self.start_jobs(paths)

    # ---------------- editing ----------------
    def save_edits(self, job_id: str, texts: dict | None = None, segment_speakers: dict | None = None) -> dict:
        _job(job_id)
        store.save_edits(job_id, {int(k): v for k, v in (texts or {}).items()}, None,
                         {int(k): int(v) for k, v in (segment_speakers or {}).items()})
        return {"ok": True}

    def replace_transcript(self, job_id: str, segments: list, speakers: dict) -> dict:
        _job(job_id)
        return store.replace_transcript(job_id, segments, speakers)

    def split(self, job_id: str, segment_id: int, start: int, end: int, speaker: int) -> dict:
        _job(job_id)
        if not 0 <= int(speaker) < 20:
            raise ValueError("bad speaker")
        return store.split(job_id, int(segment_id), int(start), int(end), int(speaker))

    def detect_names(self, job_id: str) -> dict:
        _job(job_id)
        data, found = store.apply_detected_names(job_id)
        return {"job": data, "found": {str(k): v for k, v in found.items()}}

    # ---------------- settings ----------------
    def get_settings(self) -> dict:
        s = asr.get_settings()
        try:
            purge_days = int(s.get("purge_audio_days", 0) or 0)
        except (TypeError, ValueError):
            purge_days = 0
        if purge_days not in disk.PURGE_DAYS:
            purge_days = 0
        return {**asr.status(), "meeting_mode": bool(s.get("meeting_mode", False)), "language": asr.language_mode(),
                "learn_people": bool(s.get("learn_people", True)),
                "denoise": denoise.normalize_mode(s.get("denoise")),
                "denoise_ask": s.get("denoise_ask", True) is not False,
                "denoise_threshold": round(denoise.current_threshold(), 1),
                "denoise_answers": len(denoise.answers()),
                "tour_home_done": bool(s.get("tour_home_done", False)),
                "tour_job_done": bool(s.get("tour_job_done", False)),
                "update_check": updater.enabled(), "ui_zoom": ui_zoom(), **self._rec_settings(),
                "purge_audio_days": purge_days, "meeting_suggest": s.get("meeting_suggest", True) is not False,
                "tray_enabled": s.get("tray_enabled") is True, "tray_available": tray.available(),
                "start_with_windows": autostart.enabled(), "autostart_available": autostart.supported()}

    def set_settings(self, values: dict) -> dict:
        if "use_gpu" in values:
            asr.set_use_gpu(bool(values["use_gpu"]))
        if values.get("ui_lang") in ("tr", "en"):
            asr.set_setting("ui_lang", values["ui_lang"])
        if "ui_zoom" in values:
            asr.set_setting("ui_zoom", clamp_zoom(values["ui_zoom"]))
            self.apply_zoom()
        if "meeting_mode" in values:
            asr.set_setting("meeting_mode", bool(values["meeting_mode"]))
        if "learn_people" in values:
            asr.set_setting("learn_people", bool(values["learn_people"]))
        if values.get("denoise") in denoise.MODES:
            asr.set_setting("denoise", values["denoise"])
        if "denoise_ask" in values:
            asr.set_setting("denoise_ask", bool(values["denoise_ask"]))
        for key in ("tour_home_done", "tour_job_done"):
            if key in values:
                asr.set_setting(key, bool(values[key]))
        if values.get("language") in asr.LANGUAGES:
            asr.set_setting("language", values["language"])
        if "update_check" in values:
            asr.set_setting("update_check", bool(values["update_check"]))
        for key in ("rec_system", "rec_mic", "live_default", "rec_notice_done"):
            if key in values:
                asr.set_setting(key, bool(values[key]))
        if "rec_mic_id" in values:
            asr.set_setting("rec_mic_id", str(values["rec_mic_id"] or "")[:300])
        if "purge_audio_days" in values:
            try:
                days = int(values["purge_audio_days"] or 0)
            except (TypeError, ValueError):
                days = 0
            asr.set_setting("purge_audio_days", days if days in disk.PURGE_DAYS else 0)
        if "meeting_suggest" in values:
            asr.set_setting("meeting_suggest", bool(values["meeting_suggest"]))
        if "tray_enabled" in values:
            asr.set_setting("tray_enabled", bool(values["tray_enabled"]))
            self.apply_tray()
        if "start_with_windows" in values:
            autostart.set_enabled(bool(values["start_with_windows"]))
        return self.get_settings()

    # ---------------- tray & start with Windows ----------------
    def apply_tray(self) -> None:
        """Start or stop the tray icon to match the setting (called after the setting changes)."""
        want = asr.get_settings().get("tray_enabled") is True
        if want:
            self.start_tray()
        elif self._tray is not None:
            self._tray.stop()
            self._tray = None

    def start_tray(self) -> bool:
        if self._tray is not None:
            return True
        if not tray.available():
            return False
        self._tray = tray.Tray(self, self._window)
        if not self._tray.start():
            self._tray = None
            return False
        return True

    def tray_hide_on_close(self) -> bool:
        """The window's close button: hide to the tray instead of quitting (only when enabled)."""
        if getattr(self, "_quitting", False) or self._tray is None:
            return False
        if asr.get_settings().get("tray_enabled") is not True:
            return False
        try:
            self._window().hide()
        except Exception:
            return False
        return True

    def quit_from_tray(self) -> dict:
        self._quitting = True
        if self._tray is not None:
            self._tray.stop()
            self._tray = None
        try:
            self._window().destroy()
        except Exception:
            pass
        return {"ok": True}

    # ---------------- meeting detection (microphone use by Teams / Zoom / browser) ----------------
    def start_meeting_detector(self) -> None:
        from . import meeting_detect

        if sys.platform != "win32" or self._detector is not None:
            return
        self._detector = meeting_detect.Detector(
            enabled=lambda: asr.get_settings().get("meeting_suggest", True) is not False)
        self._detector.start()

    def meeting_detect_status(self) -> dict:
        enabled = asr.get_settings().get("meeting_suggest", True) is not False
        st = self._detector.snapshot() if self._detector else {"active": False, "app": None, "name": None}
        return {"enabled": enabled, **st, "recording": bool(getattr(self, "_rec", None))}

    # ---------------- meeting recording (computer sound + microphone) ----------------
    LIVE_TEXT = True  # the simple edition has no live text
    SIMPLE = False    # the simple edition: short minutes without analysis

    def apply_zoom(self, z: float | None = None) -> None:
        """Interface size: WebView2's own zoom (like Ctrl + / - in a browser), so the layout stays right."""
        win = self._get_window() if self._get_window else None
        wv = getattr(getattr(getattr(win, "native", None), "browser", None), "webview", None)
        if wv is None:
            return
        z = ui_zoom() if z is None else z
        try:
            from System import Action  # pythonnet: WinForms controls must be touched on their own thread

            wv.Invoke(Action(lambda: setattr(wv, "ZoomFactor", z)))
        except Exception as e:
            print("zoom:", e, file=sys.stderr)

    def watch_zoom(self) -> None:
        """Ctrl + mouse wheel changes the zoom too: remember it."""
        win = self._get_window() if self._get_window else None
        wv = getattr(getattr(getattr(win, "native", None), "browser", None), "webview", None)
        if wv is None:
            return

        def changed(sender, _args):
            z = clamp_zoom(sender.ZoomFactor)
            if abs(z - ui_zoom()) > 0.001:
                asr.set_setting("ui_zoom", z)
        try:
            wv.ZoomFactorChanged += changed
        except Exception as e:
            print("zoom watch:", e, file=sys.stderr)

    def _rec_settings(self) -> dict:
        s = asr.get_settings()
        return {"rec_system": s.get("rec_system", True) is not False, "rec_mic": s.get("rec_mic", True) is not False,
                "rec_mic_id": s.get("rec_mic_id") or "", "live_default": bool(s.get("live_default", False)),
                "rec_notice_done": bool(s.get("rec_notice_done", False))}

    def rec_devices(self) -> dict:
        from . import meeting_recorder

        return {"mics": meeting_recorder.list_mics(), "settings": self._rec_settings(), "live_available": self.LIVE_TEXT}

    def rec_status(self) -> dict:
        rec = getattr(self, "_rec", None)
        live = getattr(self, "_live", None)
        if not rec:
            return {"active": False}
        return {**rec.status(), "live": live.status() if live else None,
                "live_blocked": getattr(self, "_live_blocked", "")}

    def _live_transcribe(self, samples, duration) -> str:
        words, _ = asr.transcribe(samples, duration, lambda p: None)
        return "".join(w.text for w in words).strip()

    def _start_live(self) -> None:
        from . import meeting_recorder

        self._live_blocked = ""
        if not self.LIVE_TEXT:
            return
        if pipeline._current["id"]:  # a file is being transcribed: the model is busy
            self._live_blocked = "busy"
            return
        live = meeting_recorder.LiveWriter(self._live_transcribe)
        live._offset = self._rec.seconds() if getattr(self, "_rec", None) else 0.0
        self._live = live.start(self._rec.devices)

    def start_meeting(self, live: bool | None = None) -> dict:
        from . import meeting_recorder

        if getattr(self, "_rec", None):
            return self.rec_status()
        space = disk.check()
        if space["state"] == "full":
            return {"active": False, "error": "disk_full", "free": space["free"]}
        s = self._rec_settings()
        devices = meeting_recorder.open_devices(s["rec_system"], s["rec_mic"], s["rec_mic_id"] or None)
        if not devices:
            raise ValueError("no microphone or speaker was found")
        self._live = None
        self._rec = meeting_recorder.MeetingRecorder(devices, on_audio=self._feed_live)
        self._rec.start()
        if live if live is not None else s["live_default"]:
            self._start_live()
        out = self.rec_status()
        if space["state"] == "low":  # starts anyway; the page warns once after this answer
            out["warning"] = {"code": "disk_low", "free": space["free"]}
        return out

    def _feed_live(self, source, samples) -> None:
        live = getattr(self, "_live", None)
        if live:
            live.feed(source, samples)

    def set_live(self, on: bool) -> dict:
        if not getattr(self, "_rec", None):
            return {"active": False}
        live = getattr(self, "_live", None)
        if on and (not live or live.state != "running"):
            old = live.lines if live else []
            self._start_live()
            if getattr(self, "_live", None) and old and self._live is not live:
                self._live.lines = list(old)
        elif not on and live:
            live.stop()
        return self.rec_status()

    def pause_meeting(self, on: bool = True) -> dict:
        if getattr(self, "_rec", None):
            self._rec.pause(bool(on))
        return self.rec_status()

    def stop_meeting(self) -> dict:
        """Stop, mix and process the recording like a dropped file."""
        rec = getattr(self, "_rec", None)
        if not rec:
            return {"active": False}
        live = getattr(self, "_live", None)
        if live:
            live.stop()
        self._rec, self._live = None, None
        wav = rec.stop()
        return self._start_recording_job(wav)

    def cancel_meeting(self) -> dict:
        rec = getattr(self, "_rec", None)
        if getattr(self, "_live", None):
            self._live.stop()
        self._rec, self._live = None, None
        if rec:
            rec.cancel()
        return {"active": False}

    def _start_recording_job(self, wav: Path) -> dict:
        job_id = store.create_job(wav.name)
        store.update_job(job_id, source_path=str(wav), recorded=True)
        pipeline.enqueue(job_id)

        def run():
            run_job(job_id, wav, keep_source=True)
            if (store.job_path(job_id) / "audio.mp3").exists():  # the job has its own copy: drop the raw recording
                _drop_recording_folder(str(wav))
        threading.Thread(target=run, daemon=True).start()
        return {"id": job_id, "filename": wav.name}

    @staticmethod
    def _job_of_folder() -> dict[str, dict]:
        """{recording folder name: job} for recordings already in the list (queued, running or paused)."""
        out = {}
        for j in store.list_jobs():
            try:
                sp = store.read_transcript(j["id"]).get("source_path")
            except (OSError, ValueError):
                continue
            if sp:
                out[Path(sp).parent.name] = j
        return out

    def rec_leftovers(self) -> list:
        """Recordings cut off by a crash. One that already has a job is not offered again: it would be queued twice."""
        from . import meeting_recorder

        left = meeting_recorder.leftovers()
        if not left:  # the usual case: no need to read every transcript
            return []
        used = self._job_of_folder()
        return [l for l in left if l["folder"] not in used]

    def recover_recording(self, folder: str) -> dict:
        from . import meeting_recorder

        job = self._job_of_folder().get(Path(str(folder)).name)
        if job:  # a second click, or a second window: the recording is already in the list
            return {"id": job["id"], "filename": job.get("filename", "")}
        return self._start_recording_job(meeting_recorder.recover(folder))

    def discard_recording(self, folder: str) -> list:
        from . import meeting_recorder

        meeting_recorder.discard(folder)
        return meeting_recorder.leftovers()

    # ---------------- AI assistant (questions about the recordings) ----------------
    def chat_info(self) -> dict:
        from .analysis import llm_ready

        return {"llm_ready": llm_ready()}

    def chat_ask(self, question: str, history: list | None = None, lang: str = "tr") -> dict:
        """Answer from the recordings with the local model (two model runs: read the question, then answer)."""
        from . import chat, semantic
        from .analysis import llm_ready

        if not llm_ready():
            return {"error": "no_model"}
        if pipeline._current["id"]:  # the speech model is working: answering now would make both slow
            return {"error": "busy"}
        if not getattr(self, "_live", None):
            asr.release()  # video memory for the language model (the next transcription reloads in seconds)
        self._chat_cancel = threading.Event()
        sem = chat.semantic_rows if semantic.ready() else None
        try:
            return chat.ask(question, history if isinstance(history, list) else [], lang, semantic=sem,
                            cancel=self._chat_cancel)
        except Exception as e:
            if self._chat_cancel.is_set():
                return {"cancelled": True}
            return {"error": "failed", "detail": str(e)[:300]}

    def chat_cancel(self) -> dict:
        ev = getattr(self, "_chat_cancel", None)
        if ev:
            ev.set()
        return {"ok": True}

    # ---------------- saved assistant conversations ----------------
    def chat_list(self) -> list[dict]:
        from . import chats

        return chats.list_chats()

    def chat_get(self, chat_id: str) -> dict:
        from . import chats

        if not isinstance(chat_id, str):
            return {"error": "bad_id"}
        chat = chats.get(chat_id)
        return chat if chat is not None else {"error": "not_found"}

    def chat_save(self, chat_id: str | None, msgs: list, history: list, title_hint: str = "") -> dict:
        """The page sends the whole conversation after every answer; a missing/unknown id starts a new one."""
        from . import chats

        if not (msgs is None or isinstance(msgs, list)) or not (history is None or isinstance(history, list)):
            return {"error": "bad_msgs"}
        if title_hint is None:
            title_hint = ""
        if not isinstance(title_hint, str):
            return {"error": "bad_title"}
        try:
            return chats.save(chat_id if isinstance(chat_id, str) else None, msgs or [], history or [], title_hint)
        except Exception as e:
            return {"error": "failed", "detail": str(e)[:300]}

    def chat_rename(self, chat_id: str, title: str) -> dict:
        from . import chats

        if not isinstance(chat_id, str) or not isinstance(title, str):
            return {"error": "bad_args"}
        try:
            out = chats.rename(chat_id, title)
            return out if out is not None else {"error": "not_found"}
        except Exception as e:
            return {"error": "failed", "detail": str(e)[:300]}

    def chat_delete(self, chat_id: str) -> dict:
        from . import chats

        if not isinstance(chat_id, str):
            return {"error": "bad_id"}
        try:
            return {"ok": chats.delete(chat_id)}
        except Exception as e:
            return {"error": "failed", "detail": str(e)[:300]}

    def chat_autotitle(self, chat_id: str, question: str, answer: str, lang: str = "tr") -> dict:
        """The model names a conversation nobody has named yet. A manual rename, a missing model or a
        running transcription keeps the fallback title (from the first words of the question)."""
        from . import chat, chats
        from .analysis import llm_ready

        if not isinstance(chat_id, str) or not isinstance(question, str) or not isinstance(answer, str):
            return {"error": "bad_args"}
        try:
            saved = chats.get(chat_id)
            if saved is None:
                return {"error": "not_found"}
            if not saved.get("auto_title"):
                return {"title": saved.get("title") or ""}
            if not llm_ready() or pipeline._current["id"]:
                title = chats.fallback_title(question)
            else:
                title = chat.make_title(question, answer, lang)
            out = chats.set_auto_title(chat_id, title)
            return {"title": (out or {}).get("title") or chats.fallback_title(question)}
        except Exception as e:
            return {"error": "failed", "detail": str(e)[:300]}

    # ---------------- assistant actions (proposed by the assistant, run after the user's click) ----------------
    def action_find_speaker(self, name: str) -> dict:
        """Every finished recording's speakers named `name`, grouped by voice. Can take a few seconds."""
        from . import actions

        if not isinstance(name, str) or not name.strip():
            return {"error": "bad_name"}
        try:
            return actions.find_speaker_groups(name.strip()[:80])
        except Exception as e:
            return {"error": "failed", "detail": str(e)[:300]}

    def action_add_group(self, name: str, items: list, person_id: str | None = None) -> dict:
        """Add every {"job_id", "speaker"} as a voice sample of one person (the given one, or a new `name`)."""
        from . import actions

        if not isinstance(name, str) or not name.strip():
            return {"error": "bad_name"}
        if not isinstance(items, list) or not 1 <= len(items) <= 50:
            return {"error": "bad_items"}
        clean = []
        for it in items:
            if not isinstance(it, dict):
                return {"error": "bad_items"}
            jid, spk = it.get("job_id"), it.get("speaker")
            if not isinstance(jid, str) or not jid.isalnum() or isinstance(spk, bool) \
                    or not isinstance(spk, (int, float)) or not 0 <= int(spk) < 20:
                return {"error": "bad_items"}
            clean.append({"job_id": jid, "speaker": int(spk)})
        if person_id is not None and (not isinstance(person_id, str) or not person_id.isalnum()):
            return {"error": "bad_person"}
        try:
            return actions.add_group(name.strip()[:80], clean, person_id)
        except Exception as e:
            return {"error": "failed", "detail": str(e)[:300]}

    def action_find_recording(self, words: str) -> dict:
        """{"matches": [{"id", "title", "created"}]} for words like 'son', a date or title words."""
        from . import actions

        if not isinstance(words, str):
            return {"error": "bad_words"}
        try:
            return {"matches": actions.find_recording(words[:200])}
        except Exception as e:
            return {"error": "failed", "detail": str(e)[:300]}

    def action_name_speaker(self, job_id: str, speaker: int, name: str) -> dict:
        """Give a speaker of a recording a new name."""
        from . import actions

        if not isinstance(job_id, str) or not job_id.isalnum():
            return {"error": "bad_job"}
        if isinstance(speaker, bool) or not isinstance(speaker, (int, float)) or not 0 <= int(speaker) < 20:
            return {"error": "bad_speaker"}
        if not isinstance(name, str) or not name.strip():
            return {"error": "bad_name"}
        try:
            return actions.name_speaker(job_id, int(speaker), name.strip()[:80])
        except Exception as e:
            return {"error": "failed", "detail": str(e)[:300]}

    # ---------------- version and updates ----------------
    def get_app_info(self) -> dict:
        return {"version": version.VERSION, "edition": version.edition()}

    def check_update(self, force: bool = False, lang: str = "tr") -> dict:
        updater.check(bool(force))
        return updater.status(lang)

    def update_status(self, lang: str = "tr") -> dict:
        return updater.status(lang)

    def download_update(self, lang: str = "tr") -> dict:
        updater.download()
        return updater.status(lang)

    def snooze_update(self) -> dict:
        return updater.snooze()

    def install_update(self) -> dict:
        """Runs the downloaded setup after this window closes; the setup starts the new version."""
        return updater.install(lambda: self._window().destroy())

    # ---------------- meeting analysis ----------------
    def analyze_job(self, job_id: str) -> dict:
        from . import analysis

        _job(job_id)
        return analysis.start(job_id)

    def cancel_analysis(self, job_id: str) -> dict:
        from . import analysis

        _job(job_id)
        return analysis.cancel(job_id)

    def get_analysis(self, job_id: str) -> dict:
        from . import analysis

        _job(job_id)
        return analysis.status(job_id)

    # ---------------- export & files ----------------
    def _last_dir(self, key: str = "export_dir") -> str:
        d = asr.get_settings().get(key)
        return d if d and os.path.isdir(d) else str(Path.home() / "Documents")

    def _remember_dir(self, key: str, d: str) -> None:
        asr.set_setting(key, d)

    def save_word(self, job_id: str, lang: str = "en") -> dict:
        """One click: the edited transcript as .docx. The Save dialog is pre-filled with the recording's name
        in the folder used last. Returns {"paths": [...]} or {"cancelled": True}."""
        import webview

        data = _job(job_id)
        chosen = _first(self._window().create_file_dialog(
            webview.FileDialog.SAVE, directory=self._last_dir(),
            save_filename=f"{_safe_name(Path(data['filename']).stem)}.docx", file_types=(EXPORT_TYPES["docx"],)))
        if not chosen:
            return {"cancelled": True}
        target = Path(chosen)
        if target.suffix.lower() != ".docx":
            target = target.with_name(target.name + ".docx")
        _write(target, export.render(data, "edited", "docx", lang))
        self._remember_dir("export_dir", str(target.parent))
        return {"paths": [str(target)]}

    # ---------------- meeting minutes (Settings page + "Minutes" button) ----------------
    def get_minutes_settings(self) -> dict:
        from . import minutes

        return {**minutes.config(), "logo_data": self._logo_data()}

    def _logo_data(self) -> str:
        import base64

        from . import minutes

        p = minutes.logo_path()
        if not p:
            return ""
        mime = "image/png" if p.suffix == ".png" else "image/jpeg"
        return f"data:{mime};base64," + base64.b64encode(p.read_bytes()).decode()

    def set_minutes_settings(self, values: dict) -> dict:
        from . import minutes

        if "company_name" in values:
            asr.set_setting("company_name", str(values["company_name"] or "").strip()[:120])
        if "company_color" in values:
            asr.set_setting("company_color", minutes.clean_color(values["company_color"]))
        if "sections" in values:
            asr.set_setting("minutes_sections", minutes.clean_sections(values["sections"]))
        return self.get_minutes_settings()

    def pick_logo(self) -> dict:
        import webview

        from . import minutes

        f = _first(self._window().create_file_dialog(
            webview.FileDialog.OPEN, file_types=("Picture (*.png;*.jpg;*.jpeg)",)))
        if f:
            minutes.set_logo(f)
        return self.get_minutes_settings()

    def remove_logo(self) -> dict:
        from . import minutes

        minutes.remove_logo()
        return self.get_minutes_settings()

    def pick_template(self) -> dict:
        import webview

        from . import minutes

        f = _first(self._window().create_file_dialog(
            webview.FileDialog.OPEN, directory=self._last_dir(), file_types=(EXPORT_TYPES["docx"],)))
        if f:
            minutes.set_template(f)
        return self.get_minutes_settings()

    def remove_template(self) -> dict:
        from . import minutes

        minutes.remove_template()
        return self.get_minutes_settings()

    def save_sample_template(self, lang: str = "tr") -> dict:
        """A starter Word template with every placeholder, to edit in Word and load back."""
        import webview

        from . import minutes

        chosen = _first(self._window().create_file_dialog(
            webview.FileDialog.SAVE, directory=self._last_dir(),
            save_filename="tutanak-sablonu.docx" if lang == "tr" else "minutes-template.docx",
            file_types=(EXPORT_TYPES["docx"],)))
        if not chosen:
            return {"cancelled": True}
        target = Path(chosen)
        if target.suffix.lower() != ".docx":
            target = target.with_name(target.name + ".docx")
        _write(target, minutes.sample_template(lang))
        self._remember_dir("export_dir", str(target.parent))
        return {"paths": [str(target)]}

    def save_minutes(self, job_id: str, lang: str = "tr", fmt: str = "docx") -> dict:
        """Meeting minutes as Word or PDF. Word uses the user's template when there is one, otherwise the built-in
        layout; PDF always uses the built-in layout."""
        import json

        import webview

        from . import minutes

        fmt = "pdf" if str(fmt).lower() == "pdf" else "docx"
        data = _job(job_id)
        analysis = None
        path = store.job_path(job_id) / "analysis.json"
        if path.exists():
            try:
                analysis = json.loads(path.read_text("utf-8"))
            except (OSError, ValueError):
                analysis = None
        label = minutes.LABELS.get(lang, minutes.LABELS["tr"])["minutes"]
        chosen = _first(self._window().create_file_dialog(
            webview.FileDialog.SAVE, directory=self._last_dir(),
            save_filename=f"{_safe_name(Path(data['filename']).stem)} - {label}.{fmt}",
            file_types=(EXPORT_TYPES[fmt],)))
        if not chosen:
            return {"cancelled": True}
        target = Path(chosen)
        if target.suffix.lower() != "." + fmt:
            target = target.with_name(f"{target.name}.{fmt}")
        if self.SIMPLE:  # no analysis in the simple edition: who was there and what was said
            options = {"note_missing": False, "sections": ["participants", "transcript"]}
            blob = (minutes.build_pdf(data, None, lang, **options) if fmt == "pdf"
                    else minutes.build(data, None, lang, use_template=False, **options))
        else:
            blob = minutes.build_pdf(data, analysis, lang) if fmt == "pdf" else minutes.build(data, analysis, lang)
        _write(target, blob)
        self._remember_dir("export_dir", str(target.parent))
        return {"paths": [str(target)], "analysis": analysis is not None,
                "template": minutes.template_path().exists()}

    # ---------------- folder watch ----------------
    def get_watch(self) -> dict:
        return self._watcher.status()

    def pick_watch_folder(self) -> dict:
        import webview

        folder = _first(self._window().create_file_dialog(
            webview.FileDialog.FOLDER, directory=self._last_dir("watch_dir")))
        if folder:
            self._remember_dir("watch_dir", folder)
            self._watcher.set_dir(folder)
        return self._watcher.status()

    def set_watch(self, enabled: bool) -> dict:
        self._watcher.set_enabled(bool(enabled))
        return self._watcher.status()

    def save_export(self, job_id: str, version: str, fmt: str, lang: str = "en", speakers: list | None = None) -> dict:
        """Ask where to save, write the file(s). Returns {"paths": [...]} or {"cancelled": True}."""
        import json

        import webview

        if fmt not in EXPORT_TYPES or version not in ("original", "edited", "both", "analysis"):
            return {"error": "bad format"}
        data = _job(job_id)
        stem = _safe_name(Path(data["filename"]).stem)
        win = self._window()
        speakers = sorted({int(x) for x in speakers or []})  # an empty list means everybody
        if speakers and version != "analysis":  # only these people's lines: their names go into the file name
            stem += " - " + _safe_name(", ".join(export.speaker_names(data, speakers, lang)))

        if version == "analysis":  # a meeting analysis has no subtitles
            if fmt not in ("md", "txt", "docx", "json"):
                return {"error": "bad format"}
            path = store.job_path(job_id) / "analysis.json"
            if not path.exists():
                raise ValueError("this recording has no finished analysis yet")
            try:
                analysis = json.loads(path.read_text("utf-8"))
            except (OSError, ValueError):
                raise ValueError("the analysis file could not be read") from None
            suffix = "analiz" if lang == "tr" else "analysis"
            chosen = _first(win.create_file_dialog(
                webview.FileDialog.SAVE, directory=self._last_dir(),
                save_filename=f"{stem} - {suffix}.{fmt}", file_types=(EXPORT_TYPES[fmt],)))
            if not chosen:
                return {"cancelled": True}
            target = Path(chosen)
            if target.suffix.lower() != f".{fmt}":
                target = target.with_name(target.name + f".{fmt}")
            _write(target, export.render_analysis(data, analysis, fmt, lang))
            self._remember_dir("export_dir", str(target.parent))
            return {"paths": [str(target)]}

        versions = ["original", "edited"] if version == "both" else [version]
        if len(versions) == 1:
            path = _first(win.create_file_dialog(
                webview.FileDialog.SAVE, directory=self._last_dir(),
                save_filename=f"{stem}.{versions[0]}.{fmt}", file_types=(EXPORT_TYPES[fmt],)))
            if not path:
                return {"cancelled": True}
            target = Path(path)
            if target.suffix.lower() != f".{fmt}":
                target = target.with_name(target.name + f".{fmt}")
            targets = [target]
        else:  # both versions: pick a folder, write two files
            folder = _first(win.create_file_dialog(webview.FileDialog.FOLDER, directory=self._last_dir()))
            if not folder:
                return {"cancelled": True}
            targets = [Path(folder) / f"{stem}.{v}.{fmt}" for v in versions]
        for v, t in zip(versions, targets):
            _write(t, export.render(data, v, fmt, lang, speakers))
        self._remember_dir("export_dir", str(targets[0].parent))
        return {"paths": [str(t) for t in targets]}

    def reveal(self, path: str) -> None:
        """Open Explorer with the file selected."""
        p = Path(path)
        if not p.exists():
            return
        if os.name == "nt":
            subprocess.Popen(["explorer", "/select,", str(p)])
        else:
            subprocess.Popen(["xdg-open", str(p.parent)])

    def open_url(self, url: str) -> None:
        """Open a web link in the user's normal browser (never inside the app window)."""
        import webbrowser

        if isinstance(url, str) and url.startswith(("https://", "http://")):
            webbrowser.open(url)

    # ---------------- backup / restore (Settings > Backup) ----------------
    def backup_create(self) -> dict:
        """Native Save dialog, then the data folder is zipped in a thread (backup_status is polled)."""
        import webview

        from . import backup

        if backup.status()["busy"]:
            raise ValueError("a backup is already being made")
        chosen = _first(self._window().create_file_dialog(
            webview.FileDialog.SAVE, directory=self._last_dir(), save_filename=backup.default_name(),
            file_types=("Backup (*.zip)",)))
        if not chosen:
            return {"cancelled": True}
        target = Path(chosen)
        if target.suffix.lower() != ".zip":
            target = target.with_name(target.name + ".zip")
        self._remember_dir("export_dir", str(target.parent))
        backup.run_in_thread("backup", lambda: backup.create(target), path=str(target))
        return {"started": True, "path": str(target)}

    def backup_restore_pick(self) -> dict:
        """Open dialog for a .zip and check it is one of ours. Nothing is changed yet:
        the page shows confirm() and only then calls backup_restore."""
        import webview

        from . import backup

        chosen = _first(self._window().create_file_dialog(
            webview.FileDialog.OPEN, directory=self._last_dir(), file_types=("Backup (*.zip)",)))
        if not chosen:
            return {"cancelled": True}
        return {"path": str(chosen), "manifest": backup.read_manifest(Path(chosen))}  # raises on a foreign zip

    def backup_restore(self, zip_path: str) -> dict:
        """Extract the backup over the data folder in a thread. The current data is saved first."""
        from . import backup

        if backup.status()["busy"]:
            raise ValueError("a backup is already being made")
        backup.run_in_thread("restore", lambda: backup.restore(zip_path), path=str(zip_path))
        return {"started": True}

    def backup_status(self) -> dict:
        from . import backup

        return backup.status()

    # ---- people ----
    def list_people(self) -> list[dict]:
        from . import people

        return people.list_people()

    def create_person(self, name: str) -> dict:
        from . import people

        return people.create_person(name)

    def rename_person(self, person_id: str, name: str) -> dict:
        from . import people

        return people.rename_person(person_id, name)

    def set_person_info(self, person_id: str, title: str = "", note: str = "") -> dict:
        from . import people

        return people.set_person_info(person_id, title, note)

    def delete_person(self, person_id: str) -> dict:
        from . import people

        people.delete_person(person_id)
        return {"ok": True}

    def add_person_sample_file(self, person_id: str | None = None, name: str | None = None) -> dict:
        """Native "Open" dialog, then add the chosen recording as a voice sample.
        person_id None + name: a new person is created once the sample is good enough."""
        import webview

        path = _first(self._window().create_file_dialog(
            webview.FileDialog.OPEN, directory=self._last_dir("open_dir"), file_types=MEDIA_TYPES))
        if not path:
            return {"cancelled": True}
        self._remember_dir("open_dir", str(Path(path).parent))
        return self._sample_from_path(path, person_id, name)

    def _sample_from_path(self, path: str, person_id: str | None, name: str | None) -> dict:
        from . import audio, people

        if person_id:
            return people.add_sample_from_file(person_id, path)
        if not (name or "").strip():
            raise ValueError("name required")
        speech = people.speech_only(audio.decode(Path(path))[0])
        if len(speech) / people.SR < people.MIN_SPEECH:  # nothing is created for a too short sample
            people.too_short(speech)
        pid = people.create_person(name)["id"]
        return people._enroll(pid, speech, "file:" + Path(path).name, people.MIN_SPEECH)

    def start_recording(self) -> dict:
        from . import people

        return people.start_recording()

    def recording_status(self) -> dict:
        from . import people

        return people.recording_status()

    def stop_recording(self, person_id: str | None = None, name: str | None = None) -> dict:
        from . import people

        return people.stop_recording(person_id, name)

    def cancel_recording(self) -> dict:
        from . import people

        return people.cancel_recording()

    def save_speaker_as_person(self, job_id: str, speaker: int, person_id: str | None = None,
                               name: str | None = None) -> dict:
        from . import people

        _job(job_id)
        return people.add_sample_from_job(job_id, int(speaker), person_id or None, name)

    # ---- glossary (names and terms the speech model spells wrong)
    def get_glossary(self) -> dict:
        from . import glossary

        return glossary.get()

    def set_glossary_terms(self, terms: list) -> dict:
        from . import glossary

        return glossary.set_terms([str(t) for t in terms])

    def add_glossary_fix(self, wrong: str, right: str) -> dict:
        from . import glossary

        return glossary.add_fix(str(wrong), str(right), manual=True)

    def remove_glossary_fix(self, wrong: str) -> dict:
        from . import glossary

        return glossary.remove_fix(str(wrong))

    def confirm_person(self, person_id: str) -> dict:
        from . import people

        return people.confirm_person(person_id)

    def rematch_job(self, job_id: str) -> dict:
        from . import people

        _job(job_id)
        return people.rematch_job(job_id)

    def accept_suggestion(self, job_id: str, speaker: int, person_id: str) -> dict:
        from . import people

        _job(job_id)
        return people.accept_suggestion(job_id, int(speaker), person_id)

    def accept_name_suggestion(self, job_id: str, speaker: int, name: str) -> dict:
        import json

        _job(job_id)
        name = name.strip()
        if not name:
            raise ValueError("empty name")
        job = store.save_edits(job_id, None, {int(speaker): name[:80]})
        path = store.job_path(job_id) / "analysis.json"
        try:
            data = json.loads(path.read_text("utf-8"))
            data["name_suggestions"] = [x for x in data.get("name_suggestions", []) if x.get("speaker") != int(speaker)]
            path.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
        except (OSError, ValueError):
            pass
        return job
