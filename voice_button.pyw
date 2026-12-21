# VoiceButton — локальный голосовой ввод для Windows.
# Речь распознаёт Whisper (faster-whisper) на этом ПК: на видеокарте NVIDIA, иначе на процессоре.
# Фразы режутся по паузам (Silero VAD) и сразу печатаются в активное окно,
# по окончании записи текст можно скопировать в буфер и дописать в .txt.
import ctypes
import datetime
import glob
import json
import os
import queue
import sys
import threading
import tkinter as tk
from ctypes import wintypes
from tkinter import filedialog

APP = "VoiceButton"
DATA = os.path.join(os.environ["LOCALAPPDATA"], APP)
os.makedirs(DATA, exist_ok=True)
if sys.stderr is None:  # exe без консоли: без этого tqdm/print внутри библиотек падают
    sys.stdout = sys.stderr = open(os.path.join(DATA, "log.txt"), "a", encoding="utf-8", buffering=1)
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# Повторный запуск закрывает прежнее окно и занимает его место.
_mutex = kernel32.CreateMutexW(None, True, "VoiceButton.SingleInstance")
if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
    old = user32.FindWindowW(None, APP)
    if old:
        user32.PostMessageW(old, 0x0010, 0, 0)  # WM_CLOSE
    if kernel32.WaitForSingleObject(_mutex, 5000) not in (0, 0x80):
        sys.exit()

ctypes.windll.shcore.SetProcessDpiAwareness(2)


def add_cuda_dlls():
    """CUDA-библиотеки из пакетов nvidia-* (в exe они лежат в _MEIPASS/nvidia)."""
    roots = [os.path.join(sys._MEIPASS, "nvidia")] if hasattr(sys, "_MEIPASS") else []
    try:
        import nvidia

        roots += list(nvidia.__path__)
    except ImportError:
        pass
    for d in (d for r in roots for d in glob.glob(os.path.join(r, "*", "bin"))):
        os.add_dll_directory(d)
        os.environ["PATH"] = d + os.pathsep + os.environ["PATH"]


add_cuda_dlls()

import numpy as np  # noqa: E402
import sounddevice as sd  # noqa: E402

RATE, BLOCK = 16000, 512  # Silero VAD ждёт блоки по 512 сэмплов при 16 кГц
MODELS = {"large-v3-turbo": "Точная (large-v3-turbo)", "small": "Быстрая (small)"}
LANGS = {"ru": "Русский", "en": "English", "": "Авто"}
# Whisper иногда «слышит» в шуме фразы из субтитров, на которых учился.
JUNK = ("субтитры", "продолжение следует", "спасибо за просмотр", "dimatorzok", "редактор субтитров")

# ---------- печать в активное окно ----------


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class MOUSEINPUT(ctypes.Structure):  # нужна только ради правильного размера INPUT
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]

    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


def type_text(text):
    """Печатает текст как ввод с клавиатуры, Unicode — не зависит от раскладки."""
    units = np.frombuffer(text.encode("utf-16-le"), dtype="<u2")
    events = (INPUT * (len(units) * 2))()
    for i, u in enumerate(units):
        for j, flags in enumerate((0x0004, 0x0004 | 0x0002)):  # KEYEVENTF_UNICODE, + KEYUP
            ev = events[i * 2 + j]
            ev.type, ev.ki.wScan, ev.ki.dwFlags = 1, int(u), flags
    user32.SendInput(len(events), events, ctypes.sizeof(INPUT))


# ---------- настройки ----------

SETTINGS = os.path.join(DATA, "settings.json")
DEFAULTS = {"live": True, "clip": False, "txt": False, "path": os.path.join(os.path.expanduser("~"), "Documents", "диктовка.txt"),
            "model": "large-v3-turbo", "lang": "ru", "x": None, "y": None}


def load_settings():
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            return {**DEFAULTS, **json.load(f)}
    except (OSError, ValueError):
        return dict(DEFAULTS)


# ---------- распознавание ----------


class Engine:
    def __init__(self, ui):
        self.ui = ui  # ui(fn): выполнить fn в главном потоке
        self.model = None
        self.device = ""
        self.audio = queue.Queue()
        self.stream = None
        self.lang = "ru"
        self.on_text = self.on_done = lambda *_: None

    def load(self, name, on_ready):
        def run():
            from faster_whisper import WhisperModel
            import ctranslate2

            self.model = None
            model, device = None, "cpu"
            if ctranslate2.get_cuda_device_count() > 0:
                try:
                    model = WhisperModel(name, device="cuda", compute_type="float16")
                    model.transcribe(np.zeros(RATE, dtype="float32"), language="ru")  # проверка cuDNN сразу
                    device = "видеокарта"
                except Exception as e:
                    print("CUDA недоступна:", repr(e))
                    model = None
            if model is None:
                model, device = WhisperModel(name, device="cpu", compute_type="int8"), "процессор"
            self.model, self.device = model, device
            self.ui(on_ready)

        def guarded():
            try:
                run()
            except Exception as e:
                print("Ошибка загрузки:", repr(e))
                self.ui(lambda err=e: on_ready(err))

        threading.Thread(target=guarded, daemon=True).start()

    def start(self):
        self.stream = sd.InputStream(samplerate=RATE, channels=1, dtype="float32", blocksize=BLOCK,
                                     callback=lambda data, *_: self.audio.put(data[:, 0].copy()))
        self.stream.start()

    def stop(self):
        if self.stream:
            self.stream.stop()
            self.stream.close()
            self.stream = None
            self.audio.put(None)  # сигнал: дописать последнюю фразу и закончить сессию

    def listen_loop(self):
        from faster_whisper.vad import get_vad_model

        vad = get_vad_model()
        recent, buf, speaking, silence = [], [], False, 0
        while True:
            block = self.audio.get()
            if block is None:
                if speaking:
                    self.transcribe(np.concatenate(buf))
                recent, buf, speaking, silence = [], [], False, 0
                self.ui(self.on_done)
                continue
            recent = (recent + [block])[-4:]
            prob = float(np.ravel(vad(np.concatenate(recent)))[-1])
            if prob > 0.5:
                if not speaking:
                    buf = buf[-10:]  # ~0.3 с до начала речи, чтобы не съесть первый звук
                speaking, silence = True, 0
                buf.append(block)
            elif speaking:
                buf.append(block)
                silence += 1
                seconds = len(buf) * BLOCK / RATE
                if silence * BLOCK / RATE >= 0.7 or seconds >= 25:
                    self.transcribe(np.concatenate(buf))
                    buf, speaking, silence = [], False, 0
            else:
                buf = (buf + [block])[-10:]

    def transcribe(self, audio):
        if len(audio) < RATE * 0.3:
            return
        try:
            segments, _ = self.model.transcribe(audio, language=self.lang or None, beam_size=5,
                                                condition_on_previous_text=False)
            parts = [s.text.strip() for s in segments if not (s.no_speech_prob > 0.6 and s.avg_logprob < -1)]
        except Exception as e:
            print("Ошибка распознавания:", repr(e))
            return
        text = " ".join(p for p in parts if p).strip()
        if text and not any(j in text.lower() for j in JUNK):
            self.ui(lambda: self.on_text(text))


# ---------- окно ----------

BG, PANEL, FG, MUTED, ACCENT, REC = "#1e1f22", "#2b2d31", "#f2f3f5", "#a0a4ab", "#5865f2", "#da373c"


class App:
    def __init__(self):
        self.s = load_settings()
        self.root = root = tk.Tk()
        root.title(APP)
        root.configure(bg=BG, padx=14, pady=12)
        root.attributes("-topmost", True)
        root.resizable(False, False)
        if self.s["x"] is not None:
            root.geometry(f"+{self.s['x']}+{self.s['y']}")
        if hasattr(sys, "_MEIPASS"):
            root.iconbitmap(os.path.join(sys._MEIPASS, "icon.ico"))
        elif os.path.exists("icon.ico"):
            root.iconbitmap("icon.ico")

        self.ui_q = queue.Queue()
        self.engine = Engine(self.ui_q.put)
        self.engine.lang = self.s["lang"]
        self.engine.on_text, self.engine.on_done = self.on_text, self.on_done
        self.recording = False
        self.session = []

        font, small = ("Segoe UI", 11), ("Segoe UI", 9)
        opts = dict(bg=BG, fg=FG, selectcolor=PANEL, activebackground=BG, activeforeground=FG, font=font,
                    anchor="w", highlightthickness=0, bd=0)

        top = tk.Frame(root, bg=BG)
        top.pack(fill="x")
        self.btn = tk.Button(top, text="●  Начать запись", font=("Segoe UI Semibold", 12), width=18, bd=0,
                             fg="white", bg=ACCENT, activebackground=ACCENT, activeforeground="white",
                             cursor="hand2", command=self.toggle, state="disabled")
        self.btn.pack(side="left", ipady=6)
        self.status = tk.Label(top, text="", bg=BG, fg=MUTED, font=small, justify="left", wraplength=260)
        self.status.pack(side="left", padx=12)
        self.hint = tk.Label(root, text="Ctrl+Alt+Пробел — старт/стоп из любого окна", bg=BG, fg=MUTED, font=small,
                             anchor="w")
        self.hint.pack(fill="x", pady=(6, 8))

        self.v = {k: tk.BooleanVar(value=self.s[k]) for k in ("live", "clip", "txt")}
        tk.Checkbutton(root, text="Печатать сразу в активное окно", variable=self.v["live"], command=self.save, **opts).pack(fill="x")
        tk.Checkbutton(root, text="Копировать в буфер после записи", variable=self.v["clip"], command=self.save, **opts).pack(fill="x")
        row = tk.Frame(root, bg=BG)
        row.pack(fill="x")
        tk.Checkbutton(row, text="Дописывать в файл:", variable=self.v["txt"], command=self.save, **opts).pack(side="left")
        tk.Button(row, text="Выбрать…", font=small, bd=0, bg=PANEL, fg=FG, activebackground=PANEL, activeforeground=FG,
                  cursor="hand2", command=self.pick_file).pack(side="right", ipadx=6)
        self.path_lbl = tk.Label(root, bg=BG, fg=MUTED, font=small, anchor="w")
        self.path_lbl.pack(fill="x", padx=(24, 0))
        self.show_path()

        self.model_v = tk.StringVar(value=self.s["model"])
        self.lang_v = tk.StringVar(value=self.s["lang"])
        for title, var, choices, cmd in (("Модель", self.model_v, MODELS, self.reload),
                                         ("Язык", self.lang_v, LANGS, self.save)):
            row = tk.Frame(root, bg=BG)
            row.pack(fill="x", pady=(8, 0))
            tk.Label(row, text=title, bg=BG, fg=MUTED, font=small, width=7, anchor="w").pack(side="left")
            for value, label in choices.items():
                tk.Radiobutton(row, text=label, value=value, variable=var, command=cmd, **{**opts, "font": small}).pack(side="left", padx=(0, 10))

        self.text = tk.Text(root, height=9, width=52, wrap="word", bg=PANEL, fg=FG, insertbackground=FG, bd=0,
                            font=font, padx=8, pady=6, highlightthickness=0)
        self.text.pack(fill="both", pady=(10, 6))
        row = tk.Frame(root, bg=BG)
        row.pack(fill="x")
        for label, cmd in (("Копировать всё", self.copy_all), ("Очистить", lambda: self.text.delete("1.0", "end"))):
            tk.Button(row, text=label, font=small, bd=0, bg=PANEL, fg=FG, activebackground=PANEL, activeforeground=FG,
                      cursor="hand2", command=cmd).pack(side="left", padx=(0, 8), ipadx=8, ipady=2)

        # Окно не забирает фокус при клике: текст печатается туда, где был курсор.
        root.update_idletasks()
        self.hwnd = user32.GetParent(root.winfo_id())
        ex = user32.GetWindowLongW(self.hwnd, -20)
        user32.SetWindowLongW(self.hwnd, -20, ex | 0x08000000 | 0x00040000)  # NOACTIVATE | APPWINDOW (видно в панели задач)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(self.hwnd, 20, ctypes.byref(ctypes.c_int(1)), 4)  # тёмный заголовок

        root.protocol("WM_DELETE_WINDOW", self.quit)
        threading.Thread(target=self.engine.listen_loop, daemon=True).start()
        threading.Thread(target=self.hotkey_loop, daemon=True).start()
        self.reload()
        self.pump()

    # --- служебное ---
    def pump(self):
        while not self.ui_q.empty():
            self.ui_q.get()()
        self.root.after(30, self.pump)

    def set_status(self, text, color=MUTED):
        self.status.config(text=text, fg=color)

    def save(self):
        self.s.update({k: v.get() for k, v in self.v.items()}, model=self.model_v.get(), lang=self.lang_v.get(),
                      x=self.root.winfo_x(), y=self.root.winfo_y())
        self.engine.lang = self.s["lang"]
        with open(SETTINGS, "w", encoding="utf-8") as f:
            json.dump(self.s, f, ensure_ascii=False, indent=1)

    def show_path(self):
        self.path_lbl.config(text=self.s["path"])

    def pick_file(self):
        path = filedialog.asksaveasfilename(title="Куда дописывать текст", defaultextension=".txt",
                                            initialfile=os.path.basename(self.s["path"]),
                                            initialdir=os.path.dirname(self.s["path"]),
                                            filetypes=[("Текст", "*.txt")], confirmoverwrite=False)
        if path:
            self.s["path"] = os.path.normpath(path)
            self.v["txt"].set(True)
            self.show_path()
            self.save()

    def reload(self):
        if self.recording:
            self.model_v.set(self.s["model"])
            return
        self.save()
        self.btn.config(state="disabled")
        self.set_status("Загружаю модель… При первом запуске она скачивается (до 1,6 ГБ), это займёт пару минут.")
        self.engine.load(self.s["model"], self.on_ready)

    def on_ready(self, error=None):
        if error:
            self.set_status(f"Не удалось загрузить модель: {error}", REC)
            return
        self.btn.config(state="normal")
        self.set_status(f"Готово. Распознаёт {self.engine.device}.")

    def hotkey_loop(self):
        if not user32.RegisterHotKey(None, 1, 0x4000 | 0x0002 | 0x0001, 0x20):  # NOREPEAT | CTRL | ALT, пробел
            self.ui_q.put(lambda: self.hint.config(text="Ctrl+Alt+Пробел занят другой программой — жмите кнопку", fg=REC))
            return
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == 0x0312:  # WM_HOTKEY
                self.ui_q.put(self.toggle)

    # --- запись ---
    def toggle(self):
        if self.engine.model is None or str(self.btn["state"]) == "disabled":
            return
        if self.recording:
            self.recording = False
            self.engine.stop()
            self.btn.config(text="…", state="disabled", bg=ACCENT, activebackground=ACCENT)
            self.set_status("Дописываю последнюю фразу…")
            return
        try:
            self.engine.start()
        except Exception as e:
            self.set_status(f"Микрофон недоступен: {e}", REC)
            return
        self.recording, self.session = True, []
        self.btn.config(text="■  Остановить", bg=REC, activebackground=REC)
        self.set_status("Слушаю. Говорите — текст появится после короткой паузы.")

    def on_text(self, text):
        chunk = (" " if self.session else "") + text
        self.session.append(text)
        self.text.insert("end", chunk)
        self.text.see("end")
        if self.v["live"].get():
            if user32.GetForegroundWindow() == self.hwnd:
                self.set_status("Не напечатал: активно окно VoiceButton. Кликните в нужное поле.", REC)
            else:
                type_text(chunk)

    def on_done(self):
        full = " ".join(self.session)
        self.text.insert("end", "\n\n")
        done = []
        if full and self.v["clip"].get():
            self.root.clipboard_clear()
            self.root.clipboard_append(full)
            done.append("скопировано в буфер")
        if full and self.v["txt"].get():
            try:
                with open(self.s["path"], "a", encoding="utf-8") as f:
                    f.write(f"[{datetime.datetime.now():%d.%m.%Y %H:%M}]\n{full}\n\n")
                done.append("дописано в файл")
            except OSError as e:
                self.set_status(f"Не удалось записать файл: {e}", REC)
                return
        self.btn.config(text="●  Начать запись", state="normal")
        self.set_status(("Готово: " + ", ".join(done) + ".") if done else ("Готово." if full else "Речь не распознана."))

    def copy_all(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.text.get("1.0", "end").strip())
        self.set_status("Весь текст скопирован в буфер.")

    def quit(self):
        self.engine.stop()
        self.save()
        self.root.destroy()


if __name__ == "__main__":
    App().root.mainloop()
