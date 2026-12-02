"""Read-only ENVI SAM smoke check; all outputs go to an isolated directory.

Example: .venv/Scripts/python scripts/validate_sam.py --hdr sample.hdr
  --point 80 300 --output .temp/sam-validation
Coordinates are ROW COLUMN. Inspect the overlay; this is not an accuracy metric.
"""
import argparse
import json
from pathlib import Path
import sys
import tempfile
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/'src-python')]
import numpy as np
from PIL import Image
from backend.paths import AppPaths
from backend.identity import EngineIdentity
from spectrumagent.app import create_app
from spectrumagent.display.falsecolor import select_feature_bands
from spectrumagent.annotation.engines.sam import SamView, SamPrompt, PredictRequest, unpacked
from spectrumagent.annotation.raster import decode_rle


def main():
    import logging
    import structlog
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--hdr', required=True)
    parser.add_argument('--point', type=int, nargs=2, metavar=('ROW','COLUMN'))
    parser.add_argument('--bands', type=int, nargs=3)
    parser.add_argument('--output', required=True)
    parser.add_argument('--preview-only', action='store_true')
    args = parser.parse_args()
    output = Path(args.output).resolve(); output.mkdir(parents=True, exist_ok=True)
    temp = output/'temp'; temp.mkdir(exist_ok=True); tempfile.tempdir = str(temp)
    app = create_app(AppPaths(output/'workspace'), EngineIdentity()) if (output/'workspace'/'db').exists() else None
    if app is None:
        paths = AppPaths(output/'workspace'); paths.create_directories()
        app = create_app(paths, EngineIdentity())
    registry, sam = app.state.dataset_registry, app.state.sam_engine
    cube = str(registry.import_path(str(Path(args.hdr).resolve())).datasets[0].id)
    ds, _ = registry.readable(cube, raw=False)
    bands = args.bands or list(select_feature_bands(ds, ds.shape, ds.wavelengths)[:3])
    view = SamView(bands=bands)
    rgb = sam._render(cube, view)
    Image.fromarray(rgb).save(output/'pseudocolor.png')
    summary = {'cube_id': cube, 'shape': list(ds.shape), 'bands': bands}
    if not args.preview_only:
        if args.point is None:
            parser.error('--point ROW COLUMN is required for inference; inspect --preview-only first')
        prepared = sam.prepare(cube, view)
        prompt = SamPrompt(points=[args.point], point_labels=[1])
        revision = app.state.annotation_sessions._state(cube).revision
        results = []
        for _ in range(2):
            started = perf_counter()
            result = sam.predict(cube, PredictRequest(view_ref=prepared['view_ref'], revision=revision, prompt=prompt))
            results.append({'elapsed_seconds': perf_counter()-started, **result})
        candidates = sam.pending(cube, revision)
        for i, candidate in enumerate(candidates, 1):
            payload = unpacked(sam.candidate(cube, candidate['candidate_ref'])[2])
            mask = decode_rle(payload['rows'], rgb.shape[:2])
            Image.fromarray(mask.astype('uint8')*255).save(output/f'mask-{i}.png')
            overlay = rgb.copy()
            overlay[mask] = np.rint(rgb[mask]*.55 + np.array([0,255,190])*.45).astype('uint8')
            from PIL import ImageDraw
            image = Image.fromarray(overlay); draw = ImageDraw.Draw(image)
            row, col = args.point
            draw.ellipse((col-3,row-3,col+3,row+3), fill='red')
            image.save(output/f'overlay-{i}.png')
        summary.update(preparation=prepared, predictions=results, model=sam.status(),
            candidates=[{k: v for k, v in candidate.items() if k != 'overlay'} for candidate in candidates])
    (output/'result.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == '__main__':
    main()
