"""Training-only physical identity and the report protocol reused inside CV."""
from collections import Counter
import numpy as np

from .evaluation_definition import definition_for
from .sample_evaluation import FIXED_COHORT_SCORING, aggregate, source_key, source_ref, voting_definition


def physical_ids(config, origins):
    definition = definition_for(config, training_only=True)
    if not definition or definition['mode']=='MIXED':
        raise ValueError('实物排序须明确IMAGE或MAPPED；MIXED不参与实物排序')
    if config.train.kind == 'managed_v1':
        identities = config.train.roster.identities
        if any(row['source'] not in identities or row.get('sample_id', identities[row['source']]) != identities[row['source']]
               for row in origins):
            raise ValueError('受管行与确认成员不一致')
        return np.asarray([identities[row['source']] for row in origins], dtype=str)
    mapping={row['source_ref']:row['sample_id'] for row in definition['mapping']}
    return np.asarray([source_key(row['source']) if definition['mode']=='IMAGE' else mapping[source_ref(row['source'])]
                       for row in origins],dtype=str)


class SampleScorer:
    def __init__(self, config, data, *, fixed_cohort=True):
        self.config,self.data=config,data
        self.definition=voting_definition(definition_for(config,training_only=True),
            {'scoring': FIXED_COHORT_SCORING} if fixed_cohort else None)
        self.groups=physical_ids(config,data.origins)
        self.managed = config.train.kind == 'managed_v1'
        self.sources = (list(config.train.roster.identities) if self.managed else
                        [m.header_path for m in config.train.members])
        self.truth = data.y.copy()
        self.truth.setflags(write=False)
        self.source_groups=physical_ids(config,[{'source':source} for source in self.sources])

    def score(self, prediction, indices=None):
        indices=np.arange(len(self.data.y)) if indices is None else np.asarray(indices)
        prediction = np.asarray(prediction)
        if (indices.ndim != 1 or indices.dtype.kind not in 'iu' or len(set(indices)) != len(indices)
                or np.any(indices < 0) or np.any(indices >= len(self.truth))
                or prediction.shape != indices.shape or prediction.dtype.kind not in 'iu'):
            raise ValueError('实物评分需要逐行唯一的整数预测')
        selected=set(self.groups[indices])
        if len(indices) != np.isin(self.groups, list(selected)).sum():
            raise ValueError('实物观测不能拆分评分')
        # Include zero-observation views of selected objects; OOF also lists
        # objects with no saved observations at all, without assigning fake folds.
        sources=self.sources if len(indices)==len(self.data.y) else [s for s,g in zip(self.sources,self.source_groups) if g in selected]
        report=aggregate([('test',self.truth[indices],prediction,(self.data.origins[i] for i in indices))],
            self.config.classes,self.definition,{'test':sources}, member_refs=self.managed)['roles']['test']
        missing=sorted(set(self.config.classes)-{row['truth'] for row in report['rows'] if row['status']=='included'})
        report['missing_classes']=missing
        report['defined']=report['metrics'] is not None and not missing
        if report['metrics'] is not None:
            report['metrics'].update(evaluation_unit='sample',purpose='training_oof_validation')
        return report

    def support(self, indices=None, components=None):
        # Structural eligibility only. No prediction or metric exists at this point.
        by_object = {}
        for i in range(len(self.truth)) if indices is None else indices:
            key = self.groups[i]
            by_object.setdefault(key, Counter())[int(self.truth[i])] += 1
        eligible = {label:set() for label in self.config.classes}
        for key, counts in by_object.items():
            if len(counts) == 1 and sum(counts.values()) >= self.definition['minimum_valid']:
                eligible[next(iter(counts))].add(components[key] if components else key)
        return {str(label):len(items) for label,items in eligible.items()}
