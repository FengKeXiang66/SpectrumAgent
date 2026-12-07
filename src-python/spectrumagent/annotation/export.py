"""Export confirmed pixels from a saved annotation, with source coordinates."""
import csv
import json
from pathlib import Path
from threading import RLock

import numpy as np

from backend.database import connect_database
from spectrumagent.agent.mat import MatStore
from spectrumagent.data import DataError
from spectrumagent.storage import guard as storage
from spectrumagent.storage.workspaces import atomic_json

_lock = RLock()


def export_annotation(sessions, cube_id, fmt):
    if fmt not in ('csv', 'npz', 'mat'):
        raise DataError('INVALID_EXPORT_FORMAT', '请选择 CSV、NPZ 或 MAT')
    sessions.registry.get(cube_id)
    with _lock, sessions._lock:
        with connect_database(sessions.database) as db:
            row = db.execute('SELECT id FROM annotation_version WHERE cube_id=? ORDER BY version_no DESC LIMIT 1', (str(cube_id),)).fetchone()
        if row is None:
            raise DataError('ANNOTATION_NOT_SAVED', '请先保存标注，再导出数据')
        version = row[0]
        mat = MatStore(sessions.registry, sessions.paths)
        snapshot = mat._snapshot(cube_id, version)
        labels = json.loads((snapshot / 'label_index.json').read_text('utf-8'))
        document = json.loads((snapshot / 'annotation.json').read_text('utf-8'))
        classes = {str(item['index']): item for item in document['classes']}
        with np.load(snapshot / 'label_map.npz', allow_pickle=False) as archive:
            label_map = archive['label_map'].copy()
        count = int(np.count_nonzero(label_map >= 0))
        if not count:
            raise DataError('ANNOTATION_EMPTY', '已保存标注中没有已确认像素')
        dataset, _ = sessions.registry.readable(cube_id, raw=True)
        bands = dataset.shape[2]
        folder = sessions.paths.exports / str(cube_id) / version
        storage.mkdir(folder, parents=True, exist_ok=True)
        metadata = {'schema_version': 1, 'cube_id': str(cube_id), 'annotation_version_id': version,
                    'format': fmt, 'n_spectra': count, 'n_bands': bands, 'value_stage': 'raw_dn',
                    'coordinates': 'zero_based_row_col', 'label_index': labels, 'classes': classes,
                    'wavelengths_nm': dataset.wavelengths or []}
        if fmt == 'mat':
            result = mat.generate(cube_id, version, label_map)
            target = mat.file(result)
        else:
            target = folder / ('training.' + fmt)
            with storage.temporary_directory(dir=folder, prefix='.export-') as temporary:
                temp = Path(temporary)
                maps = {}
                try:
                    if fmt == 'npz':
                        for key, dtype, shape in [('X', np.float32, (count, bands)), ('y', np.int32, (count,)),
                                                  ('rows', np.int32, (count,)), ('cols', np.int32, (count,))]:
                            maps[key] = np.lib.format.open_memmap(storage.resolve_write(temp/(key+'.npy'), kind='ANNOTATION_EXPORT'), mode='w+', dtype=dtype, shape=shape)
                    output = temp / target.name
                    with storage.resolve_write(output, kind='ANNOTATION_EXPORT').open('w', encoding='utf-8-sig', newline='') if fmt == 'csv' else storage.resolve_write(output, kind='ANNOTATION_EXPORT').open('wb') as stream:
                        writer = csv.writer(stream) if fmt == 'csv' else None
                        if writer:
                            writer.writerow(['row', 'col', 'label', 'class_code', 'class_name', *['band_'+str(i+1) for i in range(bands)]])
                        position = 0
                        for line in range(dataset.shape[0]):
                            cols = np.flatnonzero(label_map[line] >= 0)
                            if not len(cols):
                                continue
                            block = dataset.read_region(line, line+1, 0, dataset.shape[1])[0]
                            codes = label_map[line, cols]
                            if writer:
                                for col, code in zip(cols, codes):
                                    label = classes[str(int(code))]
                                    writer.writerow([line, int(col), int(code), label.get('code', ''), label.get('name', ''), *block[col].tolist()])
                            else:
                                end = position + len(cols)
                                maps['X'][position:end] = block[cols]
                                maps['y'][position:end] = codes
                                maps['rows'][position:end] = line
                                maps['cols'][position:end] = cols
                                position = end
                        if not writer:
                            np.savez_compressed(stream, **maps, wavelengths_nm=np.asarray(dataset.wavelengths or [], dtype=np.float64),
                                                label_index_json=json.dumps(labels, ensure_ascii=False), metadata_json=json.dumps(metadata, ensure_ascii=False))
                    storage.replace(output, target)
                finally:
                    for array in maps.values():
                        array._mmap.close()
        from spectrumagent.preprocess.run import file_sha256
        metadata.update(path=str(target), sha256=file_sha256(target))
        atomic_json(folder / ('export_' + fmt + '.json'), metadata)
        return metadata
