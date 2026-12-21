"""Сквозная проверка без микрофона: речь синтезирует голос Windows (Irina, ru-RU),
дальше VAD режет её на фразы, Whisper распознаёт. Запуск: .venv\\Scripts\\python tests\\selftest.py [model]"""
import importlib.machinery, importlib.util, os, queue, subprocess, sys, tempfile, threading, time, wave
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
src = os.path.join(ROOT, "voice_button.pyw")
spec = importlib.util.spec_from_file_location("vb", src, loader=importlib.machinery.SourceFileLoader("vb", src))
vb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vb)

PHRASES = ["Привет, это проверка голосового ввода.", "Напиши функцию, которая сортирует список чисел по возрастанию."]


def speak(text, path):
    ps = ("Add-Type -AssemblyName System.Speech; $s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
          "$s.SelectVoice('Microsoft Irina Desktop'); "
          "$f = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo 16000, 'Sixteen', 'Mono'; "
          f"$s.SetOutputToWaveFile('{path}', $f); $s.Speak($env:VB_TEXT); $s.Dispose()")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True, env={**os.environ, "VB_TEXT": text})
    with wave.open(path) as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype("float32") / 32768


tmp = tempfile.mkdtemp()
pause = np.zeros(int(vb.RATE * 1.5), dtype="float32")
audio = np.concatenate([pause] + [x for i, p in enumerate(PHRASES) for x in (speak(p, os.path.join(tmp, f"{i}.wav")), pause)])
audio = audio[: len(audio) // vb.BLOCK * vb.BLOCK]

q, texts, ready, done = queue.Queue(), [], threading.Event(), threading.Event()
eng = vb.Engine(q.put)
eng.on_text, eng.on_done = texts.append, done.set
eng.cfg["model"] = sys.argv[1] if len(sys.argv) > 1 else "large-v3-turbo"
eng.load(lambda err=None: ready.set())


def pump(event):
    while not event.is_set():
        while not q.empty():
            q.get()()
        time.sleep(0.05)


pump(ready)
assert eng.model is not None, "модель не загрузилась, см. %LOCALAPPDATA%\\VoiceButton\\log.txt"
threading.Thread(target=eng.listen_loop, daemon=True).start()
t0 = time.time()
for block in audio.reshape(-1, vb.BLOCK):
    eng.audio.put(block.copy())
eng.audio.put(None)
pump(done)
print(f"{eng.device}: {len(audio) / vb.RATE:.1f} с речи за {time.time() - t0:.1f} с")
for t in texts:
    print(" ", t)
assert len(texts) == 2, texts
assert "провер" in texts[0].lower() and "сорт" in texts[1].lower(), texts
print("OK")
