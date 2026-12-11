"""Read-only real SAM L2 smoke run; all state/artifacts live under --output."""
import argparse
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
from time import monotonic, sleep

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/'src-python')]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--hdr', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    output = Path(args.output).resolve(); output.mkdir(parents=True, exist_ok=True)
    os.environ['SPECTRUMAGENT_PERMANENT_ROOT'] = str(output/'permanent')
    temporary = output/'temp'; temporary.mkdir(exist_ok=True); tempfile.tempdir = str(temporary)
    import structlog
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))
    import numpy as np
    from PIL import Image
    from backend.paths import AppPaths
    from backend.identity import EngineIdentity
    from spectrumagent.app import create_app
    from spectrumagent.projects import Projects
    from spectrumagent.display.falsecolor import select_feature_bands
    from spectrumagent.annotation.automatic import AutoStart
    from spectrumagent.annotation.raster import decode_rle
    paths = AppPaths(output/'workspace'); paths.create_directories()
    app = create_app(paths, EngineIdentity())
    projects = Projects(paths.database); project = projects.create('L2 smoke'); projects.select(project['id'])
    registry, service = app.state.dataset_registry, app.state.automatic_annotation
    cube = str(registry.import_path(str(Path(args.hdr).resolve())).datasets[0].id)
    dataset, _ = registry.readable(cube, raw=False)
    bands = list(select_feature_bands(dataset, dataset.shape, dataset.wavelengths)[:3])
    request = AutoStart(revision=0, view={'bands': bands})
    started = monotonic(); result = service.start(cube, request)
    while True:
        job = service.read(cube, result['job_ref'])
        if job['status'] not in ('queued', 'running', 'canceling'):
            break
        if monotonic()-started > 240:
            service.cancel(cube, result['job_ref'])
            raise RuntimeError('Timed out; cancellation requested')
        sleep(.5)
    service.executor.shutdown(wait=True)
    job['elapsed_seconds'] = monotonic()-started
    (output/'result.json').write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding='utf-8')
    if job['status'] != 'ready':
        raise RuntimeError(json.dumps(job['error'], ensure_ascii=False))
    internal = service._load(cube, result['job_ref'])
    rgb = service.sam._render(cube, request.view)
    overlay = rgb.copy()
    union = np.zeros(rgb.shape[:2], bool)
    colors = np.array([[0,220,180], [255,180,40], [120,160,255], [255,100,160]])
    for index, candidate in enumerate(internal['candidates']):
        mask = decode_rle(candidate['rows'], rgb.shape[:2]); union |= mask
        overlay[mask] = np.rint(rgb[mask]*.5 + colors[index % len(colors)]*.5).astype(np.uint8)
    Image.fromarray(overlay).save(output/'candidates.png')
    print(json.dumps({'status': job['status'], 'candidates': len(job['candidates']), 'pixels': int(union.sum()),
                      'elapsed_seconds': job['elapsed_seconds'], 'output': str(output)}, ensure_ascii=False))


if __name__ == '__main__':
    main()
