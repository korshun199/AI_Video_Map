#!/usr/bin/env python3
"""
Скрипт «Картограф» (Этап 1): формирует компактный образ карты местности
из видеофайла первого дрона.
Отбирает резкие ключевые кадры по визуальному перекрытию, маскирует небо и пропеллеры,
сохраняет предрассчитанные признаки и строит граф пространственных связей.
"""

import argparse
import math
import os
import time
import cv2
import numpy as np
import yaml

from vision import VisionEngine
from map_io import save_map, load_map


def draw_trajectory_preview(nodes, out_path: str) -> None:
    """Рисует наглядную 2D-схему условной траектории узлов карты."""
    canvas = np.zeros((700, 900, 3), dtype=np.uint8)
    canvas[:] = (22, 26, 32)
    if not nodes:
        cv2.imwrite(out_path, canvas)
        return

    xs = np.array([n["pose"]["x"] for n in nodes], dtype=np.float32)
    ys = np.array([n["pose"]["y"] for n in nodes], dtype=np.float32)

    min_x, max_x = float(xs.min()), float(xs.max())
    min_y, max_y = float(ys.min()), float(ys.max())
    span = max(max_x - min_x, max_y - min_y, 1.0)
    margin = 70.0
    scale = (min(900, 700) - 2 * margin) / span

    pts = []
    for x, y in zip(xs, ys):
        px = int(margin + (x - min_x) * scale)
        py = int(margin + (y - min_y) * scale)
        pts.append((px, py))

    for i in range(1, len(pts)):
        cv2.line(canvas, pts[i - 1], pts[i], (0, 210, 255), 2)

    for i, (px, py) in enumerate(pts):
        color = (0, 255, 120) if i == 0 else ((0, 120, 255) if i == len(pts) - 1 else (255, 220, 80))
        cv2.circle(canvas, (px, py), 4, color, -1)
        if i % 10 == 0 or i == len(pts) - 1:
            cv2.putText(canvas, str(i), (px + 6, py - 4), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (220, 220, 220), 1)

    cv2.putText(canvas, f"AI_Video_Map: uzlov = {len(nodes)}", (20, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (255, 255, 255), 2)
    cv2.imwrite(out_path, canvas)


def build_map(video_path: str, map_name: str, cfg_path: str, max_sec: float = 0.0) -> str:
    """Собирает образ карты местности из видео и возвращает путь к папке карты."""
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    if not os.path.isfile(video_path):
        raise FileNotFoundError(f"Видео не найдено: {video_path}")

    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        raise RuntimeError(f"Не удалось открыть видео: {video_path}")

    fps = float(cap.get(cv2.CAP_PROP_FPS) or 60.0)
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    cam_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    cam_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    duration_sec = total_frames / fps if fps > 0 else 0.0
    if max_sec > 0.0:
        duration_sec = min(duration_sec, max_sec)

    mcfg = cfg["mapper"]
    sample_fps = float(mcfg["sample_fps"])
    frame_step = max(1, int(round(fps / sample_fps)))

    engine = VisionEngine(cfg)

    nodes = []
    edges = []
    features_by_id = {}
    thumbs_by_id = {}

    # Условная 2D-поза (x, y, yaw_deg) в плоскости карты для отслеживания маршрута
    pose_x, pose_y, pose_yaw = 0.0, 0.0, 0.0
    prev_cand = None
    last_node_id = None
    last_node_time = -1e9

    t_start = time.time()
    max_frame = int(duration_sec * fps)
    print(f"[Картограф] Старт: {video_path} ({cam_w}x{cam_h} @ {fps:.1f} FPS, шаг {frame_step} кадр.)")

    frame_idx = 0
    while frame_idx < max_frame:
        cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
        ok, frame = cap.read()
        if not ok or frame is None:
            break

        ts = frame_idx / fps
        blur_score = engine.compute_blur_score(frame)
        if blur_score < float(mcfg["min_blur_score"]):
            frame_idx += frame_step
            continue

        feats = engine.extract_features(frame)
        num_kpts = int(len(feats["kpts_model"]))
        if num_kpts < int(mcfg["min_kpts_after_roi"]):
            frame_idx += frame_step
            continue

        thumb = cv2.resize(frame, (int(mcfg["thumb_width"]), int(mcfg["thumb_height"])))
        cand = {
            "frame_idx": frame_idx,
            "timestamp_sec": round(ts, 3),
            "blur_score": round(blur_score, 2),
            "feats": feats,
            "thumb": thumb,
        }

        if last_node_id is None:
            # Первый опорный узел карты
            nid = 0
            nodes.append({
                "id": nid,
                "segment": 0,
                "frame_idx": cand["frame_idx"],
                "timestamp_sec": cand["timestamp_sec"],
                "blur_score": cand["blur_score"],
                "num_kpts": num_kpts,
                "pose": {"x": 0.0, "y": 0.0, "yaw_deg": 0.0},
            })
            features_by_id[nid] = cand["feats"]
            thumbs_by_id[nid] = cand["thumb"]
            last_node_id = nid
            last_node_time = ts
            prev_cand = cand
            print(f"  + Узел #{nid:03d} | t={ts:6.2f}s | kpts={num_kpts} | blur={blur_score:.1f}")
            frame_idx += frame_step
            continue

        # Сопоставляем кандидата с последним добавленным узлом
        last_feats = features_by_id[last_node_id]
        match_res = engine.match_features(
            last_feats["kpts_model"], last_feats["desc"],
            cand["feats"]["kpts_model"], cand["feats"]["desc"],
        )
        inliers = int(match_res["num_inliers"])

        need_new_node = False
        chosen = cand
        chosen_match = match_res
        segment_id = nodes[-1]["segment"]

        if inliers < int(mcfg["min_inliers_to_link"]):
            # Связь с текущим кандидатом слишком слабая — пробуем откатиться к предыдущему кандидату
            if prev_cand is not None and prev_cand["frame_idx"] > nodes[-1]["frame_idx"]:
                prev_match = engine.match_features(
                    last_feats["kpts_model"], last_feats["desc"],
                    prev_cand["feats"]["kpts_model"], prev_cand["feats"]["desc"],
                )
                if int(prev_match["num_inliers"]) >= int(mcfg["min_inliers_to_link"]):
                    chosen = prev_cand
                    chosen_match = prev_match
                    need_new_node = True
                else:
                    # Разрыв траектории (например, резкий разворот): начинаем новый связный сегмент
                    segment_id += 1
                    need_new_node = True
            else:
                segment_id += 1
                need_new_node = True
        elif inliers <= int(mcfg["target_inliers_new_node"]) or (ts - last_node_time) >= float(mcfg["max_keyframe_gap_sec"]):
            need_new_node = True

        if need_new_node:
            nid = len(nodes)
            linked = int(chosen_match["num_inliers"]) >= int(mcfg["min_inliers_to_link"])
            if linked:
                # Переносим относительный сдвиг в условную систему координат карты
                dx = -float(chosen_match["dx"]) / 100.0
                dy = -float(chosen_match["dy"]) / 100.0
                rad = math.radians(pose_yaw)
                pose_x += dx * math.cos(rad) - dy * math.sin(rad)
                pose_y += dx * math.sin(rad) + dy * math.cos(rad)
                pose_yaw = (pose_yaw - float(chosen_match["d_yaw_deg"])) % 360.0

                edges.append({
                    "from": last_node_id,
                    "to": nid,
                    "inliers": int(chosen_match["num_inliers"]),
                    "dx": round(float(chosen_match["dx"]), 2),
                    "dy": round(float(chosen_match["dy"]), 2),
                    "d_yaw_deg": round(float(chosen_match["d_yaw_deg"]), 2),
                    "scale": round(float(chosen_match["scale"]), 3),
                })

            nodes.append({
                "id": nid,
                "segment": segment_id,
                "frame_idx": chosen["frame_idx"],
                "timestamp_sec": chosen["timestamp_sec"],
                "blur_score": chosen["blur_score"],
                "num_kpts": int(len(chosen["feats"]["kpts_model"])),
                "pose": {
                    "x": round(pose_x, 3),
                    "y": round(pose_y, 3),
                    "yaw_deg": round(pose_yaw, 2),
                },
            })
            features_by_id[nid] = chosen["feats"]
            thumbs_by_id[nid] = chosen["thumb"]
            last_node_id = nid
            last_node_time = float(chosen["timestamp_sec"])
            print(
                f"  + Узел #{nid:03d} (seg={segment_id}) | t={chosen['timestamp_sec']:6.2f}s | "
                f"inliers={chosen_match['num_inliers']:3d} | kpts={len(chosen['feats']['kpts_model'])}"
            )

        prev_cand = cand
        frame_idx += frame_step

    cap.release()

    map_dir = os.path.join("/home/work/AI_Video_Map/maps", map_name)
    manifest = {
        "format_version": "1.0",
        "map_name": map_name,
        "source_video": os.path.basename(video_path),
        "camera_resolution": {"width": cam_w, "height": cam_h},
        "model_input_size": int(cfg["models"]["model_input_size"]),
        "roi": cfg["roi"],
        "quantized_descriptors": bool(mcfg["quantize_desc"]),
        "num_nodes": len(nodes),
        "num_edges": len(edges),
        "build_time_sec": round(time.time() - t_start, 2),
    }

    save_map(
        map_dir=map_dir,
        manifest=manifest,
        nodes=nodes,
        edges=edges,
        features_by_id=features_by_id,
        thumbs_by_id=thumbs_by_id,
        quantize=bool(mcfg["quantize_desc"]),
    )
    draw_trajectory_preview(nodes, os.path.join(map_dir, "trajectory_preview.png"))
    print(f"[Картограф] Готово! Узлов: {len(nodes)}, связей: {len(edges)}, время: {manifest['build_time_sec']} с -> {map_dir}")
    link_loop_closures(map_dir, cfg_path)
    return map_dir


def link_loop_closures(
    map_dir: str,
    cfg_path: str,
    min_gap: int = 6,
    min_mutual128: int = 20,
    min_inliers: int = 60,
    max_checks: int = 80,
) -> int:
    """Находит и проверяет через LightGlue+MAGSAC визуальные перемычки между несоседними узлами."""
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    manifest, graph, features_by_id = load_map(map_dir)
    nodes = graph["nodes"]
    # Оставляем только базовые последовательные рёбра, чтобы перемычки не дублировались
    seq_edges = [e for e in graph["edges"] if e.get("type", "seq") == "seq"]
    ids = [int(n["id"]) for n in nodes]
    if len(ids) < min_gap + 2:
        return 0

    top = [features_by_id[nid]["desc"][:128] for nid in ids]
    candidates = []
    for i in range(len(ids)):
        di = top[i]
        for j in range(i + min_gap, len(ids)):
            dj = top[j]
            sim = di @ dj.T
            bi = np.argmax(sim, axis=1)
            bj = np.argmax(sim, axis=0)
            q = np.arange(len(di))
            cnt = int(np.sum((bj[bi] == q) & (sim[q, bi] >= 0.72)))
            if cnt >= min_mutual128:
                candidates.append((cnt, ids[i], ids[j]))

    candidates.sort(reverse=True)
    # Отбираем наиболее сильных представителей из разных зон (шаг группировки 3 узла)
    picked = []
    seen_buckets = set()
    for cnt, u, v in candidates:
        bucket = (u // 3, v // 3)
        if bucket in seen_buckets:
            continue
        seen_buckets.add(bucket)
        picked.append((cnt, u, v))
        if len(picked) >= max_checks:
            break

    print(f"[Перемычки] Кандидатов к проверке LightGlue: {len(picked)} (из {len(candidates)})")
    engine = VisionEngine(cfg)
    loop_edges = []
    for _, u, v in picked:
        fu = features_by_id[u]
        fv = features_by_id[v]
        res = engine.match_features(fu["kpts_model"], fu["desc"], fv["kpts_model"], fv["desc"])
        inl = int(res["num_inliers"])
        if inl >= min_inliers:
            loop_edges.append({
                "from": u,
                "to": v,
                "type": "loop",
                "inliers": inl,
                "dx": round(float(res["dx"]), 2),
                "dy": round(float(res["dy"]), 2),
                "d_yaw_deg": round(float(res["d_yaw_deg"]), 2),
                "scale": round(float(res["scale"]), 3),
            })
            print(f"  + Перемычка {u:3d} <-> {v:3d} | inliers={inl}")

    all_edges = seq_edges + loop_edges
    graph["edges"] = all_edges
    manifest["num_edges"] = len(all_edges)
    manifest["num_loop_edges"] = len(loop_edges)

    import json
    with open(os.path.join(map_dir, "graph.json"), "w", encoding="utf-8") as f:
        json.dump(graph, f, ensure_ascii=False, indent=2)
    with open(os.path.join(map_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    print(f"[Перемычки] Добавлено {len(loop_edges)} перемычек в {map_dir}")
    return len(loop_edges)


def main():
    """Точка входа CLI для сборки карты местности или достройки перемычек."""
    parser = argparse.ArgumentParser(description="Картограф AI_Video_Map: сборка карты местности из видео.")
    parser.add_argument("--video", default="", help="Путь к исходному видеофайлу")
    parser.add_argument("--name", default="", help="Имя карты (папка в maps/)")
    parser.add_argument("--link-existing", default="", help="Достроить перемычки для уже готовой карты (путь к папке)")
    parser.add_argument("--config", default="/home/work/AI_Video_Map/config.yaml", help="Путь к config.yaml")
    parser.add_argument("--max-sec", type=float, default=0.0, help="Ограничение длительности видео в секундах (0 = всё видео)")
    args = parser.parse_args()
    if args.link_existing:
        link_loop_closures(args.link_existing, args.config)
    else:
        if not args.video or not args.name:
            parser.error("Нужно указать --video и --name (или --link-existing)")
        build_map(args.video, args.name, args.config, args.max_sec)


if __name__ == "__main__":
    main()
