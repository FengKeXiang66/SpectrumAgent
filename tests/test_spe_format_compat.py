"""End-to-end compatibility tests for .spe + .hdr hyperspectral cubes."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from uuid import uuid4

import numpy as np
from PIL import Image
import pytest

from fastapi.testclient import TestClient

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.annotation.engines.superpixels import Parameters
from spectrumagent.annotation.labels import LabelStore, SimpleLabelRequest
from spectrumagent.api.registry import safe_name
from spectrumagent.data import DataError
from spectrumagent.data.readers import open_envi
from spectrumagent.data.readers.header import find_header, is_data_companion
from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.agent.tools.inference import InferenceUpdate
from spectrumagent.experiments import group_split, pairing
from test_data_intake import session
from test_experiment_conversation import application, confirm_current, wait_task, workspace
from test_experiment_inference import wait as wait_inference
from test_ui_actions import action, step


def _write_spe_cube(
    folder: Path,
    stem: str,
    cube: np.ndarray,
    wavelengths: np.ndarray,
    *,
    vendor_colon_metadata: bool = True,
    double_ext_hdr: bool = False,
) -> tuple[Path, Path]:
    """Write a float64 BIL .spe cube with accompanying .hdr (optionally with vendor colon JSON blocks)."""
    lines, samples, bands = cube.shape
    assert cube.dtype == np.float64 and len(wavelengths) == bands
    spe_path = folder / f'{stem}.spe'
    hdr_path = folder / (f'{stem}.spe.hdr' if double_ext_hdr else f'{stem}.hdr')
    # BIL physical layout: (lines, bands, samples)
    bil = np.ascontiguousarray(cube.transpose(0, 2, 1), dtype='<f8')
    spe_path.write_bytes(bil.tobytes())

    vendor_block = ''
    if vendor_colon_metadata:
        vendor_block = (
            'Exposuretime:{\n'
            '\t"Max" : 5000000,\n'
            '\t"Min" : 25,\n'
            '\t"desc" : "ExposureTime[us]",\n'
            '\t"name" : "ExposureTime",\n'
            '\t"value" : 1500,\n'
            '\t"writable" : true\n'
            '}\n\n'
            'FrameRate:{\n'
            '\t"Max" : 358.89999389648438,\n'
            '\t"Min" : 0.5,\n'
            '\t"name" : "FrameRate",\n'
            '\t"value" : 40.0,\n'
            '\t"writable" : true\n'
            '}\n\n'
            'FriendlyName:ZP250715250704795\n'
            'Gain:{\n'
            '\t"desc" : "GainMode",\n'
            '\t"items" : \n'
            '\t[\n'
            '\t\t{\n'
            '\t\t\t"name" : "LCG",\n'
            '\t\t\t"value" : "LCG"\n'
            '\t\t},\n'
            '\t\t{\n'
            '\t\t\t"name" : "HCG",\n'
            '\t\t\t"value" : "HCG"\n'
            '\t\t}\n'
            '\t],\n'
            '\t"name" : "GainMode",\n'
            '\t"value" : "HCG",\n'
            '\t"writable" : true\n'
            '}\n\n'
            'last freame id = 31242\n'
        )
    waves = ','.join(f'{w:.6f}' for w in wavelengths)
    header_text = (
        'ENVI\n'
        'description = {\n'
        '  File Imported into ENVI.}\n'
        f'samples = {samples}\n'
        f'lines = {lines}\n'
        f'bands = {bands}\n'
        'header offset = 0\n'
        'file type = ENVI Standard\n'
        'data type = 5\n'
        'interleave = bil\n'
        'sensor type = Unknown\n'
        'byte order = 0\n'
        'x start = 0\n'
        'y start = 0\n'
        'default bands = {1,2,3}\n'
        f'{vendor_block}'
        'wavelength units = Nanometers\n'
        f'wavelength = {{\n{waves}}}\n'
    )
    hdr_path.write_text(header_text, encoding='utf-8')
    return hdr_path, spe_path


def _labelme_rect(path: Path, image_path: str, label: str, x0: int, y0: int, x1: int, y1: int, h: int, w: int) -> Path:
    doc = {
        'version': '5.0.0',
        'flags': {},
        'shapes': [{
            'label': label,
            'points': [[x0, y0], [x1, y0], [x1, y1], [x0, y1]],
            'group_id': None,
            'shape_type': 'polygon',
            'flags': {},
        }],
        'imagePath': image_path,
        'imageData': None,
        'imageHeight': h,
        'imageWidth': w,
    }
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')
    return path


def test_spe_vendor_hdr_colon_json_and_bil_float64_read(tmp_path):
    wavelengths = np.linspace(871.75, 1701.52, 12)
    rng = np.random.default_rng(7)
    cube = rng.uniform(0.18, 1.35, size=(10, 8, 12)).astype(np.float64)

    # 1. Vendor colon-delimited JSON blocks in .hdr + .spe float64 BIL cube.
    hdr, spe = _write_spe_cube(tmp_path, 'hy特等12一等1', cube, wavelengths, vendor_colon_metadata=True)
    ds = open_envi(hdr, raw=True)
    assert ds.shape == (10, 8, 12)
    assert ds.dtype == 'float64' and ds.interleave == 'bil'
    assert Path(ds.data_path).resolve() == spe.resolve()
    assert ds.metadata['reader'] == 'fallback_envi'
    assert ds.metadata['FriendlyName'] == 'ZP250715250704795'
    assert ds.metadata['Exposuretime']['value'] == 1500
    assert ds.metadata['Gain']['items'][1]['name'] == 'HCG'
    assert ds.as_dict()['shape'] == [10, 8, 12]
    np.testing.assert_allclose(ds.read_region(2, 6, 1, 5), cube[2:6, 1:5, :], rtol=0, atol=0)
    np.testing.assert_allclose(ds.read_pixel(3, 4), cube[3, 4, :], rtol=0, atol=0)
    np.testing.assert_allclose(np.asarray(ds.to_numpy()), cube, rtol=0, atol=0)
    assert find_header(spe) == hdr.resolve()
    assert is_data_companion(hdr, spe) is True
    assert safe_name('hy特等12一等1.spe') == 'hy特等12一等1'

    # 2. Standard ENVI .hdr (no colon blocks) + .spe opens directly via spectral EnviReader.
    std_hdr, std_spe = _write_spe_cube(tmp_path, 'std_sample', cube, wavelengths, vendor_colon_metadata=False)
    std_ds = open_envi(std_hdr, raw=True)
    assert std_ds.metadata['reader'] == 'spectral'
    assert Path(std_ds.data_path).resolve() == std_spe.resolve()
    np.testing.assert_allclose(std_ds.read_pixel(1, 2), cube[1, 2, :], rtol=0, atol=0)

    # 3. Double-extension sample.spe.hdr + sample.spe resolves cleanly both ways.
    dbl_hdr, dbl_spe = _write_spe_cube(tmp_path, 'double_ext', cube, wavelengths, double_ext_hdr=True)
    assert find_header(dbl_spe) == dbl_hdr.resolve()
    assert is_data_companion(dbl_hdr, dbl_spe) is True
    dbl_ds = open_envi(dbl_hdr, raw=True)
    assert Path(dbl_ds.data_path).resolve() == dbl_spe.resolve()

    # 4. Size mismatch and truly malformed headers still fail strictly with exact contracts.
    broken_spe = tmp_path / 'truncated.spe'
    broken_hdr = tmp_path / 'truncated.hdr'
    broken_hdr.write_text(hdr.read_text(encoding='utf-8'), encoding='utf-8')
    broken_spe.write_bytes(b'\x00' * 16)
    with pytest.raises(DataError) as size_err:
        open_envi(broken_hdr, raw=True)
    assert size_err.value.code == 'SIZE_MISMATCH'

    bad_hdr = tmp_path / 'bad.hdr'
    bad_hdr.write_text('ENVI\nmissing-equals\n', encoding='utf-8')
    with pytest.raises(DataError) as hdr_err:
        open_envi(bad_hdr, raw=True)
    assert hdr_err.value.code == 'HEADER_INVALID'
    assert hdr_err.value.payload.detail == '头字段必须为key=value，花括号必须配对'


def test_spe_pairing_and_group_split_manifest(tmp_path):
    wavelengths = np.linspace(900.0, 1600.0, 8)
    cube = np.full((12, 12, 8), 0.5, dtype=np.float64)
    train_img_dir = tmp_path / 'train_img'
    test_img_dir = tmp_path / 'test_img'
    train_roi_dir = tmp_path / 'train_roi'
    test_roi_dir = tmp_path / 'test_roi'
    for d in (train_img_dir, test_img_dir, train_roi_dir, test_roi_dir):
        d.mkdir()

    tr_hdr, tr_spe = _write_spe_cube(train_img_dir, 'hq_train', cube, wavelengths)
    te_hdr, te_spe = _write_spe_cube(test_img_dir, 'hq_test', cube, wavelengths)
    tr_roi = _labelme_rect(train_roi_dir / 'hq_train.json', 'hq_train.spe', '特等', 2, 2, 8, 8, 12, 12)
    te_roi = _labelme_rect(test_roi_dir / 'hq_test.json', 'hq_test.png', '特等', 2, 2, 8, 8, 12, 12)

    report = pairing.inventory({
        '训练原图': [train_img_dir],
        '测试原图': [test_img_dir],
        '训练标注': [train_roi_dir],
        '测试标注': [test_roi_dir],
    })
    assert not report['issues'], report['issues']
    assert len(report['pairs']) == 2
    by_role = {row['role']: row for row in report['pairs']}
    assert Path(by_role['训练']['img']).resolve() == tr_spe.resolve()
    assert Path(by_role['测试']['img']).resolve() == te_spe.resolve()

    # Saved group-split manifest validates .spe companions and rejects unrelated files.
    split_id = str(uuid4())
    plan_path = tmp_path / f'{split_id}.json'
    plan_doc = {
        'schema_version': 1,
        'split_id': split_id,
        'group_by': 'sample',
        'one_image_one_sample': True,
        'rows': [
            {**by_role['训练'], 'split': '训练', 'group': 'g1'},
            {**by_role['测试'], 'split': '测试', 'group': 'g2'},
        ],
    }
    raw = json.dumps(plan_doc, ensure_ascii=False).encode('utf-8')
    plan_path.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    loaded = group_split.load_saved_plan(plan_path, digest)
    assert len(loaded['训练']) == 1 and len(loaded['测试']) == 1

    # Tampering img to an unrelated sibling file must fail companion verification.
    decoy = train_img_dir / 'unrelated.spe'
    decoy.write_bytes(tr_spe.read_bytes())
    assert is_data_companion(tr_hdr, decoy) is False
    bad_doc = json.loads(raw)
    bad_doc['rows'][0]['img'] = str(decoy)
    bad_raw = json.dumps(bad_doc, ensure_ascii=False).encode('utf-8')
    plan_path.write_bytes(bad_raw)
    with pytest.raises(ValueError, match='不合法'):
        group_split.load_saved_plan(plan_path, hashlib.sha256(bad_raw).hexdigest())


def test_spe_end_to_end_import_annotate_train_only_and_subregion_inference(application, tmp_path):
    wavelengths = np.linspace(900.0, 1650.0, 10)
    data_dir = tmp_path / 'spe_data'
    data_dir.mkdir()
    base_a = np.linspace(0.25, 0.75, 10)
    base_b = np.linspace(0.75, 0.25, 10)
    rng = np.random.default_rng(12)
    cube_a = np.broadcast_to(base_a, (24, 24, 10)).copy() + rng.normal(0, 0.005, (24, 24, 10))
    cube_b = np.broadcast_to(base_b, (24, 24, 10)).copy() + rng.normal(0, 0.005, (24, 24, 10))
    hdr_a, spe_a = _write_spe_cube(data_dir, 'huangqi_grade1', cube_a, wavelengths)
    hdr_b, spe_b = _write_spe_cube(data_dir, 'huangqi_grade2', cube_b, wavelengths)

    # 1. Import directly via .spe path, then test chat intake on the directory containing .hdr + .spe.
    registry = application.state.dataset_registry
    imported_direct = registry.import_path(str(spe_a), raw=False)
    assert len(imported_direct.datasets) == 1
    assert Path(imported_direct.datasets[0].dataset.data_path).resolve() == spe_a.resolve()
    owner, send = session(application)
    reply, _ = send(f'导入 "{data_dir}"')
    intake = reply['data_intake']['id']
    send(f'选择导入方式 {intake} 未标注')
    cubes = [row['id'] for row in registry.catalog()['datasets']]
    assert len(cubes) == 2

    # 2. Annotate left-half ROIs on both .spe cubes and open workspace training draft.
    database = registry.database
    with connect_database(database) as db:
        project = projects.current(db)
    labels = LabelStore(database)
    label_ids = [
        labels.add(SimpleLabelRequest(project_id=project, name='特等', color_hex='#e63946'))['id'],
        labels.add(SimpleLabelRequest(project_id=project, name='一等', color_hex='#457b9d'))['id'],
    ]
    sessions = application.state.annotation_sessions
    for cube_id, label_id in zip(cubes, label_ids):
        application.state.segmentation_resources.prepare(cube_id, Parameters(n_segments=4, pca_components=3))
        for r0, r1 in ((3, 8), (14, 19)):
            mask = np.zeros((24, 24), bool)
            mask[r0:r1, 2:8] = True
            sessions.edit(cube_id, mask, action='confirm', label_id=label_id)
        sessions.save(cube_id)

    dialogue = application.state.agent_tools.experiment_dialogue
    client = TestClient(application, headers={'Authorization': 'Bearer ' + application.state.testing_identity.token})
    events = action(client, owner, 'annotation_complete', cube_ids=cubes)
    rev = dialogue._read(owner)['revision']
    assert step(events, 'experiments.draft_presentation')['draft_revision'] == rev
    dialogue.update(owner, DraftUpdate(expected_revision=rev, test_usage='none'))
    presented = dialogue.presented(owner, str(uuid4()))
    assert presented['can_run'] is True, presented
    confirm_current(application, owner)
    task = wait_task(dialogue.tasks, owner, dialogue.tasks.latest(owner))
    assert task['status'] == 'succeeded', task
    model_id = task['experiment_id']

    # 3. Direct .spe path inspection & sub-region ENVI inference (right half, zero overlap).
    inf = dialogue.inference
    inf.capture(owner, f'用模型 {model_id} 推理 "{spe_a}"')
    inspected = inf.inspect(owner, 'I1')
    assert inspected['envi_files'] == 1
    assert inspected['envi_bands'] == 10
    assert inspected['envi_wavelength_unit'] == 'nm'

    inf.update(
        owner,
        InferenceUpdate(
            expected_revision=inf.read(owner)['revision'],
            model_id=model_id,
            input={
                'kind': 'envi',
                'source_refs': ['I1'],
                'wavelength_unit': 'nm',
                'mapping_window_nm': 10.0,
                'nearest_tolerance_nm': 5.0,
                'quality': {'min_mean': 0.0, 'min_std': 0.0, 'max_zero_fraction': 1.0, 'saturation': None},
                'foreground': {'mode': 'none'},
                'region': {'mode': 'split', 'axis': 'vertical', 'position': 0.5, 'side': 'after'},
            },
        ),
    )
    review_turn = str(uuid4())
    view = inf.presented(owner, review_turn)
    assert view['can_run'] is True, view
    run_id = inf.confirm_action(
        owner,
        str(uuid4()),
        revision=inf.read(owner)['revision'],
        review_token=review_turn,
    )['inference_run_id']
    assert wait_inference(inf.service, model_id, run_id)['status'] == 'succeeded'
    row = inf.service.result(model_id, run_id)['files'][0]
    assert row['shape'] == [24, 12]
    assert row['region']['training_overlap_pixels'] == 0
    with Image.open(inf.service.artifact(model_id, run_id, '0.png')) as staining:
        assert staining.size == (12, 24)
    assert inf.service.prepare_report(model_id, run_id) == {'ready': True}
