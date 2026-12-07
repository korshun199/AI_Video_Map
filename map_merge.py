"""Офлайн-сопоставление фрагментов визуальной карты в общих условных координатах."""

from collections import Counter, defaultdict, deque
from itertools import combinations
import math

import cv2
import numpy as np


def fit_link(match, min_inliers, model_size):
    """Проверяет, что совпадения поддерживают единый 2D-сдвиг, поворот и масштаб."""
    if match["num_inliers"] < min_inliers:
        return None
    src, dst = match["inliers0"], match["inliers1"]
    affine, mask = cv2.estimateAffinePartial2D(
        src, dst, method=cv2.RANSAC, ransacReprojThreshold=5.0,
    )
    if affine is None or mask is None or not np.isfinite(affine).all():
        return None
    keep = mask.ravel().astype(bool)
    count = int(keep.sum())
    scale = float(np.hypot(*affine[0, :2]))
    if count < max(min_inliers, match["num_inliers"] * 0.45) or not 0.5 <= scale <= 2.0:
        return None
    # Совпадения из одного угла кадра плохо определяют положение остальной сцены.
    for points in (src[keep], dst[keep]):
        lo, hi = np.percentile(points, (10, 90), axis=0)
        if np.any(hi - lo < model_size * 0.10):
            return None
    return {
        "inliers": count,
        "dx": float(affine[0, 2]),
        "dy": float(affine[1, 2]),
        "d_yaw_deg": math.degrees(math.atan2(affine[1, 0], affine[0, 0])),
        "scale": scale,
    }


def _candidate_pairs(query_ids, index_ids, descriptors, index):
    """Голосами похожих дескрипторов отбирает пары узлов для точной проверки."""
    # Индекс содержит первые 128 наиболее сильных дескрипторов каждого узла.
    per_node = len(descriptors[index_ids[0]])
    candidates = []
    for query_id in query_ids:
        neighbors, distances = index.knnSearch(descriptors[query_id], 4, params={"checks": 48})
        # Один дескриптор даёт узлу не больше одного голоса. Для единичных
        # векторов квадрат расстояния 0.56 соответствует косинусу 0.72.
        votes = Counter()
        for hits, scores in zip(neighbors, distances):
            votes.update({int(hit) // per_node for hit, score in zip(hits, scores)
                          if hit >= 0 and score <= 0.56})
        for slot, score in votes.most_common(3):
            if score >= 12:
                candidates.append((score, query_id, index_ids[slot]))
    candidates.sort(reverse=True)
    # Распределяем попытки между разными участками, а не только соседними кадрами.
    buckets = set()
    for _, u, v in candidates:
        bucket = (u // 2, v // 2)
        if bucket not in buckets:
            buckets.add(bucket)
            yield u, v
        if len(buckets) >= 12:
            break


def _edge_matrix(edge):
    """Восстанавливает матрицу преобразования координат кадра from в кадр to."""
    angle = math.radians(edge["d_yaw_deg"])
    a = edge["scale"] * math.cos(angle)
    b = edge["scale"] * math.sin(angle)
    return np.array([[a, -b, edge["dx"]], [b, a, edge["dy"]], [0, 0, 1]])


def _place_nodes(nodes, edges, model_size, sources):
    """Размещает узлы по подтверждённым связям или сообщает о несвязанных группах."""
    # Последовательные связи задают форму каждого фрагмента. Между фрагментами
    # сначала используем связи с наибольшим числом геометрически верных точек.
    parent = list(range(len(nodes)))
    adjacency = defaultdict(list)

    def root(nid):
        """Находит представителя группы узлов и сокращает путь к нему."""
        while parent[nid] != nid:
            parent[nid] = parent[parent[nid]]
            nid = parent[nid]
        return nid

    for edge in sorted(edges, key=lambda e: (e.get("type") == "bridge", -e["inliers"])):
        u, v = edge["from"], edge["to"]
        a, b = root(u), root(v)
        if a == b:
            continue
        parent[b] = a
        transform = _edge_matrix(edge)
        adjacency[u].append((v, np.linalg.inv(transform)))
        adjacency[v].append((u, transform))

    groups = defaultdict(list)
    for node in nodes:
        groups[root(node["id"])].append(node)
    if len(groups) != 1:
        details = []
        for group in groups.values():
            ranges = defaultdict(list)
            for node in group:
                ranges[(node["video_id"], node["segment"])].append(node["timestamp_sec"])
            details.append(", ".join(
                f'{sources[video]["file"]} (№{video + 1}, фрагмент {segment}, '
                f'{min(times):.2f}–{max(times):.2f} с)'
                for (video, segment), times in ranges.items()
            ))
        raise ValueError(f"Остались несвязанные группы ({len(groups)}). "
                         "Подтверждённое перекрытие между ними не найдено:\n  "
                         + "\n  ".join(details))

    # Начало условных координат — центр первого кадра карты.
    center = model_size / 2
    pixel = 0.01
    matrices = {0: np.array([[pixel, 0, -center * pixel],
                             [0, pixel, -center * pixel], [0, 0, 1]])}
    pending = deque([0])
    while pending:
        u = pending.popleft()
        for v, transform in adjacency[u]:
            if v not in matrices:
                matrices[v] = matrices[u] @ transform
                pending.append(v)

    frame_center = np.array([center, center, 1.0])
    for node in nodes:
        world = matrices[node["id"]]
        if not np.isfinite(world).all():
            raise ValueError("Невозможно рассчитать общие координаты карты")
        x, y, _ = world @ frame_center
        yaw = math.degrees(math.atan2(world[1, 0], world[0, 0])) % 360.0
        node["pose"] = {"x": round(float(x), 3), "y": round(float(y), 3),
                        "yaw_deg": round(yaw, 2) % 360.0}

    # Дополнительная перемычка должна согласовываться с размещением кадров.
    # Проверяем не только центр, но и направление и масштаб по разнесённым точкам.
    probes = np.array([[center, model_size * 0.75, center],
                       [center, center, model_size * 0.75], [1, 1, 1]])
    consistent = []
    for edge in edges:
        u, v = edge["from"], edge["to"]
        a, b = matrices[u], matrices[v]
        error = np.linalg.norm((a @ probes - b @ _edge_matrix(edge) @ probes)[:2], axis=0)
        limit = model_size * 0.10 * float(np.hypot(*a[0, :2]))
        if edge.get("type") != "bridge" or error.max() <= limit:
            consistent.append(edge)
    return consistent


def merge_segments(nodes, edges, features, engine, sources):
    """Находит и проверяет перекрытия между фрагментами всех входных записей."""
    segments = defaultdict(list)
    for node in nodes:
        segments[node["segment"]].append(node["id"])
    if len(segments) < 2:
        return _place_nodes(nodes, edges, engine.input_size, sources)

    # Индексируем фрагменты по очереди, чтобы не держать все индексы в памяти.
    short_desc = {
        nid: np.ascontiguousarray(feat["desc"][:128], dtype=np.float32)
        for nid, feat in features.items()
    }
    ranked = sorted(segments.values(), key=len, reverse=True)
    bridges = []
    for i, index_ids in enumerate(ranked[:-1]):
        bank = np.concatenate([short_desc[nid] for nid in index_ids])
        index = cv2.flann_Index(bank, {"algorithm": 1, "trees": 4})
        for query_ids in ranked[i + 1:]:
            for u, v in _candidate_pairs(query_ids, index_ids, short_desc, index):
                a, b = features[u], features[v]
                matched = engine.match_features(a["kpts_model"], a["desc"],
                                                b["kpts_model"], b["desc"])
                link = fit_link(matched, min_inliers=60, model_size=engine.input_size)
                if link is not None:
                    bridges.append({"from": u, "to": v, "type": "bridge", **link})
        index.release()
    placed = _place_nodes(nodes, edges + bridges, engine.input_size, sources)
    print(f"[Объединение] Принято перемычек: {len(placed) - len(edges)} из {len(bridges)}")
    return placed
