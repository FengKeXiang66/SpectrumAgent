"""Experiment archive evidence. Never expose local path bindings in results."""
from pathlib import Path

from backend.database import connect_database
from spectrumagent.provenance import Sources, Use, ref, observed, cube_source, digest


def file_key(path):
    return digest(str(Path(path).resolve()))


def workspace_roi(book, snapshot, cube, evidence, roi, sha):
    save, version, document, raster, header_key, data_key = evidence
    annotation = observed(book, save, 'annotation', version, snapshot,
                          dict(document_sha256=document, raster_index_sha256=raster))
    book.record(ref('workspace_roi', snapshot, roi),
                dict(cube_id=cube, sha256=sha, header_key=header_key, data_key=data_key),
                [Use('annotation', annotation)], private=True,
                coverage='complete' if annotation.kind == 'annotation' else 'partial')


def csv_snapshot(db, snapshot, manifest, fingerprints, selection):
    book = Sources(db)
    for side, entry in fingerprints.items():
        parent = manifest.get('test_source', manifest) if side == 'test' else manifest
        table = ref('csv_table', parent['table_id'])
        metadata = book.identity(table).evidence
        matched = (metadata.get('sha256') == parent['data_csv_sha256'] and
                   metadata.get('metadata_sha256') == parent['metadata_sha256'])
        book.record(ref('csv_snapshot', snapshot, side), dict(
                        sha256=entry['sha256'], split_method=selection['split_method'],
                        groups=selection['split_group_counts'].get(side)),
                    [Use('source_table', table)] if matched else [], coverage='complete' if matched else 'partial')


def csv_partition(book, uses, test_usage):
    """Use only this run's verified snapshot edges. Old snapshots may lack split statistics."""
    facts = {}
    for use in uses:
        if use.source.kind != 'csv_snapshot' or use.role not in ('train', test_usage):
            continue
        side = 'train' if use.role == 'train' else 'test'
        evidence = book.identity(use.source).evidence
        if evidence.get('groups') is not None:
            facts[side + '_groups'] = evidence['groups']
        if evidence.get('split_method'):
            facts['split_method'] = evidence['split_method']
        for parent in book.upstream(use.source).items:
            if parent.source.kind == 'csv_table':
                facts[use.role + '_source_table_id'] = parent.source.object_id
    train, test = facts.get('train_source_table_id'), facts.get(test_usage + '_source_table_id')
    if test_usage == 'none':
        facts['evaluation_scope'] = '仅训练拟合'
    elif train and test:
        facts['external_test'] = train != test
        facts['evaluation_scope'] = '另一张表测试' if train != test else '同表留出测试'
    else:
        facts['evaluation_scope'] = '测试表来源无法核实'
    return facts


def inputs(paths, spec, manifest, role, member_data=()):
    """Prepare ordered references outside the write lock. Paths identify slots
    within a verified snapshot only. Bytes or a basename alone are insufficient.
    """
    files = {file_key(path): item['sha256'] for path, item in manifest.items()}
    members, consumed = [], set()
    for i, member in enumerate(getattr(spec, 'members', None) or ()):
        roi = Path(member.roi_path).resolve()
        binary = member_data[i] if member_data else member.data_path
        keys = [file_key(member.header_path), file_key(binary) if binary else None,
                file_key(roi)]
        hashes = {name: files[key] for name, key in zip(('header','data','roi'), keys) if key in files}
        managed = roi.parent.parent == (paths.exports/'workspace-training').resolve()
        source = ref('workspace_roi', roi.parent.name, keys[2]) if managed else None
        members.append((role, i, source, hashes, keys))
        consumed.update(keys)
    for path, entry in manifest.items():
        key = file_key(path)
        if key in consumed:
            continue
        path = Path(path).resolve()
        managed = path.parent.parent == (paths.exports/'csv-training').resolve()
        source = ref('csv_snapshot', path.parent.name, path.stem) if managed else None
        if getattr(spec, 'kind', None) == 'managed_v1':
            source = ref('csv_snapshot', spec.binding, 'train' if role == 'train' else 'test')
        members.append((role, len(members), source, {'file':entry['sha256']}, [key]))
    return members


def prediction_inputs(spec, current, manifest):
    members = []
    for i, name in enumerate(current['files']):
        path = Path(name).resolve()
        group = {'file': str(path)}
        source = None
        if spec.kind == 'envi':
            group = {'header': str(path), 'data': current['images'][name]['path']}
        elif spec.kind == 'csv':
            sidecar = str(path.with_name('metadata.json'))
            if sidecar in manifest:
                group['metadata'] = sidecar
            if spec.table_ids:
                source = ref('csv_table', spec.table_ids[i])
        hashes = {slot:manifest[key]['sha256'] for slot, key in group.items()}
        members.append(('prediction', i, source, hashes, [file_key(key) for key in group.values()]))
    return members


def attach(book, run, members):
    uses, complete = [], True
    for role, i, source, hashes, keys in members:
        if source:
            item = book.identity(source)
            if source.kind == 'workspace_roi' and item.evidence.get('sha256') == hashes.get('roi') and 'roi' in hashes:
                uses.append(Use(role + '_roi', source, i))
                if (keys[:2] == [item.evidence['header_key'], item.evidence['data_key']]
                        and 'header' in hashes and 'data' in hashes):
                    cube = cube_source(book, item.evidence['cube_id'], {k:hashes[k] for k in ('header','data')})
                    uses.append(Use(role, cube, i))
                    continue
            elif (source.kind in ('csv_snapshot', 'csv_table') and 'file' in hashes
                  and item.evidence.get('sha256') == hashes['file']
                  and ('metadata' not in hashes or hashes['metadata'] == item.evidence.get('metadata_sha256'))):
                uses.append(Use(role, source, i))
                continue
            complete = False
        file = book.record(ref('experiment_input', run, f'{role}:{i}'),
                           dict(files_sha256=hashes, binding_sha256=digest(keys)), private=bool(book.owner))
        uses.append(Use(role, file, i))
    return uses, complete


def method(config):
    from pydantic import TypeAdapter
    from .schema import ClassifierConfig, Step
    try:
        steps = TypeAdapter(list[Step]).validate_python(config['preprocessing'])
        model = TypeAdapter(ClassifierConfig).validate_python(config['model'])
    except (ValueError, KeyError, TypeError):
        return None
    return digest([[step.model_dump(mode='json') for step in steps], model.model_dump(mode='json')])


def adoption(db, owner, revision, study, choice, document, state):
    book = Sources(db, owner=owner)
    study_ref = ref('study', study)
    if book.identity(study_ref).coverage == 'unknown':
        book.record(study_ref, dict(result_sha256=state.get('result_sha256')), private=True, coverage='partial')
    candidate = book.record(ref('study_candidate', study, choice), dict(candidate_id=choice),
                            [Use('study', study_ref)], private=True)
    book.record(ref('adopted_plan', owner, revision), dict(method_sha256=method(document)),
                [Use('candidate', candidate)], private=True)


def selected(book, document, revision):
    selection = document.get('study_selection') or {}
    study, choice = selection.get('study_id'), selection.get('candidate_id')
    if not study or type(choice) is not int or choice < 1 or not book.owner:
        return [], not study
    candidate = ref('study_candidate', study, choice)
    if book.identity(candidate).coverage == 'unknown':
        return [], False
    uses = [Use('selected_candidate', candidate)]
    choices = book.downstream(candidate, limit=500)
    matches = [link.source for link in choices.items if link.role == 'candidate'
               and link.source.kind == 'adopted_plan' and int(link.source.version) <= revision]
    # Repeated adoption of the same candidate is ambiguous without a plan ID.
    if len(matches) != 1 or choices.more:
        return uses, False
    plan = matches[0]
    expected = book.identity(plan).evidence['method_sha256']
    actual = method(document)
    if not expected or not actual:
        return uses + [Use('adoption_unchecked', plan)], False
    same = expected == actual
    uses.append(Use('adopted' if same else 'edited_after_adoption', plan))
    return uses, True


def training(database, identifier, config, members, claim):
    owner, revision, task = claim or (None, None, None)
    document = config.model_dump(mode='json')
    internal = digest(document['preprocessing'])
    with connect_database(database) as db:
        db.execute('BEGIN IMMEDIATE')
        book = Sources(db, owner=owner)
        uses, complete = attach(book, identifier, members)
        selection, known = selected(book, document, revision)
        if task:
            uses.insert(0, Use('task', ref('experiment_task', task)))
        if owner:
            plan = book.record(ref('experiment_plan', owner, revision), dict(method_sha256=method(document)),
                               selection, private=True, coverage='complete' if known else 'partial')
            uses.insert(0, Use('reviewed_plan', plan))
        book.record(ref('experiment', identifier), dict(operators_sha256=internal, test_usage=document['test_usage']),
                    selection + uses, coverage='complete' if complete and known else 'partial')

        if getattr(config.train, 'csv_group_kind', None):
            return csv_partition(book, uses, config.test_usage)


def published(db, result):
    book = Sources(db)
    identifier = result['experiment_id']
    book.record(ref('experiment_model', identifier),
                dict(model_sha256=result['model_sha256'], config_sha256=result['config_sha256'],
                     sources_sha256=result['artifacts']['sources.json']['sha256']),
                [Use('training', ref('experiment', identifier))])


def study_result(db, state, members):
    book = Sources(db, owner=state['session_id'])
    identifier = state['study_id']
    uses, complete = attach(book, identifier, members)
    book.record(ref('study', identifier), dict(result_sha256=state['result_sha256']),
                [Use('task', ref('study_task', identifier)), *uses],
                private=True, coverage='complete' if complete else 'partial')


def prediction(db, claim, state, evidence):
    model_hash, members = evidence
    book = Sources(db, claim.submission.project, owner=claim.submission.owner)
    model = ref('experiment_model', claim.model_id)
    known = book.identity(model).evidence.get('model_sha256') == model_hash
    if not known:
        model = book.record(ref('archive_model_read', claim.model_id, model_hash),
                            dict(model_sha256=model_hash), coverage='partial')
    uses, complete = attach(book, claim.task_id, members)
    run = book.record(ref('experiment_inference', claim.task_id), dict(model_sha256=model_hash),
                      [Use('model', model), Use('task', ref('inference_task', claim.task_id)), *uses],
                      private=True, coverage='complete' if known and complete else 'partial')
    book.record(ref('experiment_result', claim.task_id), dict(result_sha256=state['result_sha256']),
                [Use('inference', run)], private=True)
