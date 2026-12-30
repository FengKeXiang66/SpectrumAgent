"""Read-only archives and explicit ROI extraction, before any model fitting."""
import csv
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path, PureWindowsPath

import numpy as np
from PIL import Image, ImageDraw

from spectrumagent.data import DataError
from spectrumagent.data.error_catalog import DiagnosticValueError
from spectrumagent.data.readers import open_envi
from .workspace_audit import isolation_reason
from .mat_io import archive_files, archive_groups, archive_labels, load_archive_arrays, spectra_matrix, wavelengths_nm

WAVELENGTH_UNITS = {
    'nm': ('nm', 'nanometers', 'nanometres'),
    'um': ('um', 'μm', 'µm', 'micrometers', 'microns'),
}


def sha256(path, check=None):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while True:
            if check:
                check()
            block = stream.read(4 * 1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()



def file_snapshot(path, check=None):
    """Get an identity that also changes when the modification time is restored."""
    import os
    if check:
        check()
    with Path(path).open('rb') as stream:
        stat = os.fstat(stream.fileno())
        change = stat.st_ctime_ns
        if os.name == 'nt':
            # Windows st_ctime is creation time. Query NTFS/SMB ChangeTime.
            change = _windows_change_time(stream)
    return {'size':stat.st_size, 'mtime_ns':stat.st_mtime_ns, 'change_time':change,
            'device':stat.st_dev, 'file_id':stat.st_ino}


def _windows_change_time(stream):
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class BasicInfo(ctypes.Structure):
        _fields_ = [('creation', ctypes.c_int64), ('access', ctypes.c_int64),
                    ('write', ctypes.c_int64), ('change', ctypes.c_int64), ('attributes', wintypes.DWORD)]

    info = BasicInfo()
    get_info = ctypes.WinDLL('kernel32', use_last_error=True).GetFileInformationByHandleEx
    get_info.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    get_info.restype = wintypes.BOOL
    handle = msvcrt.get_osfhandle(stream.fileno())
    if get_info(handle, 0, ctypes.byref(info), ctypes.sizeof(info)) and info.change:
        return info.change
    return None


class CheckedStream:
    """Insert cancellation checks into standard ZIP, CSV and image stream operations."""
    def __init__(self, stream, check):
        self.stream, self.check = stream, check

    def read(self, *args):
        self.check()
        return self.stream.read(*args)

    def write(self, data):
        self.check()
        return self.stream.write(data)

    def fileno(self):
        from io import UnsupportedOperation
        raise UnsupportedOperation('Use the checked stream operations')

    def __getattr__(self, name):
        return getattr(self.stream, name)

def source_path(value):
    path = Path(value).expanduser()
    if not path.is_absolute() or not path.is_file():
        raise DataError("EXPERIMENT_INPUT_INVALID", "输入须为存在的绝对文件路径", path=str(path), reason_code='input_missing')
    return path.resolve()


def record_source(path, manifest, check=None):
    path = source_path(path)
    key = str(path)
    if key not in manifest:
        manifest[key] = {"path": key, "size": path.stat().st_size, "sha256": sha256(path, check)}
    return path


def pin_reviewed_inputs(config, reviewed, *, exports=None, pinned=None, check=None, local=None):
    """Verify membership and bytes before admission. Keep only file identities for the SQL recheck."""
    from .workspace_evidence import pin
    try:
        fingerprints = {path: {'sha256': digest} for path, digest in reviewed.items()}
        members, checks = split_preflight(config, fingerprints, check=check, local=local)
        enforce_split(config.test_usage, checks)
        if exports is not None and config.split_manifest:
            # The caller binds the manifest path to the checked split ID.
            from .group_split import manifest_path
            path = str(manifest_path(exports, config.split_manifest.split_id).resolve())
            members[path] = config.split_manifest.sha256
        if members != reviewed:
            raise ValueError
        stamps = {}
        for path, expected in members.items():
            stamps[path], actual = (pinned or {}).get(path) or pin(path, check)
            if actual != expected:
                raise ValueError
        return stamps
    except (OSError, KeyError, ValueError) as exc:
        raise DataError('EXPERIMENT_INPUT_CHANGED', '输入或划分已变化，请重新审阅。') from exc


def verify_input_stamps(stamps):
    try:
        if all(file_snapshot(path) == stamp for path, stamp in stamps.items()):
            return
    except OSError:
        pass
    raise DataError('EXPERIMENT_INPUT_CHANGED', '输入或划分已变化，请重新审阅。')


def check_sources(manifest, check=None):
    for item in manifest.values():
        path = Path(item["path"])
        if not path.is_file() or path.stat().st_size != item["size"] or sha256(path, check) != item["sha256"]:
            if 'fingerprint' in item:
                raise DataError("SOURCE_CHANGED", "受管训练来源发生变化。")
            raise DataError("SOURCE_CHANGED", "实验读取期间源文件变化", path=str(path))


@dataclass
class Samples:
    X: np.ndarray
    y: np.ndarray
    origins: list[dict]
    sources: dict
    unit: str
    excluded: int = 0
    sampling: dict | None = None
    # Resolved ENVI binaries, including implicit header references. In-memory only.
    member_data: tuple = ()
    training_facts: dict | None = None
    target_unit: str | None = None


def mapping_weights(source, target, window, nearest_tolerance, excluded_ranges_nm=()):
    source, target = np.asarray(source), np.asarray(target)
    if not len(source) or not np.isfinite(source).all() or len(np.unique(source)) != len(source):
        raise DataError("EXPERIMENT_AXIS_INVALID", "原始波长须有限且互异", reason_code='raw_axis_invalid')
    weights = np.zeros((len(source), len(target)), np.float32)
    if excluded_ranges_nm:
        from .schema import retained_bands
        keep = retained_bands(source, excluded_ranges_nm)
        starts = sorted(r['start_nm'] for r in excluded_ranges_nm)
        segments = np.searchsorted(starts, source)
    for column, value in enumerate(target):
        nearby = (source >= value - window / 2) & (source < value + window / 2)
        if excluded_ranges_nm:
            # A large window or nearest-channel fallback cannot bridge a masked interval.
            eligible = keep & (segments == np.searchsorted(starts, value))
            nearby &= eligible
        indices = np.flatnonzero(nearby)
        if not len(indices):
            distances = np.abs(source - value)
            if excluded_ranges_nm:
                distances = np.where(eligible, distances, np.inf)
            nearest = int(np.argmin(distances))
            if distances[nearest] > nearest_tolerance:
                raise DataError("EXPERIMENT_AXIS_INVALID", "目标波长附近没有可用通道", wavelength_nm=float(value),
                                reason_code='target_wavelength_unmapped')
            indices = np.asarray([nearest])
        weights[indices, column] = 1 / len(indices)
    return weights


def map_spectra(raw, scale, weights, masked):
    # NaN * 0 would contaminate every retained channel.
    if masked and not np.isfinite(raw).all():
        used = weights.any(axis=1)
        return (raw[..., used] / float(scale)) @ weights[used]
    return (raw / float(scale)) @ weights


def masked_archive(X, waves, target, excluded_ranges_nm):
    if excluded_ranges_nm and X.shape[1] == len(waves):
        from .schema import retained_bands
        keep = retained_bands(waves, excluded_ranges_nm)
        if np.array_equal(waves[keep], target):
            return X[:, keep], waves[keep]
    return X, waves


def quality_mask(mapped, used, quality):
    valid = (np.isfinite(mapped).all(axis=-1) & (mapped.mean(axis=-1) > quality.min_mean)
             & (mapped.std(axis=-1) > quality.min_std)
             & ((used == 0).mean(axis=-1) <= quality.max_zero_fraction))
    if quality.saturation is not None:
        valid &= (used < quality.saturation).all(axis=-1)
    return valid


def roi_maps(path, shape, classes, header_hash=None, region_split=None, *, by_region=False):
    """Separate region identities prevent mixing adjacent ROIs of the same class."""
    if path.suffix.lower() == ".npz":
        with np.load(path, allow_pickle=False) as archive:
            key = 'annotation_regions' if region_split or (by_region and 'annotation_regions' in archive) else 'region_map'
            regions, labels = archive[key].copy(), archive["label_map"].copy()
            if region_split:
                ids = np.unique(regions[regions > 0])
                held = region_split.test_ids
                if (len(ids) != region_split.total or len(set(held)) != len(held)
                        or not set(held) < set(ids)):
                    raise DataError('INVALID_SPLIT', '图内留出区域与标注快照不一致。', reason_code='region_snapshot_stale')
                exclude = np.isin(regions, held) == (region_split.role == 'train')
                regions[exclude] = 0
                labels[exclude] = 0
    elif path.suffix.lower() == ".json" and not region_split:
        document = json.loads(path.read_text("utf-8-sig"))
        if document.get("material_confirmed") is False:
            raise DataError("EXPERIMENT_ROI_INVALID", "标注文件明确标记为未确认", reason_code='roi_unconfirmed')
        signature = document.get("source_signature", {}).get("hdr_sha256")
        if signature and signature != header_hash:
            raise DataError("EXPERIMENT_ROI_INVALID", "标注绑定的HDR与当前原图不同", reason_code='roi_header_mismatch')
        if document.get("imageHeight") != shape[0] or document.get("imageWidth") != shape[1]:
            raise DataError("EXPERIMENT_ROI_INVALID", "ROI声明尺寸与原图不同", reason_code='roi_size_mismatch')
        regions = np.zeros(shape, np.int32)
        labels = np.zeros(shape, np.int64)
        names = {name: label for label, name in classes.items()}
        for index, region in enumerate(document["shapes"], 1):
            label = names.get(region.get("label"))
            if label is None:
                raise DataError("EXPERIMENT_ROI_INVALID", "ROI类别未在实验中声明", reason_code='roi_unknown_class')
            points = np.asarray(region.get("points"), dtype=float)
            boundary = np.asarray([shape[1], shape[0]])
            if (points.ndim != 2 or points.shape[1] != 2 or not np.isfinite(points).all()
                    or np.any(points < 0) or np.any(points > boundary)):
                raise DataError("EXPERIMENT_ROI_INVALID", "ROI坐标非法或越界", reason_code='roi_out_of_bounds')
            points = np.where(points == boundary, boundary - 1, points)
            mask = Image.new("1", (shape[1], shape[0]))
            draw = ImageDraw.Draw(mask)
            if region.get("shape_type") == "rectangle" and len(points) == 2:
                low, high = np.floor(points.min(axis=0)), np.floor(points.max(axis=0))
                draw.rectangle([tuple(low), tuple(high)], fill=1)
            elif region.get("shape_type") == "polygon" and len(points) >= 3:
                draw.polygon([tuple(p) for p in points], fill=1)
            else:
                raise DataError("EXPERIMENT_ROI_INVALID", "仅支持rectangle或polygon区域",
                                reason_code='roi_shape_unsupported')
            selected = np.asarray(mask, dtype=bool)
            if np.any(regions[selected] != 0):
                raise DataError("EXPERIMENT_ROI_INVALID", "ROI重叠，请先消除歧义", reason_code='roi_overlap')
            regions[selected], labels[selected] = index, label
    else:
        raise DataError("EXPERIMENT_ROI_INVALID", "ROI须为JSON或含region_map/label_map的NPZ",
                        reason_code='roi_format_unsupported')
    if (regions.shape != shape or labels.shape != shape or regions.dtype.kind not in "iu"
            or labels.dtype.kind not in "iu" or np.any(regions < 0)):
        raise DataError("EXPERIMENT_ROI_INVALID", "ROI位图形状或编码不合法", reason_code='roi_bitmap_invalid')
    for region in np.unique(regions[regions > 0]):
        values = np.unique(labels[regions == region])
        if len(values) != 1 or int(values[0]) not in classes:
            raise DataError("EXPERIMENT_ROI_INVALID", "每个ROI必须对应唯一声明类别", reason_code='roi_class_ambiguous')
    return regions, labels


def continuous(values):
    from .mat_io import as_1d_vector
    try:
        vector = as_1d_vector(values, '连续目标')
        if vector.dtype.kind in 'iuf' and np.isfinite(vector).all():
            return vector.astype(np.float64)
    except ValueError:
        pass
    raise DataError('EXPERIMENT_TARGET_INVALID', '回归目标必须是一维有限数值，不能包含缺失值')


def archives(spec, target, classes, check=None, *, excluded_ranges_nm=()):
    arrays, labels, origins, manifest, seen = [], [], [], {}, set()
    for value in spec.paths:
        path = Path(value)
        candidates = archive_files(path)
        for candidate in candidates:
            path = record_source(candidate, manifest, check)
            if path in seen:
                raise DataError("EXPERIMENT_INPUT_INVALID", "输入文件重复", path=str(path), reason_code='input_duplicate')
            seen.add(path)
            if spec.archive_split_manifest_sha256:
                from .archive_split import verify_snapshot
                verify_snapshot(path, manifest[str(path)]['sha256'], spec.archive_split_manifest_sha256)
            keys = [spec.spectra_key, spec.labels_key, spec.wavelengths_key]
            if spec.groups_key:
                keys.append(spec.groups_key)
            archive = load_archive_arrays(path, keys, check=check)
            X = spectra_matrix(archive[spec.spectra_key])
            y = archive_labels(archive[spec.labels_key], classes) if classes else continuous(archive[spec.labels_key])
            waves = wavelengths_nm(archive[spec.wavelengths_key], spec.wavelength_unit)
            X, waves = masked_archive(X, waves, target, excluded_ranges_nm)
            if waves.shape != (len(target),) or not np.array_equal(waves, target):
                raise DataError("EXPERIMENT_AXIS_INVALID", "冻结光谱波长轴不匹配，不能按列号猜测", reason_code='frozen_axis_mismatch')
            if X.shape != (len(y), len(waves)):
                raise DiagnosticValueError('archive_shape_invalid', '本字段（光谱）行数须与标签一致，列数须与波长数一致。')
            groups = archive_groups(archive[spec.groups_key], len(y)) if spec.groups_key else None
            arrays.append(X)
            labels.append(y)
            group_key = 'group_id' if spec.csv_group_kind in ('source', 'batch') else 'sample_id'
            origins.extend({"source": str(path), "index": i, **({group_key:groups[i]} if groups is not None else {})}
                           for i in range(len(y)))
    if not arrays:
        raise DataError("EXPERIMENT_INPUT_INVALID", "没有找到 NPZ 或 MAT 输入", reason_code='input_archive_missing')
    return Samples(np.concatenate(arrays), np.concatenate(labels), origins, manifest, spec.evaluation_unit)


def _mapped_rows(dataset, weights, first, radius, selected_regions=None, *, masked=False):
    last = min(first + 32, dataset.shape[0])
    low, high = max(0, first-radius), min(dataset.shape[0], last+radius)
    if selected_regions is None:
        raw = dataset.read_region(low, high, 0, dataset.shape[1])
    else:
        # Never decode a held-out span for quality filtering or neighborhood extraction.
        raw = np.zeros((high-low, dataset.shape[1], dataset.shape[2]), dtype=np.float64)
        for r in range(low, high):
            edges = np.flatnonzero(np.diff(np.r_[False, selected_regions[r] > 0, False]))
            for start, stop in edges.reshape(-1, 2):
                block = dataset.read_region(r, r+1, int(start), int(stop))
                if np.iscomplexobj(block):
                    raise DataError("EXPERIMENT_INPUT_INVALID", "不支持复数光谱", reason_code='complex_spectra')
                raw[r-low, start:stop] = block[0]
    if np.iscomplexobj(raw):
        raise DataError("EXPERIMENT_INPUT_INVALID", "不支持复数光谱", reason_code='complex_spectra')
    raw = raw.astype(np.float64)
    mapped = map_spectra(raw, dataset.metadata["scale_factor"], weights, masked)
    return low, high, raw, mapped


def _center_spectrum(mapped, row, col, radius):
    # Explicit sum order matches the archived neighborhood extraction.
    total = np.zeros(mapped.shape[-1], np.float64)
    for dr in range(-radius, radius+1):
        for dc in range(-radius, radius+1):
            total += mapped[row+dr, col+dc]
    return (total / (2*radius+1)**2).astype(np.float32)


def _origin(header, member, row, col, region):
    return dict(source=str(header), sample_id=member.sample_id, row=int(row), col=int(col),
                region=int(region), **({'batch':member.batch} if member.batch else {}))


def _sample_centers(spec, target, classes, candidates, labels, manifest, excluded, progress, select=None, excluded_ranges_nm=()):
    # Keep the original global candidate order and RNG calls, including explicit
    # center CSV order. Only the selected row blocks need a second read.
    y = np.concatenate(labels)
    rng = np.random.default_rng(spec.sampling_seed)
    picks, counts = [], {}
    for label in sorted(classes):
        indices = np.flatnonzero(y == label)
        count = min(len(indices), spec.max_per_class or len(indices))
        picks.append(rng.choice(indices, count, replace=False) if count < len(indices) else indices)
        counts[str(label)] = {'eligible':len(indices), 'selected':count}
    selected = np.sort(np.concatenate(picks))
    if select is not None:
        owners = np.repeat(np.arange(len(candidates)), [len(item[3]) for item in candidates])
        selected = selected[select(y[selected], [item[0] for item in candidates], owners[selected])]
    X = np.empty((len(selected), len(target)), np.float32)
    origins = [None] * len(selected)
    offset = 0
    radius = spec.neighborhood // 2
    for member, header, data_path, positions, regions in candidates:
        start, stop = np.searchsorted(selected, (offset, offset + len(positions)))
        local = selected[start:stop] - offset
        offset += len(positions)
        if not len(local):
            continue
        if progress:
            progress()
        dataset = open_envi(header, data_path, raw=True)
        source = np.asarray(dataset.wavelengths) * (1000 if spec.wavelength_unit == "um" else 1)
        weights = mapping_weights(source, target, spec.mapping_window_nm, spec.nearest_tolerance_nm, excluded_ranges_nm)
        allowed = None
        if select is not None and member.region_split:
            allowed, _ = roi_maps(Path(member.roi_path), dataset.shape[:2], classes, region_split=member.region_split)
        block = None
        for index in np.argsort(positions[local]):
            pos = local[index]
            row, col = divmod(int(positions[pos]), dataset.shape[1])
            first = row // 32 * 32
            if block != first:
                if progress:
                    progress()
                low, _, _, mapped = _mapped_rows(dataset, weights, first, radius, allowed, masked=bool(excluded_ranges_nm))
                block = first
            X[start+index] = _center_spectrum(mapped, row-low, col, radius)
            origins[start+index] = _origin(header, member, row, col, regions[pos])
    sampling = {'max_per_class':spec.max_per_class, 'sampling_seed':spec.sampling_seed, 'class_counts':counts}
    return Samples(X, y[selected], origins, manifest, spec.evaluation_unit, excluded, sampling)


def _region_rows(dataset, weights, regions, truth, spec, report, *, masked=False):
    # Apply the frozen split before reading spectra. Only selected ROI spans reach the reader.
    from scipy.ndimage import find_objects
    from spectrumagent.extraction import kernel

    ids, inverse = np.unique(regions, return_inverse=True)
    dense = inverse.reshape(regions.shape) + int(ids[0] != 0)
    ids = ids[ids > 0]
    raster = kernel.Raster('', dataset, None, {}, {})
    used = weights.sum(axis=1) > 0
    scale = float(dataset.metadata['scale_factor'])
    for i, (region, bounds) in enumerate(zip(ids, find_objects(dense)), 1):
        report(i-1, len(ids))
        mask = regions[bounds] == region
        if spec.region_method == 'eroded_mean':
            mask = (kernel.erode_region(mask, spec.erosion_radius)
                    if min(mask.shape) > 2*spec.erosion_radius else np.zeros_like(mask))
        points = np.argwhere(mask) + [span.start for span in bounds]
        if not len(points):
            raise DataError('EXPERIMENT_ROI_INVALID', f'标注区域 {region} 腐蚀后为空，请减小半径或选区域均值。',
                            reason_code='roi_eroded_empty')
        label = int(truth[tuple(points[0])])
        group = kernel.Selection(raster, str(region), label, len(points), points.tolist(), True)
        def chunks():
            for _, raw in kernel.blocks(group):
                if np.iscomplexobj(raw):
                    raise DataError('EXPERIMENT_INPUT_INVALID', '不支持复数光谱', reason_code='complex_spectra')
                mapped = map_spectra(raw.astype(np.float64), scale, weights, masked)
                yield mapped[quality_mask(mapped, raw[:, used], spec.quality)]

        n = 0
        if spec.region_method == 'region_median':
            with kernel.median_workspace((len(points), weights.shape[1]), np.float64,
                                         memory_bytes=kernel.MEDIAN_MEMORY_BYTES, temporary_root=None) as matrix:
                for values in chunks():
                    matrix[n:n+len(values)] = values
                    n += len(values)
                if n:
                    spectrum = [kernel.exact_median(matrix[:n, j:j+1])[0] for j in range(weights.shape[1])]
        else:
            acc = np.zeros(weights.shape[1], np.float64)
            for values in chunks():
                for value in values:
                    kernel.add_spectrum(acc, value)
                n += len(values)
            if n:
                spectrum = acc / n
        if not n:
            raise DataError('EXPERIMENT_INPUT_INVALID', f'标注区域 {region} 无通过质量检查的像元，请核对筛选条件。',
                            reason_code='roi_no_valid_pixels')
        yield int(region), label, np.asarray(spectrum, dtype=np.float64), n
    report(len(ids), len(ids))


def image_samples(spec, target, classes, progress=None, *, select=None, excluded_ranges_nm=()):
    from scipy.ndimage import find_objects, minimum_filter, maximum_filter

    arrays, labels, origins, manifest, excluded = [], [], [], {}, 0
    candidates = []
    member_data = []
    for file_index, member in enumerate(spec.members, 1):
        def report(rows_done=0, rows_total=None):
            if progress:
                progress(file_index=file_index, file_total=len(spec.members), rows_done=rows_done, rows_total=rows_total)

        report()
        header = record_source(member.header_path, manifest, progress)
        roi = record_source(member.roi_path, manifest, progress)
        explicit = source_path(member.data_path) if member.data_path else None
        dataset = open_envi(header, explicit, raw=True)
        report(rows_total=dataset.shape[0])
        member_data.append(str(record_source(dataset.data_path, manifest, progress)))
        if spec.neighborhood > min(dataset.shape[:2]):
            raise DataError("EXPERIMENT_ROI_INVALID", "空间邻域大于图像尺寸", reason_code='neighborhood_exceeds_image')
        source = np.asarray(dataset.wavelengths) * (1000 if spec.wavelength_unit == "um" else 1)
        unit = str(dataset.metadata.get("wavelength units", "")).lower()
        if unit and unit not in WAVELENGTH_UNITS[spec.wavelength_unit]:
            raise DataError("EXPERIMENT_AXIS_INVALID", "声明单位与HDR波长单位冲突", reason_code='hdr_unit_conflict')
        weights = mapping_weights(source, target, spec.mapping_window_nm, spec.nearest_tolerance_nm, excluded_ranges_nm)
        regions, truth = roi_maps(roi, dataset.shape[:2], classes, manifest[str(header)]["sha256"], member.region_split,
                                  by_region=bool(spec.region_method))
        if len(np.unique(truth[regions > 0])) > 1:
            raise DataError('ANNOTATION_NOT_TRAINABLE', '同一图片的所有 ROI 必须使用同一类别。')
        if spec.region_method:
            for region, label, spectrum, n in _region_rows(dataset, weights, regions, truth, spec, report, masked=bool(excluded_ranges_nm)):
                arrays.append(spectrum[None, :])
                labels.append(np.asarray([label], np.int64))
                origins.append(dict(source=str(header), sample_id=member.sample_id, region=region,
                                    pixel_count=n, **({'batch':member.batch} if member.batch else {})))
            continue
        center_mask = regions > 0
        radius = spec.neighborhood // 2
        order = None
        if member.centers_path:
            centers = record_source(member.centers_path, manifest, progress)
            with centers.open(encoding="utf-8-sig", newline="") as stream:
                order = [(int(r["row"]), int(r["col"])) for r in csv.DictReader(stream)]
            if len(set(order)) != len(order) or not order:
                raise DataError("EXPERIMENT_INPUT_INVALID", "中心坐标须非空且不重复", reason_code='centers_invalid')
            center_mask = np.zeros(dataset.shape[:2], bool)
            for row, col in order:
                if not 0 <= row < dataset.shape[0] or not 0 <= col < dataset.shape[1] or regions[row, col] == 0:
                    raise DataError("EXPERIMENT_ROI_INVALID", "指定中心越界或不在ROI内", reason_code='centers_outside')
                center_mask[row, col] = True
        elif spec.non_overlapping and radius:
            center_mask = np.zeros_like(regions, dtype=bool)
            region_index = regions
            if roi.suffix.lower() == '.npz':
                # Stored maps may use sparse region IDs. Bound find_objects by the
                # count of regions, not by the largest external ID.
                ids, inverse = np.unique(regions, return_inverse=True)
                region_index = inverse.reshape(regions.shape) + int(ids[0] != 0)
            for region_id, bounds in enumerate(find_objects(region_index), 1):
                if bounds is None:
                    continue
                rows, cols = (slice(span.start + radius, span.stop - radius, spec.neighborhood) for span in bounds)
                center_mask[rows, cols] |= region_index[rows, cols] == region_id
        elif spec.sampling_stride > 1:
            center_mask = np.zeros(dataset.shape[:2], bool)
            stride = spec.sampling_stride
            center_mask[::stride, ::stride] = regions[::stride, ::stride] > 0
        member_rows = {}
        eligible = np.zeros_like(center_mask) if spec.max_per_class is not None or select is not None else None
        for first in range(0, dataset.shape[0], 32):
            if progress:
                progress()
            last = min(first + 32, dataset.shape[0])
            low, high, raw, mapped = _mapped_rows(dataset, weights, first, radius,
                regions if select is not None and member.region_split else None, masked=bool(excluded_ranges_nm))
            used = raw[:, :, weights.sum(axis=1) > 0]
            valid = quality_mask(mapped, used, spec.quality)
            region_block = regions[low:high]
            minimum = minimum_filter(region_block, spec.neighborhood, mode="constant", cval=0)
            maximum = maximum_filter(region_block, spec.neighborhood, mode="constant", cval=0)
            safe = (minimum > 0) & (minimum == maximum)
            safe &= minimum_filter(valid.astype(np.uint8), spec.neighborhood, mode="constant", cval=0) > 0
            valid_centers = center_mask[first:last] & safe[first-low:last-low]
            excluded += int(np.count_nonzero(center_mask[first:last]) - np.count_nonzero(valid_centers))
            if eligible is not None:
                eligible[first:last] = valid_centers
            else:
                for row, col in np.argwhere(valid_centers):
                    row += first
                    member_rows[(int(row), int(col))] = _center_spectrum(mapped, row-low, col, radius)
            report(last, dataset.shape[0])
        if eligible is not None:
            if order is None:
                positions = np.flatnonzero(eligible)
            else:
                positions = np.asarray([r*eligible.shape[1]+c for r,c in order if eligible[r,c]], dtype=np.intp)
            if len(positions):
                candidates.append((member, header, dataset.data_path, positions, regions.ravel()[positions]))
                labels.append(truth.ravel()[positions].astype(np.int64, copy=False))
            continue
        selected = [position for position in (order if order is not None else sorted(member_rows)) if position in member_rows]
        if selected:
            arrays.append(np.stack([member_rows[p] for p in selected]))
            labels.append(np.asarray([truth[p] for p in selected], np.int64))
            origins.extend(_origin(header, member, r, c, regions[r,c]) for r,c in selected)
    if not labels:
        raise DataError("EXPERIMENT_INPUT_INVALID", "没有通过ROI邻域与质量检查的中心", reason_code='roi_no_valid_centers')
    if candidates:
        output = _sample_centers(spec, target, classes, candidates, labels, manifest, excluded, progress, select, excluded_ranges_nm)
    else:
        output = Samples(np.concatenate(arrays), np.concatenate(labels), origins, manifest, spec.evaluation_unit, excluded)
    output.member_data = tuple(member_data)
    return output


def load_input(spec, target, classes, progress=None, *, select=None, local=None, claim=None,
               excluded_ranges_nm=()):
    try:
        if spec.kind == 'managed_v1':
            from .managed import resolve
            if progress:
                progress()
            data = resolve(local, spec, target, classes, claim=claim, excluded_ranges_nm=excluded_ranges_nm)
        elif spec.kind == 'npz':
            data = archives(spec, target, classes, progress, excluded_ranges_nm=excluded_ranges_nm)
        elif spec.kind == 'roi_images':
            if local is not None:
                from .managed import guard_images
                guard_images(local, *(p for m in spec.members for p in (m.header_path, m.data_path)))
            data = image_samples(spec, target, classes, progress, select=select, excluded_ranges_nm=excluded_ranges_nm)
        else:
            raise ValueError
    except DiagnosticValueError as error:
        raise DataError('EXPERIMENT_INPUT_INVALID', str(error), reason_code=error.reason_code) from error
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise DataError('EXPERIMENT_INPUT_INVALID', '无法按声明读取输入', reason_code='input_read_failed') from error
    if (data.X.ndim != 2 or data.X.shape != (len(data.y), len(target)) or data.y.ndim != 1
            or not len(data.y) or data.X.dtype.kind not in "iuf" or (classes and data.y.dtype.kind not in "iu")
            or not np.isfinite(data.X).all() or (classes and not np.isin(data.y, list(classes)).all())):
        raise DataError("EXPERIMENT_INPUT_INVALID", "需要有限二维光谱、同长整数标签和声明类别", reason_code='input_dimensions_invalid')
    if spec.kind != 'managed_v1':
        check_sources(data.sources, progress)
    return data


def sample_ids(spec, data=None):
    if spec.kind == 'managed_v1' and data is not None:
        values = [row['sample_id'] for row in data.origins]
        return set(filter(None, values)), all(values)
    if spec.kind != 'roi_images':
        return set(), False
    ids = [member.sample_id if member.sample_id != member.header_path else None for member in spec.members]
    return {item for item in ids if item}, all(ids)


def sample_label(value):
    # Existing user-supplied IDs can be paths, including paths from another OS.
    return PureWindowsPath(value).name if '/' in value or '\\' in value else value


def split_preflight(config, fingerprints=None, *, check=None, local=None):
    """Read file identities and hash bytes without extracting ROI spectra."""
    paths, sides = {}, []
    specs = (config.train, config.test) if config.test is not None else (config.train,)
    for spec in specs:
        files, originals, content_files = set(), set(), set()
        if spec.kind == 'managed_v1':
            if check:
                check()
            data = load_input(spec, config.wavelengths_nm, config.classes, local=local, **config.mask_options)
            paths.update({p: entry['sha256'] for p, entry in data.sources.items()})
            if config.test is not None:
                # The reviewed binding commits both receipts. Preflight opens only training bytes.
                return paths, dict(status='preflight', managed_holdout=True, conflicts=[],
                                   duplicate_test_spectra=None, physical_sample_independence='unknown')
            continue
        if spec.kind == 'npz':
            files.update(source_path(file) for value in spec.paths for file in archive_files(Path(value)))
            if not files:
                raise DataError('EXPERIMENT_INPUT_INVALID', '没有找到 NPZ 或 MAT 输入', reason_code='input_archive_missing')
            content_files.update(files)
        elif spec.kind == 'roi_images':
            if local is not None:
                from .managed import guard_images
                guard_images(local, *(p for m in spec.members for p in (m.header_path, m.data_path)))
            for member in spec.members:
                dataset = open_envi(member.header_path, member.data_path, raw=True)
                originals.add(source_path(dataset.header_path))
                binary = source_path(dataset.data_path)
                content_files.add(binary)
                files.update((source_path(dataset.header_path), binary, source_path(member.roi_path)))
                if member.centers_path:
                    files.add(source_path(member.centers_path))
        else:
            raise DataError('EXPERIMENT_INPUT_INVALID', '不支持该输入类型。')
        for file in files:
            key = str(file)
            if key not in paths:
                paths[key] = fingerprints[key]['sha256'] if fingerprints is not None else sha256(file, check)
            if spec.kind == 'npz' and spec.archive_split_manifest_sha256:
                from .archive_split import verify_snapshot
                verify_snapshot(file, paths[key], spec.archive_split_manifest_sha256)
        sides.append((files, originals, content_files, *sample_ids(spec)))
    if config.test is None:
        if saved := config.workspace_evidence:
            report = saved['audit']
            if report['blocked']:
                raise DataError('INVALID_SPLIT', report['summary'], reason_code=isolation_reason(report))
        return paths, {'status': 'no_test', 'conflicts': [], 'duplicate_test_spectra': None,
                       'physical_sample_independence': 'not_applicable'}
    (train, train_images, train_content, train_ids, train_known), (test, test_images, test_content, test_ids, test_known) = sides
    test_by_digest = {}
    for file in sorted(test_content - train):
        test_by_digest.setdefault(paths[str(file)], []).append(file)
    conflicts = [f'同一原图 {file.name}' for file in sorted(train_images & test_images)]
    conflicts += [f'同一文件 {file.name}' for file in sorted((train & test) - (train_images & test_images))]
    for file in sorted(train_content - test):
        conflicts.extend(f'文件内容一致 {file.name} 与 {other.name}'
                         for other in test_by_digest.get(paths[str(file)], []))
    shared_ids = train_ids & test_ids
    conflicts.extend(f'相同实物编号 {sample_label(value)}' for value in sorted(shared_ids))
    if shared_ids or train_images & test_images:
        independence = 'overlap'
    elif config.split_manifest and config.split_manifest.one_image_one_sample and train_images and test_images:
        independence = 'declared_one_image_one_sample'
    else:
        independence = 'known_ids_disjoint' if train_known and test_known else 'unknown'
    if saved := config.workspace_evidence:
        report = saved['audit']
        if report['blocked'] or config.test_usage == 'independent_test' and not report['eligible']:
            raise DataError('INVALID_SPLIT', report['summary'], reason_code=isolation_reason(report))
        if report['eligible'] and not conflicts:
            independence = 'known_ids_disjoint'
    by_region = (config.train.kind == 'roi_images' and config.test_usage == 'development_regression'
                 and all(m.region_split for m in config.train.members))
    return paths, {'status':'preflight', 'conflicts':conflicts, **({'region_holdout': True} if by_region else {}), 'duplicate_test_spectra':None,
                   'physical_sample_independence':independence}


def enforce_split(test_usage, checks):
    if test_usage == 'independent_test' and checks['conflicts']:
        raise DataError('EXPERIMENT_SPLIT_OVERLAP', split_check_text(checks) +
                        '\n请修正训练／测试划分，或改作开发复现核验。')


def split_check_text(checks, *, show_conflicts=True):
    if not checks or checks.get('status') in {'skipped','unavailable'}:
        return '划分核验：历史结果未记录重叠核验，重复光谱数量和实物独立性未知。'
    if checks.get('status') == 'no_test':
        return '划分核验：未设留出测试集（仅训练拟合定型，导出模型可供推理，不含留出测试成绩）。'
    phase = '已核对文件、原图和已知实物编号' if checks['status'] == 'preflight' else '已完成文件、原图、实物编号和光谱核验'
    duplicate = checks['duplicate_test_spectra']
    spectra = ('精确重复光谱将在准备数据后统计' if duplicate is None else
               f'测试侧有 {duplicate} 条光谱与训练侧精确相同（共 {checks["test_spectra"]} 条测试光谱）')
    independence = {'unknown':'实物独立性未知', 'known_ids_disjoint':'已提供的实物编号无交叉',
                    'declared_one_image_one_sample':'按用户声明每图独立实物无交叉',
                    'overlap':'发现相同原图或实物编号'}[checks['physical_sample_independence']]
    if checks.get('managed_holdout'):
        if checks['status'] == 'preflight':
            return '划分核验：测试数据已隔离，确认训练且拟合完成后才读取留出光谱并核验。'
        return f'划分核验：已按绑定快照评价。{spectra}。{independence}。'
    if checks.get('region_holdout'):
        return f'划分核验：{phase}。{spectra}。训练与测试共用原图，按标注区域留出，仅作同图探索性验证。'
    conflicts = checks.get('conflicts', ())
    conflict_count = len(conflicts) if 'conflicts' in checks else checks['conflict_count']
    detail = f'发现 {conflict_count} 项冲突' if conflict_count else '未发现文件、原图或已知实物编号交叉'
    if conflicts and show_conflicts:
        detail += '\n' + '\n'.join('• '+item for item in conflicts[:12])
    return f'划分核验：{phase}。{spectra}。{independence}。{detail}'


def check_split(checks, train, test):
    # Compare numerical values, including treating -0.0 and 0.0 as equal.
    def key(row):
        values = np.array(row, dtype='<f8', copy=True)
        values[values == 0] = 0
        return hashlib.sha256(values.tobytes()).digest()

    tokens = {key(row) for row in train.X}
    known_train = {row['sample_id'] for row in train.origins if row.get('sample_id')}
    known_test = {row['sample_id'] for row in test.origins if row.get('sample_id')}
    shared = known_train & known_test
    conflicts = list(checks['conflicts'])
    conflicts.extend(item for value in sorted(shared) if (item := f'相同实物编号 {sample_label(value)}') not in conflicts)
    return {**checks, 'status':'completed', 'conflicts':conflicts,
            'physical_sample_independence':'overlap' if shared else checks['physical_sample_independence'],
            'duplicate_test_spectra':sum(key(row) in tokens for row in test.X), 'test_spectra':len(test.X)}


def independent_duplicate_warning(test_usage, checks):
    repeats = (checks or {}).get('duplicate_test_spectra') or 0
    if test_usage == 'independent_test' and repeats > 0:
        return f'独立测试中存在与训练侧精确相同的光谱（{repeats} 条）。请核查同源数据后再解读独立测试成绩。'
    return None
