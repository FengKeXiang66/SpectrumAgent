import base64
from collections import OrderedDict
import logging
import math
import os
import struct
from typing import Literal
from threading import BoundedSemaphore, RLock
from time import perf_counter
from uuid import UUID
import zlib

from fastapi import APIRouter, Query
import numpy as np

from spectrumagent.data import DataError
from spectrumagent.display.falsecolor import FEATURECOLOR_ALGO_VERSION, encode_rgb, map_values, select_feature_bands
from .registry import DatasetRegistry
from .measurements import MeasurementRequest, measurements
from .band_quality import BandQuality, BandRequest
from .relink import RelinkRequest, relink_sources
from .schemas import BandResponse, DatasetRecord, Envelope, ImportReceipt, ImportRequest, ImportResponse, PreviewResponse, RegionRequest, RegionResponse

MAX_PREVIEW_SIDE = 512
PNG_CACHE_BYTES = 32 * 1024 * 1024
MAX_JSON_VALUES = 65536
MEAN_BLOCK_BYTES = 16 * 1024 * 1024


class ColorPreview(PreviewResponse):
    bands: tuple[int, int, int]
    wavelengths: list[float]
    fallback: bool


class MeanSpectrum(Envelope):
    id: UUID
    shape: tuple[int, int]
    count: int
    mean: list[float | None]
    nan_bands: list[int]


def png_gray(array: np.ndarray) -> str:
    height, width = array.shape
    def chunk(tag, data):
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))
    rows = b"".join(b"\x00" + row.tobytes() for row in array)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")
    return base64.b64encode(png).decode("ascii")


def region_bounds(ds, region):
    if not 0 <= region.l0 < region.l1 <= ds.shape[0] or not 0 <= region.s0 < region.s1 <= ds.shape[1]:
        raise DataError("INVALID_INDEX", "读取区域必须为数据范围内的左闭右开边界")
    return range(region.l0, region.l1), range(region.s0, region.s1)


def json_values(array):
    if np.iscomplexobj(array) or not np.isfinite(array).all():
        raise DataError("NON_JSON_VALUES", "JSON数组只支持有限实数；数据未静默转换")
    return array.tolist()


def region_mean(ds, region):
    """Bound float64 scratch space while retaining pixel order, including NaNs."""
    width = region.s1 - region.s0
    bands = ds.shape[2]
    pixels = max(1, MEAN_BLOCK_BYTES // (8 * bands))
    count = width * (region.l1 - region.l0)
    with np.errstate(invalid='ignore'):
        # NumPy can use pairwise summation for a single contiguous band. The
        # endpoint's pixel limit already bounds that case to less than 8 MiB.
        if count <= pixels or bands == 1:
            values = ds.read_region(region.l0, region.l1, region.s0, region.s1)
            return np.mean(values, axis=(0, 1), dtype=np.float64), np.isnan(values).all(axis=(0, 1))

        total = np.zeros(bands, dtype=np.float64)
        all_nan = np.ones(bands, dtype=bool)
        rows = max(1, pixels // width)
        for line in range(region.l0, region.l1, rows):
            for col in range(region.s0, region.s1, pixels):
                block = ds.read_region(line, min(line + rows, region.l1), col, min(col + pixels, region.s1))
                all_nan &= np.isnan(block).all(axis=(0, 1))
                # read_region owns its output. Carry the previous accumulator
                # into the first pixel instead of summing independent subtotals.
                block[0, 0] += total
                np.sum(block, axis=(0, 1), dtype=np.float64, out=total)
                del block
        return total / count, all_nan


def make_router(registry: DatasetRegistry):
    router = APIRouter(prefix="/api/v1/datasets", tags=["datasets"])
    png_cache = OrderedDict()
    png_bytes = 0
    feature_cache = OrderedDict()
    display_lock = RLock()
    # Serialize duplicate requests, not unrelated cubes. Bound concurrent
    # temporary image buffers even when several desktop windows are active.
    render_slots = BoundedSemaphore(3)
    cube_locks = [RLock() for _ in range(64)]

    def invalidate(cubes):
        nonlocal png_bytes
        with display_lock:
            for key in list(png_cache):
                if key[0] in cubes:
                    png_bytes -= len(png_cache.pop(key).png_base64)
            for cube in cubes:
                feature_cache.pop((cube, FEATURECOLOR_ALGO_VERSION), None)

    def source_stamp(ds):
        metadata = ds.metadata
        files = []
        for path in (ds.header_path, ds.data_path):
            stat = os.stat(path)
            files.append((path, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
        return (tuple(files), metadata.get("scale_factor"), metadata.get("header_offset"), metadata.get("byte_order"))

    def remember(key, result):
        nonlocal png_bytes
        size = len(result.png_base64)
        if size > PNG_CACHE_BYTES:
            return
        with display_lock:
            if key in png_cache:
                png_bytes -= len(png_cache.pop(key).png_base64)
            png_cache[key] = result
            png_bytes += size
            while len(png_cache) > 64 or png_bytes > PNG_CACHE_BYTES:
                png_bytes -= len(png_cache.popitem(last=False)[1].png_base64)

    @router.post("/import", response_model=ImportResponse)
    def import_dataset(request: ImportRequest):
        # ProjectMiddleware validates the optional project_id against its bound
        # request scope before the registry can inspect the source path.
        return registry.import_path(request.path, raw=request.raw, data_path=request.data_path,
                                    confirm_new=request.confirm_new)

    @router.post("/import/receipt", response_model=ImportReceipt)
    def import_receipt(request: ImportRequest):
        return registry.import_path(request.path, raw=request.raw, data_path=request.data_path,
                                    confirm_new=request.confirm_new, result='receipt')

    quality = BandQuality(registry)

    @router.post('/band-quality')
    def band_quality(request: BandRequest):
        return quality.request(request)

    @router.post('/measurements')
    def measurement_info(request: MeasurementRequest):
        return measurements(registry, request)

    @router.post('/relink')
    def relink(request: RelinkRequest):
        result = relink_sources(registry, request)
        if result['applied']:
            invalidate(set(result['applied']))
        return result

    @router.get('/catalog')
    def catalog(limit: int = Query(100, ge=1, le=200), offset: int = Query(0, ge=0)):
        return registry.catalog(limit=limit, offset=offset)

    @router.get("/{identifier}", response_model=DatasetRecord)
    def info(identifier: UUID):
        return registry.record(identifier)

    @router.get("/{identifier}/open", response_model=DatasetRecord)
    def open_dataset(identifier: UUID):
        return registry.open_record(identifier)

    @router.get("/{identifier}/preview", response_model=PreviewResponse | ColorPreview)
    def preview(identifier: UUID, band: int | None = Query(None, ge=0), size: Literal["preview", "full"] = "preview",
                stretch: Literal["auto", "none"] = "auto", bands: str | None = None):
        with cube_locks[identifier.int % len(cube_locks)], render_slots:
            try:
                ds, _ = registry.readable(identifier, raw=False)
                signature = source_stamp(ds)
                result = render(ds, signature, identifier, band, size, stretch, bands)
                if source_stamp(ds) != signature:
                    raise DataError('SOURCE_CHANGED', '源文件在生成预览时变化，请重新核对')
                return result
            except OSError as error:
                invalidate({str(identifier)})
                raise DataError('SOURCE_CHANGED', '预览源文件不可用，请重新核对') from error
            except DataError as error:
                if error.code == "SOURCE_CHANGED":
                    invalidate({str(identifier)})
                raise

    def render(ds, signature, identifier, band, size, stretch, bands):
        if (band is None) == (bands is None):
            raise DataError("INVALID_REQUEST", "band 与 bands 必须且只能指定一个")
        stride = 1 if size == "full" else max(1, math.ceil(max(ds.shape[:2]) / MAX_PREVIEW_SIDE))
        rows, columns = range(0, ds.shape[0], stride), range(0, ds.shape[1], stride)
        if bands is not None:
            fallback = False
            if bands == 'auto':
                feature_key = (str(identifier), FEATURECOLOR_ALGO_VERSION)
                with display_lock:
                    cached = feature_cache.get(feature_key)
                if cached is None or cached[0] != signature:
                    started = perf_counter()
                    cached = signature, select_feature_bands(ds, ds.shape, ds.wavelengths)
                    with display_lock:
                        feature_cache[feature_key] = cached
                        if len(feature_cache) > 1024:
                            feature_cache.popitem(last=False)
                    logging.getLogger(__name__).debug('display_feature_cache_miss duration_ms=%.3f', (perf_counter()-started)*1000)
                *rgb_values, fallback = cached[1]
                rgb = tuple(rgb_values)
            else:
                try:
                    rgb = tuple(int(value) for value in bands.split(','))
                except ValueError as error:
                    raise DataError("INVALID_BANDS", "bands 必须是三个不同波段索引") from error
            if len(rgb) != 3 or len(set(rgb)) != 3 or any(b < 0 or b >= ds.shape[2] for b in rgb):
                raise DataError("INVALID_BANDS", "bands 必须是范围内三个不同波段，顺序对应R/G/B")
            key = (str(identifier), signature, rgb, stretch, size)
            with display_lock:
                if key in png_cache:
                    png_cache.move_to_end(key)
                    return png_cache[key].model_copy(update={'fallback': fallback})
            started = perf_counter()
            image = ds.read_subimage(rows, columns, list(rgb))
            result = ColorPreview(id=identifier, band=rgb[0], bands=rgb,
                wavelengths=[ds.wavelengths[b] for b in rgb] if ds.wavelengths else [], fallback=fallback,
                width=image.shape[1], height=image.shape[0], png_base64=encode_rgb(image, stretch))
            remember(key, result)
            logging.getLogger(__name__).debug("display_rgb_cache_miss duration_ms=%.3f", (perf_counter()-started)*1000)
            return result
        key = (str(identifier), signature, band, stretch, size)
        with display_lock:
            if key in png_cache:
                png_cache.move_to_end(key)
                return png_cache[key]
        image = ds.read_subimage(rows, columns, [band])[:, :, 0]
        gray = map_values(image, stretch)
        result = PreviewResponse(id=identifier, band=band, width=gray.shape[1], height=gray.shape[0], png_base64=png_gray(gray))
        remember(key, result)
        return result

    @router.post("/{identifier}/spectra/mean", response_model=MeanSpectrum)
    def spectra_mean(identifier: UUID, region: RegionRequest):
        # Ignore region.raw, including a dataset registered with default raw=True.
        ds, _ = registry.readable(identifier, raw=False)
        rows, cols = region_bounds(ds, region)
        count = len(rows)*len(cols)
        if count > 1_000_000:
            raise DataError("REGION_TOO_LARGE", "均值谱区域不得超过1000000个像素", count=count)
        mean, all_nan = region_mean(ds, region)
        return MeanSpectrum(id=identifier, shape=(len(rows), len(cols)), count=count,
            mean=[float(value) if np.isfinite(value) else None for value in mean],
            nan_bands=np.flatnonzero(all_nan).tolist())

    @router.post("/{identifier}/band/{i}", response_model=BandResponse)
    def band(identifier: UUID, i: int, region: RegionRequest):
        ds, raw = registry.readable(identifier, region.raw)
        rows, cols = region_bounds(ds, region)
        if len(rows) * len(cols) > MAX_JSON_VALUES:
            raise DataError("REGION_TOO_LARGE", "JSON波段区域超过65536个数值；请缩小区域")
        values = ds.read_subimage(list(rows), list(cols), [i])[:, :, 0]
        return BandResponse(id=identifier, band=i, shape=values.shape, raw=raw, values=json_values(values))

    @router.post("/{identifier}/region", response_model=RegionResponse)
    def region(identifier: UUID, region: RegionRequest):
        ds, raw = registry.readable(identifier, region.raw)
        rows, cols = region_bounds(ds, region)
        if len(rows) * len(cols) * ds.shape[2] > MAX_JSON_VALUES:
            raise DataError("REGION_TOO_LARGE", "JSON立方体区域超过65536个数值；请缩小区域")
        values = ds.read_region(region.l0, region.l1, region.s0, region.s1)
        return RegionResponse(id=identifier, shape=values.shape, raw=raw, values=json_values(values))

    return router
