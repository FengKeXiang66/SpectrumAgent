"""Repeatable synthetic benchmarks for desktop data paths, including old checkouts."""
import argparse
from hashlib import sha256
import json
import logging
from pathlib import Path
from statistics import median
import sys
from time import perf_counter
import tracemalloc

import numpy as np
from spectral.io import envi
import structlog

ROOT = Path(__file__).resolve().parents[1]


def measure(operation, *, memory=False, repeats=3):
    times = []
    for _ in range(repeats):
        started = perf_counter()
        result = operation()
        times.append(round((perf_counter() - started) * 1000, 2))
    report = {'ms': times, 'median_ms': median(times)}
    if memory:
        tracemalloc.start()
        try:
            operation()
            report['traced_peak_mib'] = round(tracemalloc.get_traced_memory()[1] / 2**20, 2)
        finally:
            tracemalloc.stop()
    return report, result


def measure_mean(folder, shape):
    from spectrumagent.api.datasets import make_router
    from spectrumagent.api.schemas import RegionRequest
    from spectrumagent.data import MemmapAccess, SpectrumDataSet

    cube = np.memmap(folder / 'cube.dat', mode='w+', shape=shape, dtype=np.uint16)
    rng = np.random.default_rng(129)
    expected = np.zeros(shape[2], dtype=np.uint64)
    for line in cube:
        line[:] = rng.integers(0, 65536, line.shape, dtype=np.uint16)
        expected += line.sum(axis=0, dtype=np.uint64)
    data = SpectrumDataSet(name='sample', shape=shape, dtype='uint16', interleave='bip', wavelengths=[],
                           data_path='', header_path='').bind(MemmapAccess(lambda: cube), scale_factor=65535.)

    class Reader:
        def readable(self, identifier, raw):
            assert raw is False
            return data, raw

    handler = next(route.endpoint for route in make_router(Reader()).routes if route.name == 'spectra_mean')
    region = RegionRequest(l1=shape[0], s1=shape[1])
    timing, result = measure(lambda: handler('00000000-0000-4000-8000-000000000001', region), memory=True)
    np.testing.assert_allclose(result.mean, expected / (shape[0] * shape[1]) / 65535., rtol=1e-12)
    return dict(timing, shape=shape, sha256=sha256(np.asarray(result.mean).tobytes()).hexdigest())


def measure_csv(folder):
    from spectrumagent.csv_store.probe import probe_csv_file

    path = folder / 'scale.csv'
    with path.open('w', encoding='utf-8-sig', newline='') as stream:
        stream.write('sample_id,label,' + ','.join(f'band_{i}' for i in range(96)) + '\r\n')
        for r in range(20000):
            values = ','.join(f'{(r*7+i*9)%2000/2048:.5f}' for i in range(96))
            stream.write(f'{r},class{r%12},{values}\r\n')
    timing, result = measure(lambda: probe_csv_file(path), memory=True)
    assert result['row_count'] == 20000 and result['column_count'] == 98
    return dict(timing, bytes=path.stat().st_size, sha256=sha256(json.dumps(result).encode()).hexdigest())


def measure_catalog(folder, count):
    from backend.paths import AppPaths
    from spectrumagent.agent.session_migrations import initialize
    from spectrumagent.api.registry import DatasetRegistry, display_names
    from spectrumagent.projects import Projects

    paths = AppPaths(folder / 'app')
    paths.create_directories()
    registry = DatasetRegistry(paths.database)
    initialize(paths.database)
    Projects(paths.database).create('Benchmark')
    source = folder / 'images'
    source.mkdir()
    for i in range(count):
        envi.save_image(str(source / f'{i:04d}.hdr'), np.zeros((2, 2, 128), np.uint16),
                        ext='.dat', metadata={'wavelength': list(range(400, 528))})
    first = registry.import_path(str(source)).datasets[0]
    compact = hasattr(registry, 'open_record')

    def opening():
        if compact:
            return registry.open_record(first.id)
        # The previous desktop opened all catalog pages before requesting details.
        rows = [row for offset in range(0, count, 100) for row in registry.catalog(offset=offset)['datasets']]
        assert rows[0]['available'] and len(rows) == count
        return registry.record(first.id)

    def register_again():
        options = {'result': 'receipt'} if compact else {}
        return registry.import_path(str(source / '0000.hdr'), **options).model_dump_json().encode()

    opened, detail = measure(opening)
    assert detail.id == first.id and detail.display_name == first.display_name
    repeated, response = measure(register_again, repeats=5)
    assert json.loads(response)['datasets'][0]['existing']
    names, labels = measure(lambda: display_names((i, 'same.hdr', False) for i in range(3000)))
    assert len(set(labels.values())) == 3000
    return dict(count=count, compact=compact, open=opened, reimport=repeated, response_bytes=len(response),
                duplicate_names=names)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path, help='new directory for isolated inputs and results')
    parser.add_argument('--source', type=Path, default=ROOT / 'src-python', help='directory containing spectrumagent')
    parser.add_argument('--stress', action='store_true', help='also read a 1000 x 1000 x 200 cube')
    args = parser.parse_args()
    sys.path[:0] = [str(args.source.resolve()), str(ROOT)]
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.ERROR))
    folder = args.output.resolve()
    folder.mkdir(parents=True, exist_ok=False)
    results = dict(mean=measure_mean(folder, (512, 512, 128)), csv=measure_csv(folder), catalog=measure_catalog(folder, 300))
    if args.stress:
        large = folder / 'large'
        large.mkdir()
        results['stress'] = measure_mean(large, (1000, 1000, 200))
    report = json.dumps(results, indent=2)
    (folder / 'results.json').write_text(report + '\n', encoding='utf-8')
    print(report)
