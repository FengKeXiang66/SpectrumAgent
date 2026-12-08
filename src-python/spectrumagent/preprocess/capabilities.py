"""Compatible image discovery projected from the shared operator catalog."""
from spectrumagent.operator_catalog import IMAGE_UI, ai_operators, describe, image_bindings

UI_OPERATORS = IMAGE_UI
AI_OPERATORS = ai_operators()


def capabilities(registry):
    result = []
    declared = {op: (model, impl) for op, _, model, impl in image_bindings()}
    for name in UI_OPERATORS:
        entry = registry.resolve(name, 1)
        row = describe('preprocess.image_run', name)
        row['implementation_match'] = (entry.model, entry.impl) == declared[name]
        if not row['implementation_match']:
            row['identity'], row['identities'] = None, []
            row['capabilities'] = {cap: dict(available=False, applicable=False,
                reasons=['调用方替换了已注册内核/参数模型；目录没有该自定义实现的身份与能力声明'], pending=[])
                for cap in row['capabilities']}
        row['params_schema'] = entry.params_schema
        constraints = ['参数由 ' + row['parameter_model'] + ' 校验', row['semantics']['mathematics']]
        conditions = [item['rule'] for item in row['input_conditions']]
        result.append({**row, 'ai_enabled': name in ai_operators(),
                       'parameter_constraints': constraints, 'data_conditions': conditions})
    return result
