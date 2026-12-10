#!/usr/bin/env python3
"""Учебная демонстрация направления к неподвижной условной цели."""

import argparse
from dataclasses import dataclass
import re
import subprocess
import sys
import tkinter as tk


BACKGROUND = '#0c141c'
PANEL = '#12202c'
GRID = '#253949'
TEXT = '#e6eef4'
MUTED = '#9db1c1'
CYAN = '#68e1dc'
GOLD = '#ffd277'
RED = '#ff8797'
MAX_DEMO_AGE_SECONDS = 8.0


@dataclass(frozen=True)
class ScenarioStep:
    """Входные данные учебной сцены и ожидаемая сторона стрелки."""

    name: str
    nose_up: bool
    frame_time: float
    display_time: float
    expected_side: int


SCENARIO = (
    ScenarioStep('Исходное положение', True, 0.0, 1.0, 1),
    ScenarioStep('Разворот на месте', False, 2.0, 3.0, -1),
    ScenarioStep('Перед сроком устаревания', False, 2.0, 9.9, -1),
    ScenarioStep('На границе устаревания', False, 2.0, 10.0, 0),
    ScenarioStep('Кадры не обновились', False, 2.0, 12.0, 0),
    ScenarioStep('Поступил свежий кадр', False, 12.0, 12.5, -1),
)


def place_window(root):
    """Разместить окно на активном HDMI, если X11 сообщает его положение."""
    root.geometry('1200x700')
    try:
        outputs = subprocess.run(['xrandr', '--query'], capture_output=True, text=True,
                                 timeout=2, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return
    output = re.search(r'^HDMI\S*\s+connected\s+(?:primary\s+)?'
                       r'(\d+)x(\d+)\+(\d+)\+(\d+)', outputs, re.M)
    if output:
        width, height, left, top = map(int, output.groups())
        window_width, window_height = min(width, 1200), min(height, 700)
        x = left + (width - window_width) // 2
        y = top + (height - window_height) // 2
        root.geometry(f'{window_width}x{window_height}+{x}+{y}')


class TurnDemo:
    """Показать два положения носа и отказ индикации для старых данных."""

    def __init__(self, root):
        self.root = root
        self.nose_up = True
        self.frame_time = 0.0
        self.display_time = 1.0

        root.title('AI Video Map — учебный разворот')
        root.configure(bg=BACKGROUND)
        root.minsize(800, 530)
        tk.Label(root, text='Направление к цели', font=('DejaVu Sans', 23, 'bold'),
                 bg=BACKGROUND, fg=TEXT).pack(anchor='w', padx=26, pady=(20, 2))
        self.timeline = tk.Label(root, bg=BACKGROUND, fg=MUTED, font=('DejaVu Sans', 11))
        self.timeline.pack(anchor='w', padx=26, pady=(0, 12))

        panels = tk.Frame(root, bg=BACKGROUND)
        panels.pack(fill='both', expand=True, padx=26, pady=(0, 14))
        panels.rowconfigure(0, weight=1)
        panels.columnconfigure((0, 1), weight=1, uniform='panel')
        self.map_view = self.create_panel(panels, 0, 'Условная карта')
        self.body_view = self.create_panel(panels, 1, 'Относительно аппарата')
        self.map_view.bind('<Configure>', lambda _event: self.draw_map())
        self.body_view.bind('<Configure>', lambda _event: self.draw_body())

        controls = tk.Frame(root, bg=BACKGROUND)
        controls.pack(fill='x', padx=26, pady=(0, 20))
        self.turn_button = self.create_button(controls, 'Развернуть на 180°', self.turn)
        self.position_button = self.create_button(controls, 'Состарить позицию', self.toggle_position)
        tk.Label(controls, text='Esc — закрыть', bg=BACKGROUND, fg=MUTED,
                 font=('DejaVu Sans', 10)).pack(side='right')
        root.bind('<Escape>', lambda _event: root.destroy())
        root.bind('<Control-c>', lambda _event: root.destroy())
        self.report()

    @staticmethod
    def create_panel(parent, column, title):
        """Создать одну из двух схем с подписью."""
        panel = tk.Frame(parent, bg=PANEL)
        panel.grid(row=0, column=column, sticky='nsew', padx=(0, 7) if column == 0 else (7, 0))
        tk.Label(panel, text=title, bg=PANEL, fg=TEXT, font=('DejaVu Sans', 14, 'bold')).pack(
            anchor='w', padx=18, pady=(12, 0))
        canvas = tk.Canvas(panel, bg=PANEL, highlightthickness=0)
        canvas.pack(fill='both', expand=True, padx=12, pady=(4, 8))
        return canvas

    @staticmethod
    def create_button(parent, title, action):
        """Добавить кнопку для выбора состояния сценария."""
        button = tk.Button(parent, text=title, command=action, bg=PANEL, fg=TEXT,
                           activebackground=GRID, activeforeground=TEXT,
                           font=('DejaVu Sans', 12), relief='flat', padx=14, pady=8)
        button.pack(side='left', padx=(0, 12))
        return button

    def indication(self):
        """Вернуть состояние фиксированного сценария с целью справа на карте."""
        if not self.fresh:
            return 'Позиция устарела', RED
        return ('Цель справа' if self.nose_up else 'Цель слева'), CYAN

    @property
    def age(self):
        """Посчитать возраст кадра на учебных часах."""
        return self.display_time - self.frame_time

    @property
    def fresh(self):
        """Определить пригодность кадра для учебной стрелки."""
        return 0 <= self.age < MAX_DEMO_AGE_SECONDS

    def draw_map(self):
        """Показать неподвижные точки и два возможных положения носа."""
        canvas = self.map_view
        width, height = canvas.winfo_width(), canvas.winfo_height()
        canvas.delete('all')
        cy = height * 0.48
        x, target_x = width * 0.33, width * 0.75
        for i in range(1, 8):
            canvas.create_line(width * i / 8, 24, width * i / 8, height - 58, fill=GRID)
        for i in range(1, 6):
            canvas.create_line(16, 24 + (height - 82) * i / 6, width - 16,
                               24 + (height - 82) * i / 6, fill=GRID)
        canvas.create_line(x, cy, target_x, cy, fill=GOLD, dash=(4, 6), tags='route')
        canvas.create_polygon(target_x, cy - 15, target_x + 15, cy, target_x, cy + 15,
                              target_x - 15, cy, fill=GOLD, tags='target')
        canvas.create_text(target_x, cy + 39, text='Цель B', fill=GOLD, font=('DejaVu Sans', 12))
        nose = -1 if self.nose_up else 1
        canvas.create_polygon(x, cy + nose * 24, x - 16, cy - nose * 18, x, cy - nose * 9,
                              x + 16, cy - nose * 18, fill=CYAN if self.fresh else MUTED, tags='body')
        canvas.create_text(x, cy + 39, text='Аппарат A', fill=TEXT, font=('DejaVu Sans', 12))

    def draw_body(self):
        """Показать сторону от аппарата или скрыть стрелку при старой позиции."""
        canvas = self.body_view
        width, height = canvas.winfo_width(), canvas.winfo_height()
        canvas.delete('all')
        x, y = width / 2, height * 0.45
        canvas.create_line(x, y - 90, x, y + 85, fill=GRID, dash=(5, 6))
        canvas.create_text(x, y - 110, text='Нос аппарата', fill=MUTED, font=('DejaVu Sans', 12))
        canvas.create_polygon(x, y - 25, x - 15, y + 17, x, y + 9, x + 15, y + 17,
                              fill=CYAN if self.fresh else MUTED)
        if self.fresh:
            side = 1 if self.nose_up else -1
            canvas.create_line(x + side * 26, y, x + side * width * 0.32, y, fill=GOLD,
                               width=5, arrow=tk.LAST, arrowshape=(17, 21, 7), tags='direction')
        label, color = self.indication()
        canvas.create_text(x, height * 0.78, text=label, fill=color,
                           font=('DejaVu Sans', 18, 'bold'), tags='status')

    def report(self):
        """Записать состояние схемы в журнал и обновить обе панели."""
        label, _ = self.indication()
        details = f'Кадр {self.frame_time:.1f} с   ·   Показ {self.display_time:.1f} с   ·   Возраст {self.age:.1f} с'
        self.timeline.configure(text=details)
        print(f'[Демонстрация] {label} · {details}', flush=True)
        self.draw_map()
        self.draw_body()

    def turn(self):
        """Развернуть условный аппарат, сохранив обе точки на месте."""
        self.nose_up = not self.nose_up
        self.report()

    def toggle_position(self):
        """Имитировать устаревание или поступление свежей позиции."""
        if self.fresh:
            self.display_time = self.frame_time + MAX_DEMO_AGE_SECONDS
        else:
            self.frame_time = self.display_time
        self.position_button.configure(text='Состарить позицию' if self.fresh else 'Обновить позицию')
        self.report()


def run_scenario(root, demo):
    """Показать контрольные шаги и сверить то, что реально нарисовано на схеме."""
    root.title('AI Video Map — контрольный сценарий')
    root.resizable(False, False)
    demo.turn_button.configure(state='disabled')
    demo.position_button.configure(state='disabled')
    root.update_idletasks()
    initial_route = demo.map_view.coords('route')
    expected_labels = {-1: 'Цель слева', 0: 'Позиция устарела', 1: 'Цель справа'}
    result = 1

    def show_step(index):
        """Подать одну запись и проверить стрелку, подпись и неподвижность точек."""
        nonlocal result
        step = SCENARIO[index]
        demo.nose_up = step.nose_up
        demo.frame_time = step.frame_time
        demo.display_time = step.display_time
        demo.report()
        arrow = demo.body_view.coords('direction')
        if len(arrow) == 4:
            actual_side = 1 if arrow[2] > arrow[0] else -1 if arrow[2] < arrow[0] else None
        else:
            actual_side = None if arrow else 0
        label = demo.body_view.itemcget('status', 'text')
        if (actual_side != step.expected_side or label != expected_labels[step.expected_side]
                or not initial_route or demo.map_view.coords('route') != initial_route):
            print(f'[Проверка] Сбой на шаге «{step.name}».', file=sys.stderr, flush=True)
            root.destroy()
            return
        print(f'[Проверка] {index + 1}/{len(SCENARIO)} {step.name} — подтверждено.', flush=True)
        if index + 1 < len(SCENARIO):
            root.after(1600, show_step, index + 1)
        else:
            result = 0
            root.after(1600, root.destroy)

    root.after(200, show_step, 0)
    root.mainloop()
    return result


def main():
    """Открыть учебную схему в графическом сеансе."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Показать и проверить контрольный сценарий')
    args = parser.parse_args()
    try:
        root = tk.Tk()
    except tk.TclError as error:
        print(f'[Демонстрация] Не удалось открыть окно: {error}', file=sys.stderr)
        return 1
    place_window(root)
    demo = TurnDemo(root)
    if args.check:
        return run_scenario(root, demo)
    root.mainloop()
    return 0


if __name__ == '__main__':
    sys.exit(main())
