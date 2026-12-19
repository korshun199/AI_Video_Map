#!/usr/bin/env python3
"""Оценить параметры камеры и устойчивость по сохранённой серии мишени."""
import argparse
import json
from pathlib import Path
import sys

import cv2
import numpy as np
import yaml


def calculate(images, target, fixed_k3=False):
    """Выполнить калибровку и оценку чувствительности к исключению кадра."""
    obj = np.zeros((30, 3), np.float32)
    obj[:, :2] = np.mgrid[0:6, 0:5].T.reshape(-1, 2) * [target['colSpacingMeters'], target['rowSpacingMeters']]
    points, names, blur = [], [], []
    for path in images:
        gray = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
        if gray is None or gray.shape != (480, 640):
            raise ValueError(f'нечитаемый кадр или неверный размер: {path}')
        ok, corners = cv2.findChessboardCorners(gray, (6, 5), cv2.CALIB_CB_ADAPTIVE_THRESH | cv2.CALIB_CB_NORMALIZE_IMAGE)
        if not ok:
            raise ValueError(f'не распознаны все углы: {path}')
        cv2.cornerSubPix(gray, corners, (11, 11), (-1, -1),
                         (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_MAX_ITER, 30, .001))
        points.append(corners)
        names.append(path.name)
        blur.append(float(cv2.Laplacian(gray, cv2.CV_64F).var()))
    if len(points) < 10:
        raise ValueError('требуется не менее 10 ракурсов')
    flags = cv2.CALIB_FIX_K3 if fixed_k3 else 0
    rms, matrix, distortion, rotations, translations = cv2.calibrateCamera(
        [obj.copy() for _ in points], points, (640, 480), None, None, flags=flags)
    per_view = []
    for name, corners, rotation, translation, sharpness in zip(names, points, rotations, translations, blur):
        projected, _ = cv2.projectPoints(obj, rotation, translation, matrix, distortion)
        err = projected.reshape(-1, 2) - corners.reshape(-1, 2)
        per_view.append({'file': name, 'rms_px': float(np.sqrt(np.mean(np.sum(err ** 2, axis=1)))),
                         'laplacian_variance': sharpness,
                         'center_px': np.mean(corners.reshape(-1, 2), axis=0).tolist()})
    leave = []
    for i, name in enumerate(names):
        subset = [p for j, p in enumerate(points) if j != i]
        score, m, d, _, _ = cv2.calibrateCamera([obj.copy() for _ in subset], subset, (640, 480), None, None, flags=flags)
        ok, rotation, translation = cv2.solvePnP(obj, points[i], m, d)
        if not ok:
            raise ValueError(f'не удалось оценить положение исключённого кадра: {name}')
        projected, _ = cv2.projectPoints(obj, rotation, translation, m, d)
        residual = projected.reshape(-1, 2) - points[i].reshape(-1, 2)
        leave.append({'excluded': name, 'fit_rms_px': float(score),
                      'heldout_rms_px': float(np.sqrt(np.mean(np.sum(residual ** 2, axis=1)))),
                      'fx': float(m[0, 0]), 'fy': float(m[1, 1]), 'cx': float(m[0, 2]), 'cy': float(m[1, 2]),
                      'distortion': d.ravel().tolist()})
    return {'resolution': [640, 480], 'model': 'OpenCV pinhole, k1 k2 p1 p2; k3=0' if fixed_k3 else 'OpenCV pinhole, k1 k2 p1 p2 k3',
            'rms_px': float(rms), 'camera_matrix': matrix.tolist(), 'distortion': distortion.ravel().tolist(),
            'views': per_view, 'leave_one_out': leave,
            'warning': 'Предварительно: сжатые JPEG кадры; качество и применимость к полёту не подтверждены.'}


def main():
    """Прочитать серию, сохранить отчёт в новый файл и вывести итог."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('images', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--fixed-k3', action='store_true', help='зафиксировать k3=0 для сравнения с Kalibr radtan')
    args = parser.parse_args()
    try:
        config = Path(__file__).with_name('cal_target.yaml')
        target = yaml.safe_load(config.read_text())
        report = calculate(sorted(args.images.glob('frame_*.png')), target, args.fixed_k3)
        with args.output.open('x') as out:
            json.dump(report, out, ensure_ascii=False, indent=2)
            out.write('\n')
        print(f'[Камера] Кадров: {len(report["views"])}; RMS {report["rms_px"]:.3f} пикс.; отчёт: {args.output}')
    except (OSError, ValueError, KeyError, cv2.error, yaml.YAMLError) as error:
        print(f'[Ошибка] {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
