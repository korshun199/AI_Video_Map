#!/usr/bin/env python3
"""
Модуль компьютерного зрения для AI_Video_Map.
Отвечает за извлечение ориентиров местности (SuperPoint), маскирование неба и пропеллеров,
сопоставление кадров (LightGlue) и геометрическую фильтрацию (USAC_MAGSAC).
"""

from typing import Dict, Tuple, Optional
import os
from pathlib import Path
import cv2
import numpy as np
import onnxruntime as ort


class VisionEngine:
    """Движок извлечения и сопоставления визуальных ориентиров местности."""

    def __init__(self, cfg: Dict, cpu_threads: Optional[int] = None):
        """Инициализирует ONNX-сессии SuperPoint и LightGlue и параметры ROI."""
        self.cfg = cfg
        models_cfg = cfg["models"]
        self.input_size = int(models_cfg.get("model_input_size", 1024))
        self.top_k = int(models_cfg.get("top_k_keypoints", 1024))

        # Относительные пути берём от проекта независимо от каталога запуска.
        project_dir = Path(__file__).resolve().parent
        sp_path = str(project_dir / models_cfg["superpoint_1024"])
        lg_path = str(project_dir / models_cfg["lightglue_1024"])
        if not os.path.isfile(sp_path):
            raise FileNotFoundError(f"Не найдена модель SuperPoint: {sp_path}")
        if not os.path.isfile(lg_path):
            raise FileNotFoundError(f"Не найдена модель LightGlue: {lg_path}")

        # На ноутбуке и ARM CPU используем CPUExecutionProvider
        providers = ["CPUExecutionProvider"]
        options = ort.SessionOptions()
        if cpu_threads is not None:
            options.intra_op_num_threads = cpu_threads
            options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self.sp_session = ort.InferenceSession(sp_path, sess_options=options, providers=providers)
        self.lg_session = ort.InferenceSession(lg_path, sess_options=options, providers=providers)

        self.roi_cfg = cfg["roi"]
        self.magsac_cfg = cfg["magsac"]

    def compute_blur_score(self, frame: np.ndarray) -> float:
        """Вычисляет резкость кадра только по центральной области местности (без неба и краёв)."""
        if frame is None or frame.size == 0:
            return 0.0
        h, w = frame.shape[:2]
        y0 = int(h * float(self.roi_cfg["top_crop"]))
        y1 = int(h * (1.0 - float(self.roi_cfg["bottom_crop"])))
        x0 = int(w * float(self.roi_cfg["left_crop"]))
        x1 = int(w * (1.0 - float(self.roi_cfg["right_crop"])))

        roi_crop = frame[y0:y1, x0:x1]
        if roi_crop.size == 0:
            return 0.0
        gray = cv2.cvtColor(roi_crop, cv2.COLOR_BGR2GRAY)
        return float(cv2.Laplacian(gray, cv2.CV_64F).var())

    def _apply_roi_mask_to_scores(self, scores: np.ndarray) -> np.ndarray:
        """Обнуляет (ставит -1.0) отклик SuperPoint вне зоны местности (небо и пропеллеры)."""
        masked = scores.copy()
        _, h_s, w_s = masked.shape
        y_top = int(h_s * float(self.roi_cfg["top_crop"]))
        y_bot = int(h_s * (1.0 - float(self.roi_cfg["bottom_crop"])))
        x_left = int(w_s * float(self.roi_cfg["left_crop"]))
        x_right = int(w_s * (1.0 - float(self.roi_cfg["right_crop"])))

        if y_top > 0:
            masked[:, :y_top, :] = -1.0
        if y_bot < h_s:
            masked[:, y_bot:, :] = -1.0
        if x_left > 0:
            masked[:, :, :x_left] = -1.0
        if x_right < w_s:
            masked[:, :, x_right:] = -1.0
        return masked

    @staticmethod
    def _extract_kpts_desc(scores: np.ndarray, desc_map: np.ndarray, top_k: int, s: int = 8) -> Tuple[np.ndarray, np.ndarray]:
        """Извлекает top_k ключевых точек и нормированных дескрипторов из тензоров SuperPoint."""
        flat = scores[0].reshape(-1)
        indices = np.argsort(flat)[-top_k:][::-1]
        _, w_s = scores[0].shape
        y = indices // w_s
        x = indices % w_s
        kpts = np.stack([x, y], axis=-1).astype(np.float32)

        _, _, h_d, w_d = desc_map.shape
        gx = (kpts[:, 0] - s / 2 + 0.5) / (w_d * s - s / 2 - 0.5) * 2 - 1
        gy = (kpts[:, 1] - s / 2 + 0.5) / (h_d * s - s / 2 - 0.5) * 2 - 1
        ix = np.clip((gx + 1) * 0.5 * (w_d - 1), 0, w_d - 1)
        iy = np.clip((gy + 1) * 0.5 * (h_d - 1), 0, h_d - 1)

        x0 = np.floor(ix).astype(int)
        x1 = np.clip(x0 + 1, 0, w_d - 1)
        y0 = np.floor(iy).astype(int)
        y1 = np.clip(y0 + 1, 0, h_d - 1)

        wa = (x1 - ix) * (y1 - iy)
        wb = (x1 - ix) * (iy - y0)
        wc = (ix - x0) * (y1 - iy)
        wd = (ix - x0) * (iy - y0)

        dc = desc_map[0]
        sampled = dc[:, y0, x0] * wa + dc[:, y1, x0] * wb + dc[:, y0, x1] * wc + dc[:, y1, x1] * wd
        norm = np.linalg.norm(sampled, axis=0, keepdims=True) + 1e-8
        desc = (sampled / norm).T.astype(np.float32)
        return kpts, desc

    def extract_features(self, frame: np.ndarray) -> Dict[str, np.ndarray]:
        """Извлекает ориентиры местности с фильтрацией неба и пропеллеров."""
        if frame is None or frame.size == 0:
            raise ValueError("Передан пустой кадр для извлечения признаков")

        orig_h, orig_w = frame.shape[:2]
        resized = cv2.resize(frame, (self.input_size, self.input_size), interpolation=cv2.INTER_LINEAR)
        gray = cv2.cvtColor(resized, cv2.COLOR_BGR2GRAY)
        tensor = (gray.astype(np.float32) / 255.0)[np.newaxis, np.newaxis, ...]

        scores, desc_map = self.sp_session.run(None, {"image": tensor})
        # Маскируем небо и пропеллеры до отбора top_k, чтобы все 1024 ориентира были на местности
        masked_scores = self._apply_roi_mask_to_scores(scores)
        kpts_model, desc_f32 = self._extract_kpts_desc(masked_scores, desc_map, top_k=self.top_k)

        # Пересчитываем координаты в исходное разрешение камеры
        scale_x = float(orig_w) / float(self.input_size)
        scale_y = float(orig_h) / float(self.input_size)
        kpts_px = kpts_model.copy()
        kpts_px[:, 0] *= scale_x
        kpts_px[:, 1] *= scale_y

        return {
            "kpts_model": kpts_model.astype(np.float32),
            "kpts_px": kpts_px.astype(np.float32),
            "desc": desc_f32.astype(np.float32),
        }

    def _norm_kpts(self, kpts_model: np.ndarray) -> np.ndarray:
        """Нормирует координаты в [-1, 1] для входа LightGlue."""
        s = np.array([self.input_size, self.input_size], dtype=np.float32)
        return (kpts_model - s / 2.0) / (s.max() / 2.0)

    def match_features(
        self,
        kpts0_model: np.ndarray,
        desc0: np.ndarray,
        kpts1_model: np.ndarray,
        desc1: np.ndarray,
    ) -> Dict[str, object]:
        """Сопоставляет два набора ориентиров через LightGlue и фильтрует выбросы MAGSAC."""
        if len(kpts0_model) < 8 or len(kpts1_model) < 8:
            return {"num_raw": 0, "num_inliers": 0, "inliers0": np.empty((0, 2)), "inliers1": np.empty((0, 2)), "dx": 0.0, "dy": 0.0, "d_yaw_deg": 0.0, "scale": 1.0}

        nk0 = self._norm_kpts(kpts0_model)[np.newaxis, ...]
        nk1 = self._norm_kpts(kpts1_model)[np.newaxis, ...]
        d0 = desc0.astype(np.float32)[np.newaxis, ...]
        d1 = desc1.astype(np.float32)[np.newaxis, ...]

        out = self.lg_session.run(None, {"kpts0": nk0, "kpts1": nk1, "desc0": d0, "desc1": d1})
        matches0 = out[0][0]
        valid = matches0 > -1
        idx0 = np.where(valid)[0]
        idx1 = matches0[valid]

        pts0 = kpts0_model[idx0]
        pts1 = kpts1_model[idx1]
        num_raw = int(len(pts0))
        if num_raw < 8:
            return {"num_raw": num_raw, "num_inliers": 0, "inliers0": np.empty((0, 2)), "inliers1": np.empty((0, 2)), "dx": 0.0, "dy": 0.0, "d_yaw_deg": 0.0, "scale": 1.0}

        try:
            _, mask = cv2.findFundamentalMat(
                pts0,
                pts1,
                cv2.USAC_MAGSAC,
                float(self.magsac_cfg["reproj_threshold"]),
                float(self.magsac_cfg["confidence"]),
                int(self.magsac_cfg["max_iters"]),
            )
        except cv2.error:
            mask = None
        if mask is None:
            return {"num_raw": num_raw, "num_inliers": 0, "inliers0": np.empty((0, 2)), "inliers1": np.empty((0, 2)), "dx": 0.0, "dy": 0.0, "d_yaw_deg": 0.0, "scale": 1.0}

        m = mask.ravel() == 1
        inliers0 = pts0[m]
        inliers1 = pts1[m]
        num_inliers = int(len(inliers0))

        dx, dy, d_yaw_deg, scale = 0.0, 0.0, 0.0, 1.0
        if num_inliers >= 4:
            # Оцениваем относительный сдвиг, поворот и масштаб между кадрами
            try:
                affine, _ = cv2.estimateAffinePartial2D(inliers0, inliers1, method=cv2.RANSAC)
            except cv2.error:
                affine = None
            if affine is not None:
                dx = float(affine[0, 2])
                dy = float(affine[1, 2])
                scale = float(np.hypot(affine[0, 0], affine[1, 0]))
                d_yaw_deg = float(np.degrees(np.arctan2(affine[1, 0], affine[0, 0])))

        return {
            "num_raw": num_raw,
            "num_inliers": num_inliers,
            "inliers0": inliers0,
            "inliers1": inliers1,
            "dx": dx,
            "dy": dy,
            "d_yaw_deg": d_yaw_deg,
            "scale": scale,
        }
