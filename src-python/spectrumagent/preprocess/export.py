"""TASK-32: explicit, bounded ENVI export using the completed run's frozen report."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re

import numpy as np
from pydantic import ValidationError

from spectrumagent.data import DataError
from spectrumagent.data.readers.binary import mapped_dataset
from spectrumagent.data.readers.header import normalize
from . import builtin_registry
from .operators.pca import transform
from .operators.reflectance import reflectance
from .registry import PreprocessError
from .schema import ReflectanceParams


FITTED_OPS = {"pca", "mnf", "ica"}
METHOD_A = FITTED_OPS | {"snv"}
METHOD_B = {"standardize", "continuum"}
METHOD_C = {"sg_smooth", "sg_derivative", "crop", "resample"}


def mismatch():
    return PreprocessError("EXPORT_CALIBRATION_MISMATCH", "report 冻结参数或校验字段不一致")


def canonical_hash(value):
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(text.encode("utf-8")).hexdigest()


def artifact_path(root, value):
    relative = PurePosixPath(value)
    if relative.is_absolute() or ".." in relative.parts or "\\" in value or ":" in value:
        raise DataError("INVALID_ARTIFACT_PATH", "产物须为 POSIX 相对路径")
    root = Path(root).resolve()
    target = root.joinpath(*relative.parts).resolve()
    if not target.is_relative_to(root):
        raise DataError("INVALID_ARTIFACT_PATH", "产物路径越出输出根")
    return target


class ReportReplay:
    def __init__(self, report):
        self.report = report
        if any(step["op"] in {"msc", "emsc"} for step in report["steps"]):
            raise PreprocessError("EXPORT_OPERATOR_NOT_REPLAYABLE", "此算子暂不支持冻结重放",
                                  reason="参考谱未随 report 落盘、阶段二未开放")
        self.steps, self.checks = [], []
        registry = builtin_registry()
        try:
            b01 = report["b01"]
            if set(b01["params"]) != set(ReflectanceParams.model_fields):
                raise mismatch()
            self.b01_params = ReflectanceParams.model_validate(b01["params"]).model_dump()
            self.b01_meta = b01["meta"]
            for step in report["steps"]:
                op, meta = step["op"], step["meta"]
                if op not in METHOD_A | METHOD_B | METHOD_C:
                    raise mismatch()
                entry = registry.resolve(op, step["version"])
                params = entry.model.model_validate(step["params"]).model_dump()
                method_class = "A" if op in METHOD_A else "B" if op in METHOD_B else "C"
                if method_class == "A" and meta["method"] != op:
                    raise mismatch()
                if method_class == "B" and meta["method"] != params["method"]:
                    raise mismatch()
                if op == "standardize":
                    fitted = meta["fitted"]
                    if params["method"] in {"area", "vector"}:
                        if fitted != []:
                            raise mismatch()
                    else:
                        keys = {"mean", "std"} if params["method"] == "standard" else {"min", "max"}
                        if not fitted or any(set(row) != keys for row in fitted):
                            raise mismatch()
                check = {"op": op, "version": step["version"], "method_class": method_class,
                         "method_check": "not_applicable" if method_class == "C" else "matched"}
                if "axis_len" not in meta:
                    if "axis_sha256" in meta or op in FITTED_OPS | {"crop", "resample"}:
                        raise mismatch()
                    check.update(axis_branch=1, axis_len=None, axis_sha256=None, axis_digest_match=None)
                elif meta["axis_len"] is None:
                    if meta["axis_sha256"] is not None or op not in FITTED_OPS:
                        raise mismatch()
                    check.update(axis_branch=2, axis_len=None, axis_sha256=None, axis_digest_match=None)
                else:
                    if (op not in {"crop", "resample"} or type(meta["axis_len"]) is not int
                            or not isinstance(meta["axis_sha256"], str)
                            or re.fullmatch(r"[0-9a-f]{64}", meta["axis_sha256"]) is None):
                        raise mismatch()
                    if op == "crop":
                        source = np.asarray(params["source"], dtype=np.float64)
                        lo, hi = params["range"]
                        axis = source[(source >= lo) & (source <= hi)]
                    else:
                        axis = np.asarray(params["target"], dtype=np.float64)
                    digest = sha256(np.ascontiguousarray(axis).tobytes(order="C")).hexdigest()
                    if len(axis) != meta["axis_len"] or digest != meta["axis_sha256"]:
                        raise mismatch()
                    check.update(axis_branch=3, axis_len=len(axis), axis_sha256=digest, axis_digest_match=True)
                # No declaration in branch 1 does not establish an output axis.
                check["wavelengths_present"] = None if check["axis_branch"] == 1 else check["axis_branch"] == 3
                self.steps.append((op, params, meta, entry.impl, check))
                self.checks.append(check)
        except (KeyError, TypeError, ValueError, IndexError, ValidationError, DataError) as error:
            raise mismatch() from error
        frozen = [{"op": step["op"], "version": step["version"], "meta": step["meta"]}
                  for step in report["steps"] if step["op"] in FITTED_OPS
                  or (step["op"] == "standardize" and step["params"]["method"] in {"standard", "minmax"})]
        self.fit_signature = canonical_hash(frozen)

    def dimensions(self, input_bands):
        """Validate frozen structure, including every intermediate width."""
        bands = peak = input_bands
        try:
            if self.report['b01']['version'] != 1:
                raise mismatch()
            for op, params, meta, _, _ in self.steps:
                if op in FITTED_OPS:
                    mean = np.asarray(meta['mean'], dtype=np.float64)
                    loadings = np.asarray(meta['loadings'], dtype=np.float64)
                    if (mean.shape != (bands,) or loadings.shape != (bands, params['n_components'])
                            or not np.isfinite(mean).all() or not np.isfinite(loadings).all()):
                        raise mismatch()
                    bands = params['n_components']
                elif op in ('crop', 'resample'):
                    if len(params['source']) != bands:
                        raise mismatch()
                    bands = (sum(params['range'][0] <= v <= params['range'][1] for v in params['source'])
                             if op == 'crop' else len(params['target']))
                elif op == 'standardize' and params['method'] in ('standard', 'minmax'):
                    if len(meta['fitted']) != bands:
                        raise mismatch()
                if bands < 1:
                    raise mismatch()
                peak = max(peak, bands)
            axis = self.report.get('wavelengths')
            if axis is not None and len(axis) != bands:
                raise mismatch()
            return bands, peak
        except (KeyError, TypeError, ValueError, IndexError):
            raise mismatch() from None

    def apply(self, spectra):
        try:
            result, b01_meta = reflectance(spectra, deepcopy(self.b01_params))
            if any(b01_meta[key] != self.b01_meta[key] for key in ("branch", "guard")):
                raise mismatch()
            for op, params, meta, impl, check in self.steps:
                if op == "standardize" and params["method"] in {"standard", "minmax"}:
                    fitted = meta["fitted"]
                    if len(fitted) != result.shape[1]:
                        raise mismatch()
                    if params["method"] == "standard":
                        offset = np.asarray([row["mean"] for row in fitted], dtype=np.float64)
                        scale = np.asarray([row["std"] for row in fitted], dtype=np.float64)
                    else:
                        offset = np.asarray([row["min"] for row in fitted], dtype=np.float64)
                        scale = np.asarray([row["max"] for row in fitted], dtype=np.float64) - offset
                    if not np.isfinite(offset).all() or not np.isfinite(scale).all() or np.any(scale < 0):
                        raise mismatch()
                    zero = scale == 0
                    if zero.any() and params["zero_std"] == "error":
                        raise mismatch()
                    with np.errstate(divide="ignore", invalid="ignore"):
                        result = (result-offset)/scale
                    result[:, zero] = 0. if params["zero_std"] == "zeros" else np.nan
                elif op in FITTED_OPS:
                    mean = np.asarray(meta["mean"], dtype=np.float64)
                    loadings = np.asarray(meta["loadings"], dtype=np.float64)
                    if (mean.shape != (result.shape[1],) or loadings.ndim != 2
                            or loadings.shape[0] != result.shape[1] or loadings.shape[1] == 0
                            or not np.isfinite(mean).all() or not np.isfinite(loadings).all()):
                        raise mismatch()
                    result = np.concatenate([transform(row[None, :], mean, loadings) for row in result])
                    if result.shape[1] != loadings.shape[1]:
                        raise mismatch()
                else:
                    outputs = []
                    for row in result:
                        output = impl(row[None, :], deepcopy(params))
                        outputs.append(output[0] if isinstance(output, tuple) else output)
                    result = np.concatenate(outputs)
                if check["axis_branch"] == 3 and result.shape[1] != check["axis_len"]:
                    raise mismatch()
            return result
        except (KeyError, TypeError, ValueError, IndexError, DataError) as error:
            if isinstance(error, PreprocessError) and error.code == "EXPORT_CALIBRATION_MISMATCH":
                raise
            raise mismatch() from error


def replay_from_report(report, spectra):
    return ReportReplay(report).apply(spectra)


def raw_dataset(stored):
    """Bind registered physical metadata; source header is never a calibration source."""
    fields = dict(lines=stored.shape[0], samples=stored.shape[1], bands=stored.shape[2],
                  data_type=stored.dtype, interleave=stored.interleave,
                  byte_order=stored.metadata["byte_order"], header_offset=stored.metadata["header_offset"])
    return mapped_dataset(Path(stored.header_path), normalize(fields), stored.data_path, raw=True)


def envi_header(shape, wavelengths, *, precision="float64"):
    lines, samples, bands = shape
    if precision not in ("float64", "float32_lossy"):
        raise PreprocessError("INVALID_EXPORT_PRECISION", "ENVI 精度选项无效")
    code = 5 if precision == "float64" else 4
    text = (f"ENVI\nsamples = {samples}\nlines = {lines}\nbands = {bands}\n"
            f"data type = {code}\ninterleave = bsq\nbyte order = 0\nheader offset = 0\n"
            "data file = processed_cube.img\n")
    if wavelengths:
        text += "wavelength units = Nanometers\nwavelength = {" + ", ".join(repr(float(value)) for value in wavelengths) + "}\n"
    return text


def export_run(runner, identifier, *, precision="float64", missing_storage="summary_only", format="envi", scope="full_cube"):
    if scope == 'table':
        if missing_storage != 'summary_only':
            raise DataError('INVALID_EXPORT_MISSING_STORAGE', '样本表逐行缺失统计内嵌于元数据')
        from spectrumagent.exports.run_table import export
        return export(runner, str(identifier), format, precision)
    if scope != 'full_cube':
        raise DataError('INVALID_EXPORT_SCOPE', '导出范围无效')
    from spectrumagent.exports.service import cube
    return cube(runner, str(identifier), precision=precision, missing_storage=missing_storage, format=format)
