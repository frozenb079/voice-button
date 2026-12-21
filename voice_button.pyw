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
import random
import threading
import time
import tkinter as tk
import tkinter.font
from ctypes import wintypes
from math import cos as math_cos, sin as math_sin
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
DEFAULTS = {
    "live": True, "clip": False, "txt": False,
    "path": os.path.join(os.path.expanduser("~"), "Documents", "диктовка.txt"),
    "model": "large-v3-turbo", "lang": "ru", "compute": "auto", "mic": "",
    "threshold": 0.5, "pause": 0.7, "beam": 5, "prompt": "",
    "theme": "dark", "accent": "#5b7cfa", "words": 0, "x": None, "y": None,
}


def load_settings():
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            return {**DEFAULTS, **json.load(f)}
    except (OSError, ValueError):
        return dict(DEFAULTS)


def input_devices():
    """Микрофоны одного аудио-API (того же, что у системного по умолчанию) — без дублей MME/WASAPI."""
    try:
        api = sd.query_devices(kind="input")["hostapi"]
        return [d["name"] for d in sd.query_devices() if d["max_input_channels"] > 0 and d["hostapi"] == api]
    except Exception:
        return []


def device_index(name):
    if not name:
        return None
    api = sd.query_devices(kind="input")["hostapi"]
    for i, d in enumerate(sd.query_devices()):
        if d["name"] == name and d["max_input_channels"] > 0 and d["hostapi"] == api:
            return i
    return None  # микрофон отключили — берём системный


# ---------- распознавание ----------

from tqdm import tqdm as _tqdm  # noqa: E402

_DEVNULL = open(os.devnull, "w")


class DownloadProgress(_tqdm):
    """Подставляется в huggingface_hub вместо tqdm и копит скачанные байты для шкалы в окне."""

    bars = []

    def __init__(self, *args, **kwargs):
        kwargs.pop("name", None)
        kwargs.update(file=_DEVNULL, disable=False)
        super().__init__(*args, **kwargs)
        DownloadProgress.bars.append(self)

    @classmethod
    def snapshot(cls):
        """(скачано, всего) байт по самой крупной шкале — это и есть файлы модели."""
        sized = [b for b in cls.bars if b.unit == "B" and b.total]
        if not sized:
            return 0, 0
        bar = max(sized, key=lambda b: b.total)
        return bar.n, bar.total



class Engine:
    def __init__(self, ui, cfg=None):
        self.ui = ui  # ui(fn): выполнить fn в главном потоке
        self.cfg = cfg if cfg is not None else dict(DEFAULTS)  # общий словарь с окном настроек
        self.model = None
        self.device = ""
        self.audio = queue.Queue()
        self.stream = None
        self.level, self.last_speech = 0.0, 0.0
        self.on_text = self.on_done = lambda *_: None

    def load(self, on_ready):
        name, compute = self.cfg["model"], self.cfg["compute"]

        def run():
            from faster_whisper import WhisperModel
            import faster_whisper.utils
            import ctranslate2

            # shortcut: faster-whisper 1.2.1 жёстко передаёт в загрузчик disabled_tqdm; при обновлении — проверить
            faster_whisper.utils.disabled_tqdm = DownloadProgress
            DownloadProgress.bars = []
            self.model = None
            model, device = None, "процессор"
            if compute != "cpu" and ctranslate2.get_cuda_device_count() > 0:
                try:
                    model = WhisperModel(name, device="cuda", compute_type="float16")
                    model.transcribe(np.zeros(RATE, dtype="float32"), language="ru")  # проверка cuDNN сразу
                    device = "видеокарта"
                except Exception as e:
                    print("CUDA недоступна:", repr(e))
                    model = None
            if model is None:
                model = WhisperModel(name, device="cpu", compute_type="int8")
            self.model, self.device = model, device
            self.ui(on_ready)

        def guarded():
            try:
                run()
            except Exception as e:
                print("Ошибка загрузки:", repr(e))
                self.ui(lambda err=e: on_ready(err))

        threading.Thread(target=guarded, daemon=True).start()

    def open_stream(self, on_block):
        def callback(data, *_):
            block = data[:, 0].copy()
            self.level = float(np.sqrt(np.mean(block ** 2)))  # громкость для анимации
            on_block(block)

        self.level = 0.0
        stream = sd.InputStream(samplerate=RATE, channels=1, dtype="float32", blocksize=BLOCK, callback=callback,
                                device=device_index(self.cfg["mic"]))
        stream.start()
        return stream

    def start(self):
        self.last_speech = time.time()
        self.stream = self.open_stream(self.audio.put)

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
            if prob > self.cfg["threshold"]:
                self.last_speech = time.time()
                if not speaking:
                    buf = buf[-10:]  # ~0.3 с до начала речи, чтобы не съесть первый звук
                speaking, silence = True, 0
                buf.append(block)
            elif speaking:
                buf.append(block)
                silence += 1
                seconds = len(buf) * BLOCK / RATE
                if silence * BLOCK / RATE >= self.cfg["pause"] or seconds >= 25:
                    self.transcribe(np.concatenate(buf))
                    buf, speaking, silence = [], False, 0
            else:
                buf = (buf + [block])[-10:]

    def transcribe(self, audio):
        if len(audio) < RATE * 0.3:
            return
        try:
            segments, _ = self.model.transcribe(audio, language=self.cfg["lang"] or None, beam_size=int(self.cfg["beam"]),
                                                initial_prompt=self.cfg["prompt"].strip() or None,
                                                condition_on_previous_text=False)
            parts = [s.text.strip() for s in segments if not (s.no_speech_prob > 0.6 and s.avg_logprob < -1)]
        except Exception as e:
            print("Ошибка распознавания:", repr(e))
            return
        text = " ".join(p for p in parts if p).strip()
        if text and not any(j in text.lower() for j in JUNK):
            self.ui(lambda: self.on_text(text))


# ---------- окно ----------

import customtkinter as ctk  # noqa: E402
import darkdetect  # noqa: E402  (ставится вместе с customtkinter)

THEMES = {
    "dark": dict(bg="#141519", surface="#1d1e24", line="#2b2d35", text="#ececf1", muted="#8b8e99"),
    "light": dict(bg="#f4f5f7", surface="#ffffff", line="#e2e4e9", text="#17181c", muted="#6b6f7a"),
}
ACCENTS = ("#5b7cfa", "#9b6dff", "#1fae84", "#e9932b", "#e5528f")
REC, DONE = "#ef4565", "#2fbf8f"
CONFETTI = ACCENTS + (REC, DONE)
MODELS = {
    "large-v3-turbo": "Turbo — точно и быстро",
    "large-v3": "Large — максимум точности",
    "medium": "Medium — золотая середина",
    "small": "Small — для слабых ПК",
}
LANGS = {"ru": "Русский", "en": "English", "": "Авто"}
COMPUTE = {"auto": "Авто", "cuda": "Видеокарта", "cpu": "Процессор"}
THEME_NAMES = {"dark": "Тёмная", "light": "Светлая", "system": "Системная"}
EGGS = {"сделай бочку": "barrel", "запусти конфетти": "confetti"}  # фраза целиком — не печатается


def blend(a, b, t):
    """Смесь двух цветов: в Tk нет прозрачности, поэтому затухание — это смешивание с фоном."""
    ca, cb = (int(a[i:i + 2], 16) for i in (1, 3, 5)), (int(b[i:i + 2], 16) for i in (1, 3, 5))
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(ca, cb))


def plural(n, one, few, many):
    n = abs(n) % 100
    if 10 < n < 20:
        return many
    return one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many


def mb(n):
    return f"{n / 2**30:.1f} ГБ".replace(".", ",") if n >= 2**30 else f"{round(n / 2**20)} МБ"


def normalize(text):
    return "".join(ch for ch in text.lower() if ch.isalnum() or ch == " ").strip()


assert plural(1, "слово", "слова", "слов") == "слово" and plural(12, "слово", "слова", "слов") == "слов"
assert plural(23, "слово", "слова", "слов") == "слова" and normalize("Сделай бочку!") == "сделай бочку"
assert blend("#000000", "#ffffff", 0.5) == "#808080"
assert mb(1_700_000_000) == "1,6 ГБ" and mb(5 * 2**20) == "5 МБ"


class App:
    W, H = 440, 640  # окно в логических пикселях
    HEAD, R, CX = 118, 34, 62  # шапка, радиус и центр шара

    def __init__(self):
        self.s = load_settings()
        self.root = root = ctk.CTk()
        root.title(APP)
        root.attributes("-topmost", True)
        root.resizable(False, False)
        root.geometry(f"{self.W}x{self.H}" + (f"+{self.s['x']}+{self.s['y']}" if self.s["x"] is not None else ""))
        icon = os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), "icon.ico")
        if os.path.exists(icon):
            root.after(300, lambda: root.iconbitmap(icon))  # CTk ставит свою иконку через 200 мс — перебиваем
        self.k = root._get_window_scaling()
        families = set(tk.font.families(root))
        self.font = "Segoe UI Variable Text" if "Segoe UI Variable Text" in families else "Segoe UI"
        self.display = next((f for f in ("Segoe UI Variable Display Semib", "Segoe UI Semibold") if f in families), "Segoe UI")

        self.ui_q = queue.Queue()
        self.engine = Engine(self.ui_q.put, self.s)
        self.engine.on_text, self.engine.on_done = self.on_text, self.on_done
        self.state = "loading"  # loading | idle | recording | finishing
        self.session, self.cat, self.title_clicks, self.nudged = [], False, [], False
        self.particles, self.flash = [], 0.0
        self.status = ("", "", False)
        self.page = "Диктовка"
        self.mic_stream, self.mic_until = None, 0.0
        self.hwnd = None
        self.hotkey_ok = True

        self.build()
        root.update_idletasks()
        self.hwnd = user32.GetParent(root.winfo_id())
        self.set_noactivate(self.page == "Диктовка")

        root.protocol("WM_DELETE_WINDOW", self.quit)
        threading.Thread(target=self.engine.listen_loop, daemon=True).start()
        threading.Thread(target=self.hotkey_loop, daemon=True).start()
        self.reload()
        self.pump()
        self.animate()

    # ---------- сборка интерфейса ----------
    def palette(self):
        mode = self.s["theme"]
        if mode == "system":
            mode = "light" if darkdetect.theme() == "Light" else "dark"
        return {**THEMES[mode], "accent": self.s["accent"], "mode": mode}

    def f(self, size, display=False):
        return ctk.CTkFont(self.display if display else self.font, size)

    def build(self):
        """Строит всё окно заново — так проще всего сменить тему и акцент на лету."""
        old = self.text.get("1.0", "end").strip() if getattr(self, "text", None) and not self.hint_shown() else ""
        for w in self.root.winfo_children():
            w.destroy()
        P = self.P = self.palette()
        ctk.set_appearance_mode(P["mode"])  # цвет заголовка окна и полос прокрутки
        self.root.configure(fg_color=P["bg"])
        self.root.grid_columnconfigure(0, weight=1)
        self.root.grid_rowconfigure(1, weight=1)

        self.tabs = ctk.CTkSegmentedButton(
            self.root, values=["Диктовка", "Настройки"], command=self.show_page, font=self.f(13), height=32,
            corner_radius=16, fg_color=P["surface"], unselected_color=P["surface"], selected_color=P["line"],
            selected_hover_color=P["line"], unselected_hover_color=P["line"], text_color=P["text"])
        self.tabs.grid(row=0, column=0, sticky="w", padx=20, pady=(16, 0))
        self.main = ctk.CTkFrame(self.root, fg_color="transparent")
        self.settings = ctk.CTkScrollableFrame(self.root, fg_color="transparent", scrollbar_button_color=P["line"],
                                               scrollbar_button_hover_color=P["muted"])
        self.build_main(old)
        self.build_settings()
        self.show_page(self.page)

    def build_main(self, old_text):
        P, k = self.P, self.k
        page = self.main
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(2, weight=1)
        self.c = tk.Canvas(page, width=(self.W - 40) * k, height=self.HEAD * k, bg=P["bg"], highlightthickness=0)
        self.c.grid(row=0, column=0, sticky="we")
        self.build_orb()
        x = (self.CX + self.R + 26) * k
        self.headline = self.c.create_text(x, self.HEAD / 2 * k + 2 * k, anchor="sw", fill=P["text"],
                                           font=(self.display, -round(20 * k)), width=(self.W - 40) * k - x)
        self.subline = self.c.create_text(x, self.HEAD / 2 * k + 8 * k, anchor="nw", fill=P["muted"],
                                          font=(self.font, -round(13 * k)), width=(self.W - 40) * k - x)
        self.c.tag_bind(self.headline, "<Button-1>", self.on_title_click)
        self.set_status(*self.status)

        self.dl_bar = ctk.CTkProgressBar(page, height=4, corner_radius=2, fg_color=P["surface"],
                                         progress_color=P["accent"])
        self.dl_bar.set(0)
        self.dl_bar.grid(row=1, column=0, sticky="we", pady=(0, 12))
        self.dl_bar.grid_remove()
        self.text = ctk.CTkTextbox(page, font=self.f(14), fg_color=P["surface"], text_color=P["text"],
                                   corner_radius=14, border_spacing=12, wrap="word", scrollbar_button_color=P["line"])
        self.text.grid(row=2, column=0, sticky="nsew", pady=(6, 0))
        self.text.tag_config("hint", foreground=P["muted"])
        if old_text:
            self.text.insert("1.0", old_text + " ")
        else:
            self.text.insert("1.0", "Здесь появится всё, что вы скажете.", "hint")

        foot = ctk.CTkFrame(page, fg_color="transparent")
        foot.grid(row=3, column=0, sticky="we", pady=(10, 0))
        self.stats = ctk.CTkLabel(foot, text="", font=self.f(12), text_color=P["muted"])
        self.stats.pack(side="left")
        btn = dict(font=self.f(12), width=0, height=28, corner_radius=14, fg_color="transparent",
                   hover_color=P["surface"], text_color=P["text"])
        ctk.CTkButton(foot, text="Очистить", command=self.clear, **btn).pack(side="right")
        ctk.CTkButton(foot, text="Копировать всё", command=self.copy_all, **btn).pack(side="right", padx=(0, 4))
        self.show_stats()

    def build_orb(self):
        c, k, cy, r = self.c, self.k, self.HEAD / 2 * self.k, self.R * self.k
        cx = self.CX * k
        self.center = (cx, cy)
        self.rings = [c.create_oval(0, 0, 0, 0, outline=self.P["bg"], width=max(1, round(1.5 * k))) for _ in range(3)]
        ear = lambda s: (cx + s * r * 0.92, cy - r * 0.3, cx + s * r * 0.78, cy - r * 1.22, cx + s * r * 0.22, cy - r * 0.92)
        self.ears = [c.create_polygon(*ear(s), fill=self.P["accent"], state="hidden", tags="orb") for s in (-1, 1)]
        self.orb = c.create_oval(cx - r, cy - r, cx + r, cy + r, fill=self.P["accent"], outline="", tags="orb")
        w, g = max(2, round(2.5 * k)), "#ffffff"
        c.create_line(cx, cy - 13 * k, cx, cy - 2 * k, width=12 * k, capstyle="round", fill=g, tags="orb")
        c.create_arc(cx - 12 * k, cy - 16 * k, cx + 12 * k, cy + 8 * k, start=180, extent=180, style="arc",
                     width=w, outline=g, tags="orb")
        c.create_line(cx, cy + 8 * k, cx, cy + 15 * k, width=w, fill=g, tags="orb")
        c.create_line(cx - 7 * k, cy + 15 * k, cx + 7 * k, cy + 15 * k, width=w, capstyle="round", fill=g, tags="orb")
        c.tag_bind("orb", "<Button-1>", lambda _: self.toggle())
        c.tag_bind("orb", "<Enter>", lambda _: c.config(cursor="hand2"))
        c.tag_bind("orb", "<Leave>", lambda _: c.config(cursor=""))

    def build_settings(self):
        P, page = self.P, self.settings
        page.grid_columnconfigure(0, weight=1)
        row = iter(range(100))

        def section(title):
            ctk.CTkLabel(page, text=title, font=self.f(13, True), text_color=P["text"], anchor="w").grid(
                row=next(row), column=0, sticky="we", padx=(2, 12), pady=(18, 6))
            card = ctk.CTkFrame(page, fg_color=P["surface"], corner_radius=14)
            card.grid(row=next(row), column=0, sticky="we", padx=(0, 12))
            card.grid_columnconfigure(0, weight=1)
            return card

        def line(card, r, label, widget, hint=None):
            ctk.CTkLabel(card, text=label, font=self.f(13), text_color=P["text"], anchor="w").grid(
                row=r, column=0, sticky="w", padx=16, pady=(12, 0 if hint else 12))
            widget.grid(row=r, column=1, sticky="e", padx=16, pady=(12, 0 if hint else 12))
            if hint:
                ctk.CTkLabel(card, text=hint, font=self.f(11), text_color=P["muted"], anchor="w", justify="left",
                             wraplength=340).grid(row=r + 1, column=0, columnspan=2, sticky="w", padx=16, pady=(0, 12))

        seg = dict(font=self.f(12), height=28, corner_radius=14, fg_color=P["line"], unselected_color=P["line"],
                   selected_color=P["accent"], selected_hover_color=P["accent"], unselected_hover_color=P["line"],
                   text_color=P["text"])
        menu = dict(font=self.f(12), dropdown_font=self.f(12), height=28, corner_radius=10, fg_color=P["line"],
                    button_color=P["line"], button_hover_color=P["muted"], text_color=P["text"],
                    dropdown_fg_color=P["surface"], dropdown_text_color=P["text"], dropdown_hover_color=P["line"],
                    dynamic_resizing=False)
        sw = dict(text="", width=44, switch_width=40, switch_height=22, progress_color=P["accent"],
                  fg_color=blend(P["line"], P["muted"], 0.25 if P["mode"] == "dark" else 0.6), button_color="#ffffff", button_hover_color="#ffffff")

        # --- куда отправлять текст ---
        card = section("Куда отправлять текст")
        self.v = {k: tk.BooleanVar(value=self.s[k]) for k in ("live", "clip", "txt")}
        line(card, 0, "Печатать в активное окно", ctk.CTkSwitch(card, variable=self.v["live"], command=self.save, **sw),
             "Каждая фраза появляется там, где стоит курсор")
        line(card, 2, "Копировать в буфер", ctk.CTkSwitch(card, variable=self.v["clip"], command=self.save, **sw),
             "Весь текст записи — после остановки")
        line(card, 4, "Дописывать в файл", ctk.CTkSwitch(card, variable=self.v["txt"], command=self.save, **sw))
        f = ctk.CTkFrame(card, fg_color="transparent")
        f.grid(row=5, column=0, columnspan=2, sticky="we", padx=16, pady=(0, 12))
        self.path_lbl = ctk.CTkLabel(f, text="", font=self.f(11), text_color=P["muted"], anchor="w")
        self.path_lbl.pack(side="left")
        ctk.CTkButton(f, text="Изменить", font=self.f(12), width=0, height=26, corner_radius=13, fg_color=P["line"],
                      hover_color=blend(P["line"], P["accent"], 0.3), text_color=P["text"],
                      command=self.pick_file).pack(side="right")
        self.show_path()

        # --- оформление ---
        card = section("Оформление")
        theme = ctk.CTkSegmentedButton(card, values=list(THEME_NAMES.values()), command=self.set_theme, **seg)
        theme.set(THEME_NAMES[self.s["theme"]])
        line(card, 0, "Тема", theme)
        sw_row = ctk.CTkFrame(card, fg_color="transparent")
        for color in ACCENTS:
            chosen = color == self.s["accent"]
            ctk.CTkButton(sw_row, text="", width=24, height=24, corner_radius=12, fg_color=color, hover_color=color,
                          border_width=3 if chosen else 0, border_color=P["text"],
                          command=lambda c=color: self.set_accent(c)).pack(side="left", padx=(8, 0))
        line(card, 1, "Акцент", sw_row)

        # --- микрофон ---
        card = section("Микрофон")
        names = ["Системный по умолчанию"] + input_devices()
        mic = ctk.CTkOptionMenu(card, values=names, width=230, command=self.set_mic, **menu)
        mic.set(self.s["mic"] if self.s["mic"] in names else names[0])
        line(card, 0, "Устройство", mic)
        f = ctk.CTkFrame(card, fg_color="transparent")
        f.grid(row=1, column=0, columnspan=2, sticky="we", padx=16, pady=(0, 12))
        self.mic_bar = ctk.CTkProgressBar(f, height=6, corner_radius=3, fg_color=P["line"], progress_color=P["accent"])
        self.mic_bar.set(0)
        self.mic_bar.pack(side="left", fill="x", expand=True, padx=(0, 12))
        ctk.CTkButton(f, text="Проверить", font=self.f(12), width=0, height=26, corner_radius=13, fg_color=P["line"],
                      hover_color=blend(P["line"], P["accent"], 0.3), text_color=P["text"],
                      command=self.test_mic).pack(side="right")

        # --- распознавание ---
        card = section("Распознавание")
        model = ctk.CTkOptionMenu(card, values=list(MODELS.values()), width=230,
                                  command=lambda v: self.set_and_reload("model", {b: a for a, b in MODELS.items()}[v]), **menu)
        model.set(MODELS.get(self.s["model"], MODELS["large-v3-turbo"]))
        line(card, 0, "Модель", model, "Turbo ≈1,6 ГБ, Large ≈3 ГБ, Medium ≈1,5 ГБ, Small ≈0,5 ГБ. Скачивается один раз")
        lang = ctk.CTkSegmentedButton(card, values=list(LANGS.values()), **seg,
                                      command=lambda v: self.set_value("lang", {b: a for a, b in LANGS.items()}[v]))
        lang.set(LANGS[self.s["lang"]])
        line(card, 2, "Язык", lang)
        comp = ctk.CTkSegmentedButton(card, values=list(COMPUTE.values()), **seg,
                                      command=lambda v: self.set_and_reload("compute", {b: a for a, b in COMPUTE.items()}[v]))
        comp.set(COMPUTE[self.s["compute"]])
        line(card, 3, "Вычисления", comp)

        r = 4
        for key, label, lo, hi, steps, fmt, hint in (
            ("threshold", "Чувствительность к голосу", 0.2, 0.9, 14, lambda v: f"{round(v * 100)}%",
             "Выше — меньше срабатываний на шум, ниже — ловит тихую речь"),
            ("pause", "Пауза в конце фразы", 0.3, 2.0, 17, lambda v: f"{v:.1f} с".replace(".", ","),
             "Сколько молчать, чтобы фраза ушла в печать"),
            ("beam", "Точность поиска", 1, 10, 9, lambda v: str(round(v)),
             "Больше — точнее, но дольше. 5 — разумный баланс"),
        ):
            head = ctk.CTkFrame(card, fg_color="transparent")
            head.grid(row=r, column=0, columnspan=2, sticky="we", padx=16, pady=(12, 0))
            ctk.CTkLabel(head, text=label, font=self.f(13), text_color=P["text"]).pack(side="left")
            value = ctk.CTkLabel(head, text=fmt(self.s[key]), font=self.f(12), text_color=P["muted"])
            value.pack(side="right")
            slider = ctk.CTkSlider(card, from_=lo, to=hi, number_of_steps=steps, height=16, fg_color=P["line"],
                                   progress_color=P["accent"], button_color=P["accent"],
                                   button_hover_color=P["accent"])
            slider.set(self.s[key])
            slider.configure(command=lambda v, k=key, lbl=value, fm=fmt: (lbl.configure(text=fm(v)), self.set_value(k, round(v, 2))))
            slider.grid(row=r + 1, column=0, columnspan=2, sticky="we", padx=12, pady=(0, 2))
            ctk.CTkLabel(card, text=hint, font=self.f(11), text_color=P["muted"], anchor="w", justify="left",
                         wraplength=340).grid(row=r + 2, column=0, columnspan=2, sticky="w", padx=16, pady=(0, 6))
            r += 3

        ctk.CTkLabel(card, text="Словарь", font=self.f(13), text_color=P["text"], anchor="w").grid(
            row=r, column=0, sticky="w", padx=16, pady=(10, 6))
        entry = ctk.CTkEntry(card, font=self.f(12), height=32, corner_radius=10, fg_color=P["bg"],
                             border_color=P["line"], text_color=P["text"],
                             placeholder_text="Claude, Python, Kubernetes…", placeholder_text_color=P["muted"])
        if self.s["prompt"]:
            entry.insert(0, self.s["prompt"])
        entry.bind("<KeyRelease>", lambda _: self.set_value("prompt", entry.get()))
        entry.grid(row=r + 1, column=0, columnspan=2, sticky="we", padx=16)
        ctk.CTkLabel(card, text="Имена и термины через запятую — модель будет писать их правильно", font=self.f(11),
                     text_color=P["muted"], anchor="w", justify="left", wraplength=340).grid(row=r + 2, column=0, columnspan=2, sticky="w", padx=16, pady=(4, 12))

        ctk.CTkButton(page, text="Сбросить настройки распознавания", font=self.f(12), width=0, height=28,
                      fg_color="transparent", hover_color=P["surface"], text_color=P["muted"],
                      command=self.reset_recognition).grid(row=next(row), column=0, sticky="w", pady=(12, 8))

    def show_page(self, name):
        self.page = name
        self.tabs.set(name)
        if name == "Диктовка":
            self.settings.grid_remove()
            self.main.grid(row=1, column=0, sticky="nsew", padx=20, pady=(8, 18))
        else:
            self.main.grid_remove()
            self.settings.grid(row=1, column=0, sticky="nsew", padx=(20, 8), pady=(8, 12))
        self.set_noactivate(name == "Диктовка")

    def set_noactivate(self, on):
        """На вкладке диктовки окно не забирает фокус (текст идёт туда, где курсор), в настройках — обычное окно."""
        if not self.hwnd:
            return
        ex = user32.GetWindowLongW(self.hwnd, -20) | 0x00040000  # APPWINDOW: видно в панели задач
        user32.SetWindowLongW(self.hwnd, -20, ex | 0x08000000 if on else ex & ~0x08000000)

    # ---------- анимация ----------
    def animate(self):
        try:
            self.draw()
        except tk.TclError:  # окно как раз пересобирается
            pass
        self.root.after(33, self.animate)

    def draw(self):
        P, c, (cx, cy), r, t = self.P, self.c, self.center, self.R * self.k, time.time()
        color = {"recording": REC, "loading": blend(P["muted"], P["bg"], 0.35)}.get(self.state, P["accent"])
        if self.flash > 0:  # короткая вспышка «готово»
            color, self.flash = blend(color, DONE, min(1, self.flash)), self.flash - 0.04
        c.itemconfig(self.orb, fill=color)
        for e in self.ears:
            c.itemconfig(e, fill=color, state="normal" if self.cat else "hidden")
        level = min(1.0, self.engine.level * 14) if self.state == "recording" else 0
        for i, ring in enumerate(self.rings):
            if self.state == "recording":  # кольца расходятся, размах — от громкости голоса
                p = (t * 0.9 + i / 3) % 1
                rr = r + 4 * self.k + p * (10 + 12 * level) * self.k
                col = blend(REC, P["bg"], 0.3 + 0.7 * p)
            elif self.state == "loading" and i == 0:
                rr, col = r + (6 + 3 * math_sin(t * 3)) * self.k, blend(P["muted"], P["bg"], 0.6)
            else:
                rr, col = 0, P["bg"]
            c.coords(ring, cx - rr, cy - rr, cx + rr, cy + rr)
            c.itemconfig(ring, outline=col)
        self.tick_confetti()
        self.tick_download(t)
        if self.mic_stream:
            self.mic_bar.set(min(1.0, self.engine.level * 14))
            if t > self.mic_until:
                self.stop_mic_test()
        if self.state == "recording" and not self.nudged and t - self.engine.last_speech > 20:
            self.nudged = True
            self.set_status("Я тут, если что", "Слушаю дальше. Нажмите на шар, чтобы закончить.")

    def tick_download(self, t):
        """Шкала, скорость и остаток времени, пока скачивается модель."""
        done, total = DownloadProgress.snapshot() if self.state == "loading" else (0, 0)
        if not total:
            if getattr(self.dl_bar, "shown", False):
                self.dl_bar.grid_remove()
                self.dl_bar.shown = False
            return
        if not getattr(self.dl_bar, "shown", False):
            self.dl_bar.grid()
            self.dl_bar.shown, self.dl_samples = True, []
        self.dl_bar.set(done / total)
        self.dl_samples = [x for x in self.dl_samples if t - x[0] < 3] + [(t, done)]
        (t0, d0), speed = self.dl_samples[0], 0.0
        if t - t0 > 0.5:
            speed = (done - d0) / (t - t0)
        if done >= total:
            self.set_status("Загружаю модель", f"Скачано {mb(total)}. Готовлю к работе…")
            return
        parts = [f"{mb(done)} из {mb(total)}"]
        if speed > 0:
            left = (total - done) / speed
            parts += [f"{mb(speed)}/с", "осталось " + (f"{round(left)} с" if left < 90 else f"≈{round(left / 60)} мин")]
        self.set_status(f"Скачиваю модель, {done * 100 // total}%", ", ".join(parts))

    def tick_confetti(self):
        alive, k = [], self.k
        for p in self.particles:
            p["vy"] += 0.35 * k
            p["x"] += p["vx"]
            p["y"] += p["vy"]
            if p["y"] > self.HEAD * k + 10:
                self.c.delete(p["id"])
                continue
            s = 3 * k
            self.c.coords(p["id"], p["x"] - s, p["y"] - s, p["x"] + s, p["y"] + s * 0.6)
            alive.append(p)
        self.particles = alive

    def confetti(self):
        self.show_page("Диктовка")
        cx, cy = self.center
        for _ in range(60):
            self.particles.append({"id": self.c.create_rectangle(0, 0, 0, 0, fill=random.choice(CONFETTI), outline=""),
                                   "x": cx, "y": cy, "vx": random.uniform(-4, 8) * self.k,
                                   "vy": random.uniform(-9, -3) * self.k})

    def barrel_roll(self, step=0, origin=None):
        """Окно делает бочку: круг по экрану за 0,8 с."""
        x0, y0 = origin or (self.root.winfo_x(), self.root.winfo_y())
        a = step / 24 * 6.2832
        rad = 40 * self.k
        self.root.geometry(f"+{round(x0 + rad * math_sin(a))}+{round(y0 - rad + rad * math_cos(a))}")
        if step < 24:
            self.root.after(33, lambda: self.barrel_roll(step + 1, (x0, y0)))

    def on_title_click(self, _):
        now = time.time()
        self.title_clicks = [t for t in self.title_clicks if now - t < 2] + [now]
        if len(self.title_clicks) >= 5:
            self.title_clicks, self.cat = [], not self.cat
            self.set_status("Мяу-режим включён" if self.cat else "Мяу-режим выключен",
                            "Пять кликов по заголовку — и уши спрячутся." if self.cat else "Уши спрятаны.")

    # ---------- настройки ----------
    def save(self):
        if getattr(self, "v", None):
            self.s.update({k: v.get() for k, v in self.v.items()})
        if self.root.winfo_ismapped():
            self.s.update(x=self.root.winfo_x(), y=self.root.winfo_y())
        with open(SETTINGS, "w", encoding="utf-8") as f:
            json.dump(self.s, f, ensure_ascii=False, indent=1)

    def set_value(self, key, value):
        self.s[key] = value
        self.save()

    def set_and_reload(self, key, value):
        self.set_value(key, value)
        self.reload()

    def set_theme(self, name):
        self.s["theme"] = {b: a for a, b in THEME_NAMES.items()}[name]
        self.save()
        self.build()

    def set_accent(self, color):
        self.s["accent"] = color
        self.save()
        self.build()

    def set_mic(self, name):
        self.set_value("mic", "" if name == "Системный по умолчанию" else name)

    def reset_recognition(self):
        for key in ("threshold", "pause", "beam", "prompt"):
            self.s[key] = DEFAULTS[key]
        self.save()
        self.build()

    def test_mic(self):
        if self.state == "recording" or self.mic_stream:
            return
        try:
            self.mic_stream = self.engine.open_stream(lambda _: None)
            self.mic_until = time.time() + 5
        except Exception as e:
            self.mic_stream = None
            self.set_error("Микрофон не открылся", str(e))

    def stop_mic_test(self):
        self.mic_stream.stop()
        self.mic_stream.close()
        self.mic_stream = None
        self.engine.level = 0.0
        self.mic_bar.set(0)

    def show_path(self):
        path = self.s["path"]
        self.path_lbl.configure(text=path if len(path) < 44 else "…" + path[-42:])

    def show_stats(self):
        n = self.s["words"]
        minutes = round(n / 40)  # обычная скорость печати — около 40 слов в минуту
        text = f"{n:,} {plural(n, 'слово', 'слова', 'слов')}".replace(",", " ")
        if minutes:
            text += f", ≈{minutes} {plural(minutes, 'минута', 'минуты', 'минут')} без клавиатуры"
        self.stats.configure(text=text)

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

    # ---------- служебное ----------
    def pump(self):
        while not self.ui_q.empty():
            self.ui_q.get()()
        self.root.after(30, self.pump)

    def set_status(self, head, sub="", error=False):
        self.status = (head, sub, error)
        if self.cat and head and not error:
            head += ", мяу"
        self.c.itemconfig(self.headline, text=head)
        self.c.itemconfig(self.subline, text=sub, fill=REC if error else self.P["muted"])

    def set_error(self, head, sub):
        self.show_page("Диктовка")
        self.set_status(head, sub, True)

    def hint_shown(self):
        return "hint" in self.text.tag_names("1.0")

    def hint(self):
        if not self.hotkey_ok:
            return "Нажмите на шар (Ctrl+Alt+Пробел занят другой программой)"
        return "Нажмите на шар или Ctrl+Alt+Пробел"

    def reload(self):
        if self.state in ("recording", "finishing"):
            self.set_error("Модель сменится после записи", "Остановите запись и выберите модель ещё раз.")
            return
        self.state = "loading"
        self.set_status("Загружаю модель", "В первый раз она скачивается, это пара минут.")
        self.engine.load(self.on_ready)

    def on_ready(self, error=None):
        if error:
            self.set_error("Модель не загрузилась", f"{error}. Подробности в %LOCALAPPDATA%\\VoiceButton\\log.txt")
            return
        self.state = "idle"
        h = datetime.datetime.now().hour
        head = "Ночная смена? Я тоже не сплю" if h < 5 else "Готово к диктовке"
        self.set_status(head, f"{self.hint()}. Распознаёт {self.engine.device}.")

    def hotkey_loop(self):
        if not user32.RegisterHotKey(None, 1, 0x4000 | 0x0002 | 0x0001, 0x20):  # NOREPEAT | CTRL | ALT, пробел
            self.hotkey_ok = False
            return
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == 0x0312:  # WM_HOTKEY
                self.ui_q.put(self.toggle)

    # ---------- запись ----------
    def toggle(self):
        if self.state == "recording":
            self.state = "finishing"
            self.engine.stop()
            self.set_status("Дописываю последнюю фразу", "")
            return
        if self.state != "idle" or self.engine.model is None:
            return
        if self.mic_stream:
            self.stop_mic_test()
        try:
            self.engine.start()
        except Exception as e:
            self.set_error("Микрофон недоступен", f"{e}. Проверьте доступ в «Параметры → Конфиденциальность → Микрофон».")
            return
        self.state, self.session, self.nudged = "recording", [], False
        if self.hint_shown():
            self.text.delete("1.0", "end")
        self.set_status("Слушаю", "Текст появится после короткой паузы. Нажмите на шар, чтобы закончить.")

    def on_text(self, text):
        egg = EGGS.get(normalize(text))
        if egg:
            self.barrel_roll() if egg == "barrel" else self.confetti()
            return
        chunk = (" " if self.session else "") + text
        self.session.append(text)
        self.text.insert("end", chunk)
        self.text.see("end")
        before, self.s["words"] = self.s["words"], self.s["words"] + len(text.split())
        if self.s["words"] // 1000 > before // 1000:
            self.confetti()
            self.set_status(f"{self.s['words'] // 1000 * 1000} слов!", "Это уже небольшой рассказ. Продолжайте.")
        self.show_stats()
        if self.v["live"].get():
            if user32.GetForegroundWindow() == self.hwnd:
                self.set_error("Текст не напечатан", "Сейчас активно окно VoiceButton. Кликните в нужное поле.")
            else:
                type_text(chunk)

    def on_done(self):
        full = " ".join(self.session)
        if full:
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
                self.state = "idle"
                self.set_error("Файл не записан", str(e))
                return
        self.state = "idle"
        self.save()
        if full:
            self.flash = 1.0
            n = len(full.split())
            self.set_status(f"Готово, {n} {plural(n, 'слово', 'слова', 'слов')}",
                            (", ".join(done).capitalize() + ". " if done else "") + self.hint() + ".")
        else:
            self.set_status("Ничего не расслышал", "Проверьте микрофон во вкладке «Настройки».")

    def copy_all(self):
        if self.hint_shown():
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(self.text.get("1.0", "end").strip())
        self.set_status("Скопировано", "Весь текст из окна теперь в буфере обмена.")

    def clear(self):
        self.text.delete("1.0", "end")
        self.text.insert("1.0", "Здесь появится всё, что вы скажете.", "hint")

    def quit(self):
        self.engine.stop()
        if self.mic_stream:
            self.stop_mic_test()
        self.save()
        self.root.destroy()


if __name__ == "__main__":
    App().root.mainloop()
