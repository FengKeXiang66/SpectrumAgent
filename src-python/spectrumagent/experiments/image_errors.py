"""Read-only classification diagnostics from the evaluated rows of one archive."""
from collections import Counter, defaultdict
import json
import os
from pathlib import PureWindowsPath
from zipfile import BadZipFile

import numpy as np

from spectrumagent.data import DataError
from spectrumagent.storage import guard
from .sample_evaluation import origin_rows


def _sampled_images(spec):
    # A generic CSV source or a batch identifier need not represent one image.
    return (spec.get('kind') == 'managed_v1' and spec.get('csv_group_kind') == 'source'
            and bool((spec.get('spectrum') or {}).get('sampling')))


def supported_roles(config):
    return [role for role in ('train', 'test') if config.get('classes') and
            ((config.get(role) or {}).get('kind') == 'roi_images' or _sampled_images(config.get(role) or {}))]


def _images(config, role):
    members = config[role]['members']
    evidence = config.get('workspace_evidence') or {}
    refs = evidence.get('sides', {}).get(role, [])
    selected = {row['roi_ref']: row for row in evidence.get('selection', [])}
    images = {}
    for index, member in enumerate(members):
        path = member['header_path']
        row = selected.get(refs[index], {}) if len(refs) == len(members) else {}
        # A basename is for local display only. Distinct directories may share it.
        images.setdefault(os.path.normcase(path), dict(
            index=index + 1, number=row.get('number'), name=PureWindowsPath(path).stem))
    return images


def _group(config, role, score, truth, predicted, origins, *, source_names=None):
    if truth.shape != (score['n'],) or predicted.shape != truth.shape:
        raise ValueError
    sampled = _sampled_images(config[role])
    images = {} if sampled else _images(config, role)
    labels = score['confusion_labels']
    known = set(labels)
    if known != {int(label) for label in config['classes']} or len(known) != len(labels):
        raise ValueError
    counts = defaultdict(Counter)
    sources = {}
    for actual, guess, origin in zip(truth, predicted, origins, strict=True):
        source = origin['source']
        if not isinstance(source, str) or not source:
            raise ValueError
        if source not in sources:
            if sampled:
                # IDs in archived origins are opaque. Never normalize them as paths,
                # open original files, or merge different IDs with the same display name.
                index = len(images) + 1
                images[source] = dict(index=index, number=None,
                                      name=(source_names or {}).get(source, f'来源 {index}'))
                sources[source] = source
            else:
                sources[source] = os.path.normcase(source)
        key = sources[source]
        if key not in images or actual not in known or guess not in known:
            raise ValueError
        counts[key, int(actual)][int(guess)] += 1

    totals = defaultdict(Counter)
    rows = []
    for (key, label), predictions in counts.items():
        totals[label].update(predictions)
        correct = predictions[label]
        n = sum(predictions.values())
        rows.append(dict(**images[key], label=label, n=n, correct=correct, wrong=n-correct,
                         destinations=[dict(label=target, count=count)
                                       for target, count in predictions.most_common() if target != label]))
    if ([[totals[a][b] for b in labels] for a in labels] != score['confusion']
            or sum(totals[a][a] for a in labels) != score['correct']):
        raise ValueError
    rows.sort(key=lambda row: (-row['wrong'], row['index'], row['label']))
    return dict(role=role, evaluation_unit=score['evaluation_unit'], purpose=score['purpose'],
                n=score['n'], correct=score['correct'], rows=rows)


def image_errors(service, record, role):
    if role not in supported_roles(record['config']):
        raise DataError('EXPERIMENT_RESULT_NOT_READY', '所选数据没有按原图归档的分类结果，无法逐图统计。')
    identifier = record['experiment_id']

    def artifact(name):
        return guard.io_path(service.artifact(identifier, name))

    try:
        config = json.loads(artifact('config.json').read_text('utf-8'))
        if config != record['config']:
            raise ValueError
        score = json.loads(artifact('metrics.json').read_text('utf-8'))[role]
        with np.load(artifact(role + '_predictions.npz'), allow_pickle=False) as saved:
            truth, prediction = saved['truth'], saved['prediction']
        names = None
        if _sampled_images(config[role]):
            from backend.database import connect_database
            from spectrumagent.api.registry import DatasetRegistry, display_names
            with connect_database(service.paths.database) as db:
                names = display_names(DatasetRegistry._labels(db))
        return _group(config, role, score, truth, prediction,
                      origin_rows(artifact(role + '_origins.json')), source_names=names)
    except (ValueError, KeyError, TypeError, OSError, BadZipFile, EOFError) as exc:
        raise DataError('EXPERIMENT_ARTIFACT_CHANGED', '归档来源、预测与混淆矩阵无法核对，未生成逐图统计。') from exc
