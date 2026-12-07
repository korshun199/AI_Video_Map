#!/usr/bin/env python3
"""
Модуль чтения и записи образа карты местности AI_Video_Map.
Формат пакета карты (maps/<имя>/):
  - manifest.json : метаданные карты, параметры камеры и ROI
  - graph.json    : узлы маршрута (ключевые кадры) и пространственные связи между ними
  - features.npz  : предрассчитанные ключевые точки и квантованные (int8) дескрипторы
  - thumbs/       : уменьшенные превью узлов для визуализации на земле
"""

import json
import os
from typing import Dict, List, Tuple
import cv2
import numpy as np


def quantize_descriptors(desc_f32: np.ndarray) -> np.ndarray:
    """Квантует нормированные float32-дескрипторы в компактный формат int8."""
    clipped = np.clip(desc_f32 * 127.0, -127.0, 127.0)
    return np.round(clipped).astype(np.int8)


def dequantize_descriptors(desc_i8: np.ndarray) -> np.ndarray:
    """Восстанавливает float32-дескрипторы из формата int8."""
    return desc_i8.astype(np.float32) / 127.0


def save_map(
    map_dir: str,
    manifest: Dict,
    nodes: List[Dict],
    edges: List[Dict],
    features_by_id: Dict[int, Dict[str, np.ndarray]],
    thumbs_by_id: Dict[int, np.ndarray],
    quantize: bool = True,
) -> None:
    """Сохраняет собранную карту местности на диск."""
    os.makedirs(map_dir, exist_ok=True)
    thumbs_dir = os.path.join(map_dir, "thumbs")
    os.makedirs(thumbs_dir, exist_ok=True)

    # Сохраняем манифест
    manifest_path = os.path.join(map_dir, "manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    # Сохраняем граф узлов и связей
    graph_path = os.path.join(map_dir, "graph.json")
    with open(graph_path, "w", encoding="utf-8") as f:
        json.dump({"nodes": nodes, "edges": edges}, f, ensure_ascii=False, indent=2)

    # Упаковываем признаки всех узлов в сжатый NPZ
    npz_payload = {}
    for node_id, feat in features_by_id.items():
        npz_payload[f"kpts_model_{node_id}"] = feat["kpts_model"].astype(np.float16)
        npz_payload[f"kpts_px_{node_id}"] = feat["kpts_px"].astype(np.float16)
        if quantize:
            npz_payload[f"desc_q_{node_id}"] = quantize_descriptors(feat["desc"])
        else:
            npz_payload[f"desc_f_{node_id}"] = feat["desc"].astype(np.float16)

    np.savez_compressed(os.path.join(map_dir, "features.npz"), **npz_payload)

    # Сохраняем превью-картинки узлов
    for node_id, thumb in thumbs_by_id.items():
        thumb_path = os.path.join(thumbs_dir, f"node_{node_id:04d}.jpg")
        if not cv2.imwrite(thumb_path, thumb, [int(cv2.IMWRITE_JPEG_QUALITY), 85]):
            raise OSError(f"Не удалось сохранить превью узла: {thumb_path}")


def load_map(map_dir: str) -> Tuple[Dict, Dict, Dict[int, Dict[str, np.ndarray]]]:
    """Загружает образ карты местности с диска и восстанавливает дескрипторы."""
    manifest_path = os.path.join(map_dir, "manifest.json")
    graph_path = os.path.join(map_dir, "graph.json")
    features_path = os.path.join(map_dir, "features.npz")

    if not (os.path.isfile(manifest_path) and os.path.isfile(graph_path) and os.path.isfile(features_path)):
        raise FileNotFoundError(f"Неполный пакет карты в каталоге: {map_dir}")

    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    with open(graph_path, "r", encoding="utf-8") as f:
        graph = json.load(f)

    raw_npz = np.load(features_path)
    features_by_id: Dict[int, Dict[str, np.ndarray]] = {}
    for node in graph["nodes"]:
        nid = int(node["id"])
        kpts_model = raw_npz[f"kpts_model_{nid}"].astype(np.float32)
        kpts_px = raw_npz[f"kpts_px_{nid}"].astype(np.float32)
        if f"desc_q_{nid}" in raw_npz:
            desc = dequantize_descriptors(raw_npz[f"desc_q_{nid}"])
        else:
            desc = raw_npz[f"desc_f_{nid}"].astype(np.float32)
        features_by_id[nid] = {
            "kpts_model": kpts_model,
            "kpts_px": kpts_px,
            "desc": desc,
        }

    return manifest, graph, features_by_id
