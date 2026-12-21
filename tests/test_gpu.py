"""Какой тип вычислений выберет загрузка на разных видеокартах: возможности карты и сбои подменяются.
Нужна любая NVIDIA с CUDA. Запуск: .venv\\Scripts\\python tests\\test_gpu.py   (закроет запущенный VoiceButton)"""
import importlib.machinery, importlib.util, os, sys, queue, threading, time
src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "voice_button.pyw")
spec = importlib.util.spec_from_file_location("vb", src, loader=importlib.machinery.SourceFileLoader("vb", src))
vb = importlib.util.module_from_spec(spec); spec.loader.exec_module(vb)
import ctranslate2, faster_whisper
real_types, real_count, RealWM = ctranslate2.get_supported_compute_types, ctranslate2.get_cuda_device_count, faster_whisper.WhisperModel
picked = []
class Spy(RealWM):
    def __init__(self, path, device, compute_type, **kw):
        if FAIL and device == "cuda" and compute_type == FAIL: raise RuntimeError("CUDA failed with error out of memory")
        super().__init__(path, device=device, compute_type=compute_type, **kw); picked.append((device, compute_type))
faster_whisper.WhisperModel = Spy
def run(name, cuda_types=None, count=None, fail=None, expect=None):
    global FAIL; FAIL = fail; picked.clear()
    ctranslate2.get_supported_compute_types = (lambda d: cuda_types if d == "cuda" else real_types(d)) if cuda_types else real_types
    ctranslate2.get_cuda_device_count = (lambda: count) if count is not None else real_count
    q, done = queue.Queue(), threading.Event()
    e = vb.Engine(q.put, dict(vb.DEFAULTS, model="small"))
    e.load(lambda err=None: done.set())
    while not done.is_set():
        while not q.empty(): q.get()()
        time.sleep(0.05)
    got = picked[-1]
    print(("OK  " if got == expect else "FAIL"), name, got, "|", e.device)
    return got == expect
ok = all([
    run("RTX 30xx (настоящая)", expect=("cuda", "float16")),
    run("GTX 10xx без float16", cuda_types={"int8_float32", "int8", "float32"}, expect=("cuda", "int8_float32")),
    run("мало видеопамяти", fail="float16", expect=("cuda", "int8_float16")),
    run("AMD/Intel, нет CUDA", count=0, expect=("cpu", "int8")),
])
sys.exit(0 if ok else 1)
