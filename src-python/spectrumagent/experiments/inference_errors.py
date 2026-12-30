"""Controlled task diagnostics shared by local receipts and the model projection."""

REASONS = {
    'EXPERIMENT_DEGENERATE': '光谱预处理遇到退化数据，如零方差或非有限值，请核对光谱质量与预处理条件。',
    'EXPERIMENT_INPUT_INVALID': '输入光谱维度或数值不符合要求。',
    'EXPERIMENT_MODEL_INVALID': '归档模型或已拟合的预处理参数无效。',
    'EXPERIMENT_AXIS_INVALID': '预测波长轴与模型不兼容。',
    'EXPERIMENT_INPUT_CHANGED': '输入已变更，请重新审阅。',
    'INFERENCE_STAGE_MISMATCH': '输入阶段、评价单位或空间邻域与模型训练定义不一致。',
    'INFERENCE_INPUT_INVALID': '推理输入格式、尺寸或参数不符合要求。',
    'INFERENCE_AXIS_INVALID': '输入波长无法按当前规则映射到模型波长。',
    'INFERENCE_FOREGROUND_INVALID': '前景探测波段或边缘范围与图像不兼容。',
    'INFERENCE_REGION_INVALID': '推理区域无效或小于所需窗口。',
    'INFERENCE_SOURCE_CHANGED': '推理数据或模型来源已变更，请重新审阅。',
    'INFERENCE_ARTIFACT_CHANGED': '推理产物未通过完整性核验。',
    'INFERENCE_CANCELLED': '后台推理已取消。',
    'INFERENCE_INTERRUPTED': '推理已中断，请核对原任务和已保存的产物。',
    'INFERENCE_FAILED': '未取得可公开的具体原因，请查看任务卡。',
}


TASK_REASONS = {
    **REASONS,
    'EXPERIMENT_FAILED': '训练失败，请核对输入与训练配置。',
    'EXPERIMENT_CANCELLED': '训练已取消。',
    'EXPERIMENT_INTERRUPTED': '训练已中断，请核对原任务记录。',
    'STUDY_FAILED': '寻优失败，请核对训练输入与候选配置。',
    'STUDY_CANCELLED': '寻优已取消。',
    'STUDY_INTERRUPTED': '寻优已中断，请核对原任务记录。',
    'CNN1D_RUNTIME_UNAVAILABLE': '当前运行环境无法使用一维卷积神经网络。',
    'EXPERIMENT_CONFIG_INVALID': '实验配置未通过校验。',
    'EXPERIMENT_SAMPLING_INVALID': '取谱或抽样配置不符合输入要求。',
    'EXPERIMENT_LV_INVALID': '潜变量数超出当前数据允许的范围。',
    'EXPERIMENT_ROI_INVALID': '标注区域无效，请核对标注和原图。',
    'EXPERIMENT_CLASSES_MISSING': '输入数据缺少所需类别。',
    'EXPERIMENT_SPLIT_OVERLAP': '训练与测试数据存在交叉。',
    'EXPERIMENT_TARGET_INVALID': '目标数据未通过校验。',
    'EXPERIMENT_EVALUATION_INVALID': '评价配置或数据无效。',
    'STUDY_SOURCE_CHANGED': '寻优来源已变更，请重新核对。',
    'STUDY_PREPARE_INVALID': '寻优方案未通过校验。',
}


def failure_text(code):
    if not isinstance(code, str) or code not in REASONS:
        code = 'INFERENCE_FAILED'
    return f'{code} · {REASONS[code]}'
