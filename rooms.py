#!/usr/bin/env python3
"""Проверка визуальной локализации по видео двух комнат из Gazebo Harmonic."""

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
import json
import math
import os
from pathlib import Path
import random
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import xml.etree.ElementTree as ET

import cv2
import numpy as np
import yaml

from map_io import save_map
from navigate import VisualNavigator
from vision import VisionEngine


ROOT = Path(__file__).resolve().parent
ROOMS = ROOT / "tmp" / "rooms"
DOOR_LIMIT = 0.8
VIDEO_FPS = 10
REFERENCE_X = (-4.65, -3.70, -2.75, -1.92, -1.12, -0.70, -0.36, 0.02, 0.41,
               0.70, 1.12, 1.80, 2.60, 3.43, 4.42)
ZONE_NAMES = {"A": "Комната A", "door": "Проём", "B": "Комната B"}
VIDEO_NAMES = {"A": "ROOM A", "door": "DOORWAY", "B": "ROOM B", None: "LOST"}


@dataclass(frozen=True)
class View:
    """Поза камеры в метрах и радианах."""

    x: float
    y: float
    z: float
    pitch: float
    yaw: float


def zone(x):
    """Возвращает зону по положению вдоль продольной оси сцены."""
    if abs(x) <= DOOR_LIMIT:
        return "door"
    return "A" if x < 0 else "B"


def box(link, name, pose, size, color, texture=None):
    """Добавляет коробку в SDF. Плоскость с рисунком остаётся только визуальной."""
    for kind in (("visual",) if texture else ("visual", "collision")):
        part = ET.SubElement(link, kind, name=name)
        ET.SubElement(part, "pose").text = " ".join(map(str, pose))
        geom = ET.SubElement(part, "geometry")
        shape = ET.SubElement(geom, "plane" if texture else "box")
        ET.SubElement(shape, "size").text = " ".join(map(str, size))
        if texture:
            ET.SubElement(shape, "normal").text = "0 0 1"
        if kind == "visual":
            material = ET.SubElement(part, "material")
            ET.SubElement(material, "ambient").text = color
            ET.SubElement(material, "diffuse").text = color
            if texture:
                metal = ET.SubElement(ET.SubElement(material, "pbr"), "metal")
                ET.SubElement(metal, "albedo_map").text = str(texture)
                ET.SubElement(metal, "roughness").text = "0.95"
                ET.SubElement(metal, "metalness").text = "0"


def make_world(output):
    """Собирает геометрию, мебель и воспроизводимые рисунки для визуальных ориентиров."""
    tree = ET.parse(ROOT / "rooms.sdf")
    link = tree.find("./world/model[@name='interior']/link")
    wall = "0.76 0.77 0.73 1"
    wood = "0.40 0.24 0.12 1"
    blue = "0.18 0.34 0.61 1"
    yellow = "0.92 0.53 0.10 1"

    for name, center, size in [
        ("floor", (0, 0, -0.10), (13.8, 5.6, 0.2)),
        ("ceiling", (0, 0, 3.08), (13.8, 5.6, 0.16)),
        ("north", (0, 2.80, 1.50), (13.8, 0.16, 3)),
        ("south", (0, -2.80, 1.50), (13.8, 0.16, 3)),
        ("west", (-6.90, 0, 1.50), (0.16, 5.6, 3)),
        ("east", (6.90, 0, 1.50), (0.16, 5.6, 3)),
        ("door_left", (0, 1.80, 1.50), (1.60, 1.96, 3)),
        ("door_right", (0, -1.80, 1.50), (1.60, 1.96, 3)),
        ("lintel", (0, 0, 2.62), (1.60, 1.64, 0.76)),
    ]:
        color = wood if name == "floor" else yellow if name.startswith("door") else wall
        box(link, name, (*center, 0, 0, 0), size, color)

    # На длинных стенах разные рисунки, чтобы комнаты можно было различить по форме и цвету.
    palettes = {
        "A": [(69, 42, 24), (210, 151, 34), (239, 216, 115), (43, 82, 227)],
        "door": [(29, 38, 42), (16, 177, 248), (231, 240, 245), (71, 107, 182)],
        "B": [(59, 49, 88), (119, 60, 218), (66, 204, 129), (210, 207, 255)],
    }

    def panel(name, section, seed, center, rotation, size, title=""):
        """Рисует уникальный плакат и размещает его на поверхности сцены."""
        rng = np.random.default_rng(seed)
        base, *colors = palettes[section]
        art = np.full((384, 640, 3), base, dtype=np.uint8)
        for i in range(90):
            x, y = map(int, rng.integers((10, 10), (630, 374)))
            radius = int(rng.integers(6, 32))
            color = colors[i % len(colors)]
            if i % 3 == 0:
                cv2.circle(art, (x, y), radius, color, 3, cv2.LINE_AA)
            elif i % 3 == 1:
                cv2.rectangle(art, (x, y), (x + radius * 2, y + radius), color, -1)
            else:
                points = np.array([(x, y), (x + radius, y - radius), (x + 2 * radius, y)])
                cv2.fillConvexPoly(art, points, color, cv2.LINE_AA)
        if title:
            cv2.rectangle(art, (24, 136), (616, 252), base, -1)
            cv2.putText(art, title, (40, 222), cv2.FONT_HERSHEY_DUPLEX, 2.5,
                        (245, 245, 245), 5, cv2.LINE_AA)
        texture = output / f"{name}.png"
        if not cv2.imwrite(str(texture), art):
            raise OSError(f"Не удалось сохранить рисунок {texture}")
        box(link, name, (*center, *rotation), size, "1 1 1 1", texture)

    for side in (-1, 1):
        rotation = (math.pi / 2, 0, math.pi if side < 0 else 0)
        panel(f"blue_{side}", "A", 52 + side, (-3.75, side * 2.710, 1.52),
              rotation, (5.7, 2.3), "STUDIO")
        panel(f"rose_{side}", "B", 85 + side, (3.80, side * 2.710, 1.52),
              rotation, (5.7, 2.3), "GALLERY")
        panel(f"jamb_{side}", "door", 117 + side, (0, side * 0.818, 1.19),
              rotation, (1.59, 2.35))

    end_rotation = (math.pi / 2, 0, -math.pi / 2)
    panel("entry_art", "door", 140, (-0.807, 1.78, 1.42), end_rotation, (1.88, 2.65), "01")
    panel("entry_right", "door", 141, (-0.807, -1.78, 1.42), end_rotation, (1.88, 2.65), "02")
    panel("gallery_end", "B", 160, (6.81, 0, 1.48), end_rotation, (5.15, 2.58), "GALLERY")
    panel("studio_rug", "A", 170, (-3.32, 0, 0.01), (0, 0, 0), (4.8, 2.2))
    panel("threshold", "door", 171, (0, 0, 0.012), (0, 0, 0), (1.60, 1.64))
    panel("gallery_rug", "B", 172, (3.45, 0, 0.01), (0, 0, 0), (4.85, 2.3))

    for name, center, size, color in [
        ("desk", (-3.65, 1.94, 0.45), (1.90, 0.88, 0.90), blue),
        ("monitor", (-3.01, 2.05, 1.20), (0.18, 0.74, 0.55), "0.08 0.12 0.15 1"),
        ("drawer", (-2.60, -1.93, 0.41), (0.74, 0.84, 0.82), "0.54 0.17 0.09 1"),
        ("open_door", (-1.51, 0.86, 1.11), (1.42, 0.07, 2.14), wood),
        ("door_handle", (-2.10, 0.79, 1.08), (0.18, 0.10, 0.06), yellow),
        ("display_case", (2.24, -1.94, 0.43), (1.15, 0.79, 0.86), "0.58 0.17 0.40 1"),
        ("plinth", (3.68, 1.87, 0.46), (0.75, 0.84, 0.92), "0.15 0.50 0.37 1"),
        ("object", (3.62, 1.85, 1.14), (0.28, 0.40, 0.45), yellow),
        ("bench", (5.30, -1.86, 0.28), (1.38, 0.67, 0.56), wood),
    ]:
        box(link, name, (*center, 0, 0, 0), size, color)

    world = output / "world.sdf"
    tree.write(world, encoding="utf-8", xml_declaration=True)
    return world


class GazeboCamera:
    """Снимает RGB-кадры после подтверждения заданной позы камеры в Gazebo."""

    def __init__(self):
        from gz.msgs10.boolean_pb2 import Boolean
        from gz.msgs10.image_pb2 import Image, RGB_INT8
        from gz.msgs10.pose_pb2 import Pose
        from gz.transport13 import Node

        self.msg_pose, self.msg_bool, self.rgb_format = Pose, Boolean, RGB_INT8
        self.condition = threading.Condition()
        self.image = self.pose = None
        self.image_time = 0.0
        self.node = Node()
        if not self.node.subscribe(Image, "/rooms/rgb", self.on_image):
            raise RuntimeError("Не удалось подписаться на RGB-камеру Gazebo")
        if not self.node.subscribe(Pose, "/model/test_camera/pose", self.on_pose):
            raise RuntimeError("Не удалось подписаться на положение камеры Gazebo")

    def on_image(self, image):
        """Передаёт основной нити последний кадр камеры."""
        with self.condition:
            self.image = image
            self.image_time = time.monotonic()
            self.condition.notify_all()

    def on_pose(self, pose):
        """Передаёт основной нити подтверждённую позу камеры."""
        with self.condition:
            self.pose = pose
            self.condition.notify_all()

    def move(self, view):
        """Отправляет запрос на перемещение виртуальной камеры в Gazebo."""
        pose = self.msg_pose(name="test_camera")
        pose.position.x, pose.position.y, pose.position.z = view.x, view.y, view.z
        sp, cp = math.sin(view.pitch / 2), math.cos(view.pitch / 2)
        sy, cy = math.sin(view.yaw / 2), math.cos(view.yaw / 2)
        pose.orientation.x, pose.orientation.y = -sp * sy, sp * cy
        pose.orientation.z, pose.orientation.w = cp * sy, cp * cy
        ok, reply = self.node.request("/world/rooms/set_pose", pose, self.msg_pose, self.msg_bool, 2000)
        if not ok or not reply.data:
            raise RuntimeError(f"Gazebo отклонил позицию камеры X={view.x:.2f}")
        return pose

    def spawn(self, sdf):
        """Создаёт объект в нашей сцене и проверяет ответ сервера Gazebo."""
        from gz.msgs10.entity_factory_pb2 import EntityFactory

        info = EntityFactory(sdf=sdf, allow_renaming=False)
        ok, reply = self.node.request("/world/rooms/create/blocking", info, EntityFactory,
                                      self.msg_bool, 6000)
        if not ok or not reply.data:
            raise RuntimeError("Gazebo не смог разместить 3D-модель в сцене")

    def set_view(self, view):
        """Устанавливает позу и возвращает свежий кадр плюс проверенное положение камеры."""
        with self.condition:
            self.pose = None
        pose = self.move(view)

        def reached():
            return self.pose is not None and all(
                abs(getattr(getattr(self.pose, field), value) -
                    getattr(getattr(pose, field), value)) < 1e-4
                for field, names in (("position", "xyz"), ("orientation", "xyzw"))
                for value in names
            )

        with self.condition:
            if not self.condition.wait_for(reached, timeout=5):
                raise RuntimeError(f"Gazebo не подтвердил позицию камеры X={view.x:.2f}")
            confirmed = self.pose
            # Учитываем задержку между обновлением физики и камеры в нити рендера.
            after = self.stamp(confirmed) + 60_000_000
            if not self.condition.wait_for(
                lambda: self.image is not None and self.stamp(self.image) >= after, timeout=5
            ):
                raise RuntimeError(f"После перемещения камеры нет свежего кадра X={view.x:.2f}")
            image = self.image

        return self.decode(image), confirmed.position.x

    def latest_frame(self, after):
        """Возвращает только самый свежий кадр, принятый после указанного времени."""
        with self.condition:
            if self.image_time <= after:
                return None
            received, image = self.image_time, self.image
        return received, self.decode(image)

    def decode(self, image):
        """Проверяет и преобразует RGB-сообщение камеры в кадр OpenCV."""
        if image.pixel_format_type != self.rgb_format or not (
            image.height and image.width and image.step >= image.width * 3 and
            len(image.data) == image.step * image.height
        ):
            raise RuntimeError("Gazebo передал кадр неизвестного формата")
        rgb = np.frombuffer(image.data, dtype=np.uint8).reshape(image.height, image.step)
        return cv2.cvtColor(rgb[:, :image.width * 3].reshape(image.height, image.width, 3),
                            cv2.COLOR_RGB2BGR)

    @staticmethod
    def stamp(message):
        """Возвращает время сообщения в наносекундах симуляции."""
        stamp = message.header.stamp
        return stamp.sec * 1_000_000_000 + stamp.nsec

    def wait_ready(self, process, log_path):
        """Дожидается первого кадра и сообщает, если Gazebo завершился или не запустил камеру."""
        deadline = time.monotonic() + 30
        with self.condition:
            while self.image is None and process.poll() is None and time.monotonic() < deadline:
                self.condition.wait(0.25)
            if self.image is not None:
                return

        code = process.poll()
        message = ("Первый кадр Gazebo не пришёл за 30 с" if code is None
                   else f"Gazebo завершился до первого кадра (код {code})")
        with log_path.open(encoding="utf-8", errors="replace") as log:
            detail = next((line.strip() for line in log if line.strip()), "")
        if detail:
            message += f"\n[Gazebo] {detail}"
        raise RuntimeError(f"{message}\nЖурнал Gazebo: {log_path}")

    def close(self):
        """Отключает обе подписки перед остановкой сервера."""
        self.node.unsubscribe("/rooms/rgb")
        self.node.unsubscribe("/model/test_camera/pose")


def record(camera, path, positions, check):
    """Записывает проход в MP4 и сохраняет истинные зоны по подтверждённым позам."""
    metadata = []
    writer = None
    try:
        for i, x in enumerate(positions):
            # Контрольный проход снят со смещением и изменениями ракурса.
            if check:
                view = View(x, 0.09 + 0.07 * math.sin(x), 1.37 + 0.035 * math.cos(x),
                            0.30 + 0.02 * math.sin(x), 0.037 * math.cos(x))
            else:
                view = View(x, 0, 1.30, 0.28, 0)
            frame, actual_x = camera.set_view(view)
            if writer is None:
                writer = open_video(path, frame.shape)
            writer.write(frame)
            metadata.append({"frame": i, "x_m": round(actual_x, 4), "zone": zone(actual_x)})
    finally:
        if writer is not None:
            writer.release()
    return metadata


def open_video(path, shape, fps=VIDEO_FPS):
    """Открывает проверенный MP4-писатель с размером исходного кадра."""
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps,
                             (shape[1], shape[0]))
    if not writer.isOpened():
        raise OSError(f"Не удалось открыть MP4 для записи: {path}")
    return writer


def frames(path, metadata):
    """Читает записанный проход и обнаруживает недостающие или лишние кадры."""
    capture = cv2.VideoCapture(str(path))
    try:
        for item in metadata:
            ok, frame = capture.read()
            if not ok:
                raise OSError(f"Не удалось прочитать кадр {item['frame']} из {path}")
            yield item, frame
        if capture.read()[0]:
            raise OSError(f"Число кадров не сходится с журналом поз: {path}")
    finally:
        capture.release()


def make_map(output, metadata, cfg):
    """Упаковывает признаки опорного прохода в штатный формат карты навигатора."""
    engine = VisionEngine(cfg)
    nodes, edges, features, thumbs = [], [], {}, {}
    for item, frame in frames(output / "reference.mp4", metadata):
        i = item["frame"]
        nodes.append({
            "id": i, "timestamp_sec": i / VIDEO_FPS, "frame_idx": i, "zone": item["zone"],
            "pose": {"x": item["x_m"], "y": 0.0, "yaw_deg": 0.0},
        })
        if i:
            edges.append({"from": i - 1, "to": i})
        features[i] = engine.extract_features(frame)
        thumbs[i] = cv2.resize(frame, (320, 180), interpolation=cv2.INTER_AREA)
    manifest = {
        "format_version": "1.0", "map_name": "rooms", "source": "Gazebo Harmonic",
        "source_video": "reference.mp4",
        "camera_resolution": {"width": frame.shape[1], "height": frame.shape[0]},
        "model_input_size": engine.input_size, "roi": cfg["roi"],
        "num_nodes": len(nodes), "num_edges": len(edges), "quantized_descriptors": True,
    }
    save_map(str(output / "map"), manifest, nodes, edges, features, thumbs)


def locate_zone(navigator, frame):
    """Определяет зону по совпавшему узлу, когда навигатор подтвердил привязку."""
    result = navigator.localize_frame(frame)
    node = result["node_id"] if result["status"].startswith("LOCKED_") else None
    found = navigator.node_by_id[node]["zone"] if node is not None else None
    return found, node, result


def evaluate(output, metadata, cfg, preview):
    """Проверяет штатный навигатор и сохраняет оценки, промахи и видео с подписями."""
    navigator = VisualNavigator(str(output / "map"), cfg)
    totals = {name: {"frames": 0, "correct": 0, "wrong": 0, "lost": 0} for name in ZONE_NAMES}
    checks = []
    writer = None
    window = "AI Video Map | Gazebo rooms"
    try:
        for truth, frame in frames(output / "check.mp4", metadata):
            found, matched, result = locate_zone(navigator, frame)
            expected = truth["zone"]
            status = "lost" if found is None else "correct" if found == expected else "wrong"
            totals[expected]["frames"] += 1
            totals[expected][status] += 1
            checks.append({**truth, "found": found, "status": result["status"],
                           "node": matched, "inliers": result["inliers"],
                           "latency_ms": result["latency_ms"]})
            print(f"[{truth['frame'] + 1:02}/{len(metadata)}] {ZONE_NAMES[expected]} → "
                  f"{ZONE_NAMES.get(found, 'потеря позиции')} | узел {matched} | "
                  f"{result['inliers']} совпадений | {result['latency_ms']:.0f} мс")

            if writer is None:
                writer = open_video(output / "review.mp4", frame.shape, fps=3)
            color = {"correct": (125, 235, 138), "wrong": (100, 145, 255),
                     "lost": (120, 120, 255)}[status]
            cv2.rectangle(frame, (0, 0), (frame.shape[1], 70), (25, 30, 34), -1)
            cv2.putText(frame, f"Actual: {VIDEO_NAMES[expected]}   Found: {VIDEO_NAMES[found]}",
                        (12, 27), cv2.FONT_HERSHEY_SIMPLEX, 0.64, color, 2, cv2.LINE_AA)
            cv2.putText(frame, f"Node {matched}  |  {result['inliers']} inliers  |  "
                        f"{result['latency_ms']:.0f} ms  |  Q: close preview",
                        (12, 54), cv2.FONT_HERSHEY_SIMPLEX, 0.51, (225, 228, 230), 1, cv2.LINE_AA)
            writer.write(frame)
            if preview:
                cv2.imshow(window, frame)
                if cv2.waitKey(1) & 0xFF in (27, ord("q")) or cv2.getWindowProperty(
                    window, cv2.WND_PROP_VISIBLE
                ) < 1:
                    cv2.destroyAllWindows()
                    preview = False
    finally:
        if writer is not None:
            writer.release()
        if preview:
            cv2.destroyAllWindows()

    report = {"zones": totals, "frames": checks}
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                                        encoding="utf-8")
    for name, counts in totals.items():
        print(f"{ZONE_NAMES[name]}: {counts['correct']}/{counts['frames']} верно, "
              f"{counts['wrong']} ошибочных привязок, {counts['lost']} потерь")


@contextmanager
def running_camera(gz, output, world):
    """Запускает изолированный экземпляр Gazebo и освобождает его при выходе."""
    # PRoot перенаправляет штатный путь журналов Gazebo внутри запускаемого процесса.
    proot = os.environ.get("AI_MAP_PROOT") or shutil.which("proot")
    if proot is None:
        raise RuntimeError("Нужен PRoot (proot), чтобы сохранять журналы Gazebo в каталоге прогона")
    cache = output / "gz-cache"
    cache.mkdir()
    command = [
        proot, "-b", f"{cache}:{Path.home() / '.gz'}!",
        gz, "sim", "-s", "-r", "--headless-rendering", str(world),
    ]
    os.environ["GZ_PARTITION"] = output.name
    camera = GazeboCamera()
    try:
        log_path = output / "gazebo.log"
        with log_path.open("w", encoding="utf-8") as log:
            process = subprocess.Popen(command, cwd=output, stdout=log, stderr=subprocess.STDOUT,
                                       env={**os.environ, "MESA_SHADER_CACHE_DIR": str(cache)},
                                       start_new_session=True)
            try:
                camera.wait_ready(process, log_path)
                yield camera, process
            finally:
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
    finally:
        camera.close()


def main():
    """Запускает сцену, строит опорную карту и проверяет распознавание трёх зон."""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--manual", action="store_true", help="управлять камерой с клавиатуры")
    mode.add_argument("--find-cat", action="store_true", help="обследовать комнаты и найти 3D-кота")
    parser.add_argument("--headless", action="store_true", help="запуститься без окна просмотра")
    parser.add_argument("--cat-room", choices=("A", "B", "none"),
                        help="комната для проверки поиска; по умолчанию случайная")
    parser.add_argument("--cat-seed", type=int, help="повторить случайное размещение по числу")
    args = parser.parse_args()
    if (args.cat_room is not None or args.cat_seed is not None) and not args.find_cat:
        parser.error("--cat-room и --cat-seed задаются вместе с --find-cat")
    if args.manual and args.headless:
        parser.error("--manual требует окно просмотра")
    gz = os.environ.get("AI_MAP_GZ", "gz")
    try:
        has_display = os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
        preview = bool(has_display and not args.headless)
        if args.manual and not has_display:
            raise RuntimeError("Откройте ручной режим из графического сеанса")
        if args.find_cat:
            from rooms_cat import CombinedCatDetector, place_cat, scan_rooms, save_search, show_result

            detector = CombinedCatDetector()
        ROOMS.mkdir(parents=True, exist_ok=True)
        output = Path(tempfile.mkdtemp(prefix="run-", dir=ROOMS))
        print(f"Результаты прогона: {output}")
        cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
        # В помещении значимые детали есть по всему кадру.
        cfg["roi"] = {key: 0.02 for key in ("top_crop", "bottom_crop", "left_crop", "right_crop")}
        world = make_world(output)
        with running_camera(gz, output, world) as (camera, process):
            print("[Gazebo] Камера готова. Записываю опорный проход.")
            reference = record(camera, output / "reference.mp4", REFERENCE_X, check=False)
            if args.manual or args.find_cat:
                print(f"[Карта] Извлекаю признаки {len(reference)} опорных кадров.")
                make_map(output, reference, cfg)
                navigator = VisualNavigator(str(output / "map"), cfg)
                locate = partial(locate_zone, navigator)
            if args.manual:
                from rooms_manual import run_manual

                start = View(-4.5, 0, 1.37, 0.30, 0)
                camera.set_view(start)
                run_manual(camera, process, start, locate, ZONE_NAMES)
                return 0
            if args.find_cat:
                fixture = place_cat(camera, world, output, None if args.cat_room == "none"
                                    else args.cat_room or "random", random.Random(args.cat_seed))
                report = scan_rooms(camera, navigator, locate, detector, View(0, 0, 1.30, 0.28, 0),
                                    zone, output, preview)
            else:
                print("[Gazebo] Записываю контрольный проход с другим ракурсом.")
                check = record(camera, output / "check.mp4",
                               np.linspace(-4.52, 4.51, 35), check=True)

        if args.find_cat:
            save_search(output, report, fixture, ZONE_NAMES)
            if preview:
                show_result(output, report["status"] == "found")
            return 0

        print(f"[Карта] Извлекаю признаки {len(reference)} опорных кадров.")
        make_map(output, reference, cfg)
        print(f"[Навигатор] Проверяю {len(check)} контрольных кадров.")
        evaluate(output, check, cfg, preview=preview)
    except (ImportError, OSError, RuntimeError, cv2.error, yaml.YAMLError) as exc:
        print(f"[Ошибка] {exc}", flush=True)
        return 1
    except KeyboardInterrupt:
        print("\nСтенд остановлен.", flush=True)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
