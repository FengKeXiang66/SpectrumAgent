"""Fixed-parameter ENVI compatibility. No pixel reads, tuning registration or predictions."""
from copy import deepcopy
from pathlib import Path

import numpy as np

from spectrumagent.data import DataError
from spectrumagent.storage import guard as storage
from . import foreground_sources as src, foreground_screen as screen
from .inference import probe_channels
from .inputs import file_snapshot
from .source_use import digest


def proposal(dialogue, owner, entry, letter):
    row, frozen = entry['row'], entry['frozen']
    document = deepcopy(row['document'])
    selected = entry['plans'][letter]
    document['input']['foreground'] = deepcopy(selected)
    config = dialogue.config(owner, row=row, document=document, preset=frozen['preset'])
    effective = config.model_dump(mode='json')
    expected = frozen['config'].model_dump(mode='json')
    expected['input']['foreground'] = selected
    src.require(effective == expected)
    return document, config


def outcome(entry, letter):
    """Retain scalar results for the very same fixed plan across image switches."""
    values = entry['plans'][letter]
    key = digest(values)
    records = dict(entry.get('previous_results', {}).get(key, {}))
    for i, image in entry['images'].items():
        result = image.get('results', {}).get(letter, {})
        if 'kept' not in result:
            records[i] = dict(error=image.get('error') or result.get('error') or '缺少完整试算依据')
            continue
        source = entry['sources'][i]
        h, w = source['shape'][:2]
        src.require(result['reasons'].shape == (h,w) and result['total'] == h*w
                    and result['kept'] + sum(result['counts']) == h*w
                    and result['kept'] + result['removed'] == h*w)
        records[i] = dict(kept=result['kept'], total=h*w, version=source['row']['version'])
    return records


def coverage(entry, letter):
    records = outcome(entry, letter)
    for i, fact in records.items():
        if 'error' in fact:
            src.require(False, f"{letter} 在第{i}张试算失败，{fact['error']}。请修正并重新比较，不能整批采用。")
        src.require(entry['sources'][i]['row']['version'] == fact['version'])
    src.require(records and any(i in records for i in entry['numbers']), '至少需要一张该候选的完整整图试算。')
    return records


def member(path, frozen, config, check, pins, weak, pairs):
    ds, _, hdr, binary = src.open_scene(path, frozen, check, representative=False, pairs=pairs)
    spec = config.input
    values = spec.foreground.model_dump()
    h,w,bands = ds.shape
    scale = float(ds.metadata['scale_factor'])
    src.require(np.isfinite(scale) and scale > 0, '缩放因子无效')
    wave = np.asarray(ds.wavelengths)*(1000 if spec.wavelength_unit=='um' else 1)
    src.require(wave.shape == (bands,) and np.isfinite(wave).all(), '通道与波长轴不一致')
    issue = screen.validate(values, frozen['config'].input.foreground.model_dump(), w, wave,
                            spec.nearest_tolerance_nm)
    if issue:
        src.require(False, issue['reason'])
    channels = []
    if spec.foreground.mode != 'none':
        src.require(bands*len(spec.foreground.wavelengths_nm) <= 8*1024**2, '探测波长映射超出核验预算')
        channels = probe_channels(wave, spec.foreground, spec.nearest_tolerance_nm).tolist()
    stamp = file_snapshot(binary, check)
    full_h, full_w, _ = getattr(ds, 'full_shape', ds.shape)
    src.require(stamp['size'] >= full_h*full_w*bands*np.dtype(ds.dtype).itemsize, '实际二进制长度不足')
    # Hash opaque bytes only where the filesystem lacks reliable change evidence.
    fallback = None
    if not stamp['change_time'] or not stamp['file_id']:
        fallback = weak[str(binary)] = src.sha256(binary,check)
    if not hdr['stat']['change_time'] or not hdr['stat']['file_id']:
        weak[str(path)] = hdr['sha256']
    for file, snapshot in ((path,hdr['stat']), (binary,stamp)):
        src.require(file_snapshot(file,check) == snapshot == pins.setdefault(str(file),snapshot))
    return digest([hdr,str(binary),stamp,fallback,ds.shape,scale,channels,
                   getattr(ds, 'bounds', None)]), len(set(channels)) < len(channels)


def inspect(dialogue, entry, config, check):
    frozen, row = entry['frozen'], entry['row']
    paths, excluded, signature, pairs = src.manifest(dialogue, entry['owner'], frozen, row, check,
                                                    sources=entry['sources'].values())
    src.require(signature == entry['manifest'] and len(paths)==entry['total'] and len(excluded)==entry['excluded'])
    pins, weak, members, repeated = {}, {}, [], []
    for i,path in enumerate(paths,1):
        check()
        try:
            fingerprint, duplicate = member(path, frozen, config, check, pins, weak, pairs)
        except (DataError, OSError, KeyError, ValueError, TypeError, ArithmeticError) as exc:
            detail = (exc.payload.detail if isinstance(exc,DataError) and exc.code in
                      ('FOREGROUND_SOURCE','INFERENCE_AXIS_INVALID','EXPERIMENT_AXIS_INVALID')
                      else '请检查 HDR、实际二进制、缩放、波长轴与可读性')
            src.require(False, f'第{i}张未通过输入核验，{detail}。整批尚未核完，请核对后重新比较。')
        members.append(fingerprint)
        if duplicate:
            repeated.append(i)
    model = config.model_id
    for name in ('model.joblib','config.json'):
        file = storage.io_path(dialogue.base.service.folder(model)/name)
        pins[str(file)] = file_snapshot(file,check)
    if frozen['preset'][0]:
        file = storage.io_path(dialogue.service.artifact(model,frozen['preset'][0],'config.json'))
        pins[str(file)] = file_snapshot(file,check)
    if ref := row['document']['input'].get('exclusions_ref'):
        file = Path(row['sources'][ref])
        pins[str(file)] = file_snapshot(file,check)
    src.require(src.manifest(dialogue,entry['owner'],frozen,row,check)[2] == signature)
    return dict(binding=digest([signature,members,pins]), repeated=repeated, pins=pins,weak=weak,
                paths=paths,excluded=excluded)


def verify_members(entry,batch,check):
    paths,excluded = src.filtered_files(entry['frozen']['config'].input,check)
    src.require(paths==batch['paths'] and excluded==batch['excluded'],'写入前输入清单已变化，请重新比较。')


def verify_pins(batch, check, *, verify_content=False):
    if verify_content:
        for file,fingerprint in batch['weak'].items():
            src.require(src.sha256(file,check)==fingerprint)
    for file,stamp in batch['pins'].items():
        src.require(file_snapshot(file,check)==stamp, '整批核验期间文件已变化，请重新比较。')
