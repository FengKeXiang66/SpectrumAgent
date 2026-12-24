"""Shared domain/ordinal vocabulary for explicit task controls; natural-language queries stay in the main loop."""
import re

DOMAINS = {'training':'训练|分类建模', 'study':'study|寻优|调优', 'inference':'推理|预测',
           'annotation':'自动标注|sam|自动分割', 'operator':'算子|批处理',
           'preprocess':'预处理', 'operation':'业务操作|光谱提取|导入任务|csv建模'}
ORDINAL = re.compile(r'第\s*([一二三四五六七八九十]|\d{1,3})\s*(?:个|项|条)(?:任务|操作)?')


def hint(text, machine=None):
    """Natural-language queries are never regex-hijacked into observing-only mode."""
    return None
