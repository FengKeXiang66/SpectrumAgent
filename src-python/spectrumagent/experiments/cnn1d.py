"""Optional PyTorch classifier with device-independent archived weights."""
import numpy as np

from spectrumagent.data import DataError
from spectrumagent.data.error_catalog import CODE_DIAGNOSTICS

RUNTIME_UNAVAILABLE = CODE_DIAGNOSTICS['CNN1D_RUNTIME_UNAVAILABLE'].reason
NO_LINEAR_WEIGHTS = '1D-CNN 属于非线性深度学习分类器，无直接对应单个原始波长的线性权重。'


def require_torch():
    try:
        import torch
    except (ImportError, OSError):
        raise DataError('CNN1D_RUNTIME_UNAVAILABLE', RUNTIME_UNAVAILABLE) from None
    return torch


def resolve_device(torch, device):
    if device == 'cpu':
        return 'cpu'
    if torch.cuda.is_available():
        return 'cuda'
    if device == 'cuda':
        raise DataError('EXPERIMENT_INPUT_INVALID', '当前环境未检测到可用 CUDA GPU，请改用 cpu 或 auto。',
                        reason_code='cuda_unavailable')
    return 'cpu'


class SpectralCNN1DClassifier:
    def __init__(self, conv_channels=(16, 32), kernel_sizes=(5, 3), dropout=.2, epochs=30, batch_size=64,
                 learning_rate=1e-3, weight_decay=1e-4, class_weight=None, device='auto', random_state=42):
        self.conv_channels = tuple(conv_channels)
        self.kernel_sizes = tuple(kernel_sizes)
        self.dropout = dropout
        self.epochs = epochs
        self.batch_size = batch_size
        self.learning_rate = learning_rate
        self.weight_decay = weight_decay
        self.class_weight = class_weight
        self.device = device
        self.random_state = random_state
        self._network = None

    def _build(self):
        from torch import nn

        layers = []
        in_channels = 1
        for out_channels, kernel in zip(self.conv_channels, self.kernel_sizes, strict=True):
            layers.extend((nn.Conv1d(in_channels, out_channels, kernel, padding=kernel // 2),
                           nn.BatchNorm1d(out_channels), nn.ReLU()))
            in_channels = out_channels
        return nn.Sequential(*layers, nn.AdaptiveAvgPool1d(1), nn.Flatten(),
                             nn.Dropout(self.dropout), nn.Linear(in_channels, len(self.classes_)))

    @staticmethod
    def _features(X):
        X = np.asarray(X)
        if X.ndim != 2 or X.shape[1] < 4:
            raise DataError('EXPERIMENT_INPUT_INVALID', '1D-CNN 至少需要 4 个输入波段或特征。', reason_code='cnn1d_min_bands_4')
        if X.dtype.kind not in 'iuf' or not np.isfinite(X).all():
            raise DataError('EXPERIMENT_INPUT_INVALID', '1D-CNN 需要有限的二维实数光谱。', reason_code='cnn1d_invalid_input')
        return X.astype(np.float64, copy=False)

    def _standardize(self, X):
        values = ((X - self.x_mean_) / self.x_std_).astype(np.float32)
        if not np.isfinite(values).all():
            raise DataError('EXPERIMENT_DEGENERATE', '1D-CNN 标准化产生非有限值，请检查光谱数值范围。',
                            reason_code='cnn1d_scale_nonfinite')
        return values[:, None, :]

    def fit(self, X, y, *, classes=None, check=None):
        X = self._features(X)
        if len(X) < 2:
            raise DataError('EXPERIMENT_INPUT_INVALID', '1D-CNN 至少需要两条训练光谱。', reason_code='cnn1d_min_rows')
        y = np.asarray(y)
        labels = np.unique(y)
        self.classes_ = labels if classes is None else np.asarray(classes)
        if y.shape != (len(X),) or len(labels) < 2 or not np.array_equal(labels, np.sort(self.classes_)):
            raise DataError('EXPERIMENT_INPUT_INVALID', '1D-CNN 训练集必须包含与模型类别一致的有效标签。',
                            reason_code='cnn1d_missing_classes')
        indices = (y[:, None] == self.classes_).argmax(axis=1)
        self.x_mean_ = X.mean(axis=0)
        std = X.std(axis=0)
        if not np.isfinite(self.x_mean_).all() or not np.isfinite(std).all():
            raise DataError('EXPERIMENT_DEGENERATE', '1D-CNN 无法计算有限的训练集标准化参数。', reason_code='cnn1d_nonfinite_fit')
        self.x_std_ = np.where(std > 1e-12, std, 1.)
        self._network = None
        self.__dict__.pop('weights_', None)

        torch = require_torch()
        self.torch_version_ = str(torch.__version__)
        self.training_device_ = resolve_device(torch, self.device)
        devices = [torch.cuda.current_device()] if self.training_device_ == 'cuda' else []
        features = torch.from_numpy(self._standardize(X))
        targets = torch.from_numpy(indices)
        eff_batch = max(2, min(self.batch_size, len(X)))
        loader = torch.utils.data.DataLoader(
            torch.utils.data.TensorDataset(features, targets), batch_size=eff_batch, shuffle=True,
            drop_last=len(X) > eff_batch and len(X) % eff_batch == 1,
            generator=torch.Generator().manual_seed(self.random_state),
        )

        weights = None
        if self.class_weight == 'balanced':
            counts = np.bincount(indices, minlength=len(self.classes_))
            weights = torch.tensor(len(X) / (len(counts) * counts), dtype=torch.float32, device=self.training_device_)
        criterion = torch.nn.CrossEntropyLoss(weight=weights)
        with torch.random.fork_rng(devices=devices):
            torch.random.default_generator.manual_seed(self.random_state)
            if devices:
                torch.cuda.manual_seed(self.random_state)
            network = self._build().to(self.training_device_)
            optimizer = torch.optim.Adam(network.parameters(), lr=self.learning_rate, weight_decay=self.weight_decay)
            for _ in range(self.epochs):
                if check:
                    check()
                for batch, target in loader:
                    optimizer.zero_grad()
                    loss = criterion(network(batch.to(self.training_device_)), target.to(self.training_device_))
                    if not torch.isfinite(loss).item():
                        raise DataError('EXPERIMENT_DEGENERATE', '1D-CNN 训练损失出现非有限值，请降低学习率或先添加 SNV／标准化预处理。',
                                        reason_code='cnn1d_nonfinite_loss')
                    loss.backward()
                    optimizer.step()
                if check:
                    check()

        self.weights_ = {name: tensor.detach().cpu().numpy().copy() for name, tensor in network.state_dict().items()}
        self.fit_warnings_ = []
        if len(X) < 30:
            self.fit_warnings_.append(
                f'训练样本较少（{len(X)} 条），1D-CNN 易过拟合，建议结合交叉验证或优先对比 PLS-DA / 线性 SVM。')
        return self

    def decision_function(self, X):
        X = self._features(X)
        if not hasattr(self, 'weights_') or X.shape[1] != len(self.x_mean_):
            raise DataError('EXPERIMENT_INPUT_INVALID', '1D-CNN 推理特征数必须与已训练模型一致。',
                            reason_code='cnn1d_feature_mismatch')
        torch = require_torch()
        if self._network is None:
            # Both freshly trained and reloaded models predict through the same CPU path.
            with torch.random.fork_rng(devices=[]):
                network = self._build()
            network.load_state_dict({name: torch.from_numpy(array) for name, array in self.weights_.items()})
            self._network = network.eval()
        scores = np.empty((len(X), len(self.classes_)), dtype=np.float64)
        with torch.no_grad():
            for start in range(0, len(X), 2048):
                batch = torch.from_numpy(self._standardize(X[start:start+2048]))
                scores[start:start+len(batch)] = self._network(batch).numpy()
        return scores

    def __getstate__(self):
        return {key: value for key, value in vars(self).items() if key != '_network'}

    def __setstate__(self, state):
        self.__dict__.update(state)
        self._network = None
