"""Real Chrome controls with scripted IPC/model transport via local Chrome CDP.

No driver/package/network download. Run with --browser; evidence goes to --output.
"""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.request import urlopen
from websockets.sync.client import connect

ROOT=Path(__file__).resolve().parents[1]
sys.stdout.reconfigure(encoding='utf-8',errors='replace')
sys.path[:0]=[str(ROOT/'src-python'),str(ROOT)]
from spectrumagent.operator_prompts import template_rows, VERSION, PURPOSES


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--browser',required=True)
    parser.add_argument('--output',required=True)
    args=parser.parse_args()
    output=Path(args.output).resolve();output.mkdir(parents=True,exist_ok=True)
    fixture=ROOT/'.runtime'/'prompt-options.json';fixture.parent.mkdir(exist_ok=True)
    fixture.write_text(json.dumps(dict(template_version=VERSION,purposes=PURPOSES,operators=template_rows(),source=None),ensure_ascii=False),encoding='utf-8')
    def port():
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));return sock.getsockname()[1]
    driver_port,vite_port=port(),port()
    base=f'http://127.0.0.1:{driver_port}'
    def http(path):
        with urlopen(base+path,timeout=3) as response:return json.load(response)
    def wait(check):
        last=None
        for _ in range(150):
            try:
                result=check()
                if result:return result
            except Exception as error:last=error
            time.sleep(.1)
        raise AssertionError('browser wait failed: '+str(last))
    flags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0
    logs=[(output/name).open('w',encoding='utf-8') for name in ('chrome.log','vite.log')]
    stack=ExitStack()
    processes=[];connection=None;checks=[]
    try:
        processes.append(subprocess.Popen([args.browser,'--headless=new','--disable-gpu','--no-first-run','--no-default-browser-check',
            f'--remote-debugging-port={driver_port}',f'--user-data-dir={output / "profile"}','about:blank'],stdout=logs[0],stderr=subprocess.STDOUT,creationflags=flags))
        vite=ROOT/'node_modules'/'vite'/'bin'/'vite.js'
        if not vite.exists():vite=ROOT.parents[1]/'node_modules'/'vite'/'bin'/'vite.js'
        processes.append(subprocess.Popen(['node',str(vite),'--port',str(vite_port)],cwd=ROOT,stdout=logs[1],stderr=subprocess.STDOUT,creationflags=flags))
        version=wait(lambda:http('/json/version'))
        wait(lambda:urlopen(f'http://127.0.0.1:{vite_port}/tests/fixtures/operator-prompt-ui.html',timeout=2).status==200)
        target=next(t for t in http('/json/list') if t['type']=='page')
        connection=stack.enter_context(connect(target['webSocketDebuggerUrl'],open_timeout=5,max_size=4*1024*1024))
        sequence=0
        def cdp(method,params=None):
            nonlocal sequence
            sequence+=1
            connection.send(json.dumps(dict(id=sequence,method=method,params=params or {})))
            while True:
                response=json.loads(connection.recv(timeout=20))
                if response.get('id')==sequence:
                    assert 'error' not in response,response
                    return response.get('result',{})
        def js(script,*arguments):
            result=cdp('Runtime.evaluate',dict(expression='(function(){'+script+'}).apply(null,'+json.dumps(arguments)+')',returnByValue=True))
            assert 'exceptionDetails' not in result,result
            return result['result'].get('value')
        def click(text):
            point=js('const b=[...document.querySelectorAll("button")].find(b=>b.textContent===arguments[0]); if(!b||b.disabled)throw Error("button disabled/missing");b.scrollIntoView();const r=b.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2};',text)
            cdp('Input.dispatchMouseEvent',point|dict(type='mousePressed',button='left',clickCount=1))
            cdp('Input.dispatchMouseEvent',point|dict(type='mouseReleased',button='left',clickCount=1))
        def fill(label,text):
            js('const b=document.querySelector("[aria-label="+JSON.stringify(arguments[0])+"]");b.focus();b.select();',label)
            cdp('Input.insertText',dict(text=text))
        def enabled(text):return js('return [...document.querySelectorAll("button")].some(b=>b.textContent===arguments[0]&&!b.disabled)',text)
        def select(label,value):
            js('const b=document.querySelector("select[aria-label="+JSON.stringify(arguments[0])+"]");b.value=arguments[1];b.dispatchEvent(new Event("change",{bubbles:true}));',label,value)
        cdp('Page.navigate',{'url':f'http://127.0.0.1:{vite_port}/tests/fixtures/operator-prompt-ui.html'})
        wait(lambda:js('return !!document.querySelector("select")'))
        click('读取模板及已确认标注引用')
        wait(lambda:js('return document.querySelector("select[aria-label=算子实现]").options.length>2'))
        assert js('return [...document.querySelector("select[aria-label=算子实现]").options].some(o=>o.disabled&&o.text.includes("experiments.pipeline.snv"))')
        assert js('return document.body.textContent.includes("ddof 默认 1")')
        checks.append('unpublished_adapters_disabled_same_name_math_shown')
        index=js('return [...document.querySelector("select[aria-label=算子实现]").options].find(o=>o.text.includes("preprocess.image_run.snv")).value')
        select('算子实现',index)
        assert js('return document.querySelector(arguments[0]).value','input[aria-label="参数 zero_std"]')=='"zeros"'
        fill('参数 zero_std','"invalid"');click('生成预览')
        wait(lambda:js('return document.querySelector("[role=alert]")?.textContent.includes("schema")'))
        checks.append('schema_defaults_and_illegal_parameter_error')
        fill('参数 zero_std','"zeros"');click('生成预览')
        wait(lambda:js('return !!document.querySelector("textarea")'))
        assert not enabled('发送已核验提示词给 AI')
        text=js('return document.querySelector("textarea").value');definition=json.loads(text)
        assert definition['operation']['implementation_version']=='1' and definition['input']['cube_id']
        click('重新解析并核验');wait(lambda:enabled('发送已核验提示词给 AI'))
        edited=json.loads(text);edited['params']['zero_std']='error';edited=json.dumps(edited,ensure_ascii=False,indent=2)
        fill('编辑提示词',edited)
        assert not enabled('发送已核验提示词给 AI')
        click('重新解析并核验');wait(lambda:enabled('发送已核验提示词给 AI'))
        assert js('return document.body.textContent.includes("params.zero_std")')
        click('发送已核验提示词给 AI')
        sent=js('return window.testLog.filter(x=>x.action==="send")')
        assert len(sent)==1 and sent[0]['body']['content']==edited and sent[0]['body']['operator_prompt']['verification_id']
        checks.append('preview_edit_revoke_reverify_diff_and_exact_send')
        fill('编辑提示词','SNV，但使用另一个参数')
        click('重新解析并核验')
        wait(lambda:js('return document.querySelector("[role=alert]")?.textContent.includes("未核验")'))
        assert not enabled('发送已核验提示词给 AI')
        fill('编辑提示词',json.dumps(definition|{'handler':'run'}));click('重新解析并核验')
        wait(lambda:js('return document.querySelector("[role=alert]")?.textContent.includes("冲突")'))
        assert not enabled('发送已核验提示词给 AI')
        checks.append('ambiguity_and_conflict_never_reuse_verification')
        fill('编辑提示词',text);click('重新解析并核验');wait(lambda:enabled('发送已核验提示词给 AI'))
        click('切换工作区输入')
        wait(lambda:js('return !document.querySelector("textarea")'))
        checks.append('workspace_input_change_revokes_preview')
        # Return to a fresh preview then remount under another session/project.
        click('读取模板及已确认标注引用');wait(lambda:js('return document.querySelector("select[aria-label=算子实现]").options.length>2'))
        select('算子实现',index);click('生成预览');wait(lambda:js('return !!document.querySelector("textarea")'))
        click('切换会话');wait(lambda:js('return !document.querySelector("textarea")'))
        js('window.holdNext=true')
        click('读取模板及已确认标注引用');wait(lambda:js('return !!window.releaseOptions'))
        click('切换项目');wait(lambda:js('return !document.querySelector("textarea")'))
        js('window.releaseOptions({})')
        assert js('return document.querySelector("select[aria-label=算子实现]").options.length')==1
        assert len(js('return window.testLog.filter(x=>x.action==="send")'))==1
        checks.append('session_project_change_and_delayed_response_cannot_misroute_old_text')
        result=dict(passed=len(checks),checks=checks,browser=version['Browser'],
            transport='scripted; real React/Chrome controls; CDP input/select change events',
            external_model_service=False,numerical_execution=False,calls=js('return window.testLog'))
        (output/'results.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps({k:v for k,v in result.items() if k not in ('calls','driver')},ensure_ascii=False))
    finally:
        if connection:
            try:cdp('Browser.close')
            except Exception:pass
        stack.close()
        for process in processes:
            process.terminate()
            try:process.wait(timeout=10)
            except subprocess.TimeoutExpired:process.kill()
        for log in logs:log.close()


if __name__=='__main__':main()
