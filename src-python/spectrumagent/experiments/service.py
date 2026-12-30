"""A fixed-parameter train/test run, independent of conversational orchestration."""
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import platform
from threading import Lock, RLock
from time import sleep
from uuid import UUID, uuid4
import warnings

import numpy as np
from threadpoolctl import threadpool_limits

from spectrumagent.data import DataError
from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.storage import guard as storage
from .inputs import CheckedStream, check_sources, check_split, enforce_split, load_input, record_source, sha256, split_preflight
from .classifiers import SCORE_DEFINITIONS, fit_estimator, make_estimator, responses_for, svm_convergence_warning, svm_not_converged
from .pipeline import SpectralPipeline
from .report import curve_plot, html_report, importance_plot, metrics, representative_curves, wavelength_importance
from .schema import ExperimentConfig, TrainingSampling


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2)


_JSON_LOCKS=tuple(RLock() for _ in range(16))


def _json_lock(path):
    # Bounded stripes avoid a lock object for every historical artifact. Keep a
    # poller from repeatedly opening the destination during atomic replacement.
    return _JSON_LOCKS[hash(os.path.normcase(os.path.abspath(path)))%len(_JSON_LOCKS)]


@storage.logical_errors()
def read_json(path):
    """Read a complete status snapshot, tolerating transient Windows sharing."""
    with _json_lock(path):
        for attempt in range(6):
            try:return json.loads(storage.io_path(Path(path).absolute()).read_text('utf-8'))
            except PermissionError:
                if os.name!='nt' or attempt==5:raise
                sleep(.01*(attempt+1))


def write_json(path, value):
    with _json_lock(path):return _write_json(path,value)


def _write_json(path, value):
    # Keep the destination lock through sharing retries and publication.
    with storage.atomic_output(path, kind='EXPERIMENT_JSON', encoding='utf-8', attempts=6) as stream:
        stream.write(encode(value))


def save_arrays(path, *, check=None, **arrays):
    with storage.atomic_output(path, kind="EXPERIMENT_ARRAYS") as stream:
        np.savez_compressed(CheckedStream(stream,check) if check else stream, **arrays)


class ExperimentModel:
    """Only self-produced trusted joblib artifacts should be loaded by callers."""
    def __init__(self, config):
        self.config = config
        self.pipeline = SpectralPipeline(config.preprocessing, **config.mask_options)
        self.classes_ = np.asarray(sorted(config.classes), dtype=np.int64)
        self.score_definition = SCORE_DEFINITIONS[config.model.kind]
        self.estimator = make_estimator(config.model.kind, config.model.model_dump())

    def fit(self, X, y, *, check=None):
        components = getattr(self.config.model, "n_components", None)
        features = self.pipeline.fit_transform(X, y, default_components=components,
                                               wavelengths_nm=self.config.wavelengths_nm)
        kind = getattr(self.config.model, "kind", "plsda")
        if kind in ("plsda","plsr"):
            rank = int(np.linalg.matrix_rank(features-features.mean(axis=0)))
            if components > min(rank, len(X)-1, features.shape[1]):
                raise DataError("EXPERIMENT_LV_INVALID", "潜变量数量超出训练样本或特征秩", rank=rank)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            fit_estimator(self.estimator, kind, features, y, self.classes_, check=check)
        self.fit_warnings = [str(item.message) for item in caught]
        if kind=="svr" and self.estimator.fit_status_:
            self.fit_warnings.append("SVR 达到最大迭代次数仍未收敛")
        if kind == "cnn1d":
            self.fit_warnings.extend(self.estimator.fit_warnings_)
        if kind == "svm" and svm_not_converged(self.estimator, caught):
            self.fit_warnings.append(svm_convergence_warning(self.estimator.max_iter) + '。')
        return features

    def decision_function(self, X, wavelengths_nm):
        if not np.array_equal(wavelengths_nm, self.config.wavelengths_nm):
            raise DataError("EXPERIMENT_AXIS_INVALID", "预测波长与训练波长不一致", reason_code='predict_axis_mismatch')
        X = np.asarray(X)
        if X.ndim != 2 or X.shape[1] != len(wavelengths_nm) or not np.isfinite(X).all():
            raise DataError("EXPERIMENT_INPUT_INVALID", "预测需有限且维度匹配的数值光谱")
        features = self.pipeline.transform(X)
        return self._responses(features)

    def _responses(self, features):
        return responses_for(self.estimator, getattr(self.config.model, "kind", "plsda"), features, self.classes_)

    def predict_pixels(self, X, wavelengths_nm):
        """ENVI classification only. Preserve the input row mapping for exclusion masks."""
        if not np.array_equal(wavelengths_nm, self.config.wavelengths_nm):
            raise DataError("EXPERIMENT_AXIS_INVALID", "预测波长与训练波长不一致", reason_code='predict_axis_mismatch')
        features, valid = self.pipeline.transform(X, skip_degenerate=True)
        if not len(features):
            return self.classes_[:0], valid
        scores = self._responses(features)
        return self.classes_[scores.argmax(axis=1)], valid

    def predict(self, X, wavelengths_nm):
        if getattr(self,"score_definition",None) == "continuous_estimate":
            return self.decision_function(X,wavelengths_nm)[:,0]
        return self.classes_[self.decision_function(X, wavelengths_nm).argmax(axis=1)]


class ExperimentService:
    def __init__(self, paths):
        self.paths = paths
        self.lock = Lock()
        from .archive import ExperimentArchive
        self.archive = ExperimentArchive(self)
        from .sample_evaluation import SampleEvaluations
        self.sample_evaluations = SampleEvaluations(self)

    @property
    def root(self):
        return self.paths.experiment_archive

    def archive_roots(self):
        guard = storage.for_database(self.paths.database)
        return tuple(dict.fromkeys([*(root / 'experiments' for root in guard.project_outputs.values()),
                                    self.paths.credential_root / 'experiments']))

    def folder(self, identifier):
        try:
            if str(UUID(identifier)) != identifier:
                raise ValueError()
        except (ValueError, AttributeError, TypeError):
            raise DataError("EXPERIMENT_NOT_FOUND", "实验编号无效") from None
        root = self.root
        if projects._maintenance.get():
            root = next((base for base in self.archive_roots() if storage.io_path(base / identifier).is_dir()), root)
        folder = root / identifier
        if storage.io_path(folder).exists():
            with connect_database(self.paths.database) as db:
                projects.require(db, 'experiment', identifier)
        if storage.resolved_path(folder).parent != storage.resolved_path(root):
            raise DataError('EXPERIMENT_NOT_FOUND', '实验目录越界')
        return folder

    def get(self, identifier):
        with connect_database(self.paths.database) as db:
            projects.require(db, 'experiment', identifier)
        folder = self.folder(identifier)
        try:
            status = read_json(folder / "status.json")
        except FileNotFoundError:
            error = DataError("EXPERIMENT_NOT_FOUND", "实验不存在")
            error.status_code = 404
            raise error from None
        if status["status"] == "succeeded":
            result = read_json(folder / "result.json")
            config = result.get('config') or {}
            if 'csv_partition' not in result and (config.get('train') or {}).get('csv_group_kind'):
                from spectrumagent.provenance import Sources, ref
                from .sources import csv_partition
                with connect_database(self.paths.database) as db:
                    book = Sources(db)
                    uses = book.upstream(ref('experiment', identifier)).items
                    result['csv_partition'] = csv_partition(book, uses, config['test_usage'])
            return result
        return status

    def artifact(self, identifier, name, *, check=None):
        result = self.get(identifier)
        manifest = result.get("artifacts", {})
        if name not in manifest:
            raise DataError("EXPERIMENT_ARTIFACT_NOT_FOUND", "实验产物不存在")
        path = self.folder(identifier) / name
        physical = storage.io_path(path)
        if not physical.is_file() or sha256(physical,check) != manifest[name]["sha256"]:
            raise DataError("EXPERIMENT_ARTIFACT_CHANGED", "实验产物缺失或校验失败")
        return path

    def acquire_compute(self):
        # BLAS thread limits are process-wide. Reserve before consuming a confirmation.
        if not self.lock.acquire(blocking=False):
            raise DataError("EXPERIMENT_BUSY", "另有训练、推理或寻优任务正在运行，请等待完成或取消后再次确认")

    def run(self, config: ExperimentConfig, *, expected_sources=None, progress=None, on_detail=None):
        self.acquire_compute()
        try:
            return self._run_reserved(config, expected_sources=expected_sources, progress=progress, on_detail=on_detail)
        finally:
            self.lock.release()

    def _run_reserved(self, config, *, expected_sources=None, progress=None, on_detail=None, source_claim=None):
        from .evaluation_definition import normalize_config
        try:
            config = normalize_config(config)
        except ValueError as error:
            raise DataError('EXPERIMENT_EVALUATION_INVALID', '请核对实物定义、ENVI输入及完整分组表；训练未启动') from error
        from spectrumagent.annotation.palette import model_colors
        config = config.model_copy(update={'class_colors': model_colors(self.paths.database, config)})
        if config.training_sampling is not None:
            config = config.model_copy(update={'training_sampling':None})
        identifier = str(uuid4())
        folder = None
        created = False
        started = datetime.now(timezone.utc).isoformat()
        def advance(phase):
            write_json(folder / 'status.json', {'experiment_id': identifier, 'status': 'running',
                       'phase': phase, 'started_at': started})
            if progress:
                progress(phase)
        try:
            with connect_database(self.paths.database) as db:
                projects.register(db, 'experiment', identifier)
            folder = self.folder(identifier)
            storage.mkdir(folder, parents=True)
            created = True
            write_json(folder / "config.json", config.model_dump(mode="json"))
            if on_detail:
                on_detail(experiment_id=identifier)
            advance('checking')
            with threadpool_limits(limits=2):
                options = {}
                if expected_sources is not None:
                    options['expected_sources'] = expected_sources
                options['progress'] = advance
                if on_detail:
                    options['on_detail'] = on_detail
                result = self._execute(identifier, folder, config, source_claim=source_claim, **options)
            advance('reporting')
            write_json(folder / "status.json", {"experiment_id": identifier, "status": "succeeded",
                       'started_at': started, 'finished_at': datetime.now(timezone.utc).isoformat()})
            if not source_claim or not source_claim[2]:
                from .sources import published
                with connect_database(self.paths.database) as db:
                    published(db, result)
            return result
        except Exception as error:
            failure = error if isinstance(error, DataError) else DataError("EXPERIMENT_FAILED", "数值实验失败", reason=str(error))
            if created:
                try:
                    write_json(folder / "status.json", {"experiment_id": identifier, "status": "cancelled" if failure.code == 'EXPERIMENT_CANCELLED' else "failed", "error": failure.as_dict(),
                               'started_at': started, 'finished_at': datetime.now(timezone.utc).isoformat()})
                except Exception:
                    logging.getLogger(__name__).warning('EXPERIMENT_FAILURE_STATUS_WRITE_FAILED')
            raise DataError(failure.code, failure.payload.detail, **{**failure.payload.context, "experiment_id": identifier}) from error

    @storage.logical_errors()
    def _execute(self, identifier, folder, config, *, expected_sources=None, progress=None, on_detail=None, source_claim=None):
        if progress:
            progress('preparing')
        split_source = {}
        if config.split_manifest:
            from .group_split import load_saved_plan, manifest_path
            reference = config.split_manifest
            try:
                path = manifest_path(self.paths.exports, reference.split_id)
                sides = load_saved_plan(path, reference.sha256)
                for role, title in (('train', '训练'), ('test', '测试')):
                    spec = getattr(config, role)
                    expected = [(row['hdr'], row['img'], row['annotation'], row['sample_id'] or row['hdr'])
                                for row in sides[title]]
                    if spec.kind != 'roi_images' or expected != [
                            (member.header_path, member.data_path, member.roi_path, member.sample_id)
                            for member in spec.members]:
                        raise ValueError('训练与测试图像必须与已保存划分一致')
                record_source(path, split_source)
                split_bytes = path.read_bytes()
                if hashlib.sha256(split_bytes).hexdigest() != reference.sha256:
                    raise ValueError('划分清单已变化，请重新加载并审阅')
            except (OSError, ValueError, KeyError, TypeError) as error:
                raise DataError('EXPERIMENT_INPUT_CHANGED', str(error)) from error
        def prepare(role):
            spec = getattr(config, role)
            if spec.kind == 'managed_v1':
                if role != 'train' or not source_claim or expected_sources is None:
                    raise DataError('INVALID_SPLIT', '受管训练须通过当前已审阅的草稿提交。', reason_code='reviewed_submission_required')
                return load_input(spec, config.wavelengths_nm, config.classes, local=self.paths, claim=source_claim,
                                  **config.mask_options)
            if on_detail:
                def input_progress(**details):
                    on_detail(**({'role':role, **details} if details else {}))
                return load_input(spec, config.wavelengths_nm, config.classes, progress=input_progress,
                                  local=self.paths, **config.mask_options)
            return load_input(spec, config.wavelengths_nm, config.classes, local=self.paths, **config.mask_options)

        def fit_training(train):
            if config.classes and set(train.y.tolist()) != set(config.classes):
                raise DataError("EXPERIMENT_CLASSES_MISSING", "训练数据必须覆盖所有声明类别")
            model = ExperimentModel(config)
            if progress:
                progress('training')
            features = (model.fit(train.X, train.y, check=on_detail) if config.model.kind == "cnn1d"
                        else model.fit(train.X, train.y))
            return model, features

        has_test = config.test is not None
        managed = (self.paths.exports / 'workspace-training').resolve()
        specs = (config.train, config.test) if has_test else (config.train,)
        workspace = any(Path(m.roi_path).resolve().parent.parent == managed
                        for spec in specs for m in getattr(spec, 'members', []))
        if (workspace or config.workspace_evidence) and not (workspace and config.workspace_evidence and source_claim):
            raise DataError('INVALID_SPLIT', '工作台标注训练须通过已审阅的工作台草稿提交。', reason_code='reviewed_submission_required')
        accesses = []
        if workspace:
            from .workspace_evidence import record_access, validate_config
            hashes, checks = split_preflight(config)
            validate_config(config, hashes=hashes)
            enforce_split(config.test_usage, checks)
            if expected_sources != hashes:
                raise DataError('EXPERIMENT_INPUT_CHANGED', '输入版本已变化，请重新审阅。')
            accesses.append(record_access(self.paths.database, config.workspace_evidence, identifier, 'fit'))
        train = prepare('train')
        managed_test = config.train.kind == 'managed_v1' and has_test
        if config.train.kind == 'managed_v1':
            if expected_sources != {p: entry['sha256'] for p, entry in train.sources.items()}:
                raise DataError('EXPERIMENT_INPUT_CHANGED', '训练快照已变化，请重新审阅。')
            from .managed_archive import capture, FILE
            write_json(folder / FILE, capture(self.paths, config))
        if train.sampling:
            config = config.model_copy(update={'training_sampling':TrainingSampling.model_validate(train.sampling)})
            write_json(folder / 'config.json', config.model_dump(mode='json'))
        if workspace or managed_test:
            # Freeze all learned transforms, selected bands and model parameters before loading the holdout.
            model, train_features = fit_training(train)
            if has_test:
                if workspace:
                    accesses.append(record_access(self.paths.database, config.workspace_evidence, identifier, config.test_usage))
                if progress:
                    progress('testing')
        if managed_test:
            from .managed import evaluate_input
            test = evaluate_input(self.paths, config, source_claim, identifier)
        else:
            test = prepare('test') if has_test else None
        if config.split_manifest and test is not None:
            for title, data in (('训练',train),('测试',test)):
                for row in sides[title]:
                    if row.get('img_sha256') and data.sources[row['img']]['sha256'] != row['img_sha256']:
                        raise DataError('EXPERIMENT_INPUT_CHANGED', 'IMG 内容与配对清单不一致，请重新配对。')
        source_manifest = {**train.sources, **(test.sources if test is not None else {}), **split_source}
        if not managed_test and expected_sources is not None and {key: item['sha256'] for key, item in source_manifest.items()} != expected_sources:
            raise DataError('EXPERIMENT_INPUT_CHANGED', '实验输入自方案核验后发生变化，请重新检查并展示方案')
        _, split_checks = split_preflight(config, source_manifest, local=self.paths)
        if test is not None:
            split_checks = check_split(split_checks, train, test)
            enforce_split(config.test_usage, split_checks)
        external_sources = []
        for item in source_manifest.values():
            if config.train.kind == 'managed_v1' or item['path'] in split_source:
                continue
            path = Path(item['path'])
            # Replays are managed outputs. External-input registration would reject
            # their location inside the workspace. Verify the owning run and digest.
            replay_root = (self.paths.exports / 'center-replays').resolve()
            if path.parent.parent == replay_root:
                from .center_replay import verified_output
                item['center_replay_id'] = verified_output(path, item['sha256'])
            elif path.parent.parent == (self.paths.exports/'workspace-training').resolve():
                from .workspace_training import verified_output
                item['annotation_snapshot_id'] = verified_output(path, item['sha256'])
            elif path.parent.parent == (self.paths.exports/'csv-training').resolve():
                from .csv_training import verified_output
                item['csv_snapshot_id'] = verified_output(path, item['sha256'], self.paths.database)
            elif path.parent.parent == (self.paths.exports/'archive-splits').resolve():
                from .archive_split import verify_snapshot
                digests = {spec.archive_split_manifest_sha256 for spec in specs
                           if spec.kind == 'npz' and spec.archive_split_manifest_sha256 and
                           any(Path(value).resolve() == path for value in spec.paths)}
                item['archive_split_id'] = verify_snapshot(path, item['sha256'],
                                                           next(iter(digests)) if len(digests) == 1 else None,
                                                           self.paths.database)
            else:
                external_sources.append(path)
        if external_sources:
            storage.for_database(self.paths.database).add_sources(external_sources)
        if config.classes and set(train.y.tolist()) != set(config.classes):
            raise DataError("EXPERIMENT_CLASSES_MISSING", "训练数据必须覆盖所有声明类别")
        if split_source:
            with storage.atomic_output(folder / 'split_plan.json', kind='EXPERIMENT_SPLIT') as stream:
                stream.write(split_bytes)
        write_json(folder / "sources.json", source_manifest)
        from .sources import training, inputs
        members = inputs(self.paths, config.train, train.sources, 'train', train.member_data)
        if test is not None:
            members += inputs(self.paths, config.test, test.sources, config.test_usage, test.member_data)
        members += inputs(self.paths, None, split_source, 'split_manifest')
        partition = training(self.paths.database, identifier, config, members, source_claim)
        if not workspace and not managed_test:
            model, train_features = fit_training(train)
            if has_test and progress:
                progress('testing')
        elif workspace:
            split_checks.update(workspace_audit=config.workspace_evidence['audit'], accesses=accesses)
        role_sets = [("train", train, train_features)]
        if test is not None:
            test_features = model.pipeline.transform(test.X)
            role_sets.append(("test", test, test_features))
        predictions, scores, summaries, curves = {}, {}, {}, {}
        for role, data, features in role_sets:
            responses = np.concatenate([model.decision_function(data.X[start:start+8192], config.wavelengths_nm)
                                        for start in range(0, len(data.X), 8192)])
            prediction = model.classes_[responses.argmax(axis=1)] if config.classes else responses[:,0]
            predictions[role] = prediction
            scores[role] = metrics(data.y, prediction, config.classes, config.additional_metrics)
            scores[role].update(evaluation_unit=data.unit, purpose="training_fit" if role == "train" else config.test_usage)
            summaries[role] = {"observations": len(data.y), "excluded_centers": data.excluded,
                               "class_counts": {str(label): int((data.y == label).sum()) for label in sorted(config.classes)}}
            save_arrays(folder / (role + "_prepared.npz"), X=data.X, y=data.y, wavelengths_nm=config.wavelengths_nm)
            save_arrays(folder / (role + "_predictions.npz"), truth=data.y, prediction=prediction, responses=responses,
                        classes=model.classes_)
            if data.sampling:
                summaries[role]['sampling'] = data.sampling
            write_json(folder / (role + "_origins.json"),
                       {'sampling':data.sampling, 'origins':data.origins} if data.sampling else data.origins)
        if progress:
            progress('reporting')
        processed_wavelengths = model.pipeline.output_wavelengths(config.wavelengths_nm)
        axis = processed_wavelengths if processed_wavelengths is not None else list(range(1, train_features.shape[1]+1))
        for role, data, features in role_sets:
            for stage, matrix, x_axis in (("input", data.X, config.wavelengths_nm), ("processed", features, axis)):
                name = role + "_" + stage
                curves[name] = representative_curves(matrix, data.y, config.classes, x_axis)
                with storage.atomic_output(folder / (name+".png"), kind="EXPERIMENT_PLOT") as stream:
                    curve_plot(curves[name], stream, name)
        if config.task_type=='regression':
            from .report import regression_plots
            regression_plots(folder,train.y,test.y if test is not None else None,predictions)
        import joblib
        import scipy
        import sklearn

        model_path = folder / "model.joblib"
        with storage.atomic_output(model_path, kind="EXPERIMENT_MODEL") as stream:
            joblib.dump(model, stream)
        # Exercise the exact saved artifact before declaring this run complete.
        reloaded = joblib.load(storage.io_path(model_path))
        for role, data, _ in role_sets:
            actual = np.concatenate([reloaded.predict(data.X[start:start+8192], config.wavelengths_nm)
                                     for start in range(0, len(data.X), 8192)])
            if not np.array_equal(actual, predictions[role]):
                raise DataError("EXPERIMENT_MODEL_INVALID", "保存后模型预测与运行结果不同")
        check_sources(source_manifest, on_detail)
        config_document = config.model_dump(mode="json")
        result = {"experiment_id": identifier, "model_id": identifier, "status": "succeeded", "protocol": "explicit_train_test_v1",
                  "created_at": datetime.now(timezone.utc).isoformat(), "config": config_document,
                  "config_sha256": hashlib.sha256(encode(config_document).encode()).hexdigest(),
                  "spatial_policy_version": 1, "model_sha256": sha256(storage.io_path(model_path)), "score_definition": getattr(model, "score_definition", SCORE_DEFINITIONS["plsda"]),
                  "task_type":config.task_type, "metrics": scores, "datasets": summaries, "fit_warnings": model.fit_warnings,
                  "split_checks": split_checks,
                  "environment": {"python": platform.python_version(), "numpy": np.__version__,
                                  "scipy": scipy.__version__, "sklearn": sklearn.__version__, "joblib": joblib.__version__},
                  "code_sha256": {p.name: sha256(p) for p in sorted(Path(__file__).parent.glob("*.py"))}}
        if partition:
            result['csv_partition'] = partition
        if config.model.kind == "cnn1d":
            result["environment"].update(torch=model.estimator.torch_version_, cnn1d_device=model.estimator.training_device_)
        if processed_wavelengths is not None:
            result["processed_wavelengths_nm"] = processed_wavelengths
            importance = wavelength_importance(model.estimator, processed_wavelengths, config.classes)
            if importance is not None:
                summary = {key: importance[key] for key in ("method", "band_count", "above_one_count", "top_wavelengths") if key in importance}
                if any(step.op == "band_select" for step in config.preprocessing):
                    summary["selected_wavelengths_nm"] = processed_wavelengths
                    importance["selected_wavelengths_nm"] = processed_wavelengths
                result["wavelength_importance"] = summary
                write_json(folder / "wavelength_importance.json", importance)
                with storage.atomic_output(folder / "wavelength_importance.png", kind="EXPERIMENT_PLOT") as stream:
                    importance_plot(importance, stream, importance["title"])
        write_json(folder / "curves.json", curves)
        write_json(folder / "metrics.json", scores)
        figures = []
        if any((m.get('region_split') or {}).get('spatial') for m in config_document['train'].get('members', [])):
            from .spatial_split import report_maps
            for name, data, caption in report_maps(config_document, source_manifest, self.paths.exports):
                if name:
                    with storage.atomic_output(folder / name, kind="EXPERIMENT_PLOT") as stream:
                        stream.write(data)
                figures.append((name, caption))
        with storage.atomic_output(folder / "report.html", kind="EXPERIMENT_REPORT", encoding="utf-8") as stream:
            stream.write(html_report(result, figures))
        result["artifacts"] = {p.name: {"sha256": sha256(p), "bytes": p.stat().st_size}
                               for p in sorted(storage.io_path(folder).iterdir())
                               if p.name not in ("status.json", "result.json") and not p.name.endswith('.tmp') and p.is_file()}
        write_json(folder / "result.json", result)
        return result
