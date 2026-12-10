#!/usr/bin/env python3
"""
Веб-планировщик миссии AI_Video_Map 2.0.
Позволяет оператору на наземном ПК просмотреть карту местности (схему и кадры узлов),
выбрать старт, контрольные точки, указать точный ориентир цели на фото
и сохранить маршрут mission.json для второго дрона.
"""

import argparse
import base64
import heapq
import json
import os
import re
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Optional
from urllib.parse import parse_qs, urlparse


PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
MAPS_ROOT = os.path.join(PROJECT_DIR, "maps")
SAVES_DIR = os.path.join(PROJECT_DIR, "saves")
VIDEO_DIR = "/home/work/video"
TILE_CACHE_DIR = os.path.join(PROJECT_DIR, "tmp", "gmap_cache")
UI_HTML_PATH = os.path.join(PROJECT_DIR, "planner_ui.html")
UI_JS_PATH = os.path.join(PROJECT_DIR, "planner_ui.js")


def load_local_config() -> Dict:
    """Читает настройки и направляет модели в текущую копию проекта."""
    import yaml
    with open(os.path.join(PROJECT_DIR, "config.yaml"), "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    for key in ("superpoint_1024", "lightglue_1024", "superpoint_256"):
        cfg["models"][key] = os.path.join(PROJECT_DIR, "WORK_STARLINK", "models", os.path.basename(cfg["models"][key]))
    return cfg


def list_available_maps() -> List[str]:
    """Возвращает отсортированный список готовых карт в каталоге maps/."""
    if not os.path.isdir(MAPS_ROOT):
        return []
    result = []
    for name in sorted(os.listdir(MAPS_ROOT)):
        mdir = os.path.join(MAPS_ROOT, name)
        if (
            os.path.isdir(mdir)
            and os.path.isfile(os.path.join(mdir, "manifest.json"))
            and os.path.isfile(os.path.join(mdir, "graph.json"))
        ):
            result.append(name)
    return result


def compute_route(graph: Dict, waypoints: List[int]) -> List[int]:
    """Строит связную цепочку узлов через заданные контрольные точки алгоритмом Дейкстры."""
    nodes = graph.get("nodes", [])
    edges = graph.get("edges", [])
    if not nodes or not waypoints:
        return []

    node_ids = [int(n["id"]) for n in nodes]
    valid_set = set(node_ids)
    clean_wps = [int(w) for w in waypoints if int(w) in valid_set]
    if not clean_wps:
        return []
    if len(clean_wps) == 1:
        return clean_wps

    # Реальные связи (последовательные и перемычки) имеют низкий вес, шаг через разрыв — высокий
    adj: Dict[int, List[tuple]] = {nid: [] for nid in node_ids}
    edge_kind: Dict[tuple, str] = {}
    for e in edges:
        u = int(e["from"])
        v = int(e["to"])
        etype = e.get("type", "seq")
        if u in adj and v in adj:
            # Перемычки (loop) с большим числом инлайеров тоже дают полноценный переход
            w_fwd = 1.0 if etype == "seq" else 1.05
            w_rev = 1.2 if etype == "seq" else 1.05
            adj[u].append((v, w_fwd))
            adj[v].append((u, w_rev))
            edge_kind[(u, v)] = etype
            edge_kind[(v, u)] = etype

    for i in range(1, len(node_ids)):
        u = node_ids[i - 1]
        v = node_ids[i]
        adj[u].append((v, 12.0))
        adj[v].append((u, 12.0))

    def shortest_path(src: int, dst: int) -> List[int]:
        """Ищет кратчайший путь между двумя узлами графа."""
        if src == dst:
            return [src]
        dist = {src: 0.0}
        prev: Dict[int, Optional[int]] = {src: None}
        pq = [(0.0, src)]
        while pq:
            d, u = heapq.heappop(pq)
            if u == dst:
                break
            if d > dist.get(u, 1e18):
                continue
            for v, w in adj.get(u, []):
                nd = d + w
                if nd < dist.get(v, 1e18):
                    dist[v] = nd
                    prev[v] = u
                    heapq.heappush(pq, (nd, v))
        if dst not in prev:
            return [src, dst]
        path = []
        cur: Optional[int] = dst
        while cur is not None:
            path.append(cur)
            cur = prev[cur]
        path.reverse()
        return path

    full_route: List[int] = [clean_wps[0]]
    for i in range(len(clean_wps) - 1):
        seg = shortest_path(clean_wps[i], clean_wps[i + 1])
        full_route.extend(seg[1:])
    return full_route


def load_map_payload(map_name: str) -> Dict:
    """Читает метаданные, граф и сохранённую миссию (если есть) для выбранной карты."""
    if not map_name or "/" in map_name or ".." in map_name:
        raise ValueError("Некорректное имя карты")
    mdir = os.path.join(MAPS_ROOT, map_name)
    manifest_path = os.path.join(mdir, "manifest.json")
    graph_path = os.path.join(mdir, "graph.json")
    mission_path = os.path.join(mdir, "mission.json")

    if not os.path.isfile(manifest_path) or not os.path.isfile(graph_path):
        raise FileNotFoundError(f"Карта не найдена: {map_name}")

    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    with open(graph_path, "r", encoding="utf-8") as f:
        graph = json.load(f)

    mission = None
    if os.path.isfile(mission_path):
        with open(mission_path, "r", encoding="utf-8") as f:
            mission = json.load(f)

    alignment_path = os.path.join(mdir, "alignment.json")
    alignment = None
    if os.path.isfile(alignment_path):
        with open(alignment_path, "r", encoding="utf-8") as f:
            alignment = json.load(f)

    return {"manifest": manifest, "graph": graph, "mission": mission, "alignment": alignment}


def save_alignment(map_name: str, body: Dict) -> Dict:
    """Сохраняет привязку верхнего слоя точек ИИ к подложке Google Maps (включая lat/lon узлов)."""
    load_map_payload(map_name)
    alignment = {
        "version": "2.0",
        "layer": str(body.get("layer", "y")),
        "gmap": body.get("gmap", {}),
        "track": body.get("track", {}),
        "nodes_geo": body.get("nodes_geo", []),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    out_path = os.path.join(MAPS_ROOT, map_name, "alignment.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(alignment, f, ensure_ascii=False, indent=2)
    return {"alignment": alignment, "saved_path": out_path}


def fetch_google_tile(lyrs: str, z: int, x: int, y: int) -> Optional[tuple]:
    """Загружает тайл Google Maps с локальным файловым кэшем."""
    if lyrs not in ("s", "y", "m"):
        return None
    if z < 0 or z > 20:
        return None
    n = 1 << z
    if x < 0 or x >= n or y < 0 or y >= n:
        return None

    cache_path = os.path.join(TILE_CACHE_DIR, lyrs, str(z), str(x), f"{y}.tile")
    if os.path.isfile(cache_path):
        with open(cache_path, "rb") as f:
            data = f.read()
        ctype = "image/png" if data.startswith(b"\x89PNG") else "image/jpeg"
        return data, ctype

    url = f"https://mt1.google.com/vt/lyrs={lyrs}&x={x}&y={y}&z={z}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = resp.read()
            ctype = resp.headers.get("Content-Type", "image/jpeg")
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        with open(cache_path, "wb") as f:
            f.write(data)
        return data, ctype
    except Exception:
        return None


def _safe_save_name(name: str) -> str:
    """Очищает имя сохранения от опасных символов пути."""
    cleaned = re.sub(r"[^a-zA-Zа-яА-ЯёЁ0-9_\-. ]+", "_", str(name).strip())
    cleaned = cleaned.strip(". ")
    if not cleaned:
        raise ValueError("Укажите корректное имя сохранения")
    return cleaned


def list_saves() -> List[Dict]:
    """Возвращает список сохранённых сцен из папки saves/."""
    if not os.path.isdir(SAVES_DIR):
        return []
    items = []
    for fname in sorted(os.listdir(SAVES_DIR)):
        if not fname.endswith(".json"):
            continue
        fpath = os.path.join(SAVES_DIR, fname)
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                data = json.load(f)
            items.append({
                "name": fname[:-5],
                "map_name": data.get("map_name", ""),
                "waypoints": data.get("waypoints", []),
                "updated_at": data.get("updated_at", ""),
            })
        except Exception:
            continue
    return items


def save_scene(body: Dict) -> Dict:
    """Сохраняет полную сцену (трекер, положение Google Maps, миссию) в saves/."""
    os.makedirs(SAVES_DIR, exist_ok=True)
    name = _safe_save_name(body.get("name", ""))
    scene = {
        "version": "1.0",
        "name": name,
        "map_name": str(body.get("map_name", "")),
        "layer": str(body.get("layer", "y")),
        "gmap": body.get("gmap", {}),
        "track": body.get("track", {}),
        "waypoints": [int(w) for w in body.get("waypoints", [])],
        "target_point_norm": body.get("target_point_norm"),
        "note": str(body.get("note", "")),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    out_path = os.path.join(SAVES_DIR, f"{name}.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(scene, f, ensure_ascii=False, indent=2)
    return {"scene": scene, "saved_path": out_path}


def load_scene(name: str) -> Dict:
    """Загружает сохранённую сцену по имени."""
    safe = _safe_save_name(name)
    fpath = os.path.join(SAVES_DIR, f"{safe}.json")
    if not os.path.isfile(fpath):
        raise FileNotFoundError(f"Сохранение не найдено: {safe}")
    with open(fpath, "r", encoding="utf-8") as f:
        return json.load(f)


def delete_scene(name: str) -> None:
    """Удаляет сохранённую сцену по имени."""
    safe = _safe_save_name(name)
    fpath = os.path.join(SAVES_DIR, f"{safe}.json")
    if os.path.isfile(fpath):
        os.remove(fpath)


def list_available_videos() -> List[Dict]:
    """Ищет видеофайлы в /home/work/video и корне проекта."""
    exts = (".mp4", ".avi", ".mkv", ".mov")
    found = []
    for folder in (VIDEO_DIR, PROJECT_DIR):
        if not os.path.isdir(folder):
            continue
        for fname in sorted(os.listdir(folder)):
            if fname.lower().endswith(exts):
                full = os.path.join(folder, fname)
                if os.path.isfile(full):
                    size_mb = round(os.path.getsize(full) / (1024 * 1024), 1)
                    found.append({"name": fname, "path": full, "size_mb": size_mb})
    return found


class FrameLocator:
    """Однокадровый локализатор стоп-кадра из видеоплеера на карте местности."""

    def __init__(self):
        self.lock = threading.Lock()
        self._cached_map_dir = ""
        self._nav = None

    def locate_b64(self, map_name: str, image_b64: str) -> Dict:
        """Принимает base64 JPEG кадра и определяет точное положение на карте."""
        map_dir = os.path.join(MAPS_ROOT, map_name)
        if not os.path.isdir(map_dir):
            raise FileNotFoundError(f"Карта не найдена: {map_name}")

        if "," in image_b64:
            image_b64 = image_b64.split(",", 1)[1]
        raw = base64.b64decode(image_b64)

        import cv2
        import numpy as np
        import yaml
        from navigate import VisualNavigator

        arr = np.frombuffer(raw, dtype=np.uint8)
        frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if frame is None:
            raise ValueError("Не удалось декодировать кадр изображения")

        with self.lock:
            if self._nav is None or self._cached_map_dir != map_dir:
                cfg = load_local_config()
                self._nav = VisualNavigator(map_dir, cfg)
                self._cached_map_dir = map_dir

            # Разрешаем мгновенный глобальный поиск при промахе (пользователь мог перемотать видео)
            self._nav.lost_streak = int(self._nav.ncfg["lost_patience"])
            res = self._nav.localize_frame(frame)

        # Убираем тяжёлые массивы точек из ответа
        return {k: v for k, v in res.items() if k not in ("inliers_q", "inliers_m")}

    def locate_frame_bgr(self, map_name: str, frame) -> Dict:
        """Локализует готовый BGR-кадр OpenCV по указанной карте местности."""
        map_dir = os.path.join(MAPS_ROOT, map_name)
        if not os.path.isdir(map_dir):
            raise FileNotFoundError(f"Карта не найдена: {map_name}")

        import yaml
        from navigate import VisualNavigator

        with self.lock:
            if self._nav is None or self._cached_map_dir != map_dir:
                cfg = load_local_config()
                self._nav = VisualNavigator(map_dir, cfg)
                self._cached_map_dir = map_dir
            self._nav.lost_streak = int(self._nav.ncfg["lost_patience"])
            return self._nav.localize_frame(frame)


FRAME_LOCATOR = FrameLocator()


def pick_video_file_dialog() -> str:
    """Открывает системное окно выбора видеофайла на ноутбуке."""
    start_dir = VIDEO_DIR if os.path.isdir(VIDEO_DIR) else "/home/work"
    try:
        proc = subprocess.run(
            ["kdialog", "--getopenfilename", start_dir, "*.mp4 *.avi *.mkv *.mov *.MP4|Видеофайлы"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except Exception:
        pass
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        chosen = filedialog.askopenfilename(
            initialdir=start_dir,
            title="Выберите видеофайл полёта дрона",
            filetypes=[("Видеофайлы", "*.mp4 *.avi *.mkv *.mov"), ("Все файлы", "*.*")],
        )
        root.destroy()
        return chosen or ""
    except Exception:
        return ""


class ServerVideoPlayer:
    """Всеядный видеоплеер на OpenCV с определением позиции на трекере на паузе или в реальном времени."""

    def __init__(self):
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.cap = None
        self.thread: Optional[threading.Thread] = None
        self.auto_thread: Optional[threading.Thread] = None
        self.video_path: str = ""
        self.map_name: str = ""
        self.fps: float = 30.0
        self.total_frames: int = 0
        self.duration_sec: float = 0.0
        self.cur_frame = None
        self.cur_time: float = 0.0
        self.playing: bool = False
        self.auto_track: bool = False
        self.locating: bool = False
        self.latest_jpeg: Optional[bytes] = None
        self.loc_state: Dict[str, object] = {
            "status": "IDLE",
            "node_id": None,
            "inliers": 0,
            "latency_ms": 0.0,
            "pose": None,
            "dx": 0.0,
            "dy": 0.0,
            "d_yaw_deg": 0.0,
            "trail": [],
            "inliers_q": None,
        }

    def open_video(self, path: str, map_name: str) -> Dict:
        """Открывает любой видеофайл на диске через OpenCV."""
        if self.locating:
            raise RuntimeError("Дождитесь завершения определения позиции")
        if not os.path.isfile(path):
            raise FileNotFoundError(f"Видеофайл не найден: {path}")
        import cv2
        self.close()
        cap = cv2.VideoCapture(path)
        if not cap.isOpened():
            raise RuntimeError(f"OpenCV не смог открыть видео: {path}")

        self.fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
        self.total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        self.duration_sec = (self.total_frames / self.fps) if self.fps > 0 else 0.0
        ok, frm = cap.read()
        if not ok or frm is None:
            cap.release()
            raise RuntimeError("Не удалось прочитать первый кадр видео")
        with self.lock:
            self.cap = cap
            self.video_path = path
            self.map_name = map_name
            self.playing = False
            self.cur_time = 0.0
            self.cur_frame = frm if ok else None
            self.loc_state.update({
                "status": "READY",
                "node_id": None,
                "inliers": 0,
                "latency_ms": 0.0,
                "pose": None,
                "error": "",
                "map_name": map_name,
                "trail": [],
                "inliers_q": None,
            })
        self._encode_current()
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._play_loop, daemon=True)
        self.thread.start()
        return self.get_status()

    def _encode_current(self) -> None:
        """Кодирует текущий кадр в JPEG без наложения трекера."""
        import cv2
        with self.lock:
            frm = self.cur_frame.copy() if self.cur_frame is not None else None
        if frm is None:
            return
        small = cv2.resize(frm, (640, 360))
        ok_jpg, buf = cv2.imencode(".jpg", small, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        if ok_jpg:
            with self.lock:
                self.latest_jpeg = buf.tobytes()

    def _play_loop(self) -> None:
        """Фоновый цикл воспроизведения видео с реальной скоростью."""
        import cv2
        frame_skip = max(1, int(round(self.fps / 25.0)))
        period = frame_skip / max(self.fps, 1.0)
        while not self.stop_event.is_set():
            t0 = time.perf_counter()
            if self.playing and self.cap is not None:
                with self.lock:
                    # После остановки не читаем следующий кадр, даже если цикл уже ждал блокировку.
                    if not self.playing or self.cap is None:
                        continue
                    cap = self.cap
                    ok = False
                    frm = None
                    for _ in range(frame_skip):
                        ok, frm = cap.read()
                        if not ok:
                            break
                    if not ok or frm is None:
                        self.playing = False
                    else:
                        self.cur_frame = frm
                        self.cur_time = float(cap.get(cv2.CAP_PROP_POS_FRAMES)) / max(self.fps, 1.0)
                if ok and frm is not None:
                    self._encode_current()
            dt = time.perf_counter() - t0
            if dt < period:
                time.sleep(period - dt)

    def _auto_loc_loop(self) -> None:
        """Непрерывный поиск позиции при включённом режиме auto_track."""
        last_t = -1.0
        while not self.stop_event.is_set():
            if not (self.playing and self.auto_track):
                time.sleep(0.08)
                continue
            with self.lock:
                frm = self.cur_frame.copy() if self.cur_frame is not None else None
                vt = self.cur_time
                mname = self.map_name
            if frm is None or abs(vt - last_t) < 0.2:
                time.sleep(0.08)
                continue
            last_t = vt
            self._run_locate(mname, frm, vt)

    def _run_locate(self, map_name: str, frame, video_time: float) -> None:
        """Запускает локализацию стоп-кадра и сохраняет результат для карты."""
        try:
            res = FRAME_LOCATOR.locate_frame_bgr(map_name, frame)
            locked = str(res.get("status", "")).startswith("LOCKED")
            with self.lock:
                self.loc_state["status"] = res.get("status", "LOST")
                self.loc_state["node_id"] = res.get("node_id") if locked else None
                self.loc_state["map_name"] = map_name
                self.loc_state["video_time"] = video_time
                self.loc_state["error"] = ""
                self.loc_state["inliers"] = int(res.get("inliers", 0))
                self.loc_state["latency_ms"] = float(res.get("latency_ms", 0.0))
                self.loc_state["pose"] = res.get("pose")
                self.loc_state["dx"] = float(res.get("dx", 0.0))
                self.loc_state["dy"] = float(res.get("dy", 0.0))
                self.loc_state["d_yaw_deg"] = float(res.get("d_yaw_deg", 0.0))
                self.loc_state["inliers_q"] = res.get("inliers_q")
                if locked and res.get("pose") and res.get("node_id") is not None:
                    trail = list(self.loc_state.get("trail", []))
                    pt = {"x": res["pose"]["x"], "y": res["pose"]["y"], "node_id": int(res["node_id"])}
                    if not trail or trail[-1]["node_id"] != pt["node_id"]:
                        trail.append(pt)
                        if len(trail) > 60:
                            trail = trail[-60:]
                        self.loc_state["trail"] = trail
            self._encode_current()
            print(f"[Видеоплеер] t={video_time:.1f}s -> {res.get('status')} node={res.get('node_id')} inliers={res.get('inliers')} ({res.get('latency_ms')} ms)")
        except Exception as exc:
            print(f"[Видеоплеер] Ошибка локализации: {exc}")
            with self.lock:
                self.loc_state.update({"status": "ERROR", "node_id": None, "pose": None, "error": str(exc), "video_time": video_time, "map_name": map_name})
        finally:
            with self.lock:
                self.locating = False

    def play(self) -> Dict:
        """Запускает воспроизведение видео."""
        with self.lock:
            if self.locating:
                raise RuntimeError("Дождитесь завершения определения позиции")
            if self.cap is not None:
                self.loc_state["inliers_q"] = None
                self.loc_state.update({"status": "READY", "node_id": None, "pose": None})
                self.playing = True
        return self.get_status()

    def stop_only(self) -> Dict:
        """Останавливает воспроизведение видео на текущем стоп-кадре."""
        with self.lock:
            self.playing = False
        return self.get_status()

    def pause_and_locate(self, map_name: str) -> Dict:
        """Ставит видео на паузу и сразу запускает определение позиции по стоп-кадру."""
        with self.lock:
            self.playing = False
            if map_name:
                self.map_name = map_name
            frm = self.cur_frame.copy() if self.cur_frame is not None else None
            vt = self.cur_time
            mname = self.map_name
        if frm is not None and mname:
            threading.Thread(target=self._run_locate, args=(mname, frm, vt), daemon=True).start()
        return self.get_status()

    def locate_now(self, map_name: str) -> Dict:
        """Останавливает видео и определяет позицию выбранного кадра."""
        with self.lock:
            if self.locating:
                raise RuntimeError("Определение позиции уже выполняется")
            if self.cur_frame is None or not map_name:
                raise ValueError("Откройте видео и выберите карту")
            self.playing = False
            if map_name:
                self.map_name = map_name
            frm = self.cur_frame.copy() if self.cur_frame is not None else None
            vt = self.cur_time
            mname = self.map_name
            self.locating = True
            self.loc_state.update({"status": "LOCATING", "node_id": None, "pose": None, "error": "", "map_name": mname, "video_time": vt})
        if frm is not None and mname:
            threading.Thread(target=self._run_locate, args=(mname, frm, vt), daemon=True).start()
        return self.get_status()

    def seek(self, time_sec: float) -> Dict:
        """Перематывает видео на указанную секунду."""
        import cv2
        with self.lock:
            if self.cap is None:
                raise ValueError("Сначала откройте видео")
            if self.locating:
                raise RuntimeError("Дождитесь завершения определения позиции")
            target_sec = max(0.0, min(self.duration_sec, float(time_sec)))
            target_frame = int(target_sec * self.fps)
            self.cap.set(cv2.CAP_PROP_POS_FRAMES, target_frame)
            ok, frm = self.cap.read()
            if ok and frm is not None:
                self.cur_frame = frm
                self.cur_time = target_sec
                self.loc_state["inliers_q"] = None
                self.loc_state.update({"status": "READY", "node_id": None, "pose": None})
        self._encode_current()
        return self.get_status()

    def set_auto_track(self, enabled: bool, map_name: str) -> Dict:
        """Включает или выключает постоянный трекинг во время воспроизведения."""
        with self.lock:
            self.auto_track = bool(enabled)
            if map_name:
                self.map_name = map_name
        return self.get_status()

    def clear_trail(self) -> Dict:
        """Очищает след остановок на карте."""
        with self.lock:
            self.loc_state["trail"] = []
            self.loc_state["node_id"] = None
            self.loc_state["status"] = "READY"
            self.loc_state["inliers_q"] = None
        self._encode_current()
        return self.get_status()

    def close(self) -> None:
        """Закрывает открытый видеофайл и останавливает потоки."""
        self.stop_event.set()
        self.playing = False
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=1.5)
        if self.auto_thread and self.auto_thread.is_alive():
            self.auto_thread.join(timeout=1.5)
        with self.lock:
            if self.cap is not None:
                self.cap.release()
                self.cap = None

    def get_status(self) -> Dict:
        """Возвращает текущее состояние плеера и результата локализации."""
        with self.lock:
            loc_clean = {k: v for k, v in self.loc_state.items() if k != "inliers_q"}
            return {
                "opened": self.cap is not None,
                "video_path": self.video_path,
                "video_name": os.path.basename(self.video_path) if self.video_path else "",
                "playing": self.playing,
                "auto_track": self.auto_track,
                "locating": self.locating,
                "video_time": round(self.cur_time, 2),
                "duration_sec": round(self.duration_sec, 2),
                "loc": loc_clean,
            }


VIDEO_PLAYER = ServerVideoPlayer()


def save_mission(map_name: str, body: Dict) -> Dict:
    """Проверяет точки миссии, строит маршрут по графу и сохраняет mission.json."""
    payload = load_map_payload(map_name)
    graph = payload["graph"]
    waypoints = [int(w) for w in body.get("waypoints", [])]
    if len(waypoints) < 2:
        raise ValueError("Для миссии нужно минимум 2 точки (Старт и Цель)")

    route = compute_route(graph, waypoints)
    target_pt = body.get("target_point_norm")
    if target_pt is not None:
        target_pt = {
            "x": round(float(max(0.0, min(1.0, target_pt["x"]))), 4),
            "y": round(float(max(0.0, min(1.0, target_pt["y"]))), 4),
        }

    mission = {
        "version": "1.0",
        "map_name": map_name,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "start_node": waypoints[0],
        "waypoints": waypoints,
        "target_node": waypoints[-1],
        "target_point_norm": target_pt,
        "route_node_ids": route,
        "note": str(body.get("note", "")).strip(),
    }

    out_path = os.path.join(MAPS_ROOT, map_name, "mission.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(mission, f, ensure_ascii=False, indent=2)
    return {"mission": mission, "saved_path": out_path}


class PlannerHandler(BaseHTTPRequestHandler):
    """HTTP-обработчик запросов интерфейса планировщика миссий."""

    def _send_json(self, code: int, data: object) -> None:
        """Отправляет JSON-ответ с заголовком UTF-8."""
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        """Обрабатывает выдачу HTML-интерфейса, данных карты и превью узлов."""
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            if not os.path.isfile(UI_HTML_PATH):
                self._send_json(500, {"error": "Не найден файл planner_ui.html"})
                return
            with open(UI_HTML_PATH, "rb") as f:
                raw = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        if path == "/planner_ui.js":
            try:
                with open(UI_JS_PATH, "rb") as f:
                    raw = f.read()
            except OSError:
                self._send_json(500, {"error": "Не найден файл planner_ui.js"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        if path == "/api/maps":
            self._send_json(200, {"maps": list_available_maps()})
            return

        if path == "/api/videos":
            self._send_json(200, {"videos": list_available_videos()})
            return

        if path == "/api/saves":
            self._send_json(200, {"saves": list_saves()})
            return

        if path == "/api/saves/load":
            qs = parse_qs(parsed.query)
            name = (qs.get("name") or [""])[0]
            try:
                self._send_json(200, {"scene": load_scene(name)})
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})
            return

        if path == "/api/player/status":
            self._send_json(200, VIDEO_PLAYER.get_status())
            return

        if path == "/player.mjpg":
            self.send_response(200)
            self.send_header("Age", "0")
            self.send_header("Cache-Control", "no-cache, private")
            self.send_header("Pragma", "no-cache")
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=FRAME")
            self.end_headers()
            last_sent = None
            last_send_t = 0.0
            while True:
                with VIDEO_PLAYER.lock:
                    jpg = VIDEO_PLAYER.latest_jpeg
                    opened = VIDEO_PLAYER.cap is not None
                if not opened:
                    break
                now = time.monotonic()
                if jpg is not None and (jpg is not last_sent or (now - last_send_t) >= 0.25):
                    try:
                        self.wfile.write(b"--FRAME\r\n")
                        self.send_header("Content-Type", "image/jpeg")
                        self.send_header("Content-Length", str(len(jpg)))
                        self.end_headers()
                        self.wfile.write(jpg)
                        self.wfile.write(b"\r\n")
                        self.wfile.flush()
                        last_sent = jpg
                        last_send_t = now
                    except Exception:
                        break
                time.sleep(0.03)
            return

        if path == "/video":
            qs = parse_qs(parsed.query)
            vname = (qs.get("name") or [""])[0]
            vpath = None
            for item in list_available_videos():
                if item["name"] == vname:
                    vpath = item["path"]
                    break
            if not vpath or not os.path.isfile(vpath):
                self.send_response(404)
                self.end_headers()
                return

            file_size = os.path.getsize(vpath)
            range_hdr = self.headers.get("Range")
            start, end = 0, file_size - 1
            status_code = 200
            if range_hdr and range_hdr.startswith("bytes="):
                spec = range_hdr[6:].split(",")[0].strip()
                parts = spec.split("-")
                if parts[0]:
                    start = int(parts[0])
                if len(parts) > 1 and parts[1]:
                    end = min(file_size - 1, int(parts[1]))
                if start >= file_size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.end_headers()
                    return
                status_code = 206

            length = end - start + 1
            self.send_response(status_code)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if status_code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            self.end_headers()

            try:
                with open(vpath, "rb") as f:
                    f.seek(start)
                    rem = length
                    while rem > 0:
                        chunk = f.read(min(262144, rem))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        rem -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        if path == "/api/map":
            qs = parse_qs(parsed.query)
            map_name = (qs.get("name") or [""])[0]
            try:
                data = load_map_payload(map_name)
                self._send_json(200, data)
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})
            return

        if path.startswith("/gmap/"):
            parts = path.strip("/").split("/")
            if len(parts) != 5:
                self.send_response(404)
                self.end_headers()
                return
            _, lyrs, z_s, x_s, y_s = parts
            try:
                res = fetch_google_tile(lyrs, int(z_s), int(x_s), int(y_s))
            except ValueError:
                res = None
            if res is None:
                self.send_response(404)
                self.end_headers()
                return
            data, ctype = res
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path.startswith("/thumb/"):
            parts = path.strip("/").split("/")
            if len(parts) != 3:
                self.send_response(404)
                self.end_headers()
                return
            _, map_name, node_str = parts
            if "/" in map_name or ".." in map_name:
                self.send_response(400)
                self.end_headers()
                return
            try:
                nid = int(node_str)
            except ValueError:
                self.send_response(400)
                self.end_headers()
                return
            img_path = os.path.join(MAPS_ROOT, map_name, "thumbs", f"node_{nid:04d}.jpg")
            if not os.path.isfile(img_path):
                self.send_response(404)
                self.end_headers()
                return
            with open(img_path, "rb") as f:
                raw = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:
        """Обрабатывает расчёт маршрута, сохранения сцен и управление видео-трекером."""
        parsed = urlparse(self.path)
        allowed = (
            "/api/route",
            "/api/mission",
            "/api/alignment",
            "/api/saves/save",
            "/api/saves/delete",
            "/api/locate_frame",
            "/api/player/pick_file",
            "/api/player/open",
            "/api/player/play",
            "/api/player/stop",
            "/api/player/pause",
            "/api/player/seek",
            "/api/player/locate_now",
            "/api/player/set_auto",
            "/api/player/clear_trail",
        )
        if parsed.path not in allowed:
            self._send_json(404, {"error": "Неизвестный маршрут API"})
            return

        length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(length) if length > 0 else b"{}"
        try:
            body = json.loads(raw_body.decode("utf-8"))
            if parsed.path == "/api/player/pick_file":
                chosen = pick_video_file_dialog()
                self._send_json(200, {"path": chosen})
                return

            if parsed.path == "/api/player/open":
                st = VIDEO_PLAYER.open_video(str(body.get("path", "")), str(body.get("map_name", "")))
                self._send_json(200, st)
                return

            if parsed.path == "/api/player/play":
                self._send_json(200, VIDEO_PLAYER.play())
                return

            if parsed.path == "/api/player/stop":
                self._send_json(200, VIDEO_PLAYER.stop_only())
                return

            if parsed.path == "/api/player/pause":
                self._send_json(200, VIDEO_PLAYER.pause_and_locate(str(body.get("map_name", ""))))
                return

            if parsed.path == "/api/player/seek":
                self._send_json(200, VIDEO_PLAYER.seek(float(body.get("time_sec", 0.0))))
                return

            if parsed.path == "/api/player/locate_now":
                self._send_json(200, VIDEO_PLAYER.locate_now(str(body.get("map_name", ""))))
                return

            if parsed.path == "/api/player/set_auto":
                self._send_json(200, VIDEO_PLAYER.set_auto_track(bool(body.get("auto_track", False)), str(body.get("map_name", ""))))
                return

            if parsed.path == "/api/player/clear_trail":
                self._send_json(200, VIDEO_PLAYER.clear_trail())
                return

            if parsed.path == "/api/locate_frame":
                res = FRAME_LOCATOR.locate_b64(
                    map_name=str(body.get("map_name", "")),
                    image_b64=str(body.get("image_b64", "")),
                )
                print(
                    f"[Видео-пауза] t={body.get('video_time', '?')}s -> {res.get('status')} "
                    f"node={res.get('node_id')} inliers={res.get('inliers')} ({res.get('latency_ms')} ms)"
                )
                self._send_json(200, res)
                return

            if parsed.path == "/api/saves/save":
                res = save_scene(body)
                print(f"[Планировщик] Сохранена сцена '{res['scene']['name']}' -> {res['saved_path']}")
                self._send_json(200, res)
                return

            if parsed.path == "/api/saves/delete":
                delete_scene(str(body.get("name", "")))
                self._send_json(200, {"ok": True})
                return

            map_name = str(body.get("map_name", ""))
            if parsed.path == "/api/route":
                payload = load_map_payload(map_name)
                wps = [int(w) for w in body.get("waypoints", [])]
                route = compute_route(payload["graph"], wps)
                self._send_json(200, {"route_node_ids": route})
                return

            if parsed.path == "/api/alignment":
                res = save_alignment(map_name, body)
                print(f"[Планировщик] Сохранена привязка подложки для '{map_name}' -> {res['saved_path']}")
                self._send_json(200, res)
                return

            res = save_mission(map_name, body)
            print(
                f"[Планировщик] Сохранена миссия для '{map_name}': "
                f"старт={res['mission']['start_node']} -> цель={res['mission']['target_node']} "
                f"({len(res['mission']['route_node_ids'])} узлов) -> {res['saved_path']}"
            )
            self._send_json(200, res)
        except Exception as exc:
            self._send_json(400, {"error": str(exc)})

    def log_message(self, format: str, *args) -> None:
        """Подавляет лишний HTTP-спам в терминале."""
        pass


def main() -> None:
    """Точка входа веб-планировщика миссии."""
    parser = argparse.ArgumentParser(description="Веб-планировщик миссии AI_Video_Map 2.0.")
    parser.add_argument("--host", default="127.0.0.1", help="Хост сервера")
    parser.add_argument("--port", type=int, default=8096, help="Порт сервера")
    args = parser.parse_args()

    maps = list_available_maps()
    print(f"[Планировщик] Доступно карт: {len(maps)} ({', '.join(maps) if maps else 'нет'})")
    print(f"[Планировщик] Откройте в браузере: http://{args.host}:{args.port}/")
    server = ThreadingHTTPServer((args.host, args.port), PlannerHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        VIDEO_PLAYER.close()
        server.server_close()
        print("[Планировщик] Остановлен.")


if __name__ == "__main__":
    main()
