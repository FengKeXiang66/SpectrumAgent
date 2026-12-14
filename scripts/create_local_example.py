"""Generate reproducible ENVI pairs, ROI references and matching mean spectra."""
import argparse
import csv
import json
from pathlib import Path

import numpy as np
from spectral.io import envi


def create_example(root: Path):
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=False)
    images, labels = root/'images', root/'roi'
    images.mkdir()
    labels.mkdir()
    rng = np.random.default_rng(17)
    waves = np.linspace(450, 850, 41)
    with (root/'spectra.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['sample_id', 'class', *(str(int(w)) for w in waves)])
        for i in range(4):
            stem = f'sample_{i+1:02d}'
            folder = images/stem
            folder.mkdir()
            header = folder/f'{stem}.hdr'
            x = rng.uniform(.1, .3, (8, 8, len(waves)))
            x[:, :, i*8:i*8+5] += .25
            x[:4, :, :len(waves)//2] += .4
            x[4:, :, len(waves)//2:] += .4
            x = x.astype(np.float32)
            envi.save_image(str(header), x,
                            metadata={'wavelength': waves.tolist(), 'wavelength units': 'Nanometers'}, ext='.img')
            shapes = []
            for row, name in [(0, '材料A'), (4, '材料B')]:
                shapes.append(dict(label=name, shape_type='rectangle', points=[[0, row], [7, row+3]]))
                writer.writerow([stem, name, *x[row:row+4].mean(axis=(0, 1))])
            doc = dict(source_hdr=str(header), sample_id=stem, imageWidth=8, imageHeight=8, shapes=shapes)
            (labels/f'{stem}.json').write_text(json.dumps(doc, ensure_ascii=False, indent=2), 'utf-8')
    return images


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path, help='New directory for the example')
    args = parser.parse_args()
    if args.directory.exists():
        parser.error('请选择尚不存在的目录，避免覆盖已有数据')
    print(create_example(args.directory))
