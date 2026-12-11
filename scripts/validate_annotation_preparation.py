"""Read-only real SAM batch smoke; writes only to the explicit output directory."""
import argparse
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
from time import monotonic, sleep
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/'src-python')]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--hdr', required=True, action='append')
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    output = Path(args.output).resolve(); output.mkdir(parents=True, exist_ok=True)
    os.environ['SPECTRUMAGENT_PERMANENT_ROOT'] = str(output/'permanent')
    temporary = output/'temp'; temporary.mkdir(exist_ok=True); tempfile.tempdir = str(temporary)
    import structlog
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))
    from backend.paths import AppPaths
    from backend.identity import EngineIdentity
    from spectrumagent.app import create_app
    from spectrumagent.projects import Projects
    from spectrumagent.annotation.preparation import PrepareStart
    from spectrumagent.annotation.automatic import AutoStart
    from spectrumagent.display.falsecolor import select_feature_bands
    paths = AppPaths(output/'workspace'); paths.create_directories()
    app = create_app(paths, EngineIdentity())
    manager = Projects(paths.database); project = manager.create('Batch SAM smoke'); manager.select(project['id'])
    registry, service = app.state.dataset_registry, app.state.annotation_preparation
    cubes = list(dict.fromkeys(str(registry.import_path(str(Path(p).resolve())).datasets[0].id) for p in args.hdr))
    dataset, _ = registry.readable(cubes[0], raw=False)
    bands = list(select_feature_bands(dataset, dataset.shape, dataset.wavelengths)[:3])
    started = monotonic()
    try:
        receipt = service.start(cubes[0], PrepareStart(request_id=str(uuid4()), cube_ids=cubes, method='sam',
            sam=AutoStart(revision=0, view={'bands': bands})))
        last = None
        while True:
            job = service.read(cubes[0], receipt['job_ref'])
            summary = (job['status'], job['processed_count'], job['ready_count'], job['failed_count'])
            if summary != last: print(json.dumps(summary), flush=True); last = summary
            if job['status'] not in ('queued','running','canceling'): break
            if monotonic()-started > 240:
                service.cancel(cubes[0],receipt['job_ref']); raise RuntimeError('Timed out; cancellation requested')
            sleep(.3)
        job['elapsed_seconds'] = monotonic()-started
        (output/'result.json').write_text(json.dumps(job,ensure_ascii=False,indent=2),encoding='utf8')
        if job['ready_count'] + job.get('empty_count', 0) != len(cubes): raise RuntimeError('Batch did not process all images; inspect result.json')
        from PIL import Image, ImageDraw
        import numpy as np
        from spectrumagent.annotation.raster import decode_rle
        from spectrumagent.annotation.engines.sam import SamView
        sheet = Image.new('RGB',(640,145*((len(cubes)+1)//2)), 'white'); draw = ImageDraw.Draw(sheet)
        for index, row in enumerate(job['items']):
            child = app.state.automatic_annotation._load(row['cube_id'],row['auto_job_ref'])
            rgb = app.state.sam_engine._render(row['cube_id'],SamView(bands=bands))
            for candidate in child['candidates']:
                mask = decode_rle(candidate['rows'],rgb.shape[:2])
                rgb[mask] = (rgb[mask]*.4 + np.array([0,220,140])*.6).astype('uint8')
            x,y=index%2*320,index//2*145;sheet.paste(Image.fromarray(rgb).resize((320,116)),(x,y))
            draw.text((x+4,y+118),f"{row['display_name']}: {row['candidate_count']} regions",fill='black')
        sheet.save(output/'candidates.png')
        assert all(not app.state.annotation_sessions.drafts.get(cube) for cube in cubes)
        # A second identical request must reuse every ready result without inference.
        reused = service.start(cubes[0], PrepareStart(request_id=str(uuid4()),cube_ids=cubes,method='sam',
            sam=AutoStart(revision=0,view={'bands':bands})))
        while True:
            repeat = service.read(cubes[0],reused['job_ref'])
            if repeat['status'] not in ('queued','running','canceling'): break
            sleep(.2)
        assert all(row.get('action') == 'reused' for row in repeat['items'] if row['status'] == 'ready'), repeat
        (output/'reuse.json').write_text(json.dumps(repeat,ensure_ascii=False,indent=2),encoding='utf8')
        print(json.dumps({'ready':job['ready_count'],'candidates':[r['candidate_count'] for r in job['items']],
            'elapsed_seconds':job['elapsed_seconds'],'reused':sum(r.get('action') == 'reused' for r in repeat['items'])},ensure_ascii=False),flush=True)
    finally:
        service.executor.shutdown(wait=True)
        app.state.automatic_annotation.executor.shutdown(wait=True)


if __name__ == '__main__': main()
