"""Read-only adapter to trusted experiment archives; never fits a model."""
import numpy as np

from spectrumagent.data import DataError
from spectrumagent.experiments.inputs import mapping_weights, quality_mask


class AnnotationModel:
    def __init__(self, archive, identifier, labels, mapping):
        self.metadata = archive.model_metadata(identifier)
        self.model = archive.load_model(identifier)
        self.identifier = identifier
        self.labels = {str(k): v for k, v in mapping.items()}
        allowed = {item['id'] for item in labels}
        classes = set(map(str, self.metadata['classes']))
        if set(self.labels) != classes or not set(self.labels.values()) <= allowed:
            raise DataError('AUTO_CLASS_MAPPING', '请将模型的每个类别对应到当前项目标签')
        self.config = self.model.config.train

    def prepare(self, dataset):
        target = np.asarray(self.metadata['wavelengths_nm'], dtype=float)
        source = np.asarray(dataset.wavelengths, dtype=float)
        unit = str(dataset.metadata.get('wavelength units', '')).strip().lower()
        if unit in ('um', 'micrometers', 'micrometres', 'microns', 'µm'):
            source = source * 1000
        elif unit not in ('nm', 'nanometers', 'nanometres'):
            raise DataError('AUTO_AXIS_UNIT', '使用光谱模型前，请在数据头文件中明确波长单位 nm 或 um')
        if np.array_equal(source, target):
            self.weights = np.eye(len(source), dtype=np.float32)
        elif getattr(self.config, 'kind', None) == 'roi_images':
            self.weights = mapping_weights(source, target, self.config.mapping_window_nm,
                                           self.config.nearest_tolerance_nm)
        else:
            raise DataError('AUTO_AXIS_MISMATCH', '光谱矩阵模型要求输入波长与训练波长一致')
        self.scale = float(dataset.metadata.get('scale_factor', 1))
        if not np.isfinite(self.scale) or self.scale <= 0:
            raise DataError('AUTO_SCALE_INVALID', '光谱数据缩放系数须为有限正数')
        self.read_multiplier = self.scale if dataset.metadata.get('scale_applied', False) else 1

    def classify(self, dataset, mask, check):
        """Predict training-compatible pixel/neighborhood spectra, then aggregate."""
        from scipy.ndimage import minimum_filter

        k = self.metadata['neighborhood']
        radius = k // 2
        rows, cols = np.nonzero(mask)
        if not len(rows):
            return {'label_id': None, 'reason': '没有有效像素'}
        l0, l1 = max(0, int(rows.min())-radius), min(mask.shape[0], int(rows.max())+radius+1)
        s0, s1 = max(0, int(cols.min())-radius), min(mask.shape[1], int(cols.max())+radius+1)
        # Bounded region reads; never materialize a full spectral cube.
        votes = np.zeros(len(self.model.classes_), dtype=np.int64)
        score_sum = np.zeros(len(votes), dtype=np.float64)
        valid_count = 0
        for first in range(l0, l1, 16):
            check()
            last = min(first+16, l1)
            low, high = max(0, first-radius), min(mask.shape[0], last+radius)
            raw = dataset.read_region(low, high, s0, s1).astype(np.float64) * self.read_multiplier
            mapped = (raw / self.scale) @ self.weights
            valid = np.isfinite(mapped).all(axis=-1)
            quality = getattr(self.config, 'quality', None)
            if quality is not None:
                valid &= quality_mask(mapped, raw[:, :, self.weights.sum(axis=1) > 0], quality)
            safe = minimum_filter((valid & mask[low:high, s0:s1]).astype(np.uint8), k,
                                  mode='constant', cval=0)[first-low:last-low] > 0
            if not safe.any():
                continue
            padded = np.pad(mapped, ((radius, radius), (radius, radius), (0, 0)))
            total = np.zeros((last-first, s1-s0, mapped.shape[-1]), np.float64)
            for dr in range(-radius, radius+1):
                for dc in range(-radius, radius+1):
                    r, c = first-low+radius+dr, radius+dc
                    total += padded[r:r+last-first, c:c+s1-s0]
            spectra = (total[safe] / k**2).astype(np.float32)
            for start in range(0, len(spectra), 2048):
                check()
                responses = self.model.decision_function(spectra[start:start+2048], self.metadata['wavelengths_nm'])
                votes += np.bincount(responses.argmax(axis=1), minlength=len(votes))
                score_sum += responses.sum(axis=0)
                valid_count += len(responses)
        if not valid_count:
            return {'label_id': None, 'reason': '没有通过光谱及邻域检查的像素', 'valid_pixels': 0}
        winner = int(votes.argmax())
        agreement = float(votes[winner] / valid_count)
        # Agreement is an empirical within-region fraction, never a correctness probability.
        recommended = self.labels[str(int(self.model.classes_[winner]))] if agreement >= .8 else None
        return {'label_id': recommended, 'reason': '待人工核对' if recommended else '区域内类别分歧较大，请人工判断或拆分',
                'agreement': agreement, 'valid_pixels': valid_count,
                'valid_fraction': valid_count / int(mask.sum()),
                'class_votes': {str(int(c)): int(n) for c, n in zip(self.model.classes_, votes)},
                'mean_scores': (score_sum / valid_count).tolist(),
                'score_definition': self.metadata['score_definition']}
