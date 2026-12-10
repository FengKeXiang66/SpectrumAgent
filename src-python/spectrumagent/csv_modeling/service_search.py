"""Search uses the same scoped drafts, review grants and exactly-once task ledger."""
from spectrumagent.contracts.schema_v2 import OperationIdentity
from spectrumagent.csv_store.store import bounded,json_value,fail
from spectrumagent.tasks.service import digest
from spectrumagent.clarification.schema import Scope
from .service_v2 import CsvModelingV2
from .results import ArtifactsV2
from . import search_models

class SearchArtifacts(ArtifactsV2):
    files=(*ArtifactsV2.files,'search.json')

    def verify_state(self,context,record,folder):
        from . import search_engine

        report=json_value(bounded(folder/'search.json'))
        if report.get('protocol')!='csv-search/1' or report.get('sha256')!=digest({k:v for k,v in report.items() if k!='sha256'}):
            fail('寻优报告身份不符','CSV_SEARCH_STATE')
        original=context['intent']['parameters'];plan=original['frozen_split']
        if (report['input']!=plan['input'] or report['train_row_ids']!=plan['train_row_ids'] or report['test_row_ids']!=plan['test_row_ids']
            or report['folds']!=plan['folds'] or report['test_used_for_selection'] is not False):fail('寻优范围不属于冻结训练行','CSV_SEARCH_STATE')
        candidates=list(search_engine.candidates(original))
        if len(candidates)!=len(report['candidates']) or any(any(row.get(k)!=v for k,v in candidate.items()) for row,candidate in zip(report['candidates'],candidates)):
            fail('候选范围与原授权不符','CSV_SEARCH_STATE')
        selected=search_engine.winner_values(original,report)
        if json_value(bounded(folder/'split.json'))!=selected['frozen_split']:fail('最终模型未沿用原留出集','CSV_SEARCH_STATE')
        training=json_value(bounded(folder/'training.json'))
        if training['search']['report_sha256']!=report['sha256'] or record.get('search')!=training['search']:
            fail('模型登记未绑定寻优报告','CSV_SEARCH_STATE')
        translated={**context,'intent':{**context['intent'],'parameters':selected}}
        super().verify_state(translated,record,folder)

    def state_projection(self,folder):
        return {**super().state_projection(folder),'search':json_value(bounded(folder/'search.json'))}

class CsvModelingSearch(CsvModelingV2):
    operation=OperationIdentity(canonical_id='dataset.csv.supervised_search',adapter='csv.modeling',implementation_version='3')
    field_version=3
    binding_kind='csv-modeling-search'
    request_model=search_models.PrepareSearch
    execution_path='csv_modeling.search_v3'
    record_protocol='csv-model/3'
    field_definitions=staticmethod(search_models.fields)
    split_config=staticmethod(search_models.config)
    @staticmethod
    def validate_split(data,values,plan):
        from . import search_split

        return search_split.validate(data,values,plan)

    def make_artifacts(self):return SearchArtifacts(self)
    def _freeze(self,caller,reference):
        _,identifier,_,_=self._operation(caller,reference)
        document=self.drafts.load(Scope(project_id=caller.project_id,session_id=caller.session_id,draft_id=identifier))
        if not document.proposal and document.status!='cancelled' and 'search_model_mode' not in document.parameters:
            self._patch(document,{'search_model_mode':'automatic'},source='deterministic',evidence='search UI strategy default; explicit candidate lists remain authoritative; not execution authorization')
        return super()._freeze(caller,reference)
    def freeze_split(self,data,values,previous=None):
        from . import search_engine,search_split

        for chain in values['search_preprocessing']:search_engine.preprocessing(data.metadata,chain)
        return search_split.freeze(data,values,previous)
    def train(self,data,values,context):
        from . import search_engine

        return search_engine.fit(data,values,context)
