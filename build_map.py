#!/usr/bin/env python3
"""
Скрипт «Картограф» (Этап 1): формирует компактный образ карты местности
из одного или нескольких видеофайлов.
Отбирает резкие ключевые кадры по визуальному перекрытию, маскирует небо и пропеллеры,
сохраняет предрассчитанные признаки и строит граф пространственных связей.
"""

import argparse
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import time
import cv2
import numpy as np
import yaml

from vision import VisionEngine
from map_io import save_map, load_map
from map_merge import fit_link, merge_segments


# Корень текущей копии проекта, независимо от каталога запуска команды.
PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = PROJECT_DIR / "config.yaml"
MAPS_DIR = PROJECT_DIR / "maps"
# Два ONNX-сеанса используют процессор по очереди. Ограничиваем их рабочие пулы.
MAPPER_THREADS = 4


def draw_trajectory_preview(nodes, edges, out_path: str) -> None:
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

    points = {node["id"]: pt for node, pt in zip(nodes, pts)}
    for edge in edges:
        kind = edge.get("type", "seq")
        color = (255, 170, 70) if kind != "seq" else (0, 210, 255)
        cv2.line(canvas, points[edge["from"]], points[edge["to"]], color, 2)

    for i, (px, py) in enumerate(pts):
        color = (0, 255, 120) if i == 0 else ((0, 120, 255) if i == len(pts) - 1 else (255, 220, 80))
        cv2.circle(canvas, (px, py), 4, color, -1)
        if i % 10 == 0 or i == len(pts) - 1:
            cv2.putText(canvas, str(i), (px + 6, py - 4), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (220, 220, 220), 1)

    cv2.putText(canvas, f"AI_Video_Map: uzlov = {len(nodes)}", (20, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (255, 255, 255), 2)
    if not cv2.imwrite(out_path, canvas):
        raise OSError(f"Не удалось сохранить схему карты: {out_path}")


def read_clip(video_path, cfg, engine, max_sec, multi):
    """Открывает видео и освобождает декодер при любом исходе."""
    cap = cv2.VideoCapture(str(video_path))
    try:
        if not cap.isOpened():
            raise ValueError(f"Не удалось открыть видео: {video_path}")
        return collect_nodes(cap, video_path, cfg, engine, max_sec, multi)
    finally:
        cap.release()


def collect_nodes(cap, video_path, cfg, engine, max_sec, multi):
    """Отбирает ключевые кадры и собирает последовательные связи одного файла."""
    fps = float(cap.get(cv2.CAP_PROP_FPS))
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    cam_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    cam_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    if not math.isfinite(fps) or fps <= 0 or min(total_frames, cam_w, cam_h) <= 0:
        raise ValueError(f"Не прочитаны размер, частота или длительность видео: {video_path}")
    duration_sec = total_frames / fps
    if max_sec > 0.0:
        duration_sec = min(duration_sec, max_sec)

    mcfg = cfg["mapper"]
    sample_fps = float(mcfg["sample_fps"])
    if not math.isfinite(sample_fps) or sample_fps <= 0:
        raise ValueError("mapper.sample_fps должна быть положительной частотой")
    frame_step = max(1, int(round(fps / sample_fps)))
    min_link = int(mcfg["min_inliers_to_link"])

    def checked_match(a, b):
        """Сопоставляет кадры и для общей карты проверяет 2D-преобразование."""
        match = engine.match_features(a["kpts_model"], a["desc"], b["kpts_model"], b["desc"])
        if multi:
            link = fit_link(match, min_link, engine.input_size)
            if link is None:
                return {"num_inliers": 0}
            return {**link, "num_inliers": link["inliers"]}
        return match

    nodes = []
    edges = []
    features_by_id = {}
    thumbs_by_id = {}

    # Условная 2D-поза (x, y, yaw_deg) в плоскости карты для отслеживания маршрута
    pose_x, pose_y, pose_yaw = 0.0, 0.0, 0.0
    prev_cand = None
    last_node_id = None
    last_node_time = -1e9

    max_frame = min(total_frames, math.ceil(duration_sec * fps))
    print(f"[Картограф] Старт: {video_path} ({cam_w}x{cam_h} @ {fps:.1f} FPS, шаг {frame_step} кадр.)")

    frame_idx = 0
    while frame_idx < max_frame:
        if not cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx):
            raise ValueError(f"Не удалось перейти к кадру {frame_idx}: {video_path}")
        ok, frame = cap.read()
        if not ok or frame is None:
            raise ValueError(f"Не удалось прочитать кадр {frame_idx}: {video_path}")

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
        match_res = checked_match(last_feats, cand["feats"])
        inliers = int(match_res["num_inliers"])

        need_new_node = False
        chosen = cand
        chosen_match = match_res
        segment_id = nodes[-1]["segment"]

        if inliers < min_link:
            # Связь с текущим кандидатом слишком слабая — пробуем откатиться к предыдущему кандидату
            if prev_cand is not None and prev_cand["frame_idx"] > nodes[-1]["frame_idx"]:
                prev_match = checked_match(last_feats, prev_cand["feats"])
                if int(prev_match["num_inliers"]) >= min_link:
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
        elif (inliers <= int(mcfg["target_inliers_new_node"])
              or ts - last_node_time >= float(mcfg["max_keyframe_gap_sec"])
              or (multi and frame_idx + frame_step >= max_frame)):
            need_new_node = True

        if need_new_node:
            nid = len(nodes)
            linked = int(chosen_match["num_inliers"]) >= min_link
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

    if not nodes:
        raise ValueError(f"Видео не дало ни одного пригодного кадра: {video_path}")
    source = {
        "file": video_path.name,
        "camera_resolution": {"width": cam_w, "height": cam_h},
        "fps": round(fps, 3),
        "processed_seconds": round(duration_sec, 3),
        "num_nodes": len(nodes),
    }
    return source, nodes, edges, features_by_id, thumbs_by_id


def build_map(video_path, map_name: str, cfg_path=DEFAULT_CONFIG,
              max_sec: float = 0.0, output_root=MAPS_DIR) -> str:
    """Собирает и сохраняет одну карту из файла или списка файлов."""
    if (not map_name or map_name.startswith(".") or ".." in map_name
            or any(c in map_name for c in "/\\") or not map_name.isprintable()):
        raise ValueError(f"Некорректное имя карты: {map_name!r}")
    if not math.isfinite(max_sec) or max_sec < 0:
        raise ValueError("--max-sec должен быть конечным неотрицательным числом")

    output_root = Path(output_root).resolve()
    if not output_root.is_relative_to(PROJECT_DIR):
        raise ValueError("Папка для карт должна находиться внутри проекта")
    map_dir = output_root / map_name
    if os.path.lexists(map_dir):
        raise FileExistsError(f"Карта уже существует: {map_dir}. Укажите другое имя")

    videos = [video_path] if isinstance(video_path, (str, os.PathLike)) else video_path
    paths = [Path(path).resolve(strict=True) for path in videos]
    if not paths or any(not path.is_file() for path in paths):
        raise ValueError("Нужно указать один или несколько видеофайлов")
    if len(set(paths)) != len(paths):
        raise ValueError("Один и тот же видеофайл указан несколько раз")

    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    engine = VisionEngine(cfg, cpu_threads=MAPPER_THREADS)
    t_start = time.monotonic()
    multi = len(paths) > 1
    sources, nodes, edges = [], [], []
    features_by_id, thumbs_by_id = {}, {}
    next_segment = 0
    for video_id, path in enumerate(paths):
        source, clip_nodes, clip_edges, features, thumbs = read_clip(path, cfg, engine, max_sec, multi)
        source["id"] = video_id
        sources.append(source)
        base = len(nodes)  # Смещение локальных номеров узлов в общей карте.
        for node in clip_nodes:
            node["id"] += base
            node["segment"] += next_segment
            if multi:
                node["video_id"] = video_id
        next_segment = clip_nodes[-1]["segment"] + 1
        for edge in clip_edges:
            edge["from"] += base
            edge["to"] += base
        nodes.extend(clip_nodes)
        edges.extend(clip_edges)
        features_by_id.update({base + k: v for k, v in features.items()})
        thumbs_by_id.update({base + k: v for k, v in thumbs.items()})

    if multi:
        edges = merge_segments(nodes, edges, features_by_id, engine, sources)

    manifest = {
        "format_version": "1.0",
        "map_name": map_name,
        "source_video": paths[0].name if not multi else None,
        "camera_resolution": sources[0]["camera_resolution"],
        "model_input_size": engine.input_size,
        "roi": cfg["roi"],
        "quantized_descriptors": bool(cfg["mapper"]["quantize_desc"]),
        "num_nodes": len(nodes),
        "num_edges": len(edges),
        "build_time_sec": round(time.monotonic() - t_start, 2),
    }
    if multi:
        manifest["sources"] = sources
        manifest["num_bridge_edges"] = sum(edge.get("type") == "bridge" for edge in edges)

    # В maps/ появляется только полностью записанный комплект.
    tmp_root = (PROJECT_DIR / "tmp").resolve()
    if not tmp_root.is_relative_to(PROJECT_DIR):
        raise ValueError("Каталог tmp должен находиться внутри проекта")
    tmp_root.mkdir(exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix="map-build-", dir=tmp_root))
    try:
        save_map(
            map_dir=stage,
            manifest=manifest,
            nodes=nodes,
            edges=edges,
            features_by_id=features_by_id,
            thumbs_by_id=thumbs_by_id,
            quantize=manifest["quantized_descriptors"],
        )
        if not multi:
            link_loop_closures(stage, cfg_path, engine=engine)
            graph = json.loads((stage / "graph.json").read_text(encoding="utf-8"))
            edges = graph["edges"]
        draw_trajectory_preview(nodes, edges, str(stage / "trajectory_preview.png"))
        output_root.mkdir(parents=True, exist_ok=True)
        if os.path.lexists(map_dir):
            raise FileExistsError(f"Карта уже существует: {map_dir}. Укажите другое имя")
        stage.rename(map_dir)
    except Exception:
        print(f"[Картограф] Промежуточные файлы оставлены в {stage}", file=sys.stderr)
        raise
    print(f"[Картограф] Готово. Узлов: {len(nodes)}, связей: {len(edges)}. Карта: {map_dir}")
    return str(map_dir)


def link_loop_closures(
    map_dir: str,
    cfg_path: str,
    min_gap: int = 6,
    min_mutual128: int = 20,
    min_inliers: int = 60,
    max_checks: int = 80,
    *, engine=None,
) -> int:
    """Находит и проверяет через LightGlue+MAGSAC визуальные перемычки между несоседними узлами."""
    manifest, graph, features_by_id = load_map(map_dir)
    if len(manifest.get("sources", [])) > 1:
        raise ValueError("Для карты из нескольких видео выполните повторную сборку исходников")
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
    if engine is None:
        with open(cfg_path, "r", encoding="utf-8") as f:
            engine = VisionEngine(yaml.safe_load(f), cpu_threads=MAPPER_THREADS)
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

    with open(os.path.join(map_dir, "graph.json"), "w", encoding="utf-8") as f:
        json.dump(graph, f, ensure_ascii=False, indent=2)
    with open(os.path.join(map_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    print(f"[Перемычки] Добавлено {len(loop_edges)} перемычек в {map_dir}")
    return len(loop_edges)


def main():
    """Запускает сборку из одного или нескольких видео и сообщает об ошибках."""
    parser = argparse.ArgumentParser(description="Картограф AI_Video_Map: сборка карты из видео.")
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--video", action="append", help="Исходный видеофайл. Повторите для каждого файла")
    inputs.add_argument("--link-existing", help="Достроить перемычки готовой карты из одного видео")
    parser.add_argument("--name", help="Имя новой карты")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="Путь к config.yaml")
    parser.add_argument("--max-sec", type=float, default=0.0, help="Сколько секунд читать из каждого файла (0 = целиком)")
    parser.add_argument("--output-root", type=Path, default=MAPS_DIR, help="Каталог внутри проекта (по умолчанию maps/)")
    args = parser.parse_args()
    if args.video and not args.name:
        parser.error("Укажите --name для новой карты")
    try:
        if args.link_existing:
            link_loop_closures(args.link_existing, args.config)
        else:
            build_map(args.video, args.name, args.config, args.max_sec, args.output_root)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, yaml.YAMLError, cv2.error) as exc:
        print(f"[ОШИБКА] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
