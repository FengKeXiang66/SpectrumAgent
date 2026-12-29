"""Editorial labels only. Membership, parameters and publication come from registries."""

DATA, ANNOTATION, SAMPLE, PREP, BANDS, MODEL, SPLIT, STUDY, INFER, RESULT, WORK = GROUPS = (
    '数据导入与体检', '标注与样本管理', '取谱与采样', '光谱预处理', '波段选择与降维',
    '分类与回归', '划分与评价', '实验与寻优', '推理与染色', '历史结果与报告', '工作台操作',
)

OPERATORS = {
    'snv': (PREP, '标准正态变量 SNV', '逐谱校正基线偏移和尺度差异，注意标准差定义。'),
    'savgol_smooth': (PREP, '平滑 SG', '用 Savitzky–Golay 局部多项式抑制噪声，尽量保留峰形。'),
    'savgol_derivative': (PREP, '导数 SG', '用 Savitzky–Golay 一阶或二阶导突出峰形变化，注意采样间隔。'),
    'msc': (PREP, '多元散射校正 MSC', '按参考谱校正偏移与乘性散射。'),
    'emsc': (PREP, '扩展多元散射校正 EMSC', '用参考谱和多项式描述散射与基线变化。'),
    'absorbance': (PREP, '吸光度变换', '对反射率取负对数，需核对非正值处理方式。'),
    'continuum_removal': (PREP, '连续统去除', '用包络线归一化光谱，比较相对吸收深度。'),
    'mean_center': (PREP, '均值中心化', '减去各特征在训练集上的均值。'),
    'standard_scale': (PREP, '标准化 Z-score', '逐列消除均值与尺度差异。'),
    'minmax_scale': (PREP, '最小最大缩放 MinMax', '根据各特征的最小值和极差调整尺度。'),
    'area_normalize': (PREP, '面积归一化', '按每条光谱的积分面积缩放。'),
    'vector_normalize': (PREP, '向量归一化 L2', '按每条光谱的向量长度缩放。'),
    'reflectance': (PREP, '反射率标定 B01', '根据影像头信息确定标定方法，避免重复转换。'),
    'wavelength_crop': (BANDS, '波长裁剪', '保留指定区间，去掉边缘或无关波段。'),
    'wavelength_resample': (BANDS, '波长重采样', '插值到目标波长轴，便于对齐不同采样间隔。'),
    'explicit_select': (BANDS, '固定波段选择', '按给定波长和容差匹配最近通道。'),
    'band_aggregate': (BANDS, '波段聚合', '对相邻波段分箱，取均值或中位数。'),
    'vip_select': (BANDS, '变量重要性选择 VIP', '用训练标签和偏最小二乘模型筛选重要波段。'),
    'spa_select': (BANDS, '连续投影选择 SPA', '逐次投影筛选冗余较低的波段。'),
    'pca': (BANDS, '主成分分析 PCA', '把相关波段投影到方差较大的正交方向。'),
    'mnf': (BANDS, '最小噪声分离 MNF', '估计噪声协方差并白化，分离信号与噪声。'),
    'ica': (BANDS, '独立成分分析 ICA', '从混合光谱中分离统计独立分量。'),
    'extract.region_center': (SAMPLE, '区域中心像元', '从有效区域选取中心像元的光谱。'),
    'extract.specified_pixels': (SAMPLE, '指定像元取谱', '按指定行列坐标提取像元光谱。'),
    'extract.stride': (SAMPLE, '间隔采样', '在规则网格上按步长抽取有效像元。'),
    'extract.region_mean': (SAMPLE, '区域平均谱', '对各波段的区域像元求均值。'),
    'extract.region_median': (SAMPLE, '区域中位谱', '逐波段取中位数，降低极端值影响。'),
    'extract.eroded_mean': (SAMPLE, '内缩区域均值', '腐蚀轮廓后求均值，减少边界混合像元影响。'),
    'extract.patch_mean': (SAMPLE, '像元块均值', '对区域内完整且不重叠的像元块求均值。'),
    'extract.region_cluster': (SAMPLE, '区域聚类取谱', '按区域内光谱相似性分组，提取代表谱。'),
}

MODELS = {
    'plsda': ('偏最小二乘判别 PLS-DA', '提取与类别指示变量相关的潜变量进行分类。'),
    'lda': ('收缩线性判别 LDA', '收缩协方差估计，学习区分类别的线性边界。'),
    'svm': ('支持向量机 SVM', '通过线性核或径向基核寻找最大间隔分类边界。'),
    'rf': ('随机森林分类 RF', '汇总多棵随机决策树的类别预测。'),
    'cnn1d': ('一维卷积神经网络 1D-CNN', '沿波段轴学习局部特征进行分类，需本机深度学习依赖。'),
    'plsr': ('偏最小二乘回归 PLSR', '用与连续目标相关的潜变量拟合定量关系。'),
    'svr': ('支持向量回归 SVR', '在容差带外惩罚预测误差，可拟合非线性关系。'),
    'rfr': ('随机森林回归 RFR', '对多棵随机决策树的连续预测取平均。'),
}
