#!/usr/bin/env python3
"""
Скрипт «Пилот» (Этап 2): визуальная локализация дрона по готовому образу карты
местности без GPS.
Реализует двухступенчатую релокализацию (быстрый косинусный отбор + LightGlue + MAGSAC)
и быстрое сопровождение в локальном окне графа с визуализацией траектории.
"""

import argparse
import json
import os
import time
from typing import Dict, List, Optional, Tuple
import cv2
import numpy as np
import yaml

from vision import VisionEngine
from map_io import load_map


class VisualNavigator:
    """Локализатор дрона в пространстве по предрассчитанной карте местности."""

    def __init__(self, map_dir: str, cfg: Dict, cpu_threads: Optional[int] = None):
        """Загружает карту местности, нейросетевой движок и строит индекс быстрого поиска."""
        self.cfg = cfg
        self.ncfg = cfg["navigator"]
        self.engine = VisionEngine(cfg, cpu_threads=cpu_threads)
        self.manifest, self.graph, self.features_by_id = load_map(map_dir)
        self.map_dir = map_dir
        self.nodes = self.graph["nodes"]
        self.node_by_id = {int(n["id"]): n for n in self.nodes}
        self.node_ids = [int(n["id"]) for n in self.nodes]

        # Состояние навигатора
        self.current_node_id: Optional[int] = None
        self.lost_streak: int = 0

    @staticmethod
    def _coarse_score(desc_query: np.ndarray, desc_map: np.ndarray, cos_thresh: float) -> int:
        """Быстро оценивает число взаимно-лучших совпадений дескрипторов (без LightGlue)."""
        if len(desc_query) == 0 or len(desc_map) == 0:
            return 0
        # Матрица косинусного сходства (1024 x 1024), дескрипторы уже нормированы
        sim = desc_query @ desc_map.T
        best_q = np.argmax(sim, axis=1)
        best_m = np.argmax(sim, axis=0)
        q_idx = np.arange(len(desc_query))
        mutual = best_m[best_q] == q_idx
        scores = sim[q_idx, best_q]
        return int(np.sum(mutual & (scores >= cos_thresh)))

    def _candidate_order_local(self) -> List[int]:
        """Формирует список ID узлов в локальном окне вокруг текущей позиции."""
        if self.current_node_id is None:
            return []
        cur_idx = self.node_ids.index(self.current_node_id)
        back = int(self.ncfg["window_back"])
        ahead = int(self.ncfg["window_ahead"])

        # Сортируем по близости к текущему узлу (сначала текущий, затем +1, -1, +2...)
        offsets = [0]
        max_off = max(back, ahead)
        for d in range(1, max_off + 1):
            if d <= ahead:
                offsets.append(d)
            if d <= back:
                offsets.append(-d)

        ordered = []
        for off in offsets:
            idx = cur_idx + off
            if 0 <= idx < len(self.node_ids):
                ordered.append(self.node_ids[idx])
        return ordered

    def _match_node(self, query_feats: Dict[str, np.ndarray], node_id: int) -> Dict[str, object]:
        """Сопоставляет признаки текущего кадра с указанным узлом карты."""
        node_feats = self.features_by_id[node_id]
        return self.engine.match_features(
            node_feats["kpts_model"], node_feats["desc"],
            query_feats["kpts_model"], query_feats["desc"],
        )

    def localize_frame(self, frame: np.ndarray) -> Dict[str, object]:
        """Определяет положение дрона на карте по одному кадру камеры."""
        t0 = time.time()
        blur_score = self.engine.compute_blur_score(frame)
        if blur_score < float(self.ncfg["min_blur_score"]):
            self.lost_streak += 1
            return {
                "status": "BLUR",
                "blur_score": round(blur_score, 2),
                "node_id": self.current_node_id,
                "inliers": 0,
                "latency_ms": round((time.time() - t0) * 1000.0, 1),
            }

        q_feats = self.engine.extract_features(frame)
        min_inliers = int(self.ncfg["min_inliers_localize"])
        strong_inliers = int(self.ncfg["strong_inliers"])

        best_node_id = None
        best_match = None
        mode = "LOCAL"

        # 1. Если позиция известна — сортируем локальное окно по быстрому косинусному сходству
        if self.current_node_id is not None:
            cos_thresh = float(self.ncfg["coarse_cos_thresh"])
            local_ids = self._candidate_order_local()
            local_scored = [
                (self._coarse_score(q_feats["desc"], self.features_by_id[nid]["desc"], cos_thresh), nid)
                for nid in local_ids
            ]
            local_scored.sort(reverse=True)
            for _, nid in local_scored:
                m = self._match_node(q_feats, nid)
                if best_match is None or int(m["num_inliers"]) > int(best_match["num_inliers"]):
                    best_match = m
                    best_node_id = nid
                if int(m["num_inliers"]) >= strong_inliers:
                    break

        # 2. Если локально не нашли или мы ещё не привязаны — глобальная релокализация
        if best_match is None or int(best_match["num_inliers"]) < min_inliers:
            if self.current_node_id is None or self.lost_streak + 1 >= int(self.ncfg["lost_patience"]):
                mode = "RELOC"
                cos_thresh = float(self.ncfg["coarse_cos_thresh"])
                scored_nodes = []
                for nid in self.node_ids:
                    coarse = self._coarse_score(q_feats["desc"], self.features_by_id[nid]["desc"], cos_thresh)
                    scored_nodes.append((coarse, nid))
                scored_nodes.sort(reverse=True)

                top_k = int(self.ncfg["reloc_top_k"])
                for _, nid in scored_nodes[:top_k]:
                    m = self._match_node(q_feats, nid)
                    if best_match is None or int(m["num_inliers"]) > int(best_match["num_inliers"]):
                        best_match = m
                        best_node_id = nid
                    if int(m["num_inliers"]) >= strong_inliers:
                        break

        latency_ms = round((time.time() - t0) * 1000.0, 1)

        if best_match is not None and int(best_match["num_inliers"]) >= min_inliers and best_node_id is not None:
            self.current_node_id = best_node_id
            self.lost_streak = 0
            node_pose = self.node_by_id[best_node_id]["pose"]
            # Оцениваем уточнённую позу с поправкой от текущего сдвига к узлу
            est_x = round(float(node_pose["x"]) + float(best_match["dx"]) / 100.0, 3)
            est_y = round(float(node_pose["y"]) + float(best_match["dy"]) / 100.0, 3)
            est_yaw = round((float(node_pose["yaw_deg"]) + float(best_match["d_yaw_deg"])) % 360.0, 2)

            return {
                "status": f"LOCKED_{mode}",
                "blur_score": round(blur_score, 2),
                "node_id": best_node_id,
                "node_time_sec": self.node_by_id[best_node_id]["timestamp_sec"],
                "inliers": int(best_match["num_inliers"]),
                "raw_matches": int(best_match["num_raw"]),
                "dx": round(float(best_match["dx"]), 1),
                "dy": round(float(best_match["dy"]), 1),
                "d_yaw_deg": round(float(best_match["d_yaw_deg"]), 2),
                "pose": {"x": est_x, "y": est_y, "yaw_deg": est_yaw},
                "inliers_q": best_match["inliers1"],
                "inliers_m": best_match["inliers0"],
                "latency_ms": latency_ms,
            }

        self.lost_streak += 1
        if self.lost_streak >= int(self.ncfg["lost_patience"]):
            self.current_node_id = None

        return {
            "status": "LOST",
            "blur_score": round(blur_score, 2),
            "node_id": best_node_id,
            "inliers": int(best_match["num_inliers"]) if best_match else 0,
            "latency_ms": latency_ms,
        }


def render_hud(
    frame: np.ndarray,
    res: Dict[str, object],
    map_dir: str,
    nodes: List[Dict],
    model_size: int = 1024,
) -> np.ndarray:
    """Рисует наглядную панель отладки: живой кадр + совпавший узел карты + мини-карта."""
    h_panel, w_panel = 360, 640
    left = cv2.resize(frame, (w_panel, h_panel))

    # Рисуем инлайеры на текущем кадре (пересчёт из координат модели 1024x1024 в 640x360)
    if "inliers_q" in res and len(res["inliers_q"]) > 0:
        sx = w_panel / float(model_size)
        sy = h_panel / float(model_size)
        for pt in res["inliers_q"]:
            cv2.circle(left, (int(pt[0] * sx), int(pt[1] * sy)), 2, (0, 255, 0), -1)

    # Правая панель: превью совпавшего узла карты
    right = np.zeros((h_panel, w_panel, 3), dtype=np.uint8)
    nid = res.get("node_id")
    if nid is not None:
        thumb_path = os.path.join(map_dir, "thumbs", f"node_{int(nid):04d}.jpg")
        if os.path.isfile(thumb_path):
            thumb = cv2.imread(thumb_path)
            if thumb is not None:
                right = cv2.resize(thumb, (w_panel, h_panel))
        if "inliers_m" in res and len(res["inliers_m"]) > 0:
            sx = w_panel / float(model_size)
            sy = h_panel / float(model_size)
            for pt in res["inliers_m"]:
                cv2.circle(right, (int(pt[0] * sx), int(pt[1] * sy)), 2, (0, 220, 255), -1)

    # Нижняя панель: статус и мини-карта маршрута
    bottom = np.zeros((160, w_panel * 2, 3), dtype=np.uint8)
    bottom[:] = (20, 24, 30)

    status = str(res["status"])
    color = (0, 255, 120) if status.startswith("LOCKED") else (0, 120, 255)
    cv2.putText(bottom, f"STATUS: {status}", (20, 35), cv2.FONT_HERSHEY_SIMPLEX, 0.8, color, 2)
    cv2.putText(
        bottom,
        f"Node: {nid} | Inliers: {res.get('inliers', 0)} | Latency: {res.get('latency_ms', 0)} ms",
        (20, 75),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.65,
        (235, 235, 235),
        2,
    )
    if "dx" in res:
        cv2.putText(
            bottom,
            f"Shift vs map: dx={res['dx']} px, dy={res['dy']} px, dYaw={res['d_yaw_deg']} deg",
            (20, 115),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.6,
            (180, 220, 255),
            1,
        )

    # Мини-карта маршрута справа внизу
    if nodes:
        xs = np.array([n["pose"]["x"] for n in nodes], dtype=np.float32)
        ys = np.array([n["pose"]["y"] for n in nodes], dtype=np.float32)
        min_x, max_x = float(xs.min()), float(xs.max())
        min_y, max_y = float(ys.min()), float(ys.max())
        span = max(max_x - min_x, max_y - min_y, 1.0)
        map_x0, map_y0, map_w, map_h = 880, 15, 360, 130
        scale = min(map_w - 20, map_h - 20) / span
        pts = [
            (int(map_x0 + 10 + (x - min_x) * scale), int(map_y0 + 10 + (y - min_y) * scale))
            for x, y in zip(xs, ys)
        ]
        for i in range(1, len(pts)):
            cv2.line(bottom, pts[i - 1], pts[i], (90, 180, 220), 2)
        for i, p in enumerate(pts):
            cv2.circle(bottom, p, 3, (140, 140, 140), -1)
        if nid is not None and 0 <= int(nid) < len(pts) and status.startswith("LOCKED"):
            cv2.circle(bottom, pts[int(nid)], 7, (0, 255, 100), -1)

    top = np.hstack([left, right])
    cv2.putText(top, "DRON (LIVE)", (15, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (0, 255, 120), 2)
    cv2.putText(top, f"KARTA (NODE {nid})", (w_panel + 15, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (0, 220, 255), 2)
    return np.vstack([top, bottom])


def run_video_navigation(
    map_dir: str,
    video_path: str,
    cfg_path: str,
    out_dir: str,
    start_sec: float = 0.0,
    max_sec: float = 0.0,
    sample_fps_override: float = 0.0,
) -> Dict[str, object]:
    """Прогоняет видео через навигатор и сохраняет отчёт + отладочное видео."""
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    if not os.path.isfile(video_path):
        raise FileNotFoundError(f"Видео не найдено: {video_path}")

    nav = VisualNavigator(map_dir, cfg)
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        raise RuntimeError(f"Не удалось открыть видео: {video_path}")

    fps = float(cap.get(cv2.CAP_PROP_FPS) or 60.0)
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    duration_sec = total_frames / fps if fps > 0 else 0.0

    sample_fps = sample_fps_override if sample_fps_override > 0 else float(cfg["navigator"]["sample_fps"])
    frame_step = max(1, int(round(fps / sample_fps)))

    start_frame = max(0, int(start_sec * fps))
    end_sec = duration_sec if max_sec <= 0.0 else min(duration_sec, start_sec + max_sec)
    end_frame = int(end_sec * fps)

    os.makedirs(out_dir, exist_ok=True)
    out_video_path = os.path.join(out_dir, "nav_debug.mp4")
    out_log_path = os.path.join(out_dir, "nav_log.json")

    writer = cv2.VideoWriter(
        out_video_path,
        cv2.VideoWriter_fourcc(*"mp4v"),
        max(1.0, sample_fps),
        (1280, 520),
    )

    log_records = []
    locked_count = 0
    total_count = 0

    print(f"[Пилот] Карта: {map_dir} (узлов: {len(nav.nodes)}) | Видео: {video_path} [{start_sec:.1f}s .. {end_sec:.1f}s]")
    frame_idx = start_frame
    while frame_idx < end_frame:
        cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
        ok, frame = cap.read()
        if not ok or frame is None:
            break

        ts = round(frame_idx / fps, 2)
        res = nav.localize_frame(frame)
        total_count += 1
        if str(res["status"]).startswith("LOCKED"):
            locked_count += 1

        hud = render_hud(frame, res, map_dir, nav.nodes, model_size=int(cfg["models"]["model_input_size"]))
        writer.write(hud)

        # Сохраняем в JSON только лёгкие поля без массивов точек
        rec = {k: v for k, v in res.items() if k not in ("inliers_q", "inliers_m")}
        rec["video_time_sec"] = ts
        log_records.append(rec)

        print(
            f"  t={ts:6.2f}s | {res['status']:12s} | node={str(res.get('node_id')):4s} | "
            f"inliers={res.get('inliers', 0):3d} | {res.get('latency_ms', 0):6.1f} ms"
        )
        frame_idx += frame_step

    cap.release()
    writer.release()

    summary = {
        "map_dir": map_dir,
        "video_path": video_path,
        "total_frames_tested": total_count,
        "locked_frames": locked_count,
        "lock_rate_pct": round((100.0 * locked_count / total_count), 1) if total_count > 0 else 0.0,
        "records": log_records,
    }
    with open(out_log_path, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    print(f"[Пилот] Готово! Успешных привязок: {locked_count}/{total_count} ({summary['lock_rate_pct']}%) -> {out_dir}")
    return summary


def main():
    """Точка входа CLI для стендовой проверки локализации."""
    parser = argparse.ArgumentParser(description="Пилот AI_Video_Map: визуальная локализация по карте.")
    parser.add_argument("--map", required=True, help="Путь к папке карты (например maps/avatar06_40s)")
    parser.add_argument("--video", required=True, help="Путь к видео второго пролёта")
    parser.add_argument("--out", default="/home/work/AI_Video_Map/tmp/nav_test", help="Папка для отчёта и видео отладки")
    parser.add_argument("--config", default="/home/work/AI_Video_Map/config.yaml", help="Путь к config.yaml")
    parser.add_argument("--start-sec", type=float, default=0.0, help="Секунда старта в видео")
    parser.add_argument("--max-sec", type=float, default=0.0, help="Сколько секунд видео проверять (0 = до конца)")
    parser.add_argument("--sample-fps", type=float, default=0.0, help="Частота выборки кадров (0 = из config.yaml)")
    args = parser.parse_args()

    run_video_navigation(
        map_dir=args.map,
        video_path=args.video,
        cfg_path=args.config,
        out_dir=args.out,
        start_sec=args.start_sec,
        max_sec=args.max_sec,
        sample_fps_override=args.sample_fps,
    )


if __name__ == "__main__":
    main()
