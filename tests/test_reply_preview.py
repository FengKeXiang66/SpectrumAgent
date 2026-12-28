"""Fragment boundaries must neither truncate science prose nor expose private prefixes."""
import random

import pytest

from spectrumagent.agent.egress import ReplyPreview, blocked


EXAMPLES = (
    '训练集和测试集已划分。', '训练/测试已划分。', '准确率为 136/161。', '浓度单位为 mg/kg。',
    'SNV: 对每条光谱标准化。', '当 R² < 0.9 时。', '波段在 [1000, 1600] nm。',
    '准确率 84.47%，F1 为 0.86。',
    '目前有 [LDA, SVM] 两种分类模型。',
    '[训练集] 72 行，36 个编号。',
    '本次模型的 R² < 上次，原因待核对。',
    '组别 [甲、乙] 和 [A_1, B-2] 的均值 < 对照组。',
    '训练/验证/测试集 322/161，5/2/0。', 'mg/kg、g/L、nm/s，1000–1600 nm。',
    'SNV: 先标准化。PLS-DA: 分类。SVM: 比较 RMSE > 0.1。',
    '- 波段 [1000, 1100, 1200]\n- 拟合 (A+B)\n\n| x | y |\n|---|---|\n| 1 | 2 |\n',
    '公式 $y = (x - μ) / σ$，x<0，R² < 0.9。\n\n  English and 中文。',
)
SUFFIX = '后续内容仍应逐步展示。'


def chunks(text, size):
    rng = random.Random(24)
    while text:
        n = size or rng.randint(1, 11)
        yield text[:n]
        text = text[n:]


@pytest.mark.parametrize('example', EXAMPLES)
@pytest.mark.parametrize('size', [1, 2, 5, 20, None])
def test_continuous_preview(example, size):
    text = example + SUFFIX
    assert not blocked(text, '')
    seen = []
    preview = ReplyPreview(seen.append, '')
    for part in chunks(text, size):
        preview.feed(part)
        assert text.startswith(''.join(seen))
    assert ''.join(seen) == text
    if size in (1, 2, 5):
        assert SUFFIX[:4] in ''.join(seen[:-1])
    preview.feed(' A F1 English')
    preview.finish()
    assert ''.join(seen) == text + ' A F1 English'


@pytest.mark.parametrize('value,marker', [
    ('E:/private/file.csv', 'private'), ('路径为/private/sub', 'private'),
    ('数据/private/sub', 'private'), ('读取/隐私目录/文件', '隐私'),
    ('/private/data', 'private'), ('//private/share', 'private'),
    ('https://private:user@host', 'private'), ('<tool_call>private', 'private'),
    ('sk-private123456', 'private'), ('Bearer private123456', 'private'),
    ('API key: private', 'private'), ('[{"path":"private/file"}]', 'private'),
    ('[[12345, 678]]', '12345'), ('[1, {"token":"private"}]', 'private'),
    ('[甲, ["private"]]', 'private'), ('["private"]', 'private'),
    ('[注释] < tool_call>private', 'private'), ('[名字] <|DSML|>private', 'private'),
    ('[字段] API key: private', 'private'), ('[路径] E:/private/file.csv', 'private'),
    ('【样本甲.数据.csv】', '样本'), ('Mixed/Case/key', 'Mixed'),
])
def test_private_fragments(value, marker):
    for split in range(len(value)+1):
        seen = []
        preview = ReplyPreview(seen.append, 'mixed/case/key', ['样本甲.数据.csv'])
        preview.feed('已核对。')
        preview.feed(value[:split])
        for ch in value[split:]:
            preview.feed(ch)
        assert marker not in ''.join(seen)
        assert seen[0] == '已核对。'


def test_large_read_and_random_boundaries():
    text = ('\n'.join(EXAMPLES) + '\n\n') * 30
    assert len(text) > 8192
    for seed in range(12):
        rng = random.Random(seed)
        seen = []
        preview = ReplyPreview(seen.append, '')
        pos = 0
        while pos < len(text):
            width = rng.randint(1, 240) if seed else len(text)
            preview.feed(text[pos:pos+width])
            pos += width
        assert ''.join(seen) == text
