"""Real Chromium + synthetic camera; no physical BLE/camera required.
Run with the test requirements installed: python tests/browser_smoke.py
"""
import csv
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import urllib.request
from playwright.sync_api import sync_playwright

BASE=Path(__file__).resolve().parents[1]
PORT=8876
URL=f'http://localhost:{PORT}'


def run():
    with tempfile.TemporaryDirectory(prefix='nuromova-test-') as data:
        env=dict(os.environ, NUROMOVA_RECORDINGS=data)
        server_log=open(Path(data)/'server.log','w+',encoding='utf-8')
        process=subprocess.Popen([sys.executable,str(BASE/'web_server.py'),'--port',str(PORT)],cwd=BASE,env=env,stdout=server_log,stderr=server_log)
        try:
            for _ in range(100):
                try:
                    urllib.request.urlopen(URL+'/api/status',timeout=.2);break
                except Exception:
                    if process.poll() is not None:raise RuntimeError('Server exited; inspect test log')
                    time.sleep(.1)
            with sync_playwright() as p:
                browser=p.chromium.launch(headless=True,args=['--use-fake-device-for-media-stream','--use-fake-ui-for-media-stream'])
                page=browser.new_page(viewport={'width':1500,'height':1100},permissions=['camera'])
                errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
                page.on('console',lambda m: print('BROWSER:',m.text) if m.type=='error' else None)
                page.goto(URL)
                cfg={'mode':'auto','order':'fixed','actions':[{'name':'点头','label':'nod','instruction':'自然点头一次','prepare':.3,'duration':.5,'rest':.3,'repeats':2}]}
                page.evaluate('(cfg)=>localStorage.setItem("nuromova-config-v1",JSON.stringify(cfg))',cfg)
                page.reload();page.locator('#participant').fill('TEST_AUTO');page.locator('#source').select_option('demo');page.locator('#connect').click()
                page.wait_for_function('document.querySelector("#connection").classList.contains("on")')
                page.locator('#camera').click();page.wait_for_function('document.querySelector("#preview").readyState >= 2')
                page.locator('#start').click();page.wait_for_function('document.querySelector("#cue").textContent === "采样已保存"',timeout=20000)
                records=page.request.get(URL+'/api/sessions').json();assert len(records)==1
                auto=records[0];assert auto['status']=='complete' and auto['counts']['frames']>0
                assert auto['counts']['eeg']>500 and auto['counts']['imu']>50
                events=list(csv.DictReader(io.StringIO(page.request.get(f'{URL}/api/sessions/{auto["id"]}/files/events.csv').text())))
                assert sum(e['type']=='trial_end' for e in events)==2
                assert sum(e['type']=='phase_start' and e['phase']=='action' for e in events)==2
                assert len(page.request.get(f'{URL}/api/sessions/{auto["id"]}/files/video.webm').body())>1000
                decoded=page.evaluate('''async (url) => {
                    const v=document.createElement('video');v.muted=true;v.src=url;
                    await new Promise((resolve,reject)=>{v.onloadeddata=resolve;v.onerror=()=>reject(Error('Video cannot decode'));});
                    await v.play();await new Promise(r=>setTimeout(r,200));const ok=v.videoWidth>0&&v.currentTime>0;v.pause();return ok;
                }''',f'/api/sessions/{auto["id"]}/files/video.webm')
                assert decoded
                # Manual actions, pause/restart, redo, save.
                page.locator('#mode').select_option('manual');page.locator('#participant').fill('TEST_MANUAL')
                page.locator('#start').click();page.locator('#manualStart').wait_for(state='visible');page.locator('#manualStart').click();page.wait_for_timeout(300)
                page.locator('#pause').click();page.locator('#pause').click();page.locator('#manualStart').click();page.wait_for_timeout(300)
                page.locator('#redo').click();page.wait_for_timeout(300);page.locator('#manualEnd').click();page.locator('#stop').click()
                page.wait_for_function('document.querySelector("#cue").textContent === "采样已保存"',timeout=20000)
                page.locator('#historyTab').click();page.wait_for_selector('.session');assert page.locator('.session').count()==2
                records=page.request.get(URL+'/api/sessions').json();manual=next(r for r in records if r['config']['mode']=='manual')
                ev=list(csv.DictReader(io.StringIO(page.request.get(f'{URL}/api/sessions/{manual["id"]}/files/events.csv').text())))
                assert sum(e['type']=='trial_invalid' for e in ev)==2
                assert sum(e['type']=='trial_end' for e in ev)==1
                page.locator('#captureTab').click();out=BASE/'test-results';out.mkdir(exist_ok=True);page.screenshot(path=str(out/'v1-workspace.png'),full_page=True)
                assert not errors,errors
                print('PASS: auto/manual recording, camera video, frame timestamps, pause/redo, persisted CSV and session history')
                browser.close()
        except Exception:
            if 'page' in locals():
                print('PAGE ERRORS:',errors)
            raise
        finally:
            process.terminate();process.wait(timeout=10)
            server_log.close()


if __name__=='__main__':run()
