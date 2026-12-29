"""Manual integration node. Run with pytest after building the isolated Vite fixture."""
from base64 import b64decode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
from threading import Thread
import time
from urllib.request import urlopen

import numpy as np
from spectral.io import envi
from fastapi.testclient import TestClient
from websockets.sync.client import connect

from spectrumagent.sidebar_catalog import public_catalog
from test_region_vote import actions, image, workspace, configured, synthetic, checksum


def test_real_controls(actions, tmp_path, configured):
    service,sid,_,cube,_,app=actions
    ds,_=service.runner.registry.get(cube)
    doc=app.state.annotation_sessions.drafts.get(cube)['document']
    hdr=Path(ds.header_path).with_name('synthetic.hdr')
    envi.save_image(str(hdr),np.full((240,480,6),.4),dtype=np.float32,ext='.dat',
                    metadata={'wavelength':list(range(1000,1060,10))})
    cube=str(app.state.dataset_registry.import_path(str(hdr),raw=True).datasets[0].id)
    doc['cube_id']=cube
    doc['regions'][0]['geometry']['rows']=[[r,0,480] for r in range(240)]
    version=app.state.annotation_sessions.import_external(cube,doc)['id']
    result,folder,roi=synthetic((*actions[:3],cube,version,app))
    before={p.name:checksum(p.read_bytes()) for p in folder.iterdir()}
    model,run=result['model_id'],result['run_id']
    client=TestClient(app,headers={'Authorization':'Bearer '+app.state.testing_identity.token})
    root=f'/api/v1/agent/sessions/{sid}/experiment-history/{model}/inferences/{run}'
    directory=Path(os.environ['VOTE_UI_OUTPUT']).resolve()
    assets=directory/'static'
    calls=[]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def deliver(self,data,mime='application/json',code=200):
            self.send_response(code)
            self.send_header('Content-Type',mime)
            self.end_headers()
            self.wfile.write(data)
        def do_GET(self):
            if self.path=='/fixture':
                return self.deliver(json.dumps(dict(sid=sid,model=model,run=run,project=configured,
                                                    catalog=public_catalog())).encode())
            if self.path=='/':
                return self.deliver((assets/'index.html').read_bytes(),'text/html')
            for path in (assets/'assets').iterdir():
                if self.path=='/assets/'+path.name:
                    return self.deliver(path.read_bytes(),'text/css' if path.suffix=='.css' else 'text/javascript')
            self.send_error(404)
        def do_POST(self):
            if self.path!='/invoke' or self.headers.get('Origin')!=base:
                return self.send_error(403)
            r=json.loads(self.rfile.read(int(self.headers['content-length'])))
            op=r['op']
            calls.append(op)
            if op=='project_results':
                assert r['project_id']==configured
                reply=client.get(f'/api/v1/agent/projects/{configured}/results?category=inference&status=succeeded')
            else:
                assert (r['id'],r['model_id'],r['run_id'])==(sid,model,run)
                if op=='inference_task':
                    reply=client.get(root+{'get':'','result':'/result'}[r['action']])
                elif op=='prepare_inference_report':
                    reply=client.post(root+'/report')
                elif op=='inference_report_location':
                    reply=client.get(root+'/report-location')
                else:
                    n=r['file_index']
                    assert n in (0,1)
                    url=root+f'/region-votes/{n}'
                    if op=='inference_plot':
                        reply=client.get(root+f'/plots/{n}',params={'kind':r['kind']})
                    elif op=='region_vote':
                        reply=client.post(url,json={'expected':r['expected']}) if r.get('expected') else client.get(url)
                    elif op=='region_vote_export':
                        reply=client.get(url+'/export',params={'expected':r['expected']})
                        if reply.status_code==200:
                            (directory/'synthetic.zip').write_bytes(reply.content)
                            return self.deliver(json.dumps(dict(saved=True,bytes=len(reply.content))).encode())
                    else:
                        raise AssertionError(op)
            if reply.is_error:print(op,reply.text[:350])
            self.deliver(reply.content,code=reply.status_code)
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    base='http://127.0.0.1:'+str(server.server_port)
    Thread(target=server.serve_forever,daemon=True).start()
    profile=tmp_path/'chrome'
    browser=os.environ.get('VOTE_BROWSER',r'C:\Program Files\Google\Chrome\Application\chrome.exe')
    with (directory/'chrome.log').open('w') as log:
        proc=subprocess.Popen([browser,'--headless=new','--no-first-run','--disable-background-networking',
            '--disable-sync','--disable-gpu','--disable-default-apps','--no-default-browser-check',
            '--remote-debugging-port=0','--user-data-dir='+str(profile),'about:blank'],
            creationflags=subprocess.CREATE_NO_WINDOW,stdout=log,stderr=log)
    try:
        for _ in range(120):
            if (profile/'DevToolsActivePort').exists():break
            time.sleep(.1)
        port=(profile/'DevToolsActivePort').read_text().splitlines()[0]
        tabs=json.load(urlopen('http://127.0.0.1:'+port+'/json/list',timeout=3))
        with connect(next(t for t in tabs if t['type']=='page')['webSocketDebuggerUrl'],max_size=8000000) as ws:
            seq=0
            def command(method,**params):
                nonlocal seq
                seq+=1
                ws.send(json.dumps(dict(id=seq,method=method,params=params)))
                while True:
                    msg=json.loads(ws.recv(timeout=10))
                    if msg.get('method')=='Runtime.exceptionThrown':
                        print(str(msg)[:700])
                    if msg.get('id')==seq:
                        return msg['result']
            def js(expr):
                res=command('Runtime.evaluate',expression=expr,returnByValue=True)
                assert 'exceptionDetails' not in res,res
                return res['result'].get('value')
            def wait(expr):
                for _ in range(100):
                    if js(expr):return
                    time.sleep(.06)
                raise AssertionError((expr,js('document.body.innerText')[-1100:],calls))
            def click(label):
                expr=f"[...document.querySelectorAll('button')].find(b=>!b.disabled&&b.textContent==='{label}')"
                wait('!!'+expr)
                js(expr+'.click()')
            def shot(name):
                time.sleep(.15)
                (directory/(name+'.png')).write_bytes(b64decode(command('Page.captureScreenshot',format='png')['data']))
            command('Runtime.enable')
            command('Emulation.setDeviceMetricsOverride',width=1500,height=1180,deviceScaleFactor=1,mobile=False)
            command('Page.navigate',url=base)
            wait("document.body?.innerText.includes('打开对比报告（HTML）')")
            assert not js("[...document.querySelectorAll('button')].some(b=>b.textContent==='按区域投票')")
            shot('card')
            click('查看全部文件（2）')
            click('按区域投票')
            click('生成当前文件的区域投票')
            wait("document.querySelector('.rv-plot img[hidden]')?.naturalWidth>0")
            js("""(()=>{let img=document.querySelector('.rv-plot img:not([hidden])'),r=img.getBoundingClientRect();
                img.dispatchEvent(new MouseEvent('click',{bubbles:true,clientX:r.left+r.width/16,clientY:r.top+r.height/8}))})()""")
            wait("document.querySelector('.rv-controls select')?.value==='0'")
            click('仅有效像元区域染色')
            wait("!!document.querySelector('img[alt=仅有效像元区域染色]')")
            shot('valid')
            click('逐像元染色')
            wait("!!document.querySelector('img[alt=逐像元分类]')")
            shot('pixel')
            click('定位平票区域')
            wait("document.body.innerText.includes('400 票')&&document.querySelector('.rv-controls select').value==='11'")
            click('导出区域结果')
            wait("document.body.innerText.includes('已导出原分辨率')")
            js("""(()=>{let q=document.querySelector('input[type=search]');
                Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(q,'区域投票');
                q.dispatchEvent(new Event('input',{bubbles:true}))})()""")
            wait("document.querySelectorAll('.tool-row').length===1")
            js("document.querySelector('.tool-star').click()")
            wait("document.querySelector('.tool-star').getAttribute('aria-pressed')==='true'")
            shot('result')
            click('配置')
            wait("document.querySelectorAll('.tool-detail select').length===2&&document.querySelector('.tool-detail select')?.options.length===2")
            js("(()=>{let q=document.querySelector('.tool-detail select');q.selectedIndex=1;q.dispatchEvent(new Event('change',{bubbles:true}))})()")
            wait("document.querySelectorAll('.tool-detail select').length===3")
            shot('setup')
            click('打开结果并核对轮廓')
            click('合成批次 2/影像.hdr')
            click('生成当前文件的区域投票')
            wait("document.querySelector('.rv-summary')?.textContent.includes('32 区')")
            click('合成批次 1/影像.hdr')
            wait("document.querySelector('.rv-summary')?.textContent.includes('靛蓝 11')")
            assert before=={p.name:checksum(p.read_bytes()) for p in folder.iterdir()}
            assert set(calls)=={'inference_task','inference_plot','region_vote','region_vote_export','project_results'}
            command('Page.reload')
            wait("document.body?.innerText.includes('打开对比报告（HTML）')")
            start=len(calls)
            click('打开对比报告（HTML）')
            wait("document.body.dataset.report?.length===64")
            assert calls[start:]==['prepare_inference_report','inference_report_location']
            digest=js('document.body.dataset.report')
            html=(folder/f'report-{digest[:24]}.html').read_bytes()
            assert checksum(html)==digest and html.count(b'data-vote-key=')==2
            assert all(checksum((folder/name).read_bytes())==value for name,value in before.items())
            evidence=dict(calls=calls,external_model_calls=0,parent_hashes=before,parent_unchanged=True,
                          exported_sha256=checksum((directory/'synthetic.zip').read_bytes()))
            (directory/'ui-facts.json').write_text(json.dumps(evidence,indent=2))
            print(evidence)
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        server.shutdown()
        server.server_close()
