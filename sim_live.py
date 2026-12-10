#!/usr/bin/env python3
"""
Живой симулятор бортовой визуальной навигации AI_Video_Map (Этап 2.5).
Воспроизводит видеофайл в реальном времени как «живую камеру дрона»,
одновременно запускает:
  1. Быстрый контур (Optical Flow Лукас–Канаде) на 25-30 FPS для плавного трекинга сдвига;
  2. Фоновый поток ИИ (SuperPoint-1024 + LightGlue-1024 + MAGSAC) для точной привязки к карте;
  3. Вывод живого HUD-окна на рабочий стол и веб-стрима на http://127.0.0.1:8095.
"""

import argparse
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Optional, Tuple
import cv2
import numpy as np
import yaml

from navigate import VisualNavigator


HTML_PAGE = """<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <title>AI_Video_Map 2.0 — Живой симулятор полёта</title>
  <style>
    body {
      margin: 0;
      background: #0b0f14;
      color: #e2e8f0;
      font-family: 'Ubuntu', 'Consolas', sans-serif;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      min-height: 100vh;
    }
    .title {
      margin: 12px 0 8px 0;
      font-size: 20px;
      font-weight: 700;
      color: #22c55e;
      letter-spacing: 0.5px;
    }
    .frame-box {
      border: 2px solid #1e293b;
      border-radius: 10px;
      overflow: hidden;
      box-shadow: 0 10px 35px rgba(0, 0, 0, 0.65);
      background: #000;
    }
    img {
      display: block;
      width: 94vw;
      max-width: 1280px;
      height: auto;
    }
    .hint {
      margin: 10px 0 14px 0;
      color: #94a3b8;
      font-size: 13px;
    }
  </style>
</head>
<body>
  <div class="title">AI_Video_Map 2.0 // Живой симулятор навигации без GPS</div>
  <div class="frame-box">
    <img src="/stream.mjpg" alt="Live Drone Navigation HUD" />
  </div>
  <div class="hint">Поток: /stream.mjpg | Быстрый Optical Flow + фоновая привязка SuperPoint-1024 &amp; LightGlue</div>
</body>
</html>
"""


class StreamState:
    """Потокобезопасное хранилище последнего JPEG-кадра для веб-стрима."""

    def __init__(self):
        self.lock = threading.Lock()
        self.latest_jpeg: Optional[bytes] = None
        self.running = True


class LiveMjpegServer:
    """Локальный HTTP-сервер MJPEG-трансляции HUD-панели."""

    def __init__(self, state: StreamState, host: str = "127.0.0.1", port: int = 8095):
        """Создаёт и запускает сервер в фоновом потоке."""
        self.state = state
        self.host = host
        self.port = port

        class Handler(BaseHTTPRequestHandler):
            def do_GET(req):
                if req.path in ("/", "/index.html"):
                    body = HTML_PAGE.encode("utf-8")
                    req.send_response(200)
                    req.send_header("Content-Type", "text/html; charset=utf-8")
                    req.send_header("Content-Length", str(len(body)))
                    req.end_headers()
                    req.wfile.write(body)
                    return

                if req.path == "/stream.mjpg":
                    req.send_response(200)
                    req.send_header("Age", "0")
                    req.send_header("Cache-Control", "no-cache, private")
                    req.send_header("Pragma", "no-cache")
                    req.send_header("Content-Type", "multipart/x-mixed-replace; boundary=FRAME")
                    req.end_headers()
                    while state.running:
                        with state.lock:
                            jpg = state.latest_jpeg
                        if jpg is not None:
                            try:
                                req.wfile.write(b"--FRAME\r\n")
                                req.send_header("Content-Type", "image/jpeg")
                                req.send_header("Content-Length", str(len(jpg)))
                                req.end_headers()
                                req.wfile.write(jpg)
                                req.wfile.write(b"\r\n")
                            except Exception:
                                break
                        time.sleep(0.03)
                    return

                req.send_response(404)
                req.end_headers()

            def log_message(req, format, *args):
                pass

        self.server = ThreadingHTTPServer((self.host, self.port), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        """Останавливает веб-сервер."""
        self.state.running = False
        try:
            self.server.shutdown()
            self.server.server_close()
        except Exception:
            pass


class FastFlowTracker:
    """Быстрый трекер оптического потока (Лукас–Канаде) строго в зоне местности (ROI)."""

    def __init__(self, roi_cfg: Dict):
        """Запоминает границы ROI-маски для игнорирования неба и пропеллеров."""
        self.roi_cfg = roi_cfg
        self.prev_gray: Optional[np.ndarray] = None
        self.prev_pts: Optional[np.ndarray] = None
        self.accum_dx: float = 0.0
        self.accum_dy: float = 0.0
        self.last_vectors: List[Tuple[Tuple[int, int], Tuple[int, int]]] = []

    def _build_mask(self, width: int, height: int) -> np.ndarray:
        """Создаёт маску 255 внутри зоны местности и 0 на небе и пропеллерах."""
        mask = np.zeros((height, width), dtype=np.uint8)
        y0 = int(height * float(self.roi_cfg["top_crop"]))
        y1 = int(height * (1.0 - float(self.roi_cfg["bottom_crop"])))
        x0 = int(width * float(self.roi_cfg["left_crop"]))
        x1 = int(width * (1.0 - float(self.roi_cfg["right_crop"])))
        mask[y0:y1, x0:x1] = 255
        return mask

    def reset_anchor(self) -> None:
        """Сбрасывает накопленный дрейф при получении свежего якоря от ИИ."""
        self.accum_dx = 0.0
        self.accum_dy = 0.0

    def update(self, frame_small: np.ndarray) -> Tuple[float, float, List[Tuple[Tuple[int, int], Tuple[int, int]]]]:
        """Обновляет смещение по оптическому потоку и возвращает накопленный (dx, dy) и векторы."""
        gray = cv2.cvtColor(frame_small, cv2.COLOR_BGR2GRAY)
        h, w = gray.shape
        self.last_vectors = []

        if self.prev_gray is None or self.prev_pts is None or len(self.prev_pts) < 25:
            mask = self._build_mask(w, h)
            self.prev_pts = cv2.goodFeaturesToTrack(
                gray,
                maxCorners=120,
                qualityLevel=0.02,
                minDistance=12,
                mask=mask,
            )
            self.prev_gray = gray
            return self.accum_dx, self.accum_dy, self.last_vectors

        next_pts, status, _ = cv2.calcOpticalFlowPyrLK(
            self.prev_gray,
            gray,
            self.prev_pts,
            None,
            winSize=(19, 19),
            maxLevel=3,
        )

        if next_pts is not None and status is not None:
            ok_mask = status.ravel() == 1
            good_new = next_pts[ok_mask].reshape(-1, 2)
            good_old = self.prev_pts[ok_mask].reshape(-1, 2)
            if len(good_new) >= 8:
                deltas = good_new - good_old
                step_dx = float(np.median(deltas[:, 0]))
                step_dy = float(np.median(deltas[:, 1]))
                # Переводим смещение с уменьшенного кадра (640x360) к масштабу модели 1024
                self.accum_dx += step_dx * (1024.0 / float(w))
                self.accum_dy += step_dy * (1024.0 / float(h))
                for p0, p1 in zip(good_old[::2], good_new[::2]):
                    self.last_vectors.append(((int(p0[0]), int(p0[1])), (int(p1[0]), int(p1[1]))))
                self.prev_pts = good_new.reshape(-1, 1, 2)
            else:
                self.prev_pts = None
        else:
            self.prev_pts = None

        self.prev_gray = gray
        return self.accum_dx, self.accum_dy, self.last_vectors


def compute_guidance(dx: float, dy: float, d_yaw_deg: float) -> str:
    """Формирует понятную подсказку коррекции курса относительно узла карты."""
    parts = []
    if abs(dx) > 45.0:
        parts.append("LEFT <<" if dx < 0 else ">> RIGHT")
    if abs(d_yaw_deg) > 4.0:
        parts.append(f"YAW {'L' if d_yaw_deg < 0 else 'R'} {abs(d_yaw_deg):.1f}d")
    if abs(dy) > 60.0:
        parts.append("PITCH UP" if dy < 0 else "PITCH DOWN")
    return " | ".join(parts) if parts else "ON COURSE (OK)"


def draw_live_hud(
    frame: np.ndarray,
    video_time: float,
    live_fps: float,
    roi_cfg: Dict,
    flow_dx: float,
    flow_dy: float,
    flow_vectors: List[Tuple[Tuple[int, int], Tuple[int, int]]],
    ai_state: Dict[str, object],
    map_dir: str,
    nodes: List[Dict],
    thumb_cache: Dict[int, np.ndarray],
    model_size: int = 1024,
) -> np.ndarray:
    """Собирает итоговый HUD-кадр размером 1280x680 для отображения в окне и веб-потоке."""
    w_panel, h_panel = 640, 360
    left = cv2.resize(frame, (w_panel, h_panel))

    # Рисуем рамку активной зоны местности (ROI), чтобы было видно, что небо и винты отсекаются
    rx0 = int(w_panel * float(roi_cfg["left_crop"]))
    rx1 = int(w_panel * (1.0 - float(roi_cfg["right_crop"])))
    ry0 = int(h_panel * float(roi_cfg["top_crop"]))
    ry1 = int(h_panel * (1.0 - float(roi_cfg["bottom_crop"])))
    cv2.rectangle(left, (rx0, ry0), (rx1, ry1), (70, 140, 90), 1)

    # Жёлтые стрелки оптического потока (живое движение земли)
    for p0, p1 in flow_vectors:
        cv2.arrowedLine(left, p0, p1, (0, 220, 255), 1, tipLength=0.35)

    # Зелёные ориентиры последнего совпадения с картой
    inliers_q = ai_state.get("inliers_q")
    if inliers_q is not None and len(inliers_q) > 0:
        sx = w_panel / float(model_size)
        sy = h_panel / float(model_size)
        for pt in inliers_q:
            cv2.circle(left, (int(pt[0] * sx), int(pt[1] * sy)), 2, (0, 255, 100), -1)

    # Правая панель: эталонная карточка узла карты
    right = np.zeros((h_panel, w_panel, 3), dtype=np.uint8)
    right[:] = (18, 22, 28)
    nid = ai_state.get("node_id")
    if nid is not None:
        nid_int = int(nid)
        if nid_int not in thumb_cache:
            thumb_path = os.path.join(map_dir, "thumbs", f"node_{nid_int:04d}.jpg")
            if os.path.isfile(thumb_path):
                img = cv2.imread(thumb_path)
                if img is not None:
                    thumb_cache[nid_int] = cv2.resize(img, (w_panel, h_panel))
        if nid_int in thumb_cache:
            right = thumb_cache[nid_int].copy()
        inliers_m = ai_state.get("inliers_m")
        if inliers_m is not None and len(inliers_m) > 0:
            sx = w_panel / float(model_size)
            sy = h_panel / float(model_size)
            for pt in inliers_m:
                cv2.circle(right, (int(pt[0] * sx), int(pt[1] * sy)), 2, (0, 210, 255), -1)
    else:
        cv2.putText(right, "SEARCHING MAP...", (190, 185), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (180, 190, 210), 2)

    cv2.putText(left, f"DRON CAM (LIVE) t={video_time:.1f}s", (14, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.72, (0, 255, 120), 2)
    cv2.putText(right, f"MAP ANCHOR (NODE {nid})", (14, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.72, (0, 220, 255), 2)

    # Нижняя панель телеметрии и мини-карты (1280x320)
    bottom = np.zeros((320, w_panel * 2, 3), dtype=np.uint8)
    bottom[:] = (16, 20, 26)

    status = str(ai_state.get("status", "INIT"))
    anchor_age = time.time() - float(ai_state.get("anchor_wall_time", 0.0)) if ai_state.get("anchor_wall_time") else 999.0
    if status.startswith("LOCKED"):
        disp_status = status if anchor_age < 3.5 else "FLOW_HOLD (AI UPDATING)"
        st_color = (0, 255, 120) if anchor_age < 3.5 else (0, 220, 255)
    elif status == "INIT":
        disp_status = "INIT (FIRST LOCK...)"
        st_color = (0, 210, 255)
    else:
        disp_status = f"{status} (FLOW ONLY)"
        st_color = (0, 120, 255)

    # Комбинированная оценка сдвига: последний якорь ИИ + смещение оптического потока после него
    ai_dx = float(ai_state.get("dx", 0.0))
    ai_dy = float(ai_state.get("dy", 0.0))
    ai_yaw = float(ai_state.get("d_yaw_deg", 0.0))
    comb_dx = ai_dx + flow_dx
    comb_dy = ai_dy + flow_dy
    guidance = compute_guidance(comb_dx, comb_dy, ai_yaw) if status.startswith("LOCKED") else "RELOCALIZING..."

    cv2.putText(bottom, f"STATUS: {disp_status}", (24, 42), cv2.FONT_HERSHEY_SIMPLEX, 0.85, st_color, 2)
    cv2.putText(
        bottom,
        f"Node: {nid}/{len(nodes) - 1}  |  Inliers: {ai_state.get('inliers', 0)}  |  Anchor age: {anchor_age:.1f}s",
        (24, 88),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.65,
        (230, 235, 240),
        2,
    )
    cv2.putText(
        bottom,
        f"Live FPS: {live_fps:4.1f}  |  AI Latency: {ai_state.get('latency_ms', 0.0)} ms  |  Flow pts: {len(flow_vectors)*2}",
        (24, 130),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.62,
        (190, 205, 220),
        1,
    )
    cv2.putText(
        bottom,
        f"Offset (AI+Flow): dx={comb_dx:+.1f} px, dy={comb_dy:+.1f} px, dYaw={ai_yaw:+.1f} deg",
        (24, 175),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.65,
        (160, 220, 255),
        2,
    )
    cv2.putText(bottom, f"GUIDANCE: {guidance}", (24, 228), cv2.FONT_HERSHEY_SIMPLEX, 0.85, (80, 255, 180), 2)
    cv2.putText(
        bottom,
        "Controls: [SPACE] Pause/Resume | [Q / ESC] Exit | Web: http://127.0.0.1:8095",
        (24, 288),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.52,
        (130, 145, 165),
        1,
    )

    # Прицел коррекции на левом видеокадре (визуальная стрелка куда нужно довернуть/сместиться)
    if status.startswith("LOCKED"):
        cx, cy = w_panel // 2, h_panel // 2
        tx = int(np.clip(cx + comb_dx * 0.25, 40, w_panel - 40))
        ty = int(np.clip(cy + comb_dy * 0.25, 40, h_panel - 40))
        cv2.circle(left, (cx, cy), 14, (255, 255, 255), 1)
        cv2.arrowedLine(left, (cx, cy), (tx, ty), (0, 255, 140), 2, tipLength=0.3)

    # Мини-карта маршрута справа внизу
    map_x0, map_y0, map_w, map_h = 740, 20, 510, 280
    cv2.rectangle(bottom, (map_x0, map_y0), (map_x0 + map_w, map_y0 + map_h), (42, 50, 62), 1)
    cv2.putText(bottom, f"MAP TRAJECTORY ({len(nodes)} nodes)", (map_x0 + 12, map_y0 + 24), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (180, 195, 210), 1)

    if nodes:
        xs = np.array([n["pose"]["x"] for n in nodes], dtype=np.float32)
        ys = np.array([n["pose"]["y"] for n in nodes], dtype=np.float32)
        min_x, max_x = float(xs.min()), float(xs.max())
        min_y, max_y = float(ys.min()), float(ys.max())
        span = max(max_x - min_x, max_y - min_y, 1.0)
        scale = min(map_w - 50, map_h - 60) / span
        pts = [
            (
                int(map_x0 + 25 + (x - min_x) * scale),
                int(map_y0 + 42 + (y - min_y) * scale),
            )
            for x, y in zip(xs, ys)
        ]
        for i in range(1, len(pts)):
            cv2.line(bottom, pts[i - 1], pts[i], (75, 135, 175), 2)
        for p in pts:
            cv2.circle(bottom, p, 2, (130, 140, 155), -1)

        if nid is not None and 0 <= int(nid) < len(pts):
            nid_int = int(nid)
            cur_pt = pts[nid_int]
            # Подсвечиваем ближайший узел и следующий целевой узел маршрута
            nxt_id = min(nid_int + 1, len(pts) - 1)
            cv2.circle(bottom, pts[nxt_id], 6, (0, 210, 255), 2)
            cv2.circle(bottom, cur_pt, 8, (0, 255, 120) if status.startswith("LOCKED") else (0, 140, 255), -1)
            cv2.putText(bottom, f"N{nid_int}", (cur_pt[0] + 10, cur_pt[1] + 5), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1)

    top = np.hstack([left, right])
    return np.vstack([top, bottom])


def run_simulator(args: argparse.Namespace) -> None:
    """Запускает симулятор камеры дрона в реальном времени."""
    with open(args.config, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    if not os.path.isfile(args.video):
        raise FileNotFoundError(f"Видео не найдено: {args.video}")

    nav = VisualNavigator(args.map, cfg)
    cap = cv2.VideoCapture(args.video)
    if not cap.isOpened():
        raise RuntimeError(f"Не удалось открыть видео: {args.video}")

    src_fps = float(cap.get(cv2.CAP_PROP_FPS) or 60.0)
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    start_frame = max(0, int(args.start_sec * src_fps))
    if start_frame >= total_frames:
        start_frame = 0
    cap.set(cv2.CAP_PROP_POS_FRAMES, start_frame)

    stream_state = StreamState()
    web_server = LiveMjpegServer(stream_state, host="127.0.0.1", port=args.port)
    print(f"[Симулятор] Веб-трансляция: http://127.0.0.1:{args.port}/")

    flow_tracker = FastFlowTracker(cfg["roi"])
    thumb_cache: Dict[int, np.ndarray] = {}

    frame_lock = threading.Lock()
    latest_packet: Dict[str, object] = {"frame": None, "video_time": args.start_sec}

    ai_lock = threading.Lock()
    ai_state: Dict[str, object] = {
        "status": "INIT",
        "node_id": None,
        "inliers": 0,
        "dx": 0.0,
        "dy": 0.0,
        "d_yaw_deg": 0.0,
        "latency_ms": 0.0,
        "anchor_wall_time": 0.0,
        "inliers_q": None,
        "inliers_m": None,
    }
    stop_event = threading.Event()

    def ai_worker():
        """Фоновый поток точной нейросетевой локализации по карте."""
        last_processed_time = -1.0
        while not stop_event.is_set():
            with frame_lock:
                frm = latest_packet["frame"]
                v_time = float(latest_packet["video_time"])
                frm_copy = frm.copy() if frm is not None else None

            if frm_copy is None or abs(v_time - last_processed_time) < 1e-3:
                time.sleep(0.05)
                continue

            last_processed_time = v_time
            try:
                res = nav.localize_frame(frm_copy)
                res["anchor_wall_time"] = time.time()
                with ai_lock:
                    ai_state.clear()
                    ai_state.update(res)
                    if str(res.get("status", "")).startswith("LOCKED"):
                        flow_tracker.reset_anchor()
            except Exception as exc:
                print(f"[ИИ-поток] Предупреждение на t={v_time:.2f}s: {exc}")

    ai_thread = threading.Thread(target=ai_worker, daemon=True)
    ai_thread.start()

    use_window = (not args.no_window) and bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    if use_window:
        try:
            cv2.namedWindow("AI_Video_Map 2.0 // Live Simulator", cv2.WINDOW_NORMAL)
            cv2.resizeWindow("AI_Video_Map 2.0 // Live Simulator", 1280, 680)
        except Exception as exc:
            print(f"[Симулятор] Предупреждение: не удалось открыть окно OpenCV ({exc}), продолжаем веб-стрим.")
            use_window = False

    # Целевая частота отрисовки симулятора (чтобы не грузить CPU лишними кадрами)
    target_disp_fps = min(30.0, src_fps) * float(args.speed)
    frame_skip = max(1, int(round(src_fps / target_disp_fps)))
    period_sec = frame_skip / (src_fps * float(args.speed))

    paused = False
    cur_frame = None
    cur_time = args.start_sec
    live_fps = target_disp_fps
    prev_tick = time.perf_counter()
    model_size = int(cfg["models"]["model_input_size"])

    print(f"[Симулятор] Видео: {args.video} (старт с {args.start_sec:.1f}s, шаг {frame_skip} кадр.)")
    try:
        while True:
            t_loop = time.perf_counter()
            if not paused or cur_frame is None:
                ok = False
                for _ in range(frame_skip):
                    ok, frm = cap.read()
                    if not ok:
                        break
                if not ok or frm is None:
                    # Зацикливаем видео по окончании, чтобы демонстрация не обрывалась внезапно
                    cap.set(cv2.CAP_PROP_POS_FRAMES, start_frame)
                    ok, frm = cap.read()
                    if not ok or frm is None:
                        break
                cur_frame = frm
                cur_time = float(cap.get(cv2.CAP_PROP_POS_FRAMES)) / src_fps

                with frame_lock:
                    latest_packet["frame"] = cur_frame
                    latest_packet["video_time"] = cur_time

                small = cv2.resize(cur_frame, (640, 360))
                with ai_lock:
                    flow_dx, flow_dy, flow_vecs = flow_tracker.update(small)
                    ai_snapshot = dict(ai_state)
            else:
                with ai_lock:
                    flow_dx = flow_tracker.accum_dx
                    flow_dy = flow_tracker.accum_dy
                    flow_vecs = list(flow_tracker.last_vectors)
                    ai_snapshot = dict(ai_state)

            now_tick = time.perf_counter()
            dt = max(now_tick - prev_tick, 1e-4)
            live_fps = 0.85 * live_fps + 0.15 * (1.0 / dt)
            prev_tick = now_tick

            hud = draw_live_hud(
                frame=cur_frame,
                video_time=cur_time,
                live_fps=live_fps,
                roi_cfg=cfg["roi"],
                flow_dx=flow_dx,
                flow_dy=flow_dy,
                flow_vectors=flow_vecs,
                ai_state=ai_snapshot,
                map_dir=args.map,
                nodes=nav.nodes,
                thumb_cache=thumb_cache,
                model_size=model_size,
            )

            ok_jpg, buf = cv2.imencode(".jpg", hud, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
            if ok_jpg:
                with stream_state.lock:
                    stream_state.latest_jpeg = buf.tobytes()

            if use_window:
                try:
                    cv2.imshow("AI_Video_Map 2.0 // Live Simulator", hud)
                    key = cv2.waitKey(1) & 0xFF
                    if key in (27, ord("q"), ord("Q")):
                        break
                    if key == ord(" "):
                        paused = not paused
                except Exception as exc:
                    print(f"[Симулятор] Окно OpenCV закрыто/недоступно ({exc}), остаётся веб-стрим.")
                    use_window = False

            elapsed = time.perf_counter() - t_loop
            if elapsed < period_sec:
                time.sleep(period_sec - elapsed)
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        cap.release()
        web_server.stop()
        if use_window:
            cv2.destroyAllWindows()
        print("[Симулятор] Остановлен.")


def main():
    """Точка входа CLI для живого симулятора камеры дрона."""
    parser = argparse.ArgumentParser(description="Живой симулятор навигации AI_Video_Map (камера из видеофайла).")
    parser.add_argument("--map", default="/home/work/AI_Video_Map/maps/avatar06_full", help="Путь к папке карты")
    parser.add_argument("--video", default="/home/work/video/AvatarG0007.mp4", help="Путь к видеофайлу (имитация камеры)")
    parser.add_argument("--config", default="/home/work/AI_Video_Map/config.yaml", help="Путь к config.yaml")
    parser.add_argument("--start-sec", type=float, default=164.0, help="С какой секунды начать видео")
    parser.add_argument("--speed", type=float, default=1.0, help="Скорость воспроизведения (1.0 = реальное время)")
    parser.add_argument("--port", type=int, default=8095, help="Порт веб-трансляции MJPEG")
    parser.add_argument("--no-window", action="store_true", help="Не открывать окно OpenCV (только веб-стрим)")
    args = parser.parse_args()
    run_simulator(args)


if __name__ == "__main__":
    main()
