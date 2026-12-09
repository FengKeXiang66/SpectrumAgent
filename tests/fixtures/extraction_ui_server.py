"""Opt-in browser fixture: real isolated backend/storage, scripted model only."""
import argparse,json,os,sys
from pathlib import Path
from uuid import uuid4
ROOT=Path(__file__).resolve().parents[2];sys.path[:0]=[str(ROOT/'src-python'),str(ROOT),str(ROOT/'tests')]
if __name__=='__main__':
    args=argparse.ArgumentParser();args.add_argument('--root',required=True);args.add_argument('--port',type=int,default=8946);opt=args.parse_args()
    root=Path(opt.root).resolve();root.mkdir(exist_ok=False);os.environ['SPECTRUMAGENT_PERMANENT_ROOT']=str(root/'permanent')
    import numpy as np
    from spectral.io import envi
    from backend.paths import AppPaths
    from backend.identity import EngineIdentity
    from spectrumagent.app import create_app
    from spectrumagent.projects import Projects
    from spectrumagent.annotation.labels import LabelStore,SimpleLabelRequest
    from spectrumagent.agent.llm import ChatResult,ToolCall
    from test_spectral_extraction import document
    from fastapi import Request
    from fastapi.middleware.cors import CORSMiddleware
    identity=EngineIdentity();app=create_app(AppPaths(root/'application'),identity)
    projects=Projects(app.state.extraction.database);project=projects.create('N06a 浏览器验证',output_root=str(root/'output'));projects.select(project['id'])
    source=root/'source';source.mkdir();values=np.arange(1,51,dtype=np.float64).reshape(5,5,2)
    envi.save_image(str(source/'actual.hdr'),values,dtype=np.float64,ext='.dat',metadata={'wavelength':[1000,1010]})
    cube=str(app.state.dataset_registry.import_path(str(source/'actual.hdr'),raw=True).datasets[0].id)
    label=LabelStore(app.state.extraction.database).add(SimpleLabelRequest(project_id=project['id'],name='材料',color_hex='#226688'))
    doc=document(cube,values.shape);doc['classes']=doc['classes'][:1];doc['classes'][0]['code']=label['code']
    app.state.annotation_sessions.import_external(cube,doc)
    sessions=[app.state.agent_sessions.create(project_id=project['id'])['id'] for _ in range(3)]
    class Model:
        def chat(self,messages,tools):
            text=messages[-1]['content'];changes={}
            for m in messages:
                try:config=json.loads(m['content'])
                except (ValueError,TypeError):continue
                if 'parameters' in config:method=config['parameters'].get('method')
            if '中位数' in text:changes['method']='region_median'
            elif '腐蚀' in text:changes['method']='eroded_mean'
            elif '均值' in text:changes['method']='region_mean'
            elif '中心' in text:changes['method']='region_center'
            elif '步长' in text:changes['method']='stride'
            else:changes['method']=method
            if '分类' in text or '标签' in text:changes['target_kind']='classification'
            if '分组未知' in text or '无分组' in text:changes['grouping_basis']='unknown'
            if '普通' in text:changes['ordinary_without_complete_batches']=True
            if '步长2' in text or '步长二' in text:changes['step']=2
            with (root/'model.jsonl').open('a',encoding='utf-8') as f:f.write(json.dumps({'text':text,'changes':changes},ensure_ascii=False)+'\n')
            return ChatResult(content=None,finish_reason='tool_calls',tool_calls=[ToolCall(id=str(uuid4()),name='draft.propose',arguments_json=json.dumps({'changes':[dict(field=k,action='set',value=v) for k,v in changes.items()]}))])
    app.state.agent_llm_factory=lambda sid:Model()
    app.add_middleware(CORSMiddleware,allow_origins=['http://127.0.0.1:1436'],allow_methods=['*'],allow_headers=['*'])
    @app.post('/__smoke/download/{filename}')
    async def download(filename:str,request:Request):
        assert filename in ('data.csv','metadata.json')
        folder=root/'downloads';folder.mkdir(exist_ok=True)
        (folder/filename).write_bytes(await request.body());return {'saved':True}
    fixture=ROOT/'.runtime/n06a-ui.json';fixture.parent.mkdir(exist_ok=True)
    fixture.write_text(json.dumps(dict(base=f'http://127.0.0.1:{opt.port}',token=identity.token,project=project['id'],sessions=sessions,cube=cube)),'utf-8')
    import uvicorn
    uvicorn.run(app,host='127.0.0.1',port=opt.port,log_level='warning')
