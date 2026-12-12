#!/usr/bin/env python3
"""Окно управления виртуальной камерой и просмотра визуальной привязки."""

from dataclasses import replace
import math
from queue import Empty, SimpleQueue
import threading
import time
import tkinter as tk

import cv2


TITLE = "AI Video Map | Ручной проход"
KEYS = {
    "w": (1, 0), "up": (1, 0), "s": (-1, 0), "down": (-1, 0),
    "a": (0, 1), "left": (0, 1), "d": (0, -1), "right": (0, -1),
}
SPEED = 0.42
MAX_AGE = 6.0
BACKGROUND = "#131a24"
MUTED = "#a8b6c8"


def run_manual(camera, process, start, locate, names):
    """Ведёт живой показ кадров с управлением и независимым распознаванием."""
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        raise RuntimeError(f"Не удалось открыть окно ручного прохода: {exc}") from exc

    root.title(TITLE)
    root.geometry("860x620")
    root.minsize(630, 440)
    root.configure(bg=BACKGROUND)

    header = tk.Frame(root, bg=BACKGROUND)
    header.pack(fill="x", padx=20, pady=(12, 8))
    zone_label = tk.Label(header, text="Определяю зону…", fg=MUTED, bg=BACKGROUND,
                          font=("DejaVu Sans", 21, "bold"), anchor="w")
    zone_label.pack(side="left")
    info = tk.Label(header, fg=MUTED, bg=BACKGROUND, font=("DejaVu Sans", 11), anchor="e")
    info.pack(side="right")
    canvas = tk.Canvas(root, bg="#0b1017", highlightthickness=0)
    canvas.pack(fill="both", expand=True, padx=20)
    image = canvas.create_image(0, 0)
    tk.Label(root, text="Стрелки / WASD — движение    •    Esc / Q — выход",
             fg="#d4dfeb", bg=BACKGROUND, font=("DejaVu Sans", 11)).pack(pady=12)

    stop = threading.Event()
    keys_lock = threading.Lock()
    pressed = set()
    release_jobs = {}
    events = SimpleQueue()
    shown = 0.0
    result = photo = error = None

    def release(key):
        """Снимает одну клавишу и завершает отложенную обработку отпускания."""
        with keys_lock:
            pressed.discard(key)
        release_jobs.pop(key, None)

    def key_event(event):
        """Поддерживает удержание клавиш и повторные события X11."""
        key = event.keysym.lower()
        if event.type == tk.EventType.KeyPress and key in ("escape", "q"):
            root.quit()
            return "break"
        if key not in KEYS:
            return None
        job = release_jobs.pop(key, None)
        if job is not None:
            root.after_cancel(job)
        if event.type == tk.EventType.KeyPress:
            with keys_lock:
                pressed.add(key)
        else:
            release_jobs[key] = root.after(22, release, key)
        return "break"

    def reset_keys(_event):
        """Останавливает движение при переключении в другое окно."""
        for job in release_jobs.values():
            root.after_cancel(job)
        release_jobs.clear()
        with keys_lock:
            pressed.clear()

    def move_camera():
        """Перемещает камеру по свободной дорожке через проём с ограниченной скоростью."""
        view = start
        previous = time.monotonic()
        while not stop.wait(0.06):
            now = time.monotonic()
            distance = SPEED * min(now - previous, 0.15)
            previous = now
            with keys_lock:
                directions = {KEYS[key] for key in pressed}
            dx = sum(direction[0] for direction in directions)
            dy = sum(direction[1] for direction in directions)
            length = math.hypot(dx, dy)
            if not length:
                continue
            dest = replace(view,
                           x=min(4.5, max(-4.5, view.x + dx / length * distance)),
                           y=min(0.52, max(-0.52, view.y + dy / length * distance)))
            if dest != view:
                camera.move(dest)
                view = dest

    def recognize():
        """Обрабатывает свежий кадр без очереди и передаёт оконной нити только результат."""
        previous = 0.0
        while not stop.is_set():
            sample = camera.latest_frame(previous)
            if sample is None:
                stop.wait(0.04)
                continue
            previous, frame = sample
            found, node, reading = locate(frame)
            events.put(("result", (previous, found, node, reading)))

    def worker(target):
        """Доставляет сбой фоновой операции в оконную нить."""
        try:
            target()
        except Exception as exc:
            events.put(("error", exc))

    def redraw():
        """Обновляет видео и подписывает возраст кадра, по которому найдена зона."""
        nonlocal shown, photo, result, error
        try:
            while True:
                kind, value = events.get_nowait()
                if kind == "error":
                    raise value
                result = value
                _, found, node, reading = result
                print(f"[Навигатор] {names.get(found, 'Позиция потеряна')} | узел {node} | "
                      f"{reading['inliers']} совпадений | {reading['latency_ms']:.0f} мс")
        except Empty:
            pass
        except Exception as exc:
            error = exc
            root.quit()
            return

        code = process.poll()
        if code is not None:
            error = RuntimeError(f"Gazebo завершился во время ручного прохода (код {code})")
            root.quit()
            return
        try:
            sample = camera.latest_frame(shown)
            if sample is not None:
                shown, frame = sample
                h, w = frame.shape[:2]
                width, height = canvas.winfo_width(), canvas.winfo_height()
                scale = min(max(1, width) / w, max(1, height) / h)
                sw, sh = max(1, round(w * scale)), max(1, round(h * scale))
                rgb = cv2.cvtColor(cv2.resize(frame, (sw, sh)), cv2.COLOR_BGR2RGB)
                header = f"P6\n{sw} {sh}\n255\n".encode()
                photo = tk.PhotoImage(data=header + rgb.tobytes(), format="PPM")
                canvas.itemconfigure(image, image=photo)
                canvas.coords(image, width // 2, height // 2)

            now = time.monotonic()
            if now - shown > 2.0:
                zone_label.configure(text="Нет свежего видео", fg="#ff9d92")
                info.configure(text="")
            elif result is not None:
                received, found, _, _ = result
                age = now - received
                if age > MAX_AGE:
                    zone_label.configure(text="Оценка устарела", fg="#ffd185")
                elif found is None:
                    zone_label.configure(text="Позиция потеряна", fg="#ff9d92")
                else:
                    zone_label.configure(text=names[found], fg="#9dedc0")
                info.configure(text=f"Кадр {age:.1f} с назад")
            root.after(35, redraw)
        except (RuntimeError, tk.TclError, cv2.error) as exc:
            error = exc
            root.quit()

    root.bind("<KeyPress>", key_event)
    root.bind("<KeyRelease>", key_event)
    root.bind("<FocusOut>", reset_keys)
    root.protocol("WM_DELETE_WINDOW", root.quit)
    root.focus_set()
    threads = [threading.Thread(target=worker, args=(target,)) for target in (move_camera, recognize)]
    for thread in threads:
        thread.start()
    print("[Ручной проход] Стрелки или WASD — движение. Esc или Q — выход.")
    root.after(0, redraw)
    try:
        root.mainloop()
    finally:
        stop.set()
        root.destroy()
        for thread in threads:
            thread.join()
    if error is not None:
        raise RuntimeError(f"Ошибка ручного прохода: {error}") from error
