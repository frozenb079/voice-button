"""Проверка распознавания и его настроек без микрофона.
Речь синтезирует голос Windows (Irina, ru-RU), дальше VAD режет её на фразы, Whisper распознаёт.
Запуск: .venv\\Scripts\\python tests\\test_engine.py   (закроет запущенный VoiceButton — программа одна на систему)"""
import importlib.machinery, importlib.util, os, queue, subprocess, tempfile, threading, time, wave
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
src = os.path.join(ROOT, "voice_button.pyw")
spec = importlib.util.spec_from_file_location("vb", src, loader=importlib.machinery.SourceFileLoader("vb", src))
vb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vb)
TMP = tempfile.mkdtemp()


def speak(text, name):
    path = os.path.join(TMP, name + ".wav")
    ps = ("Add-Type -AssemblyName System.Speech; $s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
          "$s.SelectVoice('Microsoft Irina Desktop'); "
          "$f = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo 16000, 'Sixteen', 'Mono'; "
          f"$s.SetOutputToWaveFile('{path}', $f); $s.Speak($env:VB_TEXT); $s.Dispose()")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True, env={**os.environ, "VB_TEXT": text})
    with wave.open(path) as w:
        audio = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype("float32") / 32768
    loud = np.flatnonzero(np.abs(audio) > 0.01)  # синтезатор добавляет тишину по краям — срезаем, чтобы паузы были точными
    return audio[loud[0]:loud[-1] + 1]


def silence(sec):
    return np.zeros(int(vb.RATE * sec), dtype="float32")


def pump(q, event):
    while not event.is_set():
        while not q.empty():
            q.get()()
        time.sleep(0.02)


def load(**cfg):
    q, ready, err = queue.Queue(), threading.Event(), []
    eng = vb.Engine(q.put, {**vb.DEFAULTS, **cfg})
    eng.load(lambda e=None: (err.append(e), ready.set()))
    pump(q, ready)
    assert eng.model is not None and not err[0], err
    eng.q = q
    threading.Thread(target=eng.listen_loop, daemon=True).start()
    return eng


def run(eng, audio, **cfg):
    eng.cfg.update(cfg)
    texts, done = [], threading.Event()
    eng.on_text, eng.on_done = texts.append, done.set
    audio = audio[: len(audio) // vb.BLOCK * vb.BLOCK]
    for block in audio.reshape(-1, vb.BLOCK):
        eng.audio.put(block.copy())
    eng.audio.put(None)
    pump(eng.q, done)
    return texts


results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("OK   " if cond else "FAIL ") + name, "|", detail)


# --- логика без модели ---
s = vb.sanitize({"threshold": "abc", "pause": 99, "beam": 0.2, "model": "evil", "accent": "#000", "x": 5,
                 "words": -3, "prompt": "x" * 900, "live": "yes"})
check("испорченный файл настроек чинится", s["threshold"] == 0.5 and s["pause"] == 2.0 and s["beam"] == 1
      and s["model"] == "large-v3-turbo" and s["accent"] == vb.ACCENTS[0] and s["x"] is None
      and s["words"] == 0 and len(s["prompt"]) == 500 and s["live"] is True, s)
check("фильтр мусора не трогает обычный текст",
      not vb.is_junk("Добавь субтитры к видео") and vb.is_junk("Продолжение следует..."))

# --- распознавание с настройками ---
p1 = speak("Привет, это проверка голосового ввода.", "p1")
p2 = speak("Напиши функцию, которая сортирует список чисел.", "p2")
speech = np.concatenate([silence(1), p1, silence(1.2), p2, silence(2.5)])  # между фразами ровно 1,2 с

eng = load()
t0 = time.time()
texts = run(eng, speech)
check(f"пауза 0,7 с → две фразы ({eng.device}, {time.time() - t0:.1f} с)",
      len(texts) == 2 and "провер" in texts[0].lower() and "сорт" in texts[1].lower(), texts)
texts = run(eng, speech, pause=2.0)
check("пауза 2 с → одна фраза", len(texts) == 1 and "провер" in texts[0].lower() and "сорт" in texts[0].lower(), texts)
texts = run(eng, speech, pause=0.7, lang="en")
check("язык English → текст на английском", any(sum(c.isascii() for c in t if c.isalpha()) > 10 for t in texts), texts)
texts = run(eng, speech, lang="ru", beam=1)
check("точность поиска 1", len(texts) == 2 and "сорт" in texts[1].lower(), texts)
texts = run(eng, speech, beam=5, prompt="Claude, Python")
check("словарь передаётся в модель", len(texts) == 2, texts)
noise = (np.random.default_rng(1).standard_normal(vb.RATE * 4) * 0.03).astype("float32")
check("белый шум не превращается в текст", run(eng, noise, prompt="") == [])

cpu = load(model="small", compute="cpu")
t0 = time.time()
texts = run(cpu, speech)
check(f"вычисления «Процессор» ({cpu.device}, {time.time() - t0:.1f} с)",
      cpu.device == "процессор" and len(texts) == 2 and "сорт" in texts[1].lower(), texts)

print(f"\n{sum(results)} из {len(results)} проверок прошли")
raise SystemExit(0 if all(results) else 1)
