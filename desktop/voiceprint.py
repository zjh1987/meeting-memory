"""声纹登记窗口：照读文本、直接用麦克风录音并上传。"""

import logging
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path

import customtkinter as ctk
from tkinter import messagebox

from api import ApiError
from recorder import RecorderError, WavRecorder

BG = "#F2F2F7"
CARD = "#FFFFFF"
INPUT_BG = "#F2F2F7"
TEXT = "#1C1C1E"
MUTED = "#8E8E93"
BLUE = "#007AFF"
BLUE_HOVER = "#0066D6"
DANGER = "#FF3B30"
DANGER_HOVER = "#D92D22"
GREEN = "#34C759"
SEPARATOR = "#E5E5EA"
FAMILY = "Microsoft YaHei UI" if os.name == "nt" else "Noto Sans CJK SC"
MAX_SECONDS = 45

FALLBACK_PASSAGE = (
    "在清晨的阳光下，我们沿着河边慢慢走着，聊起最近的工作和生活。"
    "天气不冷不热，远处传来孩子们的笑声，大家的心情都很轻松。"
    "声音是每个人独有的名片。无论是会议室里的讨论，还是电话中的问候，"
    "熟悉的声音总能让人立刻想起对方。现在，请用平时说话的语速和音量，"
    "把这段话自然、完整、清楚地读一遍。"
)


class VoiceprintDialog:
    def __init__(self, app):
        self.app = app
        self.recorder = WavRecorder()
        self.path: Path | None = None
        self.recording = False
        self.closed = False
        self.started_at = 0.0
        self.max_seconds = MAX_SECONDS

        self.window = ctk.CTkToplevel(app.root)
        self.window.title("声纹登记")
        self.window.configure(fg_color=BG)
        self.window.geometry("580x620")
        self.window.minsize(520, 560)
        self.window.transient(app.root)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        try:
            self.window.grab_set()
        except Exception:
            pass
        self._build()
        self.window.after(50, self._fetch_passage)

    def _build(self) -> None:
        card = ctk.CTkFrame(self.window, fg_color=CARD, corner_radius=18)
        card.pack(fill="both", expand=True, padx=16, pady=16)
        body = ctk.CTkFrame(card, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=18, pady=16)

        ctk.CTkLabel(body, text="登记声纹", text_color=TEXT,
                     font=ctk.CTkFont(family=FAMILY, size=20,
                                      weight="bold")).pack(anchor="w")
        ctk.CTkLabel(
            body, text="填写姓名后照着下面的文字朗读，录 2-3 段效果更好。",
            text_color=MUTED, font=ctk.CTkFont(family=FAMILY, size=11),
            justify="left", wraplength=480).pack(anchor="w", pady=(4, 12))

        ctk.CTkLabel(body, text="姓名", text_color=MUTED, height=16,
                     font=ctk.CTkFont(family=FAMILY, size=11)).pack(anchor="w")
        self.name_entry = ctk.CTkEntry(
            body, height=36, corner_radius=10, fg_color=INPUT_BG,
            border_width=0, text_color=TEXT, font=ctk.CTkFont(
                family=FAMILY, size=13),
            placeholder_text="例如：张敏")
        self.name_entry.pack(fill="x", pady=(2, 12))

        ctk.CTkLabel(body, text="朗读文本", text_color=MUTED, height=16,
                     font=ctk.CTkFont(family=FAMILY, size=11)).pack(anchor="w")
        self.passage = ctk.CTkTextbox(
            body, height=150, corner_radius=10, fg_color=INPUT_BG,
            border_width=0, text_color=TEXT, font=ctk.CTkFont(
                family=FAMILY, size=13), wrap="word")
        self.passage.pack(fill="x", pady=(2, 6))
        self._set_passage("正在加载朗读文本…")

        self.timer_label = ctk.CTkLabel(
            body, text="00:00", text_color=TEXT,
            font=ctk.CTkFont(family=FAMILY, size=26, weight="bold"))
        self.timer_label.pack(pady=(10, 2))
        self.level_bar = ctk.CTkProgressBar(
            body, height=6, corner_radius=3, fg_color=SEPARATOR,
            progress_color=BLUE)
        self.level_bar.set(0)
        self.level_bar.pack(fill="x")

        self.status = ctk.CTkLabel(
            body, text="准备就绪", text_color=MUTED,
            font=ctk.CTkFont(family=FAMILY, size=11),
            justify="center", wraplength=480)
        self.status.pack(fill="x", pady=(6, 8))

        controls = ctk.CTkFrame(body, fg_color="transparent")
        controls.pack(fill="x")
        self.record_btn = ctk.CTkButton(
            controls, text="开始录音", height=40, corner_radius=12,
            fg_color=BLUE, hover_color=BLUE_HOVER,
            font=ctk.CTkFont(family=FAMILY, size=13, weight="bold"),
            command=self.start_recording)
        self.record_btn.pack(side="left", fill="x", expand=True)
        self.stop_btn = ctk.CTkButton(
            controls, text="停止", width=78, height=40, corner_radius=12,
            fg_color="#E9E9EE", hover_color="#DEDEE3", text_color=TEXT,
            font=ctk.CTkFont(family=FAMILY, size=13),
            command=self.stop_recording, state="disabled")
        self.stop_btn.pack(side="left", padx=8)
        self.upload_btn = ctk.CTkButton(
            controls, text="上传登记", width=100, height=40,
            corner_radius=12, fg_color=GREEN, hover_color="#2AAE4B",
            font=ctk.CTkFont(family=FAMILY, size=13, weight="bold"),
            command=self.upload, state="disabled")
        self.upload_btn.pack(side="left")

        ctk.CTkLabel(
            body, text="建议每段 5-30 秒，只有一个人说话，尽量无背景音乐。"
                       "登记后可在网页“声纹库”或本窗口继续追加样本。",
            text_color=MUTED, font=ctk.CTkFont(family=FAMILY, size=10),
            justify="left", wraplength=480).pack(anchor="w", pady=(10, 0))

    def _set_passage(self, text: str) -> None:
        self.passage.configure(state="normal")
        self.passage.delete("1.0", "end")
        self.passage.insert("1.0", text)
        self.passage.configure(state="disabled")

    def _fetch_passage(self) -> None:
        def worker() -> None:
            data = {}
            try:
                if self.app.api is not None:
                    data = self.app.api.passage()
            except Exception:
                logging.exception("load voiceprint passage failed")
            if not self.closed:
                try:
                    self.window.after(0, self._apply_passage, data)
                except Exception:
                    pass

        threading.Thread(target=worker, daemon=True).start()

    def _apply_passage(self, data: dict) -> None:
        text = str((data or {}).get("text") or FALLBACK_PASSAGE)
        self._set_passage(text)
        try:
            self.max_seconds = int((data or {}).get("max_seconds") or MAX_SECONDS)
        except (TypeError, ValueError):
            self.max_seconds = MAX_SECONDS
        self.max_seconds = min(max(self.max_seconds, 10), 120)

    def _set_status(self, text: str, kind: str = "muted") -> None:
        colors = {"muted": MUTED, "ok": GREEN, "error": DANGER}
        self.status.configure(text=text, text_color=colors.get(kind, MUTED))

    def start_recording(self) -> None:
        if self.recording:
            return
        if self.app.recorder.active:
            messagebox.showwarning(
                "声纹登记", "会议录音正在进行，请先结束录音再登记声纹。",
                parent=self.window)
            return
        device = self.app._selected_device()
        if device is None:
            self._set_status("未找到可用的录音设备，请检查麦克风。", "error")
            return
        self.path = Path(tempfile.gettempdir()) / (
            "meeting-memory-voice-" + uuid.uuid4().hex[:8] + ".wav")
        try:
            self.recorder.start(self.path, device.index)
        except RecorderError as exc:
            self._set_status(str(exc), "error")
            return
        self.recording = True
        self.started_at = time.perf_counter()
        self.record_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.upload_btn.configure(state="disabled")
        self._set_status("正在录音，请照着文字自然朗读…")
        self._tick()

    def _tick(self) -> None:
        if not self.recording or self.closed:
            return
        elapsed = self.recorder.elapsed()
        self.timer_label.configure(
            text=f"{int(elapsed) // 60:02d}:{int(elapsed) % 60:02d}")
        self.level_bar.set(min(max(self.recorder.level, 0.0), 1.0))
        if elapsed >= self.max_seconds:
            self._set_status(f"已达到 {self.max_seconds} 秒，自动停止。", "ok")
            self.stop_recording()
            return
        self.window.after(100, self._tick)

    def stop_recording(self) -> None:
        if not self.recording:
            return
        self.recording = False
        try:
            duration = self.recorder.stop()
        except RecorderError as exc:
            self._set_status(str(exc), "error")
            self._reset_buttons()
            return
        self.level_bar.set(0)
        path = self.path
        if duration < 1.0:
            if path is not None:
                path.unlink(missing_ok=True)
            self.path = None
            self.timer_label.configure(text="00:00")
            self._set_status("录音太短，请至少朗读 1 秒后重试。", "error")
            self._reset_buttons()
            return
        self.timer_label.configure(
            text=f"{int(duration) // 60:02d}:{int(duration) % 60:02d}")
        self._set_status(f"已录制 {duration:.1f} 秒，填写姓名后点击“上传登记”。",
                         "ok")
        self.record_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        self.upload_btn.configure(state="normal")

    def _reset_buttons(self) -> None:
        self.record_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        self.upload_btn.configure(
            state="normal" if self.path is not None else "disabled")

    def upload(self) -> None:
        name = self.name_entry.get().strip()
        if not name:
            self._set_status("请先填写姓名。", "error")
            return
        path = self.path
        if path is None or not path.exists():
            self._set_status("请先录制一段声音。", "error")
            return
        api = self.app.api
        if api is None:
            self._set_status("登录状态已失效，请重新登录。", "error")
            return
        self.record_btn.configure(state="disabled")
        self.stop_btn.configure(state="disabled")
        self.upload_btn.configure(state="disabled")
        self._set_status("正在提取声纹并上传，请稍候…")

        def worker() -> None:
            try:
                result = api.upload_voiceprint(name, str(path))
            except ApiError as exc:
                self._after_upload(False, exc.message)
                return
            except Exception as exc:
                logging.exception("upload voiceprint failed")
                self._after_upload(False, f"上传失败：{exc}")
                return
            self._after_upload(True, "", result)

        threading.Thread(target=worker, daemon=True).start()

    def _after_upload(self, ok: bool, message: str,
                      result: dict | None = None) -> None:
        if self.closed:
            return
        try:
            self.window.after(0, self._upload_done, ok, message, result)
        except Exception:
            pass

    def _upload_done(self, ok: bool, message: str,
                     result: dict | None) -> None:
        if ok:
            saved = int((result or {}).get("saved") or 1)
            self._set_status(f"登记成功，已保存 {saved} 段样本。可以继续录音登记下一段。",
                             "ok")
            if self.path is not None:
                self.path.unlink(missing_ok=True)
            self.path = None
            self.timer_label.configure(text="00:00")
            self.name_entry.delete(0, "end")
        else:
            self._set_status(message, "error")
        self._reset_buttons()

    def close(self) -> None:
        if self.closed:
            return
        if self.recording:
            self.recording = False
            try:
                self.recorder.stop()
            except Exception:
                pass
        if self.path is not None:
            self.path.unlink(missing_ok=True)
            self.path = None
        self.closed = True
        if getattr(self.app, "voiceprint_dialog", None) is self:
            self.app.voiceprint_dialog = None
        try:
            self.window.grab_release()
        except Exception:
            pass
        self.window.destroy()
