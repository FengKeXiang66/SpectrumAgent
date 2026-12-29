import numpy as np

from spectrumagent.annotation.draft import Document
from spectrumagent.annotation.raster import rle_window, polygon_mask
from spectrumagent.contracts import RegionMap
from spectrumagent.data import DataError
from spectrumagent.storage import guard as storage


def replay(document, source_id, shape):
    document = Document.model_validate(document).model_dump()
    if document['cube_id'] != source_id:
        raise DataError('INVALID_SNAPSHOT_REF', '区域文档来源不匹配')
    output = np.full(tuple(shape[:2]), -1, dtype=np.int32)
    index = []
    for region in document['regions']:
        geometry = region['geometry']
        if geometry['type'] == 'polygon':
            target, mask = output, polygon_mask(output.shape, geometry['points'])
        else:
            window, mask = rle_window(geometry['rows'], output.shape)
            target = output[window]
        if region['op'] == 'add':
            if len(index) >= np.iinfo(np.int32).max:
                raise DataError('EXPORT_TOO_LARGE', '区域数量超过 int32 索引范围')
            index.append({'source_id': source_id, 'region_id': region['region_id']})
            target[mask] = len(index) - 1
        else:
            target[mask] = -1
    return output, index


def write(instance, array, index, shape):
    if array.shape != tuple(shape[:2]) or array.dtype != np.dtype('int32'):
        raise DataError('EXPORT_REGION_MAP_INVALID', 'RegionMap 形状或 dtype 无效')
    if np.any(array < -1) or np.any(array >= len(index)):
        raise DataError('EXPORT_REGION_MAP_INVALID', 'RegionMap 索引超出 region_index 范围')
    descriptor = RegionMap(kind='region_map', array_ref=instance.ref('region_map.npz'), region_index=index)
    np.savez_compressed(storage.resolve_write(instance.folder / 'region_map.npz', kind='EXPORT_CREATE'), region_map=array)
    return descriptor.model_dump()
