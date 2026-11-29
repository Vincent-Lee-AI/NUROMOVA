import csv
import json
import struct
import time
import pytest
from fastapi.testclient import TestClient
import web_server as server
from protocol import Sample, build_frame, CMD_EEG
from recorder import Recording


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(server, 'ROOT', tmp_path)
    monkeypatch.setattr(server, 'hub', server.Hub())
    with TestClient(server.app) as client:
        yield client


def config():
    return {'participant':'P001','mode':'auto','order':'fixed',
        'actions':[{'label':'nod','name':'点头','instruction':'一次','prepare':.2,'duration':.3,'rest':.2,'repeats':1}],
        'schedule':['nod']}


def begin(client):
    assert client.post('/api/connect', json={'source':'demo'}).status_code == 200
    for _ in range(30):
        if client.get('/api/status').json()['connected']:
            break
        time.sleep(.02)
    r = client.post('/api/sessions', json=config())
    assert r.status_code == 200, r.text
    return r.json()['id']


def test_session_raw_data_events_upload_retry_and_finish(client):
    sid = begin(client)
    assert client.post('/api/connect', json={'source':'ble'}).status_code == 409
    assert client.post('/api/sessions', json=config()).status_code == 409
    e = dict(id='one', browser_ms=10., offset_ms=20., type='phase_start', action='nod', phase='action')
    for _ in range(2):
        assert client.post(f'/api/sessions/{sid}/events', json=[e]).status_code == 200
    f = dict(offset_ms=20., frames=[dict(id=1,browser_ms=10.,media_time_s=1.,presented_frames=1)])
    for _ in range(2):
        assert client.post(f'/api/sessions/{sid}/frames', json=f).status_code == 200
    assert client.put(f'/api/sessions/{sid}/video/0', content=b'header').status_code == 200
    assert client.put(f'/api/sessions/{sid}/video/0', content=b'header').status_code == 200
    assert client.put(f'/api/sessions/{sid}/video/0', content=b'different').status_code == 409
    assert client.post(f'/api/sessions/{sid}/finish', json={'chunks':2}).status_code == 409
    time.sleep(.08)
    assert client.put(f'/api/sessions/{sid}/video/1', content=b'tail').status_code == 200
    result=client.post(f'/api/sessions/{sid}/finish', json={'chunks':2}).json()
    assert result['status']=='complete'
    assert result['counts']['eeg']>0 and result['counts']['imu']>0
    assert result['counts']['frames']==1
    assert client.get(f'/api/sessions/{sid}/files/video.webm').content==b'headertail'
    rows=list(csv.DictReader(client.get(f'/api/sessions/{sid}/files/events.csv').text.splitlines()))
    assert sum(r['id']=='one' for r in rows)==1
    assert client.post(f'/api/sessions/{sid}/finish',json={'chunks':2}).status_code==200


def test_validation_and_origin(client):
    assert client.post('/api/sessions',json=config()).status_code==409
    assert client.post('/api/connect',json={'source':'demo'},headers={'Origin':'https://evil.example'}).status_code==403
    assert client.get('/api/status',headers={'Host':'evil.example'}).status_code==400
    begin(client)
    c=config(); c['actions'][0]['duration']=-2
    assert client.post('/api/sessions',json=c).status_code==422
    assert client.get('/api/sessions/not-a-session/files/session.json').status_code==404


def test_recording_preserves_device_clock_and_segments(tmp_path):
    r=Recording(tmp_path,config(),'ble')
    origin=r.start_ms
    r.samples([Sample(1000,'eeg',(1.,2.),3)],origin+10,1,origin+9)
    r.samples([Sample(0,'eeg',(3.,4.),1)],origin+50,2,origin+50)
    r.finish(0,'interrupted',{})
    rows=list(csv.DictReader((r.path/'eeg.csv').open()))
    assert [float(x['session_ms']) for x in rows]==[10.,50.]
    assert [int(x['device_us']) for x in rows]==[1000,0]
    assert [int(x['segment']) for x in rows]==[1,2]
    assert json.loads((r.path/'session.json').read_text(encoding='utf-8'))['status']=='interrupted'


def test_ble_fragment_continuation():
    from ble_core import NuromovaBleClient
    collected=[]
    c=NuromovaBleClient(lambda *a:None,lambda *a:None,collected.extend,lambda *a:None,lambda *a:None)
    raw=build_frame(CMD_EEG,struct.pack('<2f',12.,34.),10000,1)
    c._on_notify(None,bytearray(raw[:7]))
    c._on_notify(None,bytearray(raw[7:]))
    assert len(collected)==1 and collected[0].values==(12.,34.)


def test_browser_disappearance_marks_interrupted(client):
    sid=begin(client)
    server.hub.recording.last_heartbeat-=21000
    for _ in range(60):
        if server.hub.recording is None:
            break
        time.sleep(.05)
    assert server.hub.recording is None
    meta=client.get(f'/api/sessions/{sid}/files/session.json').json()
    assert meta['status']=='interrupted'
    assert client.post(f'/api/sessions/{sid}/events',json=[]).status_code==409
