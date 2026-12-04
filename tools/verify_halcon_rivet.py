"""Offline comparison of numpy input against HALCON ReadImage; no hardware I/O."""
import argparse
import json
import math
import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.vision.algorithms import halcon_rivet as matcher


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('images', type=Path, nargs='+')
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()
    report = []
    try:
        for path in args.images:
            pixels = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_UNCHANGED)
            if pixels is None:
                raise ValueError(f'Cannot decode {path}')
            gray = pixels if pixels.ndim == 2 else cv2.cvtColor(pixels, cv2.COLOR_BGR2GRAY)
            hits = matcher.detect_image(gray)
            api = matcher._halcon
            image = api.HImage()
            try:
                image.ReadImage(str(path.resolve()))
                reference = api.find_aniso_shape_model(
                    image, matcher._model, 0., math.radians(360),
                    .9, 1.1, .9, 1.1, .8, 0, .5, 'least_squares', [4, 1], .75)
            finally:
                image.Dispose()
            actual = [[hit[key] for hit in hits] for key in
                      ('v', 'u', 'angle', 'scale_row', 'scale_column', 'score')]
            equal = all(np.array_equal(a, b) for a, b in zip(actual, reference))
            report.append(dict(image=str(path), count=len(hits), exact_equal=equal, matches=hits))
            print(f'{path}: {len(hits)} matches; exact_equal={equal}')
            if not equal:
                raise AssertionError(f'HALCON ReadImage comparison differs: {path}')
        if args.report:
            args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    finally:
        matcher.close()


if __name__ == '__main__':
    main()
