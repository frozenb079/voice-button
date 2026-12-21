# Плавающая кнопка голосового ввода: клик = Win+H (встроенный голосовой ввод Windows)
# в поле, где сейчас курсор. Перетаскивание — зажать и тянуть, правый клик — закрыть.
import ctypes
import sys
import tkinter as tk

user32 = ctypes.windll.user32
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

TITLE = "VoiceButton"

# Повторный запуск закрывает прежнюю кнопку и занимает её место — иначе exe «не открывается».
_mutex = kernel32.CreateMutexW(None, True, "VoiceButton.SingleInstance")
if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
    old = user32.FindWindowW(None, TITLE)
    if old:
        user32.PostMessageW(old, 0x0010, 0, 0)  # WM_CLOSE
    if kernel32.WaitForSingleObject(_mutex, 5000) not in (0, 0x80):  # 0x80 — прежний процесс вышел
        sys.exit()

ctypes.windll.shcore.SetProcessDpiAwareness(2)  # чёткая отрисовка на экранах с масштабом
S = round(64 * user32.GetDpiForSystem() / 96)

VK_LWIN, VK_H, KEYUP = 0x5B, 0x48, 0x0002
BG, HOVER, KEY = "#2b2b2b", "#4a4a4a", "#ff00fe"


def dictate():
    for vk, flag in ((VK_LWIN, 0), (VK_H, 0), (VK_H, KEYUP), (VK_LWIN, KEYUP)):
        user32.keybd_event(vk, 0, flag, 0)


root = tk.Tk()
root.title(TITLE)
root.overrideredirect(True)
root.attributes("-topmost", True)
root.attributes("-transparentcolor", KEY)  # углы вокруг круга прозрачные
root.config(bg=KEY)
root.geometry(f"{S}x{S}+{root.winfo_screenwidth() - S - S // 2}+{root.winfo_screenheight() // 2 - S // 2}")

c = tk.Canvas(root, width=S, height=S, bg=KEY, highlightthickness=0, cursor="hand2")
c.pack()
circle = c.create_oval(1, 1, S - 2, S - 2, fill=BG, outline="#666666")
m = S / 2
w = max(2, round(S * 0.04))
c.create_line(m, S * 0.29, m, S * 0.47, width=S * 0.17, capstyle="round", fill="white")
c.create_arc(m - S * 0.17, S * 0.27, m + S * 0.17, S * 0.61, start=180, extent=180, style="arc", width=w, outline="white")
c.create_line(m, S * 0.61, m, S * 0.72, width=w, fill="white")
c.create_line(m - S * 0.1, S * 0.72, m + S * 0.1, S * 0.72, width=w, capstyle="round", fill="white")
c.bind("<Enter>", lambda _: c.itemconfig(circle, fill=HOVER))
c.bind("<Leave>", lambda _: c.itemconfig(circle, fill=BG))

# Окно не забирает фокус при клике — иначе текст полетит в саму кнопку, а не в нужное поле.
root.update_idletasks()
hwnd = user32.GetParent(root.winfo_id())
GWL_EXSTYLE, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW = -20, 0x08000000, 0x80
user32.SetWindowLongW(hwnd, GWL_EXSTYLE, user32.GetWindowLongW(hwnd, GWL_EXSTYLE) | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)

drag = {"moved": True}


def press(e):
    drag.update(x=e.x_root, y=e.y_root, wx=root.winfo_x(), wy=root.winfo_y(), moved=False)


def move(e):
    dx, dy = e.x_root - drag["x"], e.y_root - drag["y"]
    if abs(dx) + abs(dy) > 4:
        drag["moved"] = True
    if drag["moved"]:
        root.geometry(f"+{drag['wx'] + dx}+{drag['wy'] + dy}")


def release(_):
    if not drag["moved"]:
        dictate()


c.bind("<ButtonPress-1>", press)
c.bind("<B1-Motion>", move)
c.bind("<ButtonRelease-1>", release)
c.bind("<Button-3>", lambda _: root.destroy())
root.mainloop()
