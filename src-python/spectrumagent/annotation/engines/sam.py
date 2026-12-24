"""Local SAM 2.1 image inference. Weights, embeddings and pending masks are separate.

No implicit downloads or SLIC generation. The predictor is serialized because
set_image changes its feature state. Pending candidates survive process restarts.
"""
import base64
from collections import OrderedDict
from contextlib import nullcontext
from hashlib import sha256
import importlib.util
from io import BytesIO
import json
import os
from pathlib import Path
from threading import RLock
from time import perf_counter
from uuid import uuid4
import zlib

import numpy as np
from PIL import Image
from pydantic import Field, model_validator
from typing import Annotated, Literal

from backend.database import connect_database
from spectrumagent.annotation.draft import Input, conflict
from spectrumagent.annotation.raster import encode_rle, decode_rle
from spectrumagent.annotation.edge_trim import MAX_RADIUS, trim_mask, trim_summary
from spectrumagent.data import DataError
from spectrumagent.display.falsecolor import map_values
from ..spectral_quality import valid_display_pixels

MODEL = 'sam2.1_hiera_tiny'
CONFIG = 'configs/sam2.1/sam2.1_hiera_t.yaml'
OFFICIAL_SHA256 = '7402e0d864fa82708a20fbd15bc84245c2f26dff0eb43a4b5b93452deb34be69'


def mask_diagnostics(mask):
    """Describe 8-connected foreground without filling holes or removing islands."""
    from scipy import ndimage

    components, count = ndimage.label(mask, structure=np.ones((3, 3), dtype=bool))
    sizes = np.bincount(components.ravel())[1:]
    pixels = int(mask.sum())
    return {'component_count': int(count),
            'largest_component_fraction': float(sizes.max() / pixels) if pixels else 0.,
            'image_fraction': float(pixels / mask.size) if mask.size else 0.}


def view_rgb(values, view):
    rgb = map_values(values, view.stretch)
    if view.stretch == 'none':
        lut = np.floor(np.clip((np.arange(256)-view.black)/(view.white-view.black), 0, 1)**(1/view.gamma)*255+.5).astype(np.uint8)
        rgb = lut[rgb]
    return rgb


class SamView(Input):
    bands: Annotated[list[Annotated[int, Field(ge=0)]], Field(min_length=3, max_length=3)]
    stretch: Literal['auto', 'none'] = 'auto'
    black: Annotated[float, Field(ge=0, le=128)] = 0
    white: Annotated[float, Field(ge=128, le=255)] = 255
    gamma: Annotated[float, Field(ge=.2, le=5)] = 1

    @model_validator(mode='after')
    def valid_lut(self):
        if self.white - self.black < 16:
            raise ValueError('高光与阴影至少相差16')
        return self


class SamPrompt(Input):
    points: Annotated[list[list[Annotated[int, Field(ge=0)]]], Field(max_length=64)] = Field(default_factory=list)
    point_labels: Annotated[list[Literal[0, 1]], Field(max_length=64)] = Field(default_factory=list)
    box: Annotated[list[Annotated[int, Field(ge=0)]], Field(min_length=4, max_length=4)] | None = None

    @model_validator(mode='after')
    def valid_points(self):
        if len(self.points) != len(self.point_labels) or any(len(p) != 2 for p in self.points):
            raise ValueError('提示坐标与前景背景标记须一一对应')
        if not any(self.point_labels) and self.box is None:
            raise ValueError('请先点击物体或框选物体')
        return self


class PredictRequest(Input):
    view_ref: Annotated[str, Field(pattern=r'^v-[a-f0-9]{64}$')]
    revision: Annotated[int, Field(ge=0)]
    prompt: SamPrompt
    # Older clients keep their original geometry; the workbench explicitly opts in.
    edge_trim_radius: Annotated[int, Field(ge=0, le=MAX_RADIUS)] = 0


class TrimRequest(Input):
    candidate_ref: Annotated[str, Field(pattern=r'^c-[a-f0-9]{32}$')]
    revision: Annotated[int, Field(ge=0)]
    radius: Annotated[int, Field(ge=0, le=MAX_RADIUS)]


class AcceptRequest(Input):
    candidate_ref: Annotated[str, Field(pattern=r'^c-[a-f0-9]{32}$')]
    revision: Annotated[int, Field(ge=0)]
    label_id: str


def packed(value):
    return zlib.compress(json.dumps(value, separators=(',', ':')).encode())


def unpacked(value):
    return json.loads(zlib.decompress(value))


def mask_overlay(mask, original=None):
    rgba = np.zeros((*mask.shape, 4), dtype=np.uint8)
    rgba[mask] = [34, 211, 238, 145]
    if original is not None:
        rgba[original & ~trim_mask(original, 1)] = [255, 255, 255, 225]
    stream = BytesIO()
    Image.fromarray(rgba).save(stream, format='PNG')
    return {'width': mask.shape[1], 'height': mask.shape[0], 'mime': 'image/png',
            'png_base64': base64.b64encode(stream.getvalue()).decode()}


def trimmed_payload(payload, shape, radius):
    original_rows = payload.get('original_rows', payload['rows'])
    original = decode_rle(original_rows, shape)
    mask = trim_mask(original, radius)
    return {**payload, 'original_rows': original_rows, 'rows': encode_rle(mask),
            'pixel_count': int(mask.sum()), 'edge_trim': trim_summary(original, mask, radius),
            **mask_diagnostics(mask)}


class SamEngine:
    def __init__(self, registry, sessions, superpixels, paths):
        self.registry, self.sessions, self.superpixels, self.paths = registry, sessions, superpixels, paths
        self.lock = RLock()
        self.predictor = None
        self.embedding_ref = None
        self.weight_hash = None
        self.device = None
        self.images = OrderedDict()
        with connect_database(paths.database) as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS annotation_sam_view (
                    ref TEXT PRIMARY KEY, cube_id TEXT NOT NULL REFERENCES dataset_registry(id) ON DELETE CASCADE,
                    source_hash TEXT NOT NULL, config TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS annotation_sam_candidate (
                    ref TEXT PRIMARY KEY, cube_id TEXT NOT NULL REFERENCES dataset_registry(id) ON DELETE CASCADE,
                    view_ref TEXT NOT NULL REFERENCES annotation_sam_view(ref) ON DELETE CASCADE,
                    revision INTEGER NOT NULL, group_ref TEXT NOT NULL, payload BLOB NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', owner_session TEXT, region_id TEXT);
                CREATE INDEX IF NOT EXISTS sam_pending ON annotation_sam_candidate(cube_id,status,revision);
            ''')

    def checkpoint(self):
        configured = os.environ.get('SPECTRUMAGENT_SAM_CHECKPOINT')
        if configured:
            return Path(configured)
        import sys
        candidates = [self.paths.root / 'models' / (MODEL + '.pt'),
                      Path(__file__).resolve().parents[4] / 'models' / (MODEL + '.pt'),
                      Path(getattr(sys, '_MEIPASS', Path(sys.executable).parent)) / 'models' / (MODEL + '.pt'),
                      Path(sys.executable).parent / 'models' / (MODEL + '.pt')]
        return next((p for p in candidates if p.is_file()), candidates[0])

    def status(self):
        runtime = all(importlib.util.find_spec(m) is not None for m in ('torch', 'torchvision', 'sam2'))
        weights = self.checkpoint().is_file()
        return {'model_name': MODEL, 'available': runtime and weights, 'loaded': self.predictor is not None,
                'runtime_installed': runtime, 'weights_installed': weights, 'device': self.device,
                'detail': '模型可用' if runtime and weights else '请运行 scripts/install_sam.ps1 安装本地 SAM 运行库和权重'}

    def _load(self):
        if self.predictor is not None:
            return
        if not self.status()['available']:
            raise DataError('SAM_NOT_INSTALLED', self.status()['detail'])
        try:
            import torch
            from sam2.build_sam import build_sam2
            from sam2.sam2_image_predictor import SAM2ImagePredictor
            target = os.environ.get('SPECTRUMAGENT_SAM_DEVICE', 'auto')
            if target not in ('auto', 'cpu', 'cuda'):
                raise DataError('SAM_DEVICE_INVALID', 'SAM 设备须为 auto、cpu 或 cuda')
            self.device = ('cuda' if torch.cuda.is_available() else 'cpu') if target == 'auto' else target
            checkpoint = self.checkpoint()
            with checkpoint.open('rb') as stream:
                self.weight_hash = sha256()
                for chunk in iter(lambda: stream.read(1024*1024), b''):
                    self.weight_hash.update(chunk)
                self.weight_hash = self.weight_hash.hexdigest()
            expected = os.environ.get('SPECTRUMAGENT_SAM_SHA256', OFFICIAL_SHA256)
            if self.weight_hash != expected:
                raise DataError('SAM_WEIGHT_MISMATCH', 'SAM 权重校验失败，请重新安装官方 Tiny 权重或配置正确的校验值')
            model = build_sam2(CONFIG, str(checkpoint), device=self.device, apply_postprocessing=False)
            self.predictor = SAM2ImagePredictor(model, max_hole_area=0, max_sprinkle_area=0)
        except DataError:
            raise
        except Exception as error:
            self.predictor = None
            raise DataError('SAM_LOAD_FAILED', 'SAM 加载失败，请核对运行库、权重和设备配置') from error

    def _lease(self, cube):
        resources = self.sessions.resources
        return resources.lease(cube, required=False, restore=False) if resources else nullcontext()

    def _render(self, cube, view, *, for_segmentation=False):
        dataset, _ = self.registry.readable(cube, raw=False)
        h, w, bands = dataset.shape
        if any(b >= bands for b in view.bands):
            raise DataError('INVALID_BANDS', 'SAM 输入波段超出数据范围')
        if h*w > 16_000_000:
            raise DataError('SAM_IMAGE_TOO_LARGE', '当前 SAM 支持最多1600万像素的图像，请先裁剪')
        values = dataset.read_subimage(list(range(h)), list(range(w)), view.bands)
        rgb = view_rgb(values, view)
        if for_segmentation:
            # A flat stretch/LUT or sentinel-only contrast cannot support a mask.
            # Keep the original rendering available for inspecting historical results.
            valid = valid_display_pixels(dataset, values, view.bands)
            if not any(plane.min(where=mask, initial=255) < plane.max(where=mask, initial=0)
                       for plane, mask in zip(np.moveaxis(rgb, 2, 0), np.moveaxis(valid, 2, 0))):
                raise DataError('INVALID_BANDS', '当前视图缺少有效的可见变化，无法分割，请调整拉伸或切换波段')
        return np.ascontiguousarray(rgb)

    def prepare(self, cube, view):
        cube = str(cube)
        started = perf_counter()
        # Capture a consistent RGB/source pair before acquiring the model lock.
        with self._lease(cube):
            identity, signature = self.superpixels.source_identity(cube)
            rgb = self._render(cube, view, for_segmentation=True)
            if self.superpixels.source_identity(cube, full=True) != (identity, signature):
                raise DataError('SOURCE_CHANGED', '源数据已变化，请重新打开伪彩图')
        config = view.model_dump()
        body = json.dumps({'cube': cube, 'source': identity, 'config': config}, sort_keys=True)
        ref = 'v-' + sha256(body.encode()).hexdigest()
        with self.lock:
            self._load()
            if self.embedding_ref != ref:
                try:
                    self.predictor.set_image(rgb)
                except Exception as error:
                    self.embedding_ref = None
                    raise DataError('SAM_ENCODING_FAILED', 'SAM 图像编码失败，请检查可用内存或切换 CPU') from error
                self.embedding_ref = ref
            self.images[ref] = rgb
            self.images.move_to_end(ref)
            while len(self.images) > 2 or sum(a.nbytes for a in self.images.values()) > 96*1024**2:
                self.images.popitem(last=False)
        with connect_database(self.paths.database) as db:
            db.execute('INSERT OR IGNORE INTO annotation_sam_view VALUES (?,?,?,?)',
                       (ref, cube, identity, json.dumps(config)))
        return {'cube_id': cube, 'view_ref': ref, 'model_name': MODEL, 'device': self.device,
                'elapsed_seconds': perf_counter()-started}

    def _view(self, cube, ref):
        with connect_database(self.paths.database) as db:
            row = db.execute('SELECT source_hash,config FROM annotation_sam_view WHERE ref=? AND cube_id=?', (ref, str(cube))).fetchone()
        if row is None:
            raise DataError('SAM_VIEW_NOT_FOUND', '伪彩图引用不存在，请重新准备当前视图')
        if self.superpixels.source_identity(cube)[0] != row[0]:
            raise DataError('SOURCE_CHANGED', '候选对应的源数据已变化')
        return row[0], SamView.model_validate_json(row[1])

    def predict(self, cube, request, owner=None):
        cube = str(cube)
        started = perf_counter()
        with self._lease(cube):
            state = self.sessions._state(cube)
            if state.revision != request.revision:
                raise conflict()
            source, view = self._view(cube, request.view_ref)
            shape = state.label_map.shape
        prompt = request.prompt
        if any(p[0] >= shape[0] or p[1] >= shape[1] for p in prompt.points):
            raise DataError('INVALID_PROMPT', '提示点超出原图范围')
        box = None
        if prompt.box is not None:
            l0, l1, s0, s1 = prompt.box
            if not (0 <= l0 < l1 <= shape[0] and 0 <= s0 < s1 <= shape[1]):
                raise DataError('INVALID_PROMPT', '提示框超出原图范围')
            box = np.array([s0, l0, s1-1, l1-1], dtype=np.float32)
        with self.lock:
            if self.embedding_ref != request.view_ref:
                self.prepare(cube, view)
            coords = np.asarray(prompt.points, dtype=np.float32)[:, ::-1].copy() if prompt.points else None
            try:
                masks, scores, _ = self.predictor.predict(point_coords=coords,
                    point_labels=np.asarray(prompt.point_labels) if coords is not None else None,
                    box=box, multimask_output=True)
            except Exception as error:
                raise DataError('SAM_PREDICT_FAILED', 'SAM 分割失败，请重新准备视图或减少提示点') from error
        group = 'g-' + uuid4().hex
        candidates = []
        for index in np.argsort(scores)[::-1]:
            mask = np.asarray(masks[index], dtype=bool)
            if mask.shape != shape or not mask.any() or not np.isfinite(scores[index]):
                continue
            if coords is not None and any(bool(mask[l, s]) != bool(positive) for (l, s), positive in zip(prompt.points, prompt.point_labels)):
                continue
            ref = 'c-' + uuid4().hex
            payload = {'rows': encode_rle(mask), 'score': float(scores[index]), 'model_name': MODEL,
                       'weight_hash': self.weight_hash, 'source_hash': source, 'view_ref': request.view_ref,
                       'prompt': prompt.model_dump(), 'pixel_count': int(mask.sum()),
                       **mask_diagnostics(mask)}
            if request.edge_trim_radius:
                payload = trimmed_payload(payload, shape, request.edge_trim_radius)
            candidates.append((ref, payload))
        if not candidates:
            raise DataError('SAM_EMPTY_MASK', '没有得到包含目标点的有效选区，请补点或使用框选')
        with self._lease(cube), self.sessions._lock:
            if self.sessions._state(cube).revision != request.revision:
                raise conflict()
            self._view(cube, request.view_ref)
            with connect_database(self.paths.database) as db:
                db.execute("UPDATE annotation_sam_candidate SET status='superseded' WHERE cube_id=? AND status='pending'", (cube,))
                db.executemany('INSERT INTO annotation_sam_candidate(ref,cube_id,view_ref,revision,group_ref,payload,owner_session) VALUES (?,?,?,?,?,?,?)',
                    [(ref, cube, request.view_ref, request.revision, group, packed(p), owner) for ref, p in candidates])
            # Bound superseded payloads; accepted geometry is authoritative in the draft.
            with connect_database(self.paths.database) as db:
                db.execute("DELETE FROM annotation_sam_candidate WHERE cube_id=? AND status!='pending' AND ref NOT IN (SELECT ref FROM annotation_sam_candidate WHERE cube_id=? ORDER BY rowid DESC LIMIT 100)", (cube, cube))
        return {'cube_id': cube, 'candidate_ref': candidates[0][0], 'revision': request.revision,
                'status': 'preview', 'candidate_count': len(candidates), 'pixel_count': candidates[0][1]['pixel_count'],
                'predicted_iou': candidates[0][1]['score'], 'method': 'sam', 'elapsed_seconds': perf_counter()-started}

    def trim(self, cube, request):
        """Replace the complete alternative group, never mutate an issued reference."""
        cube = str(cube)
        with self._lease(cube), self.sessions._lock:
            row = self.candidate(cube, request.candidate_ref)
            state = self.sessions._state(cube)
            if row[3] != 'pending':
                raise DataError('CANDIDATE_NOT_FOUND', '候选已消费或失效，请重新点击物体')
            if state.revision != request.revision or row[1] != state.revision:
                raise conflict()
            self._view(cube, row[0])
            group = 'g-' + uuid4().hex
            selected = None
            with connect_database(self.paths.database) as db:
                db.execute('BEGIN IMMEDIATE')
                rows = db.execute("SELECT ref,payload,owner_session FROM annotation_sam_candidate "
                    "WHERE cube_id=? AND group_ref=? AND status='pending' ORDER BY rowid", (cube, row[5])).fetchall()
                replacements = []
                for reference, payload, owner in rows:
                    new_ref = 'c-' + uuid4().hex
                    updated = trimmed_payload(unpacked(payload), state.label_map.shape, request.radius)
                    replacements.append((new_ref, cube, row[0], state.revision, group, packed(updated), owner))
                    if reference == request.candidate_ref:
                        selected = new_ref
                if selected is None:
                    raise DataError('CANDIDATE_NOT_FOUND', '候选已失效，请刷新工作态')
                db.execute("UPDATE annotation_sam_candidate SET status='superseded' WHERE cube_id=? AND group_ref=? AND status='pending'", (cube, row[5]))
                db.executemany('INSERT INTO annotation_sam_candidate(ref,cube_id,view_ref,revision,group_ref,payload,owner_session) VALUES (?,?,?,?,?,?,?)', replacements)
                db.execute("DELETE FROM annotation_sam_candidate WHERE cube_id=? AND status!='pending' AND ref NOT IN "
                    "(SELECT ref FROM annotation_sam_candidate WHERE cube_id=? ORDER BY rowid DESC LIMIT 100)", (cube, cube))
            return {'cube_id': cube, 'candidate_ref': selected, 'revision': state.revision, 'method': 'sam'}

    def pending(self, cube, revision):
        self.registry.get(cube)
        with connect_database(self.paths.database) as db:
            rows = db.execute("SELECT ref,view_ref,payload,group_ref FROM annotation_sam_candidate WHERE cube_id=? AND revision=? AND status='pending' ORDER BY rowid", (str(cube), revision)).fetchall()
        shape = self.sessions._state(cube).label_map.shape
        candidates = []
        for ref, view, payload, group in rows:
            p = unpacked(payload)
            mask = decode_rle(p['rows'], shape)
            diagnostic_keys = ('component_count', 'largest_component_fraction', 'image_fraction')
            # Existing persisted candidates predate these descriptive fields.
            diagnostics = ({k: p[k] for k in diagnostic_keys} if all(k in p for k in diagnostic_keys)
                           else mask_diagnostics(mask))
            original = decode_rle(p['original_rows'], shape) if p.get('edge_trim', {}).get('radius', 0) else None
            candidates.append({'candidate_ref': ref, 'method': 'sam', 'view_ref': view, 'group_ref': group,
                'revision': revision, 'pixel_count': p['pixel_count'], 'predicted_iou': p['score'],
                'model_name': p['model_name'], **diagnostics,
                **({'edge_trim': p['edge_trim']} if 'edge_trim' in p else {}),
                'overlay': mask_overlay(mask, original)})
        return candidates

    def candidate(self, cube, reference):
        self.registry.get(cube)
        with connect_database(self.paths.database) as db:
            row = db.execute('SELECT view_ref,revision,payload,status,owner_session,group_ref FROM annotation_sam_candidate WHERE ref=? AND cube_id=?', (reference, str(cube))).fetchone()
        if row is None:
            raise DataError('CANDIDATE_NOT_FOUND', '候选不存在或已清理，请重新点击物体')
        return row

    def bind(self, cube, reference, owner):
        row = self.candidate(cube, reference)
        if row[3] != 'pending' or row[4] not in (None, owner):
            raise DataError('SESSION_SCOPE_MISMATCH', '该候选不属于当前对话或已失效')
        with self._lease(cube), self.sessions._lock:
            state = self.sessions._state(cube)
            if state.revision != row[1]:
                raise conflict()
            self._view(cube, row[0])
            with connect_database(self.paths.database) as db:
                changed = db.execute('UPDATE annotation_sam_candidate SET owner_session=? WHERE ref=? AND (owner_session IS NULL OR owner_session=?)', (owner, reference, owner)).rowcount
                if changed != 1:
                    raise DataError('SESSION_SCOPE_MISMATCH', '候选已关联其他对话')

    def accept(self, cube, request):
        cube = str(cube)
        with self._lease(cube), self.sessions._lock:
            row = self.candidate(cube, request.candidate_ref)
            state = self.sessions._state(cube)
            document = json.loads(state.document_json)
            prior = next((r for r in document['regions'] if (r.get('provenance') or {}).get('candidate_ref') == request.candidate_ref), None)
            if prior is not None:
                code = document['classes'][prior['class_index']]['code']
                labels = {item[0]: item[1] for item in self.sessions.drafts.labels(cube)}
                if labels.get(request.label_id) != code:
                    raise DataError('CANDIDATE_ALREADY_APPLIED', '该候选已赋为其他类别，请在工作台整图改类')
                self._consume(request.candidate_ref, row[5], prior['region_id'])
                return {'cube_id': cube, 'status': 'applied', 'revision': state.revision, 'region_id': prior['region_id'], 'method': 'sam'}
            if row[3] != 'pending':
                raise DataError('CANDIDATE_NOT_FOUND', '候选已消费或失效，请重新点击物体')
            if state.revision != request.revision or row[1] != state.revision:
                raise conflict()
            self._view(cube, row[0])
            payload = unpacked(row[2])
            mask = decode_rle(payload['rows'], state.label_map.shape)
            if not mask.any():
                raise DataError('SAM_TRIM_EMPTY', '去边后没有可标注像素，请减小去边宽度或关闭自动去边')
            self.sessions.edit(cube, mask, action='confirm', label_id=request.label_id, source='model',
                confidence='medium', provenance={k: v for k, v in payload.items() if k != 'rows'} | {'candidate_ref': request.candidate_ref})
            state = self.sessions._state(cube)
            region = json.loads(state.document_json)['regions'][-1]['region_id']
            self._consume(request.candidate_ref, row[5], region)
            return {'cube_id': cube, 'status': 'applied', 'revision': state.revision, 'region_id': region, 'method': 'sam'}

    def _consume(self, ref, group, region):
        # If this receipt write fails, provenance in the committed draft makes retries idempotent.
        with connect_database(self.paths.database) as db:
            db.execute("UPDATE annotation_sam_candidate SET status='superseded' WHERE group_ref=? AND status='pending'", (group,))
            db.execute("UPDATE annotation_sam_candidate SET status='accepted',region_id=? WHERE ref=?", (region, ref))

    def reject(self, cube, reference):
        self.candidate(cube, reference)
        with connect_database(self.paths.database) as db:
            db.execute("UPDATE annotation_sam_candidate SET status='rejected' WHERE ref=? AND status='pending'", (reference,))
        return {'cube_id': str(cube), 'status': 'rejected', 'method': 'sam'}
