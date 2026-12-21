# VoiceButton — локальный голосовой ввод для Windows.
# Речь распознаёт Whisper (faster-whisper) на этом ПК: на видеокарте NVIDIA, иначе на процессоре.
# Фразы режутся по паузам (Silero VAD) и сразу печатаются в активное окно,
# по окончании записи текст можно скопировать в буфер и дописать в .txt.
import ctypes
import datetime
import glob
import json
import math
import os
import queue
import random
import sys
import threading
import time
import tkinter as tk
import tkinter.font
from ctypes import wintypes
from tkinter import filedialog

APP = "VoiceButton"
DATA = os.path.join(os.environ["LOCALAPPDATA"], APP)
os.makedirs(DATA, exist_ok=True)
if sys.stderr is None:  # exe без консоли: без этого tqdm/print внутри библиотек падают
    log = os.path.join(DATA, "log.txt")
    mode = "w" if os.path.exists(log) and os.path.getsize(log) > 2 * 2**20 else "a"  # журнал не растёт бесконечно
    sys.stdout = sys.stderr = open(log, mode, encoding="utf-8", buffering=1)
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
HWND = wintypes.HWND
for fn, res, args in (
    ("GetForegroundWindow", HWND, []), ("GetParent", HWND, [HWND]), ("FindWindowW", HWND, [wintypes.LPCWSTR] * 2),
    ("SetForegroundWindow", wintypes.BOOL, [HWND]), ("IsWindow", wintypes.BOOL, [HWND]),
    ("PostMessageW", wintypes.BOOL, [HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]),
    ("GetWindowLongW", wintypes.LONG, [HWND, ctypes.c_int]), ("SetWindowLongW", wintypes.LONG, [HWND, ctypes.c_int, wintypes.LONG]),
    ("MonitorFromPoint", wintypes.HMONITOR, [wintypes.POINT, wintypes.DWORD]),
    ("GetDC", wintypes.HDC, [HWND]), ("ReleaseDC", ctypes.c_int, [HWND, wintypes.HDC]),
    ("SetWindowPos", wintypes.BOOL, [HWND, HWND] + [ctypes.c_int] * 4 + [wintypes.UINT]),
):
    getattr(user32, fn).restype, getattr(user32, fn).argtypes = res, args

# Повторный запуск закрывает прежнее окно и занимает его место.
kernel32.CreateMutexW.restype = wintypes.HANDLE
_mutex = kernel32.CreateMutexW(None, True, "VoiceButton.SingleInstance")
if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
    old = user32.FindWindowW("TkTopLevel", APP)
    if old:
        user32.PostMessageW(old, 0x0010, 0, 0)  # WM_CLOSE
    if kernel32.WaitForSingleObject(_mutex, 5000) not in (0, 0x80):
        sys.exit()

ctypes.windll.shcore.SetProcessDpiAwareness(2)
ctypes.windll.winmm.timeBeginPeriod(1)  # точность таймеров 1 мс — иначе анимация упирается в 64 кадра/с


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
MODELS = {
    "large-v3-turbo": "Turbo — точно и быстро",
    "large-v3": "Large — максимум точности",
    "medium": "Medium — золотая середина",
    "small": "Small — для слабых ПК",
}
LANGS = {"ru": "Русский", "en": "English", "": "Авто"}
COMPUTE = {"auto": "Авто", "cuda": "Видеокарта", "cpu": "Процессор"}
GPU_TYPES = ("float16", "int8_float16", "int8_float32", "float32")  # от лучшего к запасному
THEME_NAMES = {"dark": "Тёмная", "light": "Светлая", "system": "Системная"}
ACCENTS = ("#5b7cfa", "#9b6dff", "#1fae84", "#e9932b", "#e5528f")
RANGES = {"threshold": (0.2, 0.9), "pause": (0.3, 2.0), "beam": (1, 10)}

# Whisper иногда «слышит» в тишине титры из роликов, на которых учился. Режем только такие фразы целиком.
JUNK = ("субтитры сделал", "субтитры создавал", "редактор субтитров", "корректор", "продолжение следует",
        "спасибо за просмотр", "dimatorzok", "подписывайтесь на канал")


def is_junk(text):
    t = text.lower()
    return len(t.split()) <= 8 and any(j in t for j in JUNK)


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
    text = "".join(ch for ch in text if ch >= " " and not "\x7f" <= ch <= "\x9f")  # управляющие символы могли бы нажать Enter/Tab
    units = np.frombuffer(text.encode("utf-16-le"), dtype="<u2")
    events = (INPUT * (len(units) * 2))()
    for i, u in enumerate(units):
        for j, flags in enumerate((0x0004, 0x0004 | 0x0002)):  # KEYEVENTF_UNICODE, + KEYUP
            ev = events[i * 2 + j]
            ev.type, ev.ki.wScan, ev.ki.dwFlags = 1, int(u), flags
    return user32.SendInput(len(events), events, ctypes.sizeof(INPUT)) == len(events)


# ---------- настройки ----------

def desktop():
    """Настоящий рабочий стол: OneDrive и политики компаний часто переносят его из %USERPROFILE%\\Desktop."""
    buf = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf) == 0:  # CSIDL_DESKTOPDIRECTORY
        return buf.value
    return os.path.join(os.path.expanduser("~"), "Desktop")


SETTINGS = os.path.join(DATA, "settings.json")
OLD_PATH = os.path.join(os.path.expanduser("~"), "Documents", "диктовка.txt")  # прежнее значение по умолчанию
DEFAULTS = {
    "live": True, "clip": False, "txt": False,
    "path": os.path.join(desktop(), "диктовка.txt"),
    "model": "large-v3-turbo", "lang": "ru", "compute": "auto", "mic": "",
    "threshold": 0.5, "pause": 0.7, "beam": 5, "prompt": "",
    "theme": "dark", "accent": ACCENTS[0], "words": 0, "x": None, "y": None,
}
CHOICES = {"model": MODELS, "lang": LANGS, "compute": COMPUTE, "theme": THEME_NAMES, "accent": ACCENTS}


def sanitize(raw):
    """Файл настроек могли испортить руками: берём только значения правильного типа и в допустимых пределах."""
    s = dict(DEFAULTS)
    if not isinstance(raw, dict):
        return s
    for key, default in DEFAULTS.items():
        v = raw.get(key, default)
        if key in ("x", "y"):
            s[key] = v if type(v) is int else None
        elif type(default) is bool:
            s[key] = v if type(v) is bool else default
        elif type(default) in (int, float):
            s[key] = v if type(v) in (int, float) and math.isfinite(v) else default
        else:
            s[key] = v if isinstance(v, str) else default
    for key, (lo, hi) in RANGES.items():
        s[key] = min(hi, max(lo, s[key]))
    s["beam"], s["words"] = int(round(s["beam"])), max(0, int(s["words"]))
    for key, allowed in CHOICES.items():
        if s[key] not in allowed:
            s[key] = DEFAULTS[key]
    s["prompt"] = s["prompt"][:500]
    if s["path"] == OLD_PATH:  # путь никто не выбирал — переносим на рабочий стол
        s["path"] = DEFAULTS["path"]
    if s["x"] is None or s["y"] is None:
        s["x"] = s["y"] = None
    return s


def load_settings():
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            return sanitize(json.load(f))
    except (OSError, ValueError):
        return dict(DEFAULTS)


def input_devices():
    """Микрофоны одного аудио-API (того же, что у системного по умолчанию) — без дублей MME/WASAPI."""
    try:
        api = sd.query_devices(kind="input")["hostapi"]
        names = [d["name"] for d in sd.query_devices() if d["max_input_channels"] > 0 and d["hostapi"] == api]
        return list(dict.fromkeys(names))
    except Exception:
        return []


def device_index(name):
    if not name:
        return None
    try:
        api = sd.query_devices(kind="input")["hostapi"]
        for i, d in enumerate(sd.query_devices()):
            if d["name"] == name and d["max_input_channels"] > 0 and d["hostapi"] == api:
                return i
    except Exception:
        pass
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
        self.gen = getattr(threading.current_thread(), "vb_gen", None)  # чья это загрузка: старая могла ещё качаться
        DownloadProgress.bars.append(self)

    @classmethod
    def snapshot(cls, gen):
        """(скачано, всего) байт по самой крупной шкале текущей загрузки — это и есть файлы модели."""
        sized = [b for b in list(cls.bars) if b.unit == "B" and b.total and b.gen == gen]
        if not sized:
            return 0, 0
        bar = max(sized, key=lambda b: b.total)
        return min(bar.n, bar.total), bar.total


class Engine:
    def __init__(self, ui, cfg=None):
        self.ui = ui  # ui(fn): выполнить fn в главном потоке
        self.cfg = cfg if cfg is not None else dict(DEFAULTS)  # общий словарь с окном настроек
        self.model = None
        self.device = ""
        self.phase = "idle"  # check | load | ready | error — что сейчас делает загрузка
        self.generation = 0
        self.audio = queue.Queue()
        self.stream = None
        self.level, self.last_speech = 0.0, 0.0
        self.on_text = self.on_done = lambda *_: None

    def load(self, on_ready):
        """Скачивает (если нужно) и загружает модель в фоне. Последний вызов побеждает."""
        self.generation += 1
        gen, name, compute = self.generation, self.cfg["model"], self.cfg["compute"]
        self.model, self.phase = None, "check"
        DownloadProgress.bars = []

        def run():
            threading.current_thread().vb_gen = gen
            from faster_whisper import WhisperModel
            import faster_whisper.utils as fwu
            import ctranslate2

            # shortcut: faster-whisper 1.2.1 жёстко передаёт в загрузчик disabled_tqdm; при обновлении — проверить
            fwu.disabled_tqdm = DownloadProgress
            try:
                path = fwu.download_model(name)
            except Exception as e:  # нет сети — берём из кэша, если модель уже скачана
                print("Не удалось проверить модель в сети:", repr(e))
                path = fwu.download_model(name, local_files_only=True)
            if gen != self.generation:
                return
            self.phase = "load"
            model, device = None, "процессор"
            if compute != "cpu" and ctranslate2.get_cuda_device_count() > 0:
                # GTX 10xx и старше не умеют float16, карты на 2–4 ГБ могут не вместить модель — пробуем два лучших типа
                kinds = [k for k in GPU_TYPES if k in ctranslate2.get_supported_compute_types("cuda")][:2]
                for kind in kinds:
                    try:
                        model = WhisperModel(path, device="cuda", compute_type=kind)
                        list(model.transcribe(np.zeros(RATE, dtype="float32"), language="ru")[0])  # генератор: без list() cuDNN не проверится
                        device = "видеокарта"
                        break
                    except Exception as e:
                        print(f"Видеокарта не справилась ({kind}):", repr(e))
                        model = None
            if model is None:
                kind = "int8" if "int8" in ctranslate2.get_supported_compute_types("cpu") else "float32"
                model = WhisperModel(path, device="cpu", compute_type=kind, cpu_threads=min(8, os.cpu_count() or 4))
                if compute == "cuda":
                    device = "процессор (видеокарта недоступна)"
            self.ui(lambda: self._accept(gen, model, device, on_ready))

        def guarded():
            try:
                run()
            except Exception as e:
                print("Ошибка загрузки:", repr(e))
                self.ui(lambda err=e: self._accept(gen, None, "", on_ready, err))

        threading.Thread(target=guarded, daemon=True).start()

    def _accept(self, gen, model, device, on_ready, error=None):
        """Главный поток: принимаем результат, только если после него не начали другую загрузку."""
        if gen != self.generation:
            return
        self.model, self.device, self.phase = model, device, "error" if error else "ready"
        on_ready(error) if error else on_ready()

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
        if self.model is None:
            raise RuntimeError("модель ещё не загружена")
        self.last_speech = time.time()
        self.stream = self.open_stream(self.audio.put)

    def stop(self):
        stream, self.stream = self.stream, None
        if not stream:
            return
        try:
            stream.stop()
            stream.close()
        except Exception as e:  # микрофон выдернули — сессию всё равно надо закончить
            print("Микрофон закрылся с ошибкой:", repr(e))
        finally:
            self.level = 0.0
            self.audio.put(None)  # сигнал: дописать последнюю фразу и закончить сессию

    def listen_loop(self):
        from faster_whisper.vad import get_vad_model

        try:
            vad = get_vad_model()
        except Exception as e:
            print("VAD не загрузился:", repr(e))
            vad = None
        recent, buf, speaking, silence, failed = [], [], False, 0, False
        while True:
            block = self.audio.get()
            try:
                if block is None:
                    if speaking:
                        self.transcribe(np.concatenate(buf))
                    continue
                if vad is None:
                    raise RuntimeError("детектор речи не загрузился")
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
            except Exception as e:
                if not failed:  # одна запись в журнал на сессию, а не 30 в секунду
                    print("Ошибка обработки звука:", repr(e))
                failed, buf, speaking, silence = True, [], False, 0
            finally:
                if block is None:
                    recent, buf, speaking, silence, failed = [], [], False, 0, False
                    self.ui(self.on_done)

    def transcribe(self, audio):
        model = self.model
        if model is None or len(audio) < RATE * 0.3:
            return
        try:
            segments, _ = model.transcribe(audio, language=self.cfg["lang"] or None, beam_size=int(self.cfg["beam"]),
                                           initial_prompt=self.cfg["prompt"].strip() or None,
                                           condition_on_previous_text=False)
            parts = [s.text.strip() for s in segments if not (s.no_speech_prob > 0.6 and s.avg_logprob < -1)]
        except Exception as e:
            print("Ошибка распознавания:", repr(e))
            return
        text = " ".join(p for p in parts if p).strip()
        if text and not is_junk(text):
            self.ui(lambda: self.on_text(text))


# ---------- окно ----------

import customtkinter as ctk  # noqa: E402
import darkdetect  # noqa: E402  (ставится вместе с customtkinter)

# CTk красит заголовок окна, пряча и снова показывая окно — выглядит как перезапуск. Красим сами в apply_theme.
ctk.CTk._deactivate_windows_window_header_manipulation = True

THEMES = {
    "dark": dict(bg="#141519", surface="#1d1e24", line="#2b2d35", text="#ececf1", muted="#8b8e99"),
    "light": dict(bg="#f4f5f7", surface="#ffffff", line="#e2e4e9", text="#17181c", muted="#6b6f7a"),
}
REC, DONE = "#ef4565", "#2fbf8f"
CONFETTI = ACCENTS + (REC, DONE)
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


def refresh_rate():
    """Частота монитора: волны рисуются с той же частотой, что и экран."""
    hdc = user32.GetDC(None)
    gdi32 = ctypes.WinDLL("gdi32")
    gdi32.GetDeviceCaps.argtypes = [wintypes.HDC, ctypes.c_int]
    hz = gdi32.GetDeviceCaps(hdc, 116)  # VREFRESH
    user32.ReleaseDC(None, hdc)
    return hz if 30 <= hz <= 360 else 60


def on_screen(x, y):
    return bool(user32.MonitorFromPoint(wintypes.POINT(x + 60, y + 20), 0))  # MONITOR_DEFAULTTONULL


class App:
    W, H = 440, 640  # окно в логических пикселях
    HEAD, R, CX = 126, 34, 66  # шапка, радиус и центр шара

    def __init__(self):
        self.s = load_settings()
        self.root = root = ctk.CTk()
        root.title(APP)
        root.attributes("-topmost", True)
        root.resizable(False, False)
        pos = f"+{self.s['x']}+{self.s['y']}" if self.s["x"] is not None and on_screen(self.s["x"], self.s["y"]) else ""
        root.geometry(f"{self.W}x{self.H}{pos}")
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
        self.state = "loading"  # loading | idle | recording | finishing | error
        self.session, self.cat, self.title_clicks, self.nudged = [], False, [], False
        self.particles, self.flash, self.level = [], 0.0, 0.0
        self.status = ("", "", False)
        self.page = "Диктовка"
        self.mic_stream, self.mic_until = None, 0.0
        self.hwnd = self.prev_fg = None
        self.last_typed = (None, 0.0)  # окно и время последней печати — чтобы новая запись не слиплась с прошлой
        self.type_queue, self.type_job = [], None
        self.hotkey_ok = True
        self.pending_reload = False
        self.save_job = None
        self.dl_samples, self.dl_text_at = [], 0.0
        self.frame_dt = 1 / refresh_rate()
        self.veil_a, self.veil_dir, self.veil_swap = 0.0, 0, None
        self.frames = 0

        self.build()
        root.update_idletasks()
        self.hwnd = user32.GetParent(root.winfo_id())
        self.apply_theme()
        self.set_noactivate(True)

        root.protocol("WM_DELETE_WINDOW", self.quit)
        threading.Thread(target=self.engine.listen_loop, daemon=True).start()
        threading.Thread(target=self.hotkey_loop, daemon=True).start()
        self.reload()
        self.pump()
        self.last_frame = self.next_frame = time.perf_counter()
        self.frame()

    # ---------- сборка интерфейса ----------
    def palette(self):
        mode = self.s["theme"]
        if mode == "system":
            mode = "light" if darkdetect.theme() == "Light" else "dark"
        return {**THEMES[mode], "accent": self.s["accent"], "mode": mode}

    def tones(self):
        """Цвета для виджетов CTk парами (светлая, тёмная): при смене темы CTk перекрашивает их сам, без пересборки."""
        L, D, a = THEMES["light"], THEMES["dark"], self.s["accent"]
        return {**{k: (L[k], D[k]) for k in D}, "accent": a,
                "switch": (blend(L["line"], L["muted"], 0.6), blend(D["line"], D["muted"], 0.25)),
                "hover": (blend(L["line"], a, 0.3), blend(D["line"], a, 0.3))}

    def f(self, size, display=False):
        return ctk.CTkFont(self.display if display else self.font, size)

    def build(self):
        P, T = self.P, self.T = self.palette(), self.tones()
        ctk.set_appearance_mode(P["mode"])
        self.root.configure(fg_color=T["bg"])
        self.root.grid_columnconfigure(0, weight=1)
        self.root.grid_rowconfigure(2, weight=1)

        self.tabs = ctk.CTkSegmentedButton(
            self.root, values=["Диктовка", "Настройки"], command=self.show_page, font=self.f(13), height=32,
            corner_radius=16, fg_color=T["surface"], unselected_color=T["surface"], selected_color=T["line"],
            selected_hover_color=T["line"], unselected_hover_color=T["line"], text_color=T["text"])
        self.tabs.grid(row=0, column=0, sticky="w", padx=20, pady=(16, 0))

        # Полоса загрузки модели — над обеими вкладками, чтобы её было видно, откуда бы ни меняли модель.
        self.strip = ctk.CTkFrame(self.root, fg_color="transparent")
        self.strip.grid(row=1, column=0, sticky="we", padx=20, pady=(10, 0))
        self.strip_bar = ctk.CTkProgressBar(self.strip, height=4, corner_radius=2, fg_color=T["surface"],
                                            progress_color=T["accent"], mode="determinate")
        self.strip_bar.set(0)
        self.strip_text = ctk.CTkLabel(self.strip, text="", font=self.f(12), text_color=T["muted"], anchor="w",
                                       justify="left", wraplength=390)
        self.strip.grid_columnconfigure(0, weight=1)
        self.strip_bar.grid(row=0, column=0, sticky="we")
        self.strip_text.grid(row=1, column=0, sticky="we", pady=(6, 0))
        self.strip_bar.grid_remove()
        self.strip_text.grid_remove()
        self.strip_mode = None
        self.strip.grid_remove()
        self.strip_shown = self.strip_bar_shown = self.strip_text_shown = False

        self.pages = ctk.CTkFrame(self.root, fg_color="transparent")
        self.pages.grid(row=2, column=0, sticky="nsew", padx=(20, 8), pady=(4, 14))
        self.main = ctk.CTkFrame(self.pages, fg_color="transparent")
        self.settings = ctk.CTkScrollableFrame(self.pages, fg_color="transparent", scrollbar_button_color=T["line"],
                                               scrollbar_button_hover_color=T["muted"])
        self.build_main()
        self.build_settings()
        self.show_page(self.page, restore_focus=False, animate=False)

        # Слой для переходов: прозрачность окна анимирует Windows, а двигать или перекрашивать виджеты Tk каждый кадр — рывки.
        v = self.veil = tk.Toplevel(self.root)
        v.overrideredirect(True)
        v.attributes("-alpha", 0.0)
        v.transient(self.root)  # всегда над главным окном и сворачивается вместе с ним
        v.update_idletasks()
        h = user32.GetParent(v.winfo_id())
        user32.SetWindowLongW(h, -20, user32.GetWindowLongW(h, -20) | 0x080800A0)  # NOACTIVATE, LAYERED, TOOLWINDOW, клики насквозь

    def build_main(self):
        P, T, k = self.P, self.T, self.k
        page = self.main
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(1, weight=1)
        self.c = tk.Canvas(page, width=(self.W - 40) * k, height=self.HEAD * k, bg=P["bg"], highlightthickness=0)
        self.c.grid(row=0, column=0, sticky="w")
        self.build_orb()
        x = (self.CX + self.R + 28) * k
        self.headline = self.c.create_text(x, self.HEAD / 2 * k + 2 * k, anchor="sw", fill=P["text"],
                                           font=(self.display, -round(20 * k)), width=(self.W - 40) * k - x)
        self.subline = self.c.create_text(x, self.HEAD / 2 * k + 8 * k, anchor="nw", fill=P["muted"],
                                          font=(self.font, -round(13 * k)), width=(self.W - 40) * k - x)
        self.c.tag_bind(self.headline, "<Button-1>", self.on_title_click)
        self.set_status(*self.status)

        self.text = ctk.CTkTextbox(page, font=self.f(14), fg_color=T["surface"], text_color=T["text"],
                                   corner_radius=14, border_spacing=12, wrap="word", scrollbar_button_color=T["line"])
        self.text.grid(row=1, column=0, sticky="nsew", padx=(0, 12), pady=(4, 0))
        self.text.tag_config("hint", foreground=P["muted"])
        self.text.insert("1.0", "Здесь появится всё, что вы скажете.", "hint")

        foot = ctk.CTkFrame(page, fg_color="transparent")
        foot.grid(row=2, column=0, sticky="we", padx=(0, 12), pady=(10, 0))
        btn = dict(font=self.f(12), width=0, height=28, corner_radius=14, fg_color="transparent",
                   hover_color=T["surface"], text_color=T["text"])
        ctk.CTkButton(foot, text="Очистить", command=self.clear, **btn).pack(side="right")
        ctk.CTkButton(foot, text="Копировать всё", command=self.copy_all, **btn).pack(side="right", padx=(0, 4))
        self.stats = ctk.CTkLabel(foot, text="", font=self.f(12), text_color=T["muted"])  # после кнопок: место сначала им
        self.stats.pack(side="left")
        self.show_stats()

    def build_orb(self):
        c, k, cy, r = self.c, self.k, self.HEAD / 2 * self.k, self.R * self.k
        cx = self.CX * k
        self.center = (cx, cy)
        self.rings = [c.create_oval(0, 0, 0, 0, outline=self.P["bg"], width=1) for _ in range(4)]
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
        T, page = self.T, self.settings
        page.grid_columnconfigure(0, weight=1)
        row = iter(range(100))

        def section(title):
            ctk.CTkLabel(page, text=title, font=self.f(13, True), text_color=T["text"], anchor="w").grid(
                row=next(row), column=0, sticky="we", padx=(2, 12), pady=(14, 6))
            card = ctk.CTkFrame(page, fg_color=T["surface"], corner_radius=14)
            card.grid(row=next(row), column=0, sticky="we", padx=(0, 12))
            card.grid_columnconfigure(0, weight=1)
            return card

        def line(card, r, label, widget, hint=None):
            ctk.CTkLabel(card, text=label, font=self.f(13), text_color=T["text"], anchor="w").grid(
                row=r, column=0, sticky="w", padx=16, pady=(12, 0 if hint else 12))
            widget.grid(row=r, column=1, sticky="e", padx=16, pady=(12, 0 if hint else 12))
            if hint:
                ctk.CTkLabel(card, text=hint, font=self.f(11), text_color=T["muted"], anchor="w", justify="left",
                             wraplength=340).grid(row=r + 1, column=0, columnspan=2, sticky="w", padx=16, pady=(0, 12))

        seg = dict(font=self.f(12), height=28, corner_radius=14, fg_color=T["line"], unselected_color=T["line"],
                   selected_color=T["accent"], selected_hover_color=T["accent"], unselected_hover_color=T["line"],
                   text_color=T["text"])
        menu = dict(font=self.f(12), dropdown_font=self.f(12), height=28, corner_radius=10, fg_color=T["line"],
                    button_color=T["line"], button_hover_color=T["muted"], text_color=T["text"],
                    dropdown_fg_color=T["surface"], dropdown_text_color=T["text"], dropdown_hover_color=T["line"],
                    dynamic_resizing=False)
        sw = dict(text="", width=44, switch_width=40, switch_height=22, border_width=0, progress_color=T["accent"],
                  fg_color=T["switch"],
                  button_color="#ffffff", button_hover_color="#ffffff")
        small_btn = dict(font=self.f(12), width=0, height=26, corner_radius=13, fg_color=T["line"],
                         hover_color=T["hover"], text_color=T["text"])

        # --- куда отправлять текст ---
        card = section("Куда отправлять текст")
        self.v = {k: tk.BooleanVar(value=self.s[k]) for k in ("live", "clip", "txt")}
        line(card, 0, "Печатать в активное окно", ctk.CTkSwitch(card, variable=self.v["live"], command=self.save_soon, **sw),
             "Каждая фраза появляется там, где стоит курсор")
        line(card, 2, "Копировать в буфер", ctk.CTkSwitch(card, variable=self.v["clip"], command=self.save_soon, **sw),
             "Весь текст записи — после остановки")
        line(card, 4, "Дописывать в файл", ctk.CTkSwitch(card, variable=self.v["txt"], command=self.save_soon, **sw))
        f = ctk.CTkFrame(card, fg_color="transparent")
        f.grid(row=5, column=0, columnspan=2, sticky="we", padx=16, pady=(0, 12))
        self.path_lbl = ctk.CTkLabel(f, text="", font=self.f(11), text_color=T["muted"], anchor="w")
        self.path_lbl.pack(side="left")
        ctk.CTkButton(f, text="Изменить", command=self.pick_file, **small_btn).pack(side="right")
        self.show_path()

        # --- оформление ---
        card = section("Оформление")
        theme = ctk.CTkSegmentedButton(card, values=list(THEME_NAMES.values()), command=self.set_theme, **seg)
        theme.set(THEME_NAMES[self.s["theme"]])
        line(card, 0, "Тема", theme)
        sw_row = ctk.CTkFrame(card, fg_color="transparent")
        self.swatches = {}
        for color in ACCENTS:
            b = self.swatches[color] = ctk.CTkButton(
                sw_row, text="", width=24, height=24, corner_radius=12, fg_color=color, hover_color=color,
                border_width=3 if color == self.s["accent"] else 0, border_color=T["text"],
                command=lambda c=color: self.set_accent(c))
            b.pack(side="left", padx=(8, 0))
        line(card, 1, "Акцент", sw_row)

        # --- микрофон ---
        card = section("Микрофон")
        names = ["Системный по умолчанию"] + input_devices()
        mic = ctk.CTkOptionMenu(card, values=names, width=230, command=self.set_mic, **menu)
        mic.set(self.s["mic"] if self.s["mic"] in names else names[0])
        line(card, 0, "Устройство", mic)
        f = ctk.CTkFrame(card, fg_color="transparent")
        f.grid(row=1, column=0, columnspan=2, sticky="we", padx=16, pady=(0, 12))
        self.mic_bar = ctk.CTkProgressBar(f, height=6, corner_radius=3, fg_color=T["line"], progress_color=T["accent"])
        self.mic_bar.set(0)
        self.mic_bar.pack(side="left", fill="x", expand=True, padx=(0, 12))
        self.mic_btn = ctk.CTkButton(f, text="Стоп" if self.mic_stream else "Проверить", command=self.test_mic, **small_btn)
        self.mic_btn.pack(side="right")

        # --- распознавание ---
        card = section("Распознавание")
        model = ctk.CTkOptionMenu(card, values=list(MODELS.values()), width=230,
                                  command=lambda v: self.set_and_reload("model", {b: a for a, b in MODELS.items()}[v]), **menu)
        model.set(MODELS[self.s["model"]])
        line(card, 0, "Модель", model, "Turbo ≈1,6 ГБ, Large ≈3 ГБ, Medium ≈1,5 ГБ, Small ≈0,5 ГБ. Скачивается один раз")
        lang = ctk.CTkSegmentedButton(card, values=list(LANGS.values()), **seg,
                                      command=lambda v: self.set_value("lang", {b: a for a, b in LANGS.items()}[v]))
        lang.set(LANGS[self.s["lang"]])
        line(card, 2, "Язык", lang)
        comp = ctk.CTkSegmentedButton(card, values=list(COMPUTE.values()), **seg,
                                      command=lambda v: self.set_and_reload("compute", {b: a for a, b in COMPUTE.items()}[v]))
        comp.set(COMPUTE[self.s["compute"]])
        line(card, 3, "Вычисления", comp)

        r, self.sliders = 4, {}
        for key, label, steps, fmt, hint in (
            ("threshold", "Чувствительность к голосу", 14, lambda v: f"{round(v * 100)}%",
             "Выше — меньше срабатываний на шум, ниже — ловит тихую речь"),
            ("pause", "Пауза в конце фразы", 17, lambda v: f"{v:.1f} с".replace(".", ","),
             "Сколько молчать, чтобы фраза ушла в печать"),
            ("beam", "Точность поиска", 9, lambda v: str(round(v)),
             "Больше — точнее, но дольше. 5 — разумный баланс"),
        ):
            lo, hi = RANGES[key]
            head = ctk.CTkFrame(card, fg_color="transparent")
            head.grid(row=r, column=0, columnspan=2, sticky="we", padx=16, pady=(12, 0))
            ctk.CTkLabel(head, text=label, font=self.f(13), text_color=T["text"]).pack(side="left")
            value = ctk.CTkLabel(head, text=fmt(self.s[key]), font=self.f(12), text_color=T["muted"])
            value.pack(side="right")
            slider = ctk.CTkSlider(card, from_=lo, to=hi, number_of_steps=steps, height=16, fg_color=T["line"],
                                   progress_color=T["accent"], button_color=T["accent"],
                                   button_hover_color=T["accent"])
            slider.set(self.s[key])
            self.sliders[key] = (slider, value, fmt)
            slider.configure(command=lambda v, k=key, lbl=value, fm=fmt: self.on_slider(k, v, lbl, fm))
            slider.grid(row=r + 1, column=0, columnspan=2, sticky="we", padx=12, pady=(0, 2))
            ctk.CTkLabel(card, text=hint, font=self.f(11), text_color=T["muted"], anchor="w", justify="left",
                         wraplength=340).grid(row=r + 2, column=0, columnspan=2, sticky="w", padx=16, pady=(0, 6))
            r += 3

        ctk.CTkLabel(card, text="Словарь", font=self.f(13), text_color=T["text"], anchor="w").grid(
            row=r, column=0, sticky="w", padx=16, pady=(10, 6))
        entry = self.prompt_entry = ctk.CTkEntry(card, font=self.f(12), height=32, corner_radius=10, fg_color=T["bg"],
                             border_color=T["line"], text_color=T["text"],
                             placeholder_text="Claude, Python, Kubernetes…", placeholder_text_color=T["muted"])
        if self.s["prompt"]:
            entry.insert(0, self.s["prompt"])
        entry.bind("<KeyRelease>", lambda _: self.set_value("prompt", entry.get()[:500]))
        entry.grid(row=r + 1, column=0, columnspan=2, sticky="we", padx=16)
        ctk.CTkLabel(card, text="Имена и термины через запятую — модель будет писать их правильно", font=self.f(11),
                     text_color=T["muted"], anchor="w", justify="left", wraplength=340).grid(
            row=r + 2, column=0, columnspan=2, sticky="w", padx=16, pady=(4, 12))

        ctk.CTkButton(page, text="Сбросить настройки распознавания", font=self.f(12), width=0, height=28,
                      fg_color="transparent", hover_color=T["surface"], text_color=T["muted"],
                      command=self.reset_recognition).grid(row=next(row), column=0, sticky="w", pady=(12, 8))

    def show_page(self, name, restore_focus=True, animate=True):
        if animate and (name != self.page or self.veil_dir):
            self.tabs.set(name)
            self.transition(lambda: self.show_page(name, restore_focus, False), self.pages)
            return
        self.page = name
        self.tabs.set(name)
        new, old = (self.main, self.settings) if name == "Диктовка" else (self.settings, self.main)
        if name != "Диктовка":
            fg = user32.GetForegroundWindow()
            if fg and fg != self.hwnd:
                self.prev_fg = fg  # сюда вернём фокус, когда пользователь уйдёт из настроек
        old.place_forget()
        new.place(relx=0, rely=0, relwidth=1, relheight=1)
        self.set_noactivate(name == "Диктовка")
        if name == "Диктовка" and restore_focus and self.hwnd and user32.GetForegroundWindow() == self.hwnd:
            if self.prev_fg and user32.IsWindow(self.prev_fg):
                user32.SetForegroundWindow(self.prev_fg)
        self.update_strip(force=True)

    def transition(self, swap, area):
        """Плавная смена: слой цвета фона проявляется над area, под ним выполняется swap, затем слой тает."""
        self.veil_swap = swap  # быстрые повторные клики: выполнится последний
        if self.veil_a == 0:
            self.veil.configure(bg=self.P["bg"])
            self.veil.geometry(f"{area.winfo_width()}x{area.winfo_height()}+{area.winfo_rootx()}+{area.winfo_rooty()}")
        self.veil_dir = 1
        self.kick()

    def set_noactivate(self, on):
        """На вкладке диктовки окно не забирает фокус (текст идёт туда, где курсор), в настройках — обычное окно."""
        if not self.hwnd:
            return
        ex = user32.GetWindowLongW(self.hwnd, -20) | 0x00040000  # APPWINDOW: видно в панели задач
        user32.SetWindowLongW(self.hwnd, -20, ex | 0x08000000 if on else ex & ~0x08000000)

    # ---------- кадры ----------
    def frame(self):
        """Цикл анимации с частотой монитора; когда анимировать нечего — редкие кадры, чтобы не грузить ПК."""
        now = time.perf_counter()
        dt, self.last_frame = min(0.1, now - self.last_frame), now
        try:
            self.draw(dt)
        except tk.TclError:  # окно как раз закрывается
            pass
        except Exception as e:  # анимация не должна умирать навсегда из-за одной ошибки
            print("Ошибка кадра:", repr(e))
        self.frames += 1
        busy = (self.state in ("recording", "loading", "finishing") or self.particles or self.flash > 0
                or self.mic_stream or self.veil_dir)
        step = self.frame_dt if busy else 0.1
        self.next_frame = max(self.next_frame + step, now + step * 0.5) if busy else now + step
        self.frame_job = self.root.after(max(1, int((self.next_frame - time.perf_counter()) * 1000)), self.frame)

    def kick(self):
        """Сразу перейти на частые кадры — иначе анимация после клика стартовала бы с задержкой до 0,1 с."""
        if getattr(self, "frame_job", None):
            self.root.after_cancel(self.frame_job)
            self.next_frame = time.perf_counter()
            self.frame_job = self.root.after(1, self.frame)

    def tick_veil(self, dt):
        if self.veil_dir > 0:
            self.veil_a = min(1.0, self.veil_a + dt / 0.09)
            if self.veil_a >= 1:
                swap, self.veil_swap, self.veil_dir = self.veil_swap, None, -1
                try:
                    swap()
                    self.root.update()  # дорисовать новое под слоем, а не на глазах
                finally:  # слой не должен остаться висеть, даже если swap упал
                    self.last_frame = time.perf_counter()  # время перерисовки не съедает начало проявления
        elif self.veil_dir < 0:
            self.veil_a = max(0.0, self.veil_a - dt / 0.2)
            if self.veil_a == 0:
                self.veil_dir = 0
        a = self.veil_a
        self.veil.attributes("-alpha", a * a * (3 - 2 * a))

    def draw(self, dt):
        P, c, (cx, cy), k, t = self.P, self.c, self.center, self.k, time.perf_counter()
        if self.veil_dir:
            self.tick_veil(dt)
            P = self.P  # тема могла смениться под слоем
        target = min(1.0, self.engine.level * 14) if self.state == "recording" else 0.0
        self.level += (target - self.level) * (1 - math.exp(-dt * (18 if target > self.level else 6)))  # быстро вверх, плавно вниз

        color = {"recording": REC, "loading": blend(P["muted"], P["bg"], 0.35),
                 "error": blend(P["muted"], P["bg"], 0.35)}.get(self.state, P["accent"])
        if self.flash > 0:  # короткая вспышка «готово»
            color, self.flash = blend(color, DONE, min(1.0, self.flash)), self.flash - dt * 1.2
        r = self.R * k * (1 + 0.06 * self.level)
        c.coords(self.orb, cx - r, cy - r, cx + r, cy + r)
        c.itemconfig(self.orb, fill=color)
        for e in self.ears:
            c.itemconfig(e, fill=color, state="normal" if self.cat else "hidden")

        n = len(self.rings)
        for i, ring in enumerate(self.rings):
            if self.state == "recording":  # волны расходятся непрерывно, размах — от громкости голоса
                p = (t * 0.55 + i / n) % 1
                ease = 1 - (1 - p) ** 3
                rr = r + 2 * k + ease * (8 + 16 * self.level) * k
                col = blend(REC, P["bg"], 0.15 + 0.85 * p)
                width = max(1, round((3 - 2 * p) * k))
            elif self.state == "loading" and i == 0:
                rr, col, width = r + (6 + 3 * math.sin(t * 3)) * k, blend(P["muted"], P["bg"], 0.6), max(1, round(2 * k))
            else:
                rr, col, width = 0, P["bg"], 1
            c.coords(ring, cx - rr, cy - rr, cx + rr, cy + rr)
            c.itemconfig(ring, outline=col, width=width)

        self.tick_confetti(dt)
        self.update_strip()
        if self.mic_stream:
            self.mic_bar.set(min(1.0, self.engine.level * 14))
            if time.time() > self.mic_until:
                self.stop_mic_test()
        if self.state == "recording" and not self.nudged and time.time() - self.engine.last_speech > 20:
            self.nudged = True
            self.set_status("Я тут, если что", "Слушаю дальше. Нажмите на шар, чтобы закончить.")

    def update_strip(self, force=False):
        """Полоса над вкладками: загрузка модели (проценты, скорость, остаток) и ошибки, пока открыты настройки."""
        loading = self.state == "loading"
        on_main = self.page == "Диктовка"
        error_note = self.status[2] and not on_main
        if not (loading or error_note):
            if self.strip_shown:
                self.strip.grid_remove()
                self.strip_bar.stop()
                self.strip_shown, self.strip_mode = False, None
            return
        if not self.strip_shown:
            self.strip.grid()
            self.strip_shown, self.dl_samples = True, []
        if loading != self.strip_bar_shown:
            self.strip_bar.grid() if loading else self.strip_bar.grid_remove()
            self.strip_bar_shown = loading
        if (not on_main) != self.strip_text_shown:  # на главной вкладке те же слова уже есть рядом с шаром
            self.strip_text.grid() if not on_main else self.strip_text.grid_remove()
            self.strip_text_shown = not on_main
        if not loading:
            head, sub, _ = self.status
            self.strip_text.configure(text=f"{head}. {sub}", text_color=REC)
            return
        self.strip_text.configure(text_color=self.T["muted"])

        t = time.perf_counter()
        done, total = DownloadProgress.snapshot(self.engine.generation)
        downloading = self.engine.phase == "check" and total and done < total
        mode = "determinate" if downloading else "indeterminate"
        if mode != self.strip_mode:
            self.strip_bar.stop()
            self.strip_bar.configure(mode=mode)
            if mode == "indeterminate":
                self.strip_bar.start()
            self.strip_mode = mode
        if downloading:
            self.strip_bar.set(done / total)
        if not force and t - self.dl_text_at < 0.25:  # цифры обновляем 4 раза в секунду, чтобы не мельтешили
            return
        self.dl_text_at = t
        name = MODELS[self.s["model"]].split(" —")[0]
        if downloading:
            self.dl_samples = [x for x in self.dl_samples if t - x[0] < 3] + [(t, done)]
            (t0, d0), speed = self.dl_samples[0], 0.0
            if t - t0 > 0.5:
                speed = (done - d0) / (t - t0)
            parts = [f"{mb(done)} из {mb(total)}"]
            if speed > 0:
                left = (total - done) / speed
                parts += [f"{mb(speed)}/с", "осталось " + (f"{round(left)} с" if left < 90 else f"≈{round(left / 60)} мин")]
            head, sub = f"Скачиваю {name}, {done * 100 // total}%", ", ".join(parts)
        elif self.engine.phase == "load":
            head, sub = f"Загружаю {name}", "Модель уже на диске, готовлю её к работе."
        else:
            head, sub = f"Проверяю {name}", "Если модели ещё нет на ПК, она скачается, здесь будет видна шкала."
        self.set_status(head, sub)
        self.strip_text.configure(text=f"{head}. {sub}")

    def tick_confetti(self, dt):
        alive, k, g = [], self.k, 60 * dt
        for p in self.particles:
            p["vy"] += 0.35 * k * g
            p["x"] += p["vx"] * g
            p["y"] += p["vy"] * g
            if p["y"] > self.HEAD * k + 10:
                self.c.delete(p["id"])
                continue
            s = 3 * k
            self.c.coords(p["id"], p["x"] - s, p["y"] - s, p["x"] + s, p["y"] + s * 0.6)
            alive.append(p)
        self.particles = alive

    def confetti(self):
        if self.page != "Диктовка":
            self.show_page("Диктовка")
        cx, cy = self.center
        for _ in range(60):
            self.particles.append({"id": self.c.create_rectangle(0, 0, 0, 0, fill=random.choice(CONFETTI), outline=""),
                                   "x": cx, "y": cy, "vx": random.uniform(-4, 8) * self.k,
                                   "vy": random.uniform(-9, -3) * self.k})
        self.kick()

    def barrel_roll(self, start=None, origin=None):
        """Окно делает бочку: круг по экрану за 0,8 с, кадры — с частотой монитора."""
        now = time.perf_counter()
        start = start or now
        x0, y0 = origin or (self.root.winfo_x(), self.root.winfo_y())
        a = min(1.0, (now - start) / 0.8) * 2 * math.pi
        rad = 40 * self.k
        self.root.geometry(f"+{round(x0 + rad * math.sin(a))}+{round(y0 - rad + rad * math.cos(a))}")
        if a < 2 * math.pi:
            self.root.after(max(1, int(self.frame_dt * 1000)), lambda: self.barrel_roll(start, (x0, y0)))

    def on_title_click(self, _):
        now = time.time()
        self.title_clicks = [t for t in self.title_clicks if now - t < 2] + [now]
        if len(self.title_clicks) >= 5:
            self.title_clicks, self.cat = [], not self.cat
            self.set_status("Мяу-режим включён" if self.cat else "Мяу-режим выключен",
                            "Пять кликов по заголовку — и уши спрячутся." if self.cat else "Уши спрятаны.")

    # ---------- настройки ----------
    def save(self):
        if self.save_job:
            self.root.after_cancel(self.save_job)
            self.save_job = None
        if getattr(self, "v", None):
            self.s.update({k: v.get() for k, v in self.v.items()})
        if self.root.winfo_ismapped():
            self.s.update(x=self.root.winfo_x(), y=self.root.winfo_y())
        tmp = SETTINGS + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.s, f, ensure_ascii=False, indent=1)
            os.replace(tmp, SETTINGS)  # атомарно: при сбое не останется полузаписанного файла
        except OSError as e:
            print("Настройки не сохранены:", repr(e))

    def save_soon(self):
        """Ползунки и поле словаря меняются часто — пишем файл не чаще раза в 0,4 с."""
        if getattr(self, "v", None):
            self.s.update({k: v.get() for k, v in self.v.items()})
        if not self.save_job:
            self.save_job = self.root.after(400, self.save)

    def set_value(self, key, value):
        self.s[key] = value
        self.save_soon()

    def on_slider(self, key, v, label, fmt):
        v = int(round(v)) if key == "beam" else round(v, 2)
        label.configure(text=fmt(v))
        self.set_value(key, v)

    def set_and_reload(self, key, value):
        if self.s[key] == value:
            return
        self.set_value(key, value)
        self.reload()

    def set_theme(self, name):
        self.s["theme"] = {b: a for a, b in THEME_NAMES.items()}[name]
        self.save()
        self.transition(self.apply_theme, self.root)

    def apply_theme(self):
        """Виджеты CTk перекрашивает сама CTk (цвета заданы парами), холст и заголовок окна — здесь."""
        P = self.P = self.palette()
        ctk.set_appearance_mode(P["mode"])
        dark = ctypes.c_int(P["mode"] == "dark")
        ctypes.windll.dwmapi.DwmSetWindowAttribute(HWND(self.hwnd), 20, ctypes.byref(dark), 4)  # тёмный заголовок
        user32.SetWindowPos(self.hwnd, None, 0, 0, 0, 0, 0x37)  # перерисовать рамку, не трогая место, размер и фокус
        self.c.configure(bg=P["bg"])
        self.c.itemconfig(self.headline, fill=P["text"])
        self.text.tag_config("hint", foreground=P["muted"])
        self.set_status(*self.status)

    def set_accent(self, color):
        old, self.s["accent"] = self.T, color
        self.save()
        self.P, self.T = self.palette(), self.tones()
        self.recolor(self.root, {old["accent"]: color, old["hover"]: self.T["hover"]})
        for c, b in self.swatches.items():
            b.configure(border_width=3 if c == color else 0)

    def recolor(self, w, pairs):
        """Меняет старый акцент на новый во всех виджетах. Кружки выбора акцента не трогаем — у них свой цвет."""
        if w in self.swatches.values():
            return
        for opt in ("fg_color", "hover_color", "progress_color", "button_color", "button_hover_color",
                    "selected_color", "selected_hover_color"):
            try:
                v = w.cget(opt)
            except (ValueError, tk.TclError):  # у этого виджета нет такого цвета
                continue
            if isinstance(v, (str, tuple)) and v in pairs:
                w.configure(**{opt: pairs[v]})
        for child in w.winfo_children():
            self.recolor(child, pairs)

    def set_mic(self, name):
        if self.mic_stream:
            self.stop_mic_test()
        self.set_value("mic", "" if name == "Системный по умолчанию" else name)

    def reset_recognition(self):
        for key in ("threshold", "pause", "beam", "prompt"):
            self.s[key] = DEFAULTS[key]
        for key, (slider, label, fmt) in self.sliders.items():
            slider.set(self.s[key])
            label.configure(text=fmt(self.s[key]))
        self.prompt_entry.delete(0, "end")
        self.save()

    def test_mic(self):
        if self.mic_stream:
            self.stop_mic_test()
            return
        if self.state in ("recording", "finishing"):
            return
        try:
            self.mic_stream = self.engine.open_stream(lambda _: None)
        except Exception as e:
            self.mic_stream = None
            self.set_error("Микрофон не открылся", str(e))
            return
        self.mic_until = time.time() + 6
        self.mic_btn.configure(text="Стоп")
        self.kick()

    def stop_mic_test(self):
        stream, self.mic_stream = self.mic_stream, None
        if stream:
            try:
                stream.stop()
                stream.close()
            except Exception as e:
                print("Тест микрофона закрылся с ошибкой:", repr(e))
        self.engine.level = 0.0
        try:
            self.mic_bar.set(0)
            self.mic_btn.configure(text="Проверить")
        except tk.TclError:
            pass

    def show_path(self):
        path = self.s["path"]
        self.path_lbl.configure(text=path if len(path) < 44 else "…" + path[-42:])

    def show_stats(self):
        n = self.s["words"]
        minutes = round(n / 40)  # обычная скорость печати — около 40 слов в минуту
        text = f"{n:,} {plural(n, 'слово', 'слова', 'слов')}".replace(",", " ")
        if minutes >= 60:
            text += f", ≈{round(minutes / 60)} ч без клавиатуры"
        elif minutes:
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
            try:
                self.ui_q.get()()
            except Exception as e:  # ошибка в одном обработчике не должна останавливать окно
                print("Ошибка в окне:", repr(e))
        self.root.after(15, self.pump)

    def set_status(self, head, sub="", error=False):
        self.status = (head, sub, error)
        if self.cat and head and not error:
            head += ", мяу"
        self.c.itemconfig(self.headline, text=head)
        self.c.itemconfig(self.subline, text=sub, fill=REC if error else self.P["muted"])
        if self.state != "loading":
            self.update_strip(force=True)

    def set_error(self, head, sub):
        self.set_status(head, sub, True)

    def hint_shown(self):
        return "hint" in self.text.tag_names("1.0")

    def hint(self):
        if not self.hotkey_ok:
            return "Нажмите на шар (Ctrl+Alt+Пробел занят другой программой)"
        return "Нажмите на шар или Ctrl+Alt+Пробел"

    def reload(self):
        if self.state in ("recording", "finishing"):
            self.pending_reload = True
            self.set_status("Слушаю", "Новая модель загрузится, как только вы остановите запись.")
            return
        self.pending_reload = False
        self.state = "loading"
        self.engine.load(self.on_ready)
        self.kick()
        self.update_strip(force=True)

    def on_ready(self, error=None):
        if error:
            self.state = "error"
            self.set_error("Модель не загрузилась", f"{error}. Нажмите на шар, чтобы попробовать снова. "
                                                    "Подробности в %LOCALAPPDATA%\\VoiceButton\\log.txt")
            return
        self.state = "idle"
        self.flash = 0.6
        self.kick()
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
        if self.state == "error":
            return self.reload()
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
        self.kick()
        if self.hint_shown():
            self.text.delete("1.0", "end")
        self.set_status("Слушаю", "Текст появится после короткой паузы. Нажмите на шар, чтобы закончить.")

    def on_text(self, text):
        egg = EGGS.get(normalize(text))
        if egg:
            self.barrel_roll() if egg == "barrel" else self.confetti()
            return
        self.text.insert("end", (" " if self.session else "") + text)
        self.text.see("end")
        self.session.append(text)
        before, self.s["words"] = self.s["words"], self.s["words"] + len(text.split())
        if self.s["words"] // 1000 > before // 1000:
            self.confetti()
            self.set_status(f"{self.s['words'] // 1000 * 1000} слов!", "Это уже небольшой рассказ. Продолжайте.")
        self.show_stats()
        if self.v["live"].get():
            self.type_queue.append(text)
            self.flush_typing()

    def flush_typing(self):
        """Печатает очередь фраз, когда отпущены модификаторы: иначе Ctrl+Alt от горячей клавиши
        превратил бы буквы в чужие сочетания клавиш."""
        self.type_job = None
        if not self.type_queue:
            return
        if any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in (0x10, 0x11, 0x12, 0x5B, 0x5C)):
            self.type_job = self.root.after(25, self.flush_typing)
            return
        target = user32.GetForegroundWindow()
        if target == self.hwnd:
            self.type_queue.clear()
            self.set_error("Текст не напечатан", "Сейчас активно окно VoiceButton. Кликните в нужное поле.")
            return
        while self.type_queue:
            text = self.type_queue.pop(0)
            same_window = self.last_typed[0] == target and time.time() - self.last_typed[1] < 600
            prefix = " " if same_window else ""
            if not type_text(prefix + text):
                self.set_error("Текст не напечатан", "Windows не дала напечатать в это окно — возможно, оно запущено "
                                                     "от администратора.")
            self.last_typed = (target, time.time())

    def on_done(self):
        full = " ".join(self.session)
        if full:
            self.text.insert("end", "\n\n")
        self.state = "idle"
        done, error = [], None
        if full and self.v["clip"].get():
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(full)
                done.append("скопировано в буфер")
            except tk.TclError as e:
                error = e
        if full and self.v["txt"].get():
            try:
                with open(self.s["path"], "a", encoding="utf-8") as f:
                    f.write(f"[{datetime.datetime.now():%d.%m.%Y %H:%M}]\n{full}\n\n")
                done.append("дописано в файл")
            except OSError as e:
                error = e
        self.state = "idle"
        self.save()
        if self.pending_reload:
            self.reload()
        if error:
            self.set_error("Текст не сохранён", f"{error}. Проверьте файл в настройках.")
        elif full:
            self.flash = 1.0
            self.kick()
            n = len(full.split())
            self.set_status(f"Готово, {n} {plural(n, 'слово', 'слова', 'слов')}",
                            (", ".join(done).capitalize() + ". " if done else "") + self.hint() + ".")
        elif self.state == "idle":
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
        try:
            self.engine.stop()
        except Exception as e:
            print("Ошибка при закрытии:", repr(e))
        if self.mic_stream:
            self.stop_mic_test()
        self.save()
        self.root.destroy()


assert plural(1, "слово", "слова", "слов") == "слово" and plural(12, "слово", "слова", "слов") == "слов"
assert plural(23, "слово", "слова", "слов") == "слова" and normalize("Сделай бочку!") == "сделай бочку"
assert blend("#000000", "#ffffff", 0.5) == "#808080" and mb(1_700_000_000) == "1,6 ГБ" and mb(5 * 2**20) == "5 МБ"
assert not is_junk("Добавь субтитры к видео") and is_junk("Субтитры сделал DimaTorzok")
assert sanitize({"path": OLD_PATH})["path"] == DEFAULTS["path"] and sanitize({"path": "D:\\a.txt"})["path"] == "D:\\a.txt"

if __name__ == "__main__":
    App().root.mainloop()
