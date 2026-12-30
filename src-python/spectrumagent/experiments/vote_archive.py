"""Local, file-scoped derivatives of successful ENVI classification receipts."""
from base64 import b64encode
from collections import Counter
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from zipfile import BadZipFile, ZipFile, ZipInfo

import numpy as np
from PIL import Image

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.annotation.references import skipped_members
from spectrumagent.data import DataError
from spectrumagent.dataset_version.store import cube_content_hash
from spectrumagent.exports.region_map import replay
from spectrumagent.provenance import Sources, Use, ref, digest
from spectrumagent.storage import guard as storage
from . import inference_report as report, region_vote as kernel, source_use, workspace_evidence
from .region_vote import require
from .service import encode


def checksum(data):
    return sha256(data).hexdigest()


def read(folder, name, expected):
    data = storage.io_path(report.archive_path(folder, name)).read_bytes()
    report.verify_digest(checksum(data), len(data), expected)
    return data


def count_rows(archive, expected):
    """Stream the compact ASCII array written by region_vote.products, verifying before return."""
    decoder = json.JSONDecoder()
    checksum = sha256()
    size = 0
    buf = ''
    separator = '['
    with archive.open('details.json') as stream:
        while chunk := stream.read(65536):
            size += len(chunk)
            checksum.update(chunk)
            buf += chunk.decode('ascii')
            index = 0
            while index+1 < len(buf) and buf[index] == separator:
                if buf[index:index+2] == '[]':
                    index += 1
                    break
                try:
                    item, end = decoder.raw_decode(buf,index+1)
                except json.JSONDecodeError:
                    break
                require(isinstance(item,dict))
                yield item
                separator, index = ',', end
            buf = buf[index:]
    require(buf == ']')
    report.verify_digest(checksum.hexdigest(), size, expected)


def pair(folder, result, index):
    config = report.verified_json(folder, result, 'config.json')
    sources = report.verified_json(folder, result, 'sources.json')
    review = report.verified_json(folder, result, 'review.json')
    require(config['model_id'] == result['model_id'] and config['input']['kind'] == 'envi'
            and review['model_sha256'] == result['model_sha256']
            and len(result['files']) == len(review['files']) and 0 <= index < len(result['files']))
    row = result['files'][index]
    header = review['files'][index]
    info = review.get('images', {}).get(header)
    require(info and row['file_index'] == index and Path(header).name == row['name']
            and info.get('region') == row.get('region'), '归档缺少可信的文件配对或空间坐标。')
    hashes = []
    for path in (header, info['path']):
        source = sources[path]
        require(source['path'] == path and len(source['sha256']) == 64
                and (path not in review['sources'] or review['sources'][path] == source))
        hashes.append(source['sha256'])
    full = info['shape'][:2]
    region = row.get('region')
    mode = (config['input'].get('region') or {}).get('mode', 'full')
    require(mode in ('full','box','split','model_holdout') and
            mode == (region['mode'] if region else 'full'))
    box = [0, full[0], 0, full[1]]
    if region:
        require(region['full_shape'] == full and region['shape'] == row['shape'])
        fields = ('row_start','row_end','col_start','col_end')
        box = [region[k] for k in fields]
        if mode == 'box':
            require(box == [config['input']['region'][k] for k in fields])
    require([box[1]-box[0],box[3]-box[2]] == row['shape'])
    return dict(header_hash=hashes[0], source_hash=hashes[1], full_shape=full, crop_box=box)


def archived_mask(paths, model, grid):
    saved = model['config'].get('workspace_evidence') or {}
    require(not any(r.get('source_hash') == grid['source_hash'] for r in saved.get('inference_reserve', [])),
            '此来源仅预留推理，归档未授权使用其轮廓。')
    matches = [r for r in saved.get('selection', []) if
               all(r.get(k) == grid[k] for k in ('header_hash','source_hash'))]
    require(len(matches) <= 1, '同源影像存在多个轮廓版本，请先核对。')
    if not matches:
        return None
    row = matches[0]
    folder = storage.resolved_path(paths.experiment_archive / model['model_id'])
    sources = report.verified_json(folder, model, 'sources.json')
    candidates = set()
    for role in ('train','test'):
        for key, member in zip(saved['sides'][role], (model['config'].get(role) or {}).get('members', []), strict=True):
            if key != row['roi_ref']:
                continue
            for k, field in [('header','header_hash'),('data','source_hash'),('roi','roi_sha256')]:
                require(sources[member[k+'_path']]['sha256'] == row[field])
            require(sources[member['roi_path']].get('annotation_snapshot_id') == Path(member['roi_path']).parent.name,
                    '缺少匹配的工作台轮廓快照编号。')
            candidates.add(Path(member['roi_path']))
    require(len(candidates) == 1)
    path = candidates.pop()
    root = storage.resolved_path(paths.exports / 'workspace-training')
    require(path.parent.parent == root and path.name == row['cube_id']+'.npz' and
            storage.resolved_path(path) == path, '实例轮廓不在受控的项目归档中。')
    return row, path


def permission(db, project, model, grid, archived):
    """No raw access. Reserved masks are never recovered from draft aliases."""
    combined = cube_content_hash(grid['header_hash'], grid['source_hash'])
    proofs = db.execute("""SELECT p.cube_id,p.operation FROM annotation_reference_proof p
        JOIN dataset_registry r ON r.id=p.cube_id WHERE p.source_hash=? AND r.project_id=?""",
        (combined, project)).fetchall()
    if archived:
        row, _ = archived
        cube = row['cube_id']
        require(all(p[0] == cube for p in proofs), '存在多份同源标注，请先核对轮廓版本。')
    else:
        require(len(proofs) == 1, '缺少唯一、同源且已正式保存的实例轮廓，请前往标注核对。')
        cube, operation = proofs[0]
    projects.require(db, 'cube', cube)
    image = source_use.image(cube, grid['source_hash'])
    graph = workspace_evidence.read_graph(db, [image])
    group = graph.group(image)
    cubes = {k[5:] for k in group if k.startswith('cube:')}
    require(not skipped_members(db, project, cubes) and not group & graph.conflicts and not any(
        r['cube_id'] in cubes and not r.get('retired') and r['purpose']=='exclude'
        for r in graph.reference_rows.values()), '来源已排除或实物身份存在冲突。')
    saved = db.execute("""SELECT v.id,c.document_sha256,d.revision,r.payload
        FROM annotation_confirmation_state c JOIN annotation_draft d USING(cube_id)
        JOIN annotation_version v ON v.cube_id=c.cube_id AND c.annotation_version_id=v.id
        JOIN dataset_registry r ON r.id=c.cube_id
        WHERE c.cube_id=? AND d.revision=c.draft_revision AND NOT EXISTS
        (SELECT 1 FROM annotation_review_open WHERE cube_id=c.cube_id)""", (cube,)).fetchone()
    require(saved and json.loads(saved[3])['shape'][:2] == grid['full_shape'], '标注版本或原图网格已变化。')
    version = workspace_evidence.registry_version(db, cube)
    origin = dict(cube_id=cube, annotation_version=saved[0], annotation_sha256=saved[1],
                  revision=saved[2], registry_version=version)
    if archived:
        require(all(row.get(k) == origin[k] for k in ('annotation_version','annotation_sha256','registry_version')),
                '模型归档与当前标注版本不同，请核对来源。')
        # An already consumed test ROI is usable only as that exact model artifact.
        # The historical access receipt must bind the whole row, not just its path.
        used = db.execute("""SELECT purpose FROM image_source_use WHERE project_id=? AND operation=?
            AND cube_id=? AND binary_hash=? AND version_digest=? AND verified=1""",
            (project, model, cube, grid['source_hash'], source_use.digest(row))).fetchall()
        purposes = {p for p, in used}
        require(purposes & {'fit','independent_test','development_regression'}, '没有此轮廓的已完成使用记录。')
        if not purposes & {'independent_test','development_regression'}:
            graph.protect(image)
            workspace_evidence.check_profile_holdouts(db, cubes)
        elif 'independent_test' not in purposes:
            graph.protect(image)
        return dict(origin, kind='annotation_regions', roi_sha256=row['roi_sha256'], access=sorted(purposes))
    graph.protect(image)
    workspace_evidence.check_profile_holdouts(db, cubes)
    receipt = db.execute("SELECT result FROM annotation_save_item WHERE cube_id=? AND operation=?",
                         (cube,operation)).fetchone()
    require(receipt and json.loads(receipt[0])['saved']['id'] == saved[0], '标注缺少正式保存回执。')
    return dict(origin, kind='saved_geometry', operation=operation)


def geometry(db, origin, archived, grid):
    if archived:
        from .workspace_training import verified_output
        _, path = archived
        report.archive_path(path.parent, 'manifest.json')
        verified_output(path, origin['roi_sha256'])
        data = read(path.parent, path.name, {'sha256':origin['roi_sha256']})
        with np.load(BytesIO(data), allow_pickle=False) as mask:
            require('annotation_regions' in mask.files, '存档缺少实例轮廓，不能用连通域代替。')
            regions = mask['annotation_regions']
    else:
        doc = json.loads(db.execute('SELECT document_json FROM annotation_draft WHERE cube_id=?',
                                    (origin['cube_id'],)).fetchone()[0])
        require(digest(doc) == origin['annotation_sha256'])
        owners, _ = replay(doc, origin['cube_id'], grid['full_shape'])
        regions = owners + 1
    return kernel.align(regions, grid['full_shape'], grid['crop_box'])


def compute(data, result, index, grid, regions):
    row = result['files'][index]
    with np.load(BytesIO(data), allow_pickle=False) as archive:
        for field in ('crop_box','full_shape'):
            require((field in archive.files) == bool(row.get('region')), '裁剪元数据缺失或不一致。')
            if field in archive.files:
                a = archive[field]
                require(a.dtype.kind in 'iu' and a.tolist() == grid[field], '原图坐标与归档不一致。')
        pred, valid, reason = (archive[k] for k in ('prediction_map','valid_mask','exclusion_reason'))
    details, arrays = kernel.vote(pred, valid, reason, regions, result['classes'])
    require(list(pred.shape) == row['shape'] and pred.size == row['total'] and int(valid.sum()) == row['classified']
            and int((~valid).sum()) == row['excluded'] and
            row['counts'] == {k:int(((pred == int(k)) & valid).sum()) for k in result['classes']})
    return kernel.products(details, arrays, result['colors'])


def bundle(binding, files):
    out = BytesIO()
    manifest = dict(binding=binding, note=kernel.NOTE, status_codes=kernel.STATUS,
                    artifacts={name:dict(sha256=checksum(data), bytes=len(data)) for name,data in files.items()})
    with ZipFile(out, 'w') as archive:
        for name, data in files.items():
            archive.writestr(ZipInfo(name), data)
        archive.writestr(ZipInfo('manifest.json'), encode(manifest).encode())
    return out.getvalue()


def verified_items(data, binding):
    with ZipFile(BytesIO(data)) as archive:
        manifest = json.loads(archive.read('manifest.json'))
        require(manifest['binding'] == binding)
        items = {}
        for name, expected in manifest['artifacts'].items():
            content = archive.read(name)
            report.verify_digest(checksum(content), len(content), expected)
            items[name] = content
    return items


def report_figure(items):
    """Keep the original-resolution display plane, never the class or truth plane."""
    rows = json.loads(items['details.json'])
    states = Counter(row['status'] for row in rows)
    counts = Counter(row['winner'] for row in rows if row['status'] == 'winner')
    return dict(png=items['whole.png'], total=len(rows), winners=states['winner'],
                tie=states['tie'], empty=states['empty'], counts=counts)


def display(data, binding):
    items = verified_items(data, binding)
    details = json.loads(items['details.json'])
    previews = {}
    for mode in ('whole','valid'):
        image = Image.open(BytesIO(items[mode+'.png']))
        image.thumbnail((900,900), Image.Resampling.NEAREST)
        previews[mode] = b64encode(kernel.png(image)).decode()
    # A nearest-neighbour index image supports hit testing without exposing a spectral matrix.
    with np.load(BytesIO(items['regions.npz']), allow_pickle=False) as arrays:
        regions = arrays['annotation_regions']
    require(len(details) < 2**24)
    ids = np.array([0]+[int(d['region_id']) for d in details], dtype=regions.dtype)
    index = np.searchsorted(ids,regions).astype(np.uint32)
    rgb = np.stack([index >> 16, index >> 8, index], axis=-1).astype(np.uint8)
    hit = Image.fromarray(rgb).resize(image.size, Image.Resampling.NEAREST)
    previews['hit'] = b64encode(kernel.png(hit)).decode()
    return dict(details=details, previews=previews, note=kernel.NOTE)


def scope(db, owner, model, run):
    project = projects.current(db)
    projects.require(db, 'experiment', model)
    record = db.execute("""SELECT t.revision,t.state_json FROM experiment_inference_task t
        JOIN agent_session s ON t.session_id=s.id AND t.project_id=s.project_id
        JOIN agent_session_scope g ON g.session_id=s.id AND g.scope_kind='global'
        WHERE t.session_id=? AND t.project_id=? AND t.model_id=? AND t.run_id=?
        AND t.status='succeeded' AND NOT EXISTS
        (SELECT 1 FROM agent_session_archive WHERE session_id=s.id)""", (owner, project, model, run)).fetchone()
    require(record and record[1], '请在原项目的推理会话中打开已完成的记录。')
    state = json.loads(record[1])
    require(record[0] is not None and state['revision'] == record[0] and state['status']=='succeeded'
            and state['owner_session_id']==owner and state['project_id']==project
            and state['run_id']==run and state['model_id']==model and state['kind']=='envi'
            and state.get('finished_at') and not state.get('error') and state.get('result_sha256'))
    return project, record[0], state['result_sha256']


class RegionVotes:
    def __init__(self, service):
        self.service = service
        self.paths = service.experiments.paths

    def comparison(self, owner, folder, result, cached):
        model, run = result['model_id'], result['run_id']
        try:
            with connect_database(self.paths.database) as db:
                context = scope(db, owner, model, run)
        except DataError:
            # Other sessions can still read their usual report, never a private derivative.
            return report.REPORT, {}
        require(context[2] == report.result_digest(result))
        with projects.activity(self.paths.database, context[0]):
            def figure(index):
                return self.request(owner, model, run, index, for_report=True)
            comparison = report.comparison(folder, result, cached, figure)
            with connect_database(self.paths.database) as db:
                require(scope(db, owner, model, run) == context)
            return comparison

    def counts(self, owner, model, run, index, key, *, region=None, ties=False, offset=0):
        # Distinct from expected (generation): require an existing signed-off archive.
        return self.request(owner, model, run, index, query=(key, region, ties, offset))

    def request(self, owner, model, run, index, *, expected=None, output=None, for_report=False, query=None):
        try:
            with connect_database(self.paths.database) as db:
                project, revision, parent = scope(db, owner, model, run)
            with projects.activity(self.paths.database, project):
                return self._request(project, revision, parent, owner, model, run, index, expected, output, for_report, query)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, BadZipFile, EOFError, OverflowError):
            raise DataError('REGION_VOTE_INVALID','归档不完整、版本不符或无法保存，请核对后重试。') from None

    def _request(self, project, revision, parent, owner, model, run, index, expected, output, for_report, query=None):
        folder = storage.resolved_path(self.service.folder(model, run))
        result = self.service._saved_result(folder, model, run)
        require(report.result_digest(result) == parent and result['kind']=='envi'
                and result['task_type']=='classification' and set(result['classes']) == set(result['colors']))
        grid = pair(folder, result, index)
        record = self.service.experiments.get(model)
        require(record['status']=='succeeded' and record['model_id']==record['experiment_id']==model
                and record['model_sha256']==result['model_sha256'] and record['task_type']=='classification'
                and record['config']['classes']==result['classes']
                and checksum(encode(record['config']).encode())==record['config_sha256'])
        with connect_database(self.paths.database) as db:
            book = Sources(db, project, owner=owner)
            proof = book.identity(ref('experiment_model',model)).evidence
            require(proof.get('config_sha256')==record['config_sha256']
                    and proof.get('model_sha256')==record['model_sha256']
                    and proof.get('sources_sha256')==record['artifacts']['sources.json']['sha256'],
                    '模型缺少可信的归档摘要。')
        archived = archived_mask(self.paths, record, grid)
        name = f'{index}.npz'
        artifact = result['artifacts'][name]
        with connect_database(self.paths.database) as db:
            origin = permission(db, project, model, grid, archived)
        binding = dict(operator=kernel.VERSION, parameters=kernel.PARAMETERS, project_id=project,
                       session_id=owner, model_id=model, model_sha256=result['model_sha256'],
                       run_id=run, revision=revision, parent_sha256=parent, file_index=index,
                       prediction_sha256=artifact['sha256'], grid=grid, origin=origin,
                       classes=result['classes'], colors=result['colors'])
        key = digest(binding)
        require(expected is None or key==expected, '来源或修订已变化，请重新核对。')
        if query is None:
            prediction = read(folder,name,artifact)
        target = report.archive_path(folder.parent.parent, 'region-votes')
        path = report.archive_path(target, key+'.zip')
        product = ref('region_vote', key)
        def check(db):
            require(scope(db,owner,model,run)==(project,revision,parent)
                    and permission(db,project,model,grid,archived)==origin, '投票权限或输入已变化。')
            return Sources(db,project,owner=owner)

        with connect_database(self.paths.database) as db:
            evidence = check(db).identity(product).evidence
        view = dict(key=key, file_index=index, run_id=run, source=origin['kind'],
                    annotation_version=origin['annotation_version'])
        if query is not None:
            requested, region, ties, offset = query
            require(requested == key and evidence and evidence['run_id'] == run and evidence['file_index'] == index)
            with storage.io_path(path).open('rb') as stream:
                checksum_state = sha256()
                while block := stream.read(1024*1024):
                    checksum_state.update(block)
                report.verify_digest(checksum_state.hexdigest(), stream.tell(), evidence)
                stream.seek(0)
                with ZipFile(stream) as archive:
                    manifest = json.loads(archive.read('manifest.json'))
                    require(manifest['binding'] == binding)
                    page, count = [], 0
                    for item in count_rows(archive,manifest['artifacts']['details.json']):
                        if (region is not None and item['region_id'] != str(region)) or (ties and item['status'] != 'tie'):
                            continue
                        if offset <= count < offset+12:
                            values = {str(int(k)):int(v) for k,v in item['counts'].items()}
                            require(set(values)==set(result['classes']) and all(v>=0 for v in values.values()))
                            page.append(dict(region=int(item['region_id']), counts=values))
                        count += 1
            with connect_database(self.paths.database) as db:
                require(check(db).identity(product).evidence == evidence)
            return dict(total=count, offset=offset, items=page)
        if not evidence:
            require(output is None, '当前文件尚未生成区域投票。')
            if expected is None and not for_report:
                return view
            with connect_database(self.paths.database) as db:
                check(db)
                regions = geometry(db, origin, archived, grid)
            files = compute(prediction, result,index,grid,regions)
            data = bundle(binding,files)
            evidence = dict(sha256=checksum(data), bytes=len(data), run_id=run, file_index=index)
            storage.mkdir(target, parents=True, exist_ok=True)
            # A crash before the receipt may leave an unclaimed file. Only adopt
            # it after reproducing the exact same bytes, never overwrite it.
            try:
                with storage.atomic_output(path,kind='REGION_VOTE',exclusive=True) as stream:
                    stream.write(data)
            except FileExistsError:
                read(target,path.name,evidence)
            with connect_database(self.paths.database) as db:
                db.execute('BEGIN IMMEDIATE')
                book = check(db)
                inputs = [Use('prediction',ref('experiment_result',run),index)]
                if annotation := book.head('annotation',origin['annotation_version']):
                    inputs.append(Use('geometry',annotation))
                book.record(product,evidence,inputs,private=True)
            with connect_database(self.paths.database) as db:
                require(check(db).identity(product).evidence == evidence)
        data = read(target,path.name,evidence)
        if output is not None:
            output.write(data)
            return
        if for_report:
            return dict(key=key, **report_figure(verified_items(data, binding)))
        return dict(view, sha256=evidence['sha256'], **display(data,binding))
