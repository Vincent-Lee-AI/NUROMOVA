"""Local-only browser collector: python web_server.py [--port 8765]."""
from __future__ import annotations
import argparse
import asyncio
import contextlib
import json
import math
import os
import re
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request, Query
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ConfigDict
from starlette.middleware.trustedhost import TrustedHostMiddleware
from recorder import Recording, atomic_json, DataRootLease
from protocol import Sample
from review_data import load_review, save_review, signal_window, estimate_duration

BASE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get('NUROMOVA_RECORDINGS', str(BASE / 'recordings'))).resolve()


class Model(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra='forbid')


class Action(Model):
    label: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=80)
    instruction: str = Field(default='', max_length=500)
    prepare: float = Field(default=3, ge=0.1, le=3600)
    duration: float = Field(default=4, ge=0.1, le=3600)
    rest: float = Field(default=5, ge=0.1, le=3600)
    repeats: int = Field(default=5, ge=1, le=100)


class SessionConfig(Model):
    participant: str = Field(min_length=1, max_length=80)
    mode: Literal['auto', 'manual']
    order: Literal['fixed', 'random']
    actions: list[Action] = Field(min_length=1, max_length=50)
    schedule: list[str] = Field(min_length=1, max_length=5000)


class Event(Model):
    id: str = Field(min_length=1, max_length=100)
    browser_ms: float
    offset_ms: float
    rtt_ms: float = Field(default=0, ge=0)
    type: str = Field(min_length=1, max_length=80)
    trial: str = Field(default='', max_length=100)
    action: str = Field(default='', max_length=80)
    phase: str = Field(default='', max_length=80)
    detail: dict = Field(default_factory=dict)


class Frame(Model):
    id: int = Field(ge=0)
    browser_ms: float
    media_time_s: float
    presented_frames: int = Field(ge=0)
    capture_ms: float | None = None
    clock_source: str = Field(default='presentation', max_length=40)


class FrameBatch(Model):
    offset_ms: float
    frames: list[Frame] = Field(max_length=1000)


class Finish(Model):
    chunks: int = Field(ge=0, le=100000)
    status: Literal['complete', 'interrupted'] = 'complete'
    video: dict = Field(default_factory=dict)


class Connect(Model):
    source: Literal['ble', 'demo']
    address: str = Field(default='', max_length=100)
    serial: str = Field(default='', max_length=100)


class Annotation(Model):
    id: str = Field(min_length=1, max_length=100)
    trial: str = Field(default='', max_length=100)
    action: str = Field(min_length=1, max_length=80)
    start_ms: float = Field(ge=0)
    end_ms: float = Field(gt=0)
    valid: bool = True
    note: str = Field(default='', max_length=1000)
    origin: Literal['cue', 'manual'] = 'manual'


class Review(Model):
    revision: int = Field(ge=0)
    reviewer: str = Field(min_length=1, max_length=80)
    intervals: list[Annotation] = Field(max_length=10000)
    video_offset_ms: float = Field(ge=-3600000, le=3600000)
    alignment_note: str = Field(default='', max_length=1000)


class Hub:
    def __init__(self):
        self.source = 'none'
        self.connected = False
        self.name = ''
        self.status = '尚未连接设备'
        self.stats = {}
        self.devices = []
        self.battery = {}
        self.task = None
        self.client = None
        self.recording = None
        self.segment = 0
        self.offset = None
        self.last_sample = 0
        self.recent = {'eeg': deque(maxlen=2500), 'imu': deque(maxlen=300)}

    def on_status(self, level, message):
        self.status = message
        if level == 'error' or '数据流中断' in message:
            self.connected = False
        if self.recording:
            self.recording.server_event('device_status', {'level': level, 'message': message})

    def on_connected(self, name):
        self.name = name
        self.connected = True
        self.segment += 1
        self.offset = None
        if self.recording:
            self.recording.server_event('device_segment', {'segment': self.segment, 'name': name})

    def on_samples(self, samples):
        if not samples:
            return
        now = time.perf_counter()*1000
        self.last_sample = now
        # Fixed offset per connection segment; anchors preserve latency/drift evidence.
        if self.offset is None:
            self.offset = now - samples[-1].t_us/1000
        self.connected = True
        if self.recording:
            self.recording.samples(samples, now, self.segment, self.offset)
        for s in samples:
            self.recent[s.kind].append([s.t_us/1000+self.offset,
                *[v if math.isfinite(v) else None for v in s.values]])

    async def stop(self):
        if self.client:
            self.client.stop_flag.set()
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
        if self.client:
            await self.client._disconnect_async()
        self.task = self.client = None
        self.connected = False

    async def demo(self):
        self.on_connected('DEMO · 合成数据')
        self.status = '演示模式：合成 EEG / IMU，不是真实采样'
        start = time.perf_counter()
        eeg_n = imu_n = 0
        while True:
            await asyncio.sleep(.02)
            elapsed = time.perf_counter()-start
            n = int(elapsed*500)
            eeg = [Sample(i*2000, 'eeg', (24*math.sin(i*.126), 18*math.sin(i*.101)), i//10)
                   for i in range(eeg_n, n)]
            eeg_n = n
            self.on_samples(eeg)
            n = int(elapsed*52)
            imu = [Sample(round(i*1e6/52), 'imu', tuple(300*math.sin(i*.1+j) for j in range(6)), i)
                   for i in range(imu_n, n)]
            imu_n = n
            self.on_samples(imu)
            self.stats = {'eeg_hz': 500, 'imu_hz': 52, 'errors': 0, 'dropped': 0}

    async def connect(self, req):
        await self.stop()
        for q in self.recent.values():
            q.clear()
        self.last_sample = 0
        self.source = req.source
        if req.source == 'demo':
            self.task = asyncio.create_task(self.demo())
        else:
            from ble_core import NuromovaBleClient
            self.client = NuromovaBleClient(
                on_status=self.on_status,
                on_devices=lambda d: setattr(self, 'devices', d),
                on_samples=self.on_samples, on_connected=self.on_connected,
                on_stats=lambda s: setattr(self, 'stats', s),
                on_battery=lambda b: setattr(self, 'battery', b),
                on_fatal=lambda m: self.on_status('error', m),
                requested_address=req.address or None, target_serial=req.serial or None)
            async def run():
                try:
                    await self.client.run()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.on_status('error', str(exc))
            self.task = asyncio.create_task(run())


hub = Hub()


@asynccontextmanager
async def lifespan(app):
    ROOT.mkdir(parents=True, exist_ok=True)
    lease = DataRootLease(ROOT)
    lease.__enter__()
    # Preserve unfinished sessions after a process crash.
    for p in ROOT.glob('*/session.json'):
        try:
            m = json.loads(p.read_text(encoding='utf-8'))
            if m.get('status') == 'recording':
                m.update(status='interrupted', duration_ms=estimate_duration(p.parent), recovery_note='服务在正常结束之前退出；原始 CSV 和视频分块已保留')
                atomic_json(p, m)
        except (OSError, ValueError):
            pass
    async def watchdog():
        while True:
            await asyncio.sleep(2)
            r = hub.recording
            if r and time.perf_counter()*1000-r.last_heartbeat > 20000:
                r.finish(0, 'interrupted', {'reason': 'browser_heartbeat_timeout'})
                hub.recording = None
    watcher = asyncio.create_task(watchdog())
    try:
        yield
    finally:
        try:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
            if hub.recording:
                hub.recording.finish(0, 'interrupted', {'reason': 'server_shutdown'})
                hub.recording = None
            await hub.stop()
        finally:
            lease.__exit__()


app = FastAPI(lifespan=lifespan)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=['localhost', '127.0.0.1', 'testserver'])


@app.middleware('http')
async def local_only(request: Request, call_next):
    origin = request.headers.get('origin')
    if origin and origin != f'{request.url.scheme}://{request.headers.get("host")}':
        return JSONResponse({'detail': '仅允许同源访问'}, status_code=403)
    if request.headers.get('sec-fetch-site') == 'cross-site':
        return JSONResponse({'detail': '仅允许同源访问'}, status_code=403)
    response = await call_next(request)
    response.headers['Cache-Control'] = 'no-store'
    return response


def active(sid):
    if not hub.recording or hub.recording.id != sid:
        raise HTTPException(409, '采样已结束或不属于当前会话')
    return hub.recording


def session_path(sid):
    if not re.fullmatch(r'\d{8}_\d{6}_[a-f0-9]{8}', sid):
        raise HTTPException(404, '未找到会话')
    p = ROOT / sid
    if not (p/'session.json').is_file():
        raise HTTPException(404, '未找到会话')
    return p


@app.get('/api/clock')
async def clock():
    return {'host_ms': time.perf_counter()*1000}


@app.get('/api/status')
async def status():
    age = time.perf_counter()*1000-hub.last_sample
    return dict(source=hub.source, connected=hub.connected and age < 2000,
                name=hub.name, message=hub.status, stats=hub.stats, battery=hub.battery,
                devices=hub.devices, session=hub.recording.id if hub.recording else None,
                signals={k: list(v)[::5 if k == 'eeg' else 1] for k, v in hub.recent.items()})


@app.post('/api/connect')
async def connect(req: Connect):
    if hub.recording:
        raise HTTPException(409, '采样期间不能切换设备或数据源')
    await hub.connect(req)
    return {'ok': True}


@app.post('/api/sessions')
async def begin(config: SessionConfig):
    if hub.recording:
        raise HTTPException(409, '已有正在进行的采样')
    if not hub.connected or time.perf_counter()*1000-hub.last_sample > 2000:
        raise HTTPException(409, '请先连接设备并确认收到数据')
    labels = [a.label for a in config.actions]
    if len(labels) != len(set(labels)) or any(x not in labels for x in config.schedule):
        raise HTTPException(422, '动作标签必须唯一，执行顺序必须引用已有动作')
    hub.recording = Recording(ROOT, config.model_dump(), hub.source)
    hub.recording.server_event('session_start', {'segment': hub.segment, 'device': hub.name})
    return hub.recording.meta


@app.post('/api/sessions/{sid}/heartbeat')
async def heartbeat(sid: str):
    active(sid).last_heartbeat = time.perf_counter()*1000
    return {'ok': True}


@app.post('/api/sessions/{sid}/events')
async def events(sid: str, batch: list[Event]):
    if len(batch) > 500:
        raise HTTPException(413, '事件批次过大')
    r = active(sid)
    for e in batch:
        r.event(e.model_dump())
    return {'ok': True}


@app.post('/api/sessions/{sid}/frames')
async def frames(sid: str, batch: FrameBatch):
    active(sid).frames([f.model_dump() for f in batch.frames], batch.offset_ms)
    return {'ok': True}


@app.put('/api/sessions/{sid}/video/{index}')
async def video(sid: str, index: int, request: Request):
    r = active(sid)
    if index < 0 or index > 100000:
        raise HTTPException(422, '无效分块序号')
    data = bytearray()
    async for block in request.stream():
        data.extend(block)
        if len(data) > 32*1024*1024:
            raise HTTPException(413, '视频分块超过 32 MB')
    if not data:
        raise HTTPException(422, '空视频分块')
    # Recheck after awaiting upload, in case the heartbeat has expired.
    active(sid)
    target = r.path / 'chunks' / f'{index:08d}.part'
    if target.exists():
        if target.read_bytes() != data:
            raise HTTPException(409, '重复分块内容不一致')
    else:
        tmp = target.with_suffix('.tmp')
        tmp.write_bytes(data)
        tmp.replace(target)
    return {'ok': True}


@app.post('/api/sessions/{sid}/finish')
async def finish(sid: str, req: Finish):
    if not hub.recording or hub.recording.id != sid:
        meta = json.loads((session_path(sid)/'session.json').read_text(encoding='utf-8'))
        if meta['status'] == 'complete':
            return meta
        raise HTTPException(409, '会话不再活动')
    try:
        meta = active(sid).finish(req.chunks, req.status, req.video)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    hub.recording = None
    return meta


@app.get('/api/sessions')
async def sessions():
    items = []
    for p in sorted(ROOT.glob('*/session.json'), reverse=True):
        items.append(json.loads(p.read_text(encoding='utf-8')))
    return items


@app.get('/api/sessions/{sid}/files/{filename}')
async def file(sid: str, filename: str):
    allowed = {'session.json', 'eeg.csv', 'imu.csv', 'events.csv', 'frames.csv', 'anchors.csv', 'video.webm', 'video.mp4'}
    if filename not in allowed:
        raise HTTPException(404)
    p = session_path(sid)/filename
    if not p.is_file():
        raise HTTPException(404)
    return FileResponse(p)


def reviewable(sid):
    path = session_path(sid)
    meta = json.loads((path/'session.json').read_text(encoding='utf-8'))
    if meta['status']=='recording':
        raise HTTPException(409, '录制结束后才能回放和修订标签')
    if 'duration_ms' not in meta:
        meta['duration_ms'] = estimate_duration(path)
    return path, meta


@app.get('/api/sessions/{sid}/review')
async def review(sid: str):
    path, _ = reviewable(sid)
    return await asyncio.to_thread(load_review, path)


@app.put('/api/sessions/{sid}/review')
async def update_review(sid: str, payload: Review):
    path, meta = reviewable(sid)
    labels = {a['label'] for a in meta['config']['actions']}
    ids = set()
    limit = meta.get('duration_ms', float('inf'))
    for a in payload.intervals:
        if a.id in ids or a.action not in labels or a.end_ms<=a.start_ms or a.end_ms>limit:
            raise HTTPException(422, '标签须属于会话动作；区间 ID 不可重复，起止须在会话范围内且开始早于结束')
        ids.add(a.id)
    if not payload.reviewer.strip():
        raise HTTPException(422, '请填写复核人员')
    # Single event loop serializes the revision check + atomic write, without await.
    try:
        return save_review(path, payload.model_dump())
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get('/api/sessions/{sid}/signals')
async def signals(sid: str, start_ms: float = Query(ge=0), end_ms: float = Query(gt=0),
                  maximum: int = Query(default=1200, ge=100, le=4000)):
    path, _ = reviewable(sid)
    if not math.isfinite(start_ms) or not math.isfinite(end_ms) or end_ms<=start_ms or end_ms-start_ms>60000:
        raise HTTPException(422, '波形窗口须在 0–60 秒范围内')
    return await asyncio.to_thread(signal_window,path,start_ms,end_ms,maximum)


@app.get('/api/sessions/{sid}/annotations.csv')
async def export_annotations(sid: str):
    import csv
    import io
    path, _ = reviewable(sid)
    r = (await asyncio.to_thread(load_review,path))['review']
    out = io.StringIO(newline='')
    writer = csv.writer(out)
    writer.writerow(['id','trial','action','start_ms','end_ms','valid','note','origin','revision','reviewer','video_offset_ms'])
    for a in r['intervals']:
        writer.writerow([a[k] for k in ['id','trial','action','start_ms','end_ms','valid','note','origin']]+[r['revision'],r['reviewer'],r['video_offset_ms']])
    return Response(out.getvalue(),media_type='text/csv; charset=utf-8',headers={'Content-Disposition':'attachment; filename="annotations.csv"'})


app.mount('/', StaticFiles(directory=BASE/'web', html=True), name='web')


if __name__ == '__main__':
    import uvicorn
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    uvicorn.run(app, host='127.0.0.1', port=args.port)
