#!/usr/bin/env python3
"""Поиск кота по RGB-кадрам в сцене с двумя комнатами."""

from dataclasses import dataclass, replace
import hashlib
import json
import math
from pathlib import Path
import random
import subprocess
import tempfile
import xml.etree.ElementTree as ET

import cv2
import numpy as np
import onnxruntime as ort


ASSETS = Path(__file__).resolve().parent / "tmp" / "rooms" / "assets"
CAT_MESH = (
    "tabby.glb", "https://mint.gg/free-3d-models/download/tabby-house-cat",
    "c462f71d7d2aa1acfa92ca14bbd96930de1f620e584288983f7f212409a0dba0",
)
WEIGHTS = (
    "yolox-tiny.onnx",
    "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_tiny.onnx",
    "427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7",
)
WEIGHTS_S = (
    "yolox-s.onnx",
    "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_s.onnx",
    "c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063",
)
CAT_CLASS = 15
FOV = 1.56
CONFIDENCE = 0.35
WINDOW = "AI Video Map | Cat search"


@dataclass(frozen=True)
class Detection:
    """Рамка кота в координатах RGB-кадра и оценка модели."""

    box: tuple
    score: float


def asset(spec):
    """Скачивает файл в кэш проекта и сверяет его контрольную сумму."""
    filename, url, expected = spec
    ASSETS.mkdir(parents=True, exist_ok=True)
    target = ASSETS / filename

    def digest(path):
        """Читает SHA-256 файла без загрузки всего файла в память."""
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    if not target.is_file():
        print(f"[Ресурсы] Загружаю {filename}.")
        with tempfile.TemporaryDirectory(dir=ASSETS) as staging:
            download = Path(staging) / filename
            fetched = subprocess.run(
                ["curl", "-fsSL", "--max-time", "60", "--output", str(download), url],
                capture_output=True, text=True,
            )
            if fetched.returncode:
                raise RuntimeError(f"Не удалось скачать {filename}: {fetched.stderr.strip()}")
            if digest(download) != expected:
                raise RuntimeError(f"Контрольная сумма скачанного файла не совпала: {filename}")
            download.replace(target)
    if digest(target) != expected:
        raise RuntimeError(f"Контрольная сумма локального файла не совпала: {target}")
    return target


class CatDetector:
    """Запускает YOLOX-Tiny и возвращает лучшую рамку класса cat."""

    def __init__(self, path):
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        self.net = ort.InferenceSession(str(path), sess_options=options,
                                        providers=["CPUExecutionProvider"])
        self.input = self.net.get_inputs()[0].name
        self.size = int(self.net.get_inputs()[0].shape[2])
        grids, steps = [], []
        for stride in (8, 16, 32):
            axis = np.arange(self.size // stride)
            x, y = np.meshgrid(axis, axis)
            grids.append(np.stack((x, y), axis=-1).reshape(-1, 2))
            steps.append(np.full((x.size, 1), stride, dtype=np.float32))
        self.grid = np.concatenate(grids)
        self.steps = np.concatenate(steps)

    def detect(self, frame):
        """Проверяет весь кадр и центральные фрагменты с увеличением."""
        height, width = frame.shape[:2]
        best = self.detect_crop(frame)
        for width_ratio, height_ratio in ((0.60, 0.70), (0.34, 0.46)):
            left = round(width * (1 - width_ratio) / 2)
            top = round(height * (1 - height_ratio) / 2)
            candidate = self.detect_crop(frame[top:height - top, left:width - left])
            if candidate is not None and (best is None or candidate.score > best.score):
                x1, y1, x2, y2 = candidate.box
                best = Detection((x1 + left, y1 + top, x2 + left, y2 + top), candidate.score)
        return best

    def detect_crop(self, frame):
        """Декодирует результат YOLOX в исходные координаты изображения."""
        height, width = frame.shape[:2]
        ratio = self.size / max(height, width)
        resized = cv2.resize(frame, (int(width * ratio), int(height * ratio)))
        padded = np.full((self.size, self.size, 3), 114, dtype=np.uint8)
        h, w = resized.shape[:2]
        padded[:h, :w] = resized
        model_input = np.ascontiguousarray(padded.transpose(2, 0, 1)[None], dtype=np.float32)
        pred = self.net.run(None, {self.input: model_input})[0][0]
        classes = pred[:, 5:]
        scores = pred[:, 4] * classes[:, CAT_CLASS]
        matches = np.flatnonzero((scores >= CONFIDENCE) & (classes.argmax(axis=1) == CAT_CLASS))
        if not len(matches):
            return None

        idx = matches[scores[matches].argmax()]
        center = (pred[idx, :2] + self.grid[idx]) * self.steps[idx] / ratio
        radius = np.exp(pred[idx, 2:4]) * self.steps[idx] / (2 * ratio)
        lo = np.maximum(0, center - radius)
        hi = np.minimum((width - 1, height - 1), center + radius)
        if min(hi - lo) < 10 or min(lo) < 2 or hi[0] >= width - 2 or hi[1] >= height - 2:
            return None
        return Detection(tuple(map(float, (*lo, *hi))), float(scores[idx]))


class CombinedCatDetector:
    """Проверяет кадр двумя моделями с разным размером входа."""

    def __init__(self):
        self.tiny = CatDetector(asset(WEIGHTS))
        self.large = CatDetector(asset(WEIGHTS_S))

    def detect(self, frame):
        """Использует более крупную модель, если первая не увидела кота."""
        return self.tiny.detect(frame) or self.large.detect(frame)


def cat_entity(mesh, room, rng=None):
    """Возвращает скрытое от алгоритма размещение статичной 3D-модели кота."""
    if room is None:
        return None, None
    rng = rng or random.SystemRandom()
    room = rng.choice(("A", "B")) if room == "random" else room
    # Мебель и открытое дверное полотно с запасом на габариты кота.
    obstacles = [
        (-4.60, -2.70, 1.50, 2.38), (-3.10, -2.10, -2.45, -1.40),
        (-2.25, -0.75, 0.72, 1.02), (1.66, 2.82, -2.34, -1.55),
        (3.30, 4.06, 1.45, 2.29), (4.61, 5.99, -2.20, -1.52),
    ]
    for _ in range(1000):
        x = rng.uniform(-5.60, -1.50) if room == "A" else rng.uniform(1.50, 5.60)
        y = rng.choice((-1, 1)) * rng.uniform(0.75, 1.60)
        if all(not (x0 - 0.35 <= x <= x1 + 0.35 and y0 - 0.35 <= y <= y1 + 0.35)
               for x0, x1, y0, y1 in obstacles):
            break
    else:
        raise RuntimeError("Не удалось выбрать свободное место для кота")
    yaw = rng.uniform(-math.pi, math.pi)
    scale = 0.23
    # У glTF вертикаль Y, низ этой модели находится в Y = -0.92234.
    height = 0.92234 * scale + 0.015
    model = ET.Element("model", name="tabby")
    ET.SubElement(model, "static").text = "true"
    ET.SubElement(model, "pose").text = f"{x} {y} {height} 0 0 {yaw}"
    link = ET.SubElement(model, "link", name="body")
    visual = ET.SubElement(link, "visual", name="fur")
    ET.SubElement(visual, "pose").text = f"0 0 0 {math.pi / 2} 0 0"
    shape = ET.SubElement(ET.SubElement(visual, "geometry"), "mesh")
    ET.SubElement(shape, "uri").text = mesh.as_uri()
    ET.SubElement(shape, "scale").text = f"{scale} {scale} {scale}"
    return model, {"room": room, "x_m": x, "y_m": y, "yaw_rad": yaw}


def place_cat(camera, world, output, room, rng=None):
    """Добавляет кота после построения опорной карты и сохраняет полную сцену."""
    model, fixture = cat_entity(asset(CAT_MESH), room, rng) if room is not None else (None, None)
    tree = ET.parse(world)
    if model is not None:
        tree.find("world").append(model)
        sdf = ET.Element("sdf", version="1.10")
        sdf.append(model)
        camera.spawn(ET.tostring(sdf, encoding="unicode"))
    tree.write(output / "search-world.sdf", encoding="utf-8", xml_declaration=True)
    return fixture


def floor_point(view, detection, image_shape):
    """Проецирует нижний центр рамки на пол с учётом ракурса RGB-камеры."""
    height, width = image_shape[:2]
    left, _, right, bottom = detection.box
    if bottom >= height - 2 or left < 2 or right >= width - 2:
        return None
    focal = (width / 2) / math.tan(FOV / 2)
    side = (width / 2 - (left + right) / 2) / focal
    down = (bottom - height / 2) / focal
    forward = math.cos(view.pitch) - math.sin(view.pitch) * down
    vertical = -math.sin(view.pitch) - math.cos(view.pitch) * down
    if vertical >= -0.03:
        return None
    distance = -view.z / vertical
    x = view.x + distance * (math.cos(view.yaw) * forward - math.sin(view.yaw) * side)
    y = view.y + distance * (math.sin(view.yaw) * forward + math.cos(view.yaw) * side)
    return (x, y) if abs(x) < 6.8 and abs(y) < 2.7 else None


def confirm(camera, detector, view, frame, detection, zone):
    """Перенаправляет камеру на рамку и сверяет две независимые оценки места."""
    first = floor_point(view, detection, frame.shape)
    if first is None:
        return None
    h, w = frame.shape[:2]
    left, top, right, bottom = detection.box
    focal = (w / 2) / math.tan(FOV / 2)
    yaw_shift = math.atan2(w / 2 - (left + right) / 2, focal)
    pitch_shift = math.atan2((top + bottom) / 2 - h / 2, focal)
    directed = replace(view, x=view.x + 0.08, yaw=view.yaw + yaw_shift + 0.07,
                       pitch=min(1.0, max(0.10, view.pitch + pitch_shift)))
    fresh, _ = camera.set_view(directed)
    repeated = detector.detect(fresh)
    second = floor_point(directed, repeated, fresh.shape) if repeated else None
    if second is None or math.dist(first, second) > 0.60 or zone(first[0]) != zone(second[0]):
        return None

    point = tuple(round((a + b) / 2, 2) for a, b in zip(first, second))
    result = {"room": zone(point[0]), "x_m": point[0], "y_m": point[1],
              "scores": [round(detection.score, 3), round(repeated.score, 3)],
              "box_px": [round(value) for value in repeated.box]}
    return result, fresh, directed


def overlay(frame, camera_room, node, view, result=None):
    """Рисует найденного кота и положение камеры на плане двух комнат."""
    image = cv2.copyMakeBorder(frame, 0, 144, 0, 0, cv2.BORDER_CONSTANT, value=(32, 26, 22))
    height, width = frame.shape[:2]
    mint = (159, 241, 150)
    text = (232, 233, 227)
    if result is not None:
        x1, y1, x2, y2 = result["box_px"]
        cv2.rectangle(image, (x1, y1), (x2, y2), mint, 2, cv2.LINE_AA)
        cv2.putText(image, "CAT", (x1, max(20, y1 - 8)), cv2.FONT_HERSHEY_DUPLEX, 0.67,
                    mint, 2, cv2.LINE_AA)
        region = "DOORWAY" if result["room"] == "door" else f"ROOM {result['room']}"
        title = f"Cat found in {region}"
        status = f"Estimated position  X {result['x_m']:+.2f} m  Y {result['y_m']:+.2f} m"
    else:
        title = "Searching for the cat"
        status = f"Camera: {camera_room or 'locating'}   |   Map node: {node if node is not None else '...'}"
    cv2.putText(image, title, (16, height + 40), cv2.FONT_HERSHEY_DUPLEX,
                0.63, mint if result else text, 1, cv2.LINE_AA)
    cv2.putText(image, status, (16, height + 68), cv2.FONT_HERSHEY_SIMPLEX,
                0.42, text, 1, cv2.LINE_AA)
    cv2.putText(image, "Esc / Q: close", (16, height + 104), cv2.FONT_HERSHEY_SIMPLEX,
                0.43, (185, 184, 176), 1, cv2.LINE_AA)

    cx, cy = width - 144, height + 73
    line = (122, 119, 108)

    def pixel(x, y):
        """Переводит метры сцены в координаты мини-карты."""
        return round(cx + 18 * x), round(cy - 18 * y)

    cv2.rectangle(image, pixel(-6.9, 2.8), pixel(6.9, -2.8), line, 1)
    cv2.line(image, pixel(0, 2.8), pixel(0, 0.82), line, 1)
    cv2.line(image, pixel(0, -0.82), pixel(0, -2.8), line, 1)
    for label, x in (("A", -6.24), ("B", 5.85)):
        cv2.putText(image, label, pixel(x, 1.68), cv2.FONT_HERSHEY_SIMPLEX, 0.50,
                    text, 1, cv2.LINE_AA)
    cv2.circle(image, pixel(view.x, view.y), 4, (245, 180, 90), -1, cv2.LINE_AA)
    if result:
        mark = pixel(result["x_m"], result["y_m"])
        cv2.circle(image, mark, 6, mint, -1, cv2.LINE_AA)
    return image


def preview_frame(image, wait_ms=1):
    """Обновляет окно и возвращает запрос на закрытие."""
    cv2.imshow(WINDOW, image)
    key = cv2.waitKey(wait_ms) & 0xFF
    return key in (27, ord("q")) or cv2.getWindowProperty(WINDOW, cv2.WND_PROP_VISIBLE) < 1


def scan_rooms(camera, navigator, locate, detector, start, zone, output, preview):
    """Проходит опорные узлы и обследует разные направления в каждой комнате."""
    readings = []
    image = None
    for node in navigator.nodes:
        # Узлы карты сняты вдоль свободной дорожки. По бокам камера поворачивается на месте.
        center = replace(start, x=float(node["pose"]["x"]))
        frame, _ = camera.set_view(center)
        room, matched, _ = locate(frame)
        print(f"[Поиск] Опорный узел {node['id']} | привязка {matched} | зона {room or 'не найдена'}")
        views = [(center, frame)]
        if room is not None and room != "door":
            views.extend((replace(center, yaw=yaw, pitch=0.64), None)
                         for yaw in (-0.82, 0.82, -1.24, 1.24, -1.68, 1.68,
                                     -2.08, 2.08, -2.42, 2.42))
        for view, image in views:
            if image is None:
                image, _ = camera.set_view(view)
            detection = detector.detect(image)
            readings.append({"camera_node": matched, "camera_room": room, "x_m": view.x,
                             "yaw_deg": round(math.degrees(view.yaw), 1),
                             "cat_score": round(detection.score, 3) if detection else None})
            if preview and preview_frame(overlay(image, room, matched, view)):
                return {"status": "cancelled", "views": readings}
            if detection is None:
                continue
            checked = confirm(camera, detector, view, image, detection, zone)
            if checked is None:
                continue
            result, fresh, directed = checked
            annotated = overlay(fresh, room, matched, directed, result)
            if not cv2.imwrite(str(output / "found.png"), annotated):
                raise OSError("Не удалось сохранить кадр обнаружения")
            return {"status": "found", "target": result, "views": readings}
    return {"status": "not_found", "views": readings}


def save_search(output, report, fixture, names):
    """Сохраняет результат и отдельно записывает контрольное размещение сценой."""
    (output / "search.json").write_text(
        json.dumps({**report, "fixture": fixture}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    if report["status"] == "found":
        target = report["target"]
        print(f"[Результат] Кот найден. {names[target['room']]} | "
              f"X {target['x_m']:+.2f} м, Y {target['y_m']:+.2f} м. Кадр: {output / 'found.png'}")
    elif report["status"] == "not_found":
        print("[Результат] Поиск завершён, кот не найден.")
    else:
        print("[Результат] Поиск остановлен.")


def show_result(output, found):
    """Оставляет итоговый кадр на экране до закрытия окна."""
    try:
        if found:
            image = cv2.imread(str(output / "found.png"))
            if image is None:
                raise OSError("Не удалось открыть кадр обнаружения")
            while not preview_frame(image, wait_ms=40):
                pass
    finally:
        cv2.destroyAllWindows()
