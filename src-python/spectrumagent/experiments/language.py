"""Shared conversation literals. No model, file readers or numerical imports."""
import re
from pathlib import Path

# Quote paths containing spaces. Bare paths terminate at Chinese punctuation.
PATHS = re.compile(r'''["“‘'](?P<quoted>(?:[A-Za-z]:[\\/]|/)[^"”’'\r\n]+)["”’']|(?P<bare>[A-Za-z]:[\\/][^\s,，。；;、"“”‘’'<>]+|(?<![\w:/])/(?:[^\s,，。；;、"“”‘’'<>]+))''')
INFERENCE_INTENT = re.compile(r'推理|\binfer(?:ence)?\b|(?:用|使用|拿).{0,60}(?:模型|归档).{0,60}预测|(?:预测|判别)(?:这些|这批|下列|该目录)', re.I)

CAPABILITY = ('本机实验流程支持已有 ENVI 原图和外部 ROI 标注 JSON，也支持已整理好的训练和测试 NPZ。'
              '原图与标注优先按 source_hdr 只读配对。标准 LabelMe 标注或路径迁移时可在指定原图目录用 imagePath 匹配。'
              '核对 HDR、IMG 和 shapes 中的区域与材质标签，列出缺失和异常。'
              '可分轮提供目录和用途。已有训练与测试划分时可显式配对，未划分时可先按已确认的实物、批次或原图分组划分。'
              '后续可按需进行波长对齐、从标注区域取谱，仅用训练集自动比较预处理与模型参数（Study），审阅并确认显式实验训练和测试方案，'
              '再用归档模型做 ENVI 整图或 NPZ 批量推理。')


PAIRING_PAGE = re.compile(r'(?:查看)?(配对明细|未配对原图|配对异常)(?:\s*第?\s*(\d{1,6})\s*页?)?[。！!\s]*')
REPLAY = re.compile(r'^\s*(?:请)?(?:核验中心取谱|按中心清单(?:重新)?取谱)(?=$|[\s，,：:；;。！!“"])')
PREPARE_REPLAY = '用本次取谱结果新建训练方案'
SPLIT_PAGE = re.compile(r'(?:查看)?划分明细(?:\s*第?\s*(\d{1,6})\s*页?)?')
IMAGE = '每张图是一件独立实物'
INDIVIDUAL = re.compile(r'(?:确认)?每(?:张|幅)(?:原)?图(?:像)?(?:都是|对应|是|就是)(?:一件|一个)?(?:不同的?|独立的?)?(?:实物|样品)[。！!\s]*')
CONFIRM = '确认保存划分'
BASELINE_COMMAND = '用已保存划分新建基线训练方案'
BASELINE = re.compile(rf'{BASELINE_COMMAND}(?:[：:\s]+(.+))?')


def source_aliases(existing, paths, prefix):
    """Allocate the same request-local references for projection and capture."""
    sources = dict(existing)
    for value in paths:
        if value not in sources.values():
            sources[prefix + str(len(sources) + 1)] = value
    return sources


def pairing_requested(content, path_pattern):
    text = path_pattern.sub(' ', content)
    return bool(content.strip(' 。！!') == PREPARE_REPLAY or REPLAY.match(content) or PAIRING_PAGE.fullmatch(text.strip()) or '配对预览' in text or
                (re.search(r'(?:训练|测试)(?:集)?(?:的)?标注(?:目录|文件夹)', text)
                 and path_pattern.search(content)))


def split_requested(text, paths):
    semantic = paths.sub(' ', text).strip(' 。！!')
    if (paths.search(text) and re.search('划分|分出训练集|分成训练集|识别新.*样品|新批次', semantic)
            and '标注' in semantic and re.search('原图|原始数据|原始光谱',semantic)):
        # Explicit already-assigned input roles still belong to the existing pairing workflow.
        return not re.search(r'(?:训练|测试)(?:集)?(?:的)?(?:原图|标注|数据)(?:目录)?', semantic)
    return bool(BASELINE.fullmatch(text.strip(' 。！!')) or
                semantic in (CONFIRM, '查看划分方案', IMAGE, '按实物划分', '按批次划分', '自动选择测试组')
                or INDIVIDUAL.fullmatch(semantic) or SPLIT_PAGE.fullmatch(semantic)
                or semantic.startswith(('划分预览','调整划分','提供分组表','排除规则','排除关键词','排除前缀','清空排除规则','指定测试组','指定测试批次','把测试比例改为','测试占比改为')))


def plain_csv_request(text, paths):
    """Match a CSV attachment for ordinary import, excluding explicit auxiliary requests."""
    return (bool(paths) and all(Path(path).suffix.lower() == '.csv' for path in paths)
            and not re.search(r'不要|不用', text)
            and not re.search(r'清单|manifest|实物|目标值|连续量|测量值|排除|配对|中心|原图|推理', text, re.I))
