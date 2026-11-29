"""Durable raw recording. All methods run on the server's single asyncio loop.

Device/host alignment is a receive-time estimate, not a hardware synchronization.
Raw device times and receive anchors remain available for offline re-estimation.
"""
from __future__ import annotations
import csv
import json
import math
import time
import uuid
import os
from pathlib import Path
from datetime import datetime, timezone


class DataRootLease:
    """Prevent concurrent servers from recovering or writing the same dataset."""
    def __init__(self, root):
        self.root = root
        self.file = None

    def __enter__(self):
        self.root.mkdir(parents=True, exist_ok=True)
        self.file = (self.root/'.server.lock').open('a+b')
        try:
            self.file.seek(0, 2)
            if not self.file.tell():
                self.file.write(b'0')
                self.file.flush()
            self.file.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.file.close()
            raise RuntimeError('该数据目录已有服务运行，请先关闭原服务或使用另一个数据目录') from exc
        return self

    def __exit__(self, *_):
        self.file.close()


def atomic_json(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
    tmp.replace(path)


class Recording:
    def __init__(self, root: Path, config: dict, source: str):
        self.id = datetime.now().strftime('%Y%m%d_%H%M%S_') + uuid.uuid4().hex[:8]
        self.path = root / self.id
        self.path.mkdir(parents=True)
        (self.path / 'chunks').mkdir()
        self.start_ms = time.perf_counter() * 1000
        self.last_heartbeat = self.start_ms
        self.closed = False
        self.files = {}
        self.writers = {}
        self.counts = {'eeg': 0, 'imu': 0, 'events': 0, 'frames': 0}
        self.event_ids = set()
        self.frame_ids = set()
        self.meta = dict(id=self.id, version=1, status='recording', source=source,
                         started_utc=datetime.now(timezone.utc).isoformat(),
                         start_host_ms=self.start_ms, config=config,
                         synchronization={'method': 'software_receive_time_estimate',
                           'limitations': 'BLE latency, camera capture/encoding latency and display latency are not calibrated. Preview frame times are not encoded-frame PTS.'})
        headers = {
            'eeg': ['session_ms', 'device_us', 'receive_host_ms', 'segment', 'sequence', 'ch1_uv', 'ch2_uv'],
            'imu': ['session_ms', 'device_us', 'receive_host_ms', 'segment', 'sequence', 'ax_mg', 'ay_mg', 'az_mg', 'gx_mdps', 'gy_mdps', 'gz_mdps'],
            'anchors': ['receive_host_ms', 'device_last_us', 'segment', 'offset_ms', 'kind'],
            'events': ['id', 'session_ms', 'browser_ms', 'offset_ms', 'rtt_ms', 'type', 'trial', 'action', 'phase', 'detail'],
            'frames': ['id', 'session_ms', 'browser_ms', 'media_time_s', 'presented_frames', 'capture_ms', 'clock_source'],
        }
        for key, header in headers.items():
            self.files[key] = (self.path / f'{key}.csv').open('w', encoding='utf-8', newline='')
            self.writers[key] = csv.writer(self.files[key])
            self.writers[key].writerow(header)
            self.files[key].flush()
        atomic_json(self.path / 'session.json', self.meta)

    def samples(self, samples, receive_ms, segment, offset_ms):
        if self.closed or not samples:
            return
        kind = samples[0].kind
        self.writers['anchors'].writerow([receive_ms, samples[-1].t_us, segment, offset_ms, kind])
        for s in samples:
            t = s.t_us / 1000 + offset_ms - self.start_ms
            self.writers[kind].writerow([t, s.t_us, receive_ms, segment, s.device_seq,
                                        *(v if math.isfinite(v) else '' for v in s.values)])
            self.counts[kind] += 1
        self.files[kind].flush()
        self.files['anchors'].flush()

    def event(self, e):
        if self.closed or e['id'] in self.event_ids:
            return
        self.event_ids.add(e['id'])
        host = e['browser_ms'] + e['offset_ms']
        self.writers['events'].writerow([e['id'], host-self.start_ms, e['browser_ms'],
            e['offset_ms'], e.get('rtt_ms', 0), e['type'], e.get('trial', ''),
            e.get('action', ''), e.get('phase', ''), json.dumps(e.get('detail', {}), ensure_ascii=False)])
        self.counts['events'] += 1
        self.files['events'].flush()

    def server_event(self, kind, detail=None):
        self.event(dict(id=uuid.uuid4().hex, browser_ms=time.perf_counter()*1000,
                        offset_ms=0, type=kind, detail=detail or {}))

    def frames(self, frames, offset):
        if self.closed:
            return
        for f in frames:
            if f['id'] in self.frame_ids:
                continue
            self.frame_ids.add(f['id'])
            self.writers['frames'].writerow([f['id'], f['browser_ms']+offset-self.start_ms,
                f['browser_ms'], f['media_time_s'], f['presented_frames'],
                f.get('capture_ms', ''), f.get('clock_source', 'presentation')])
            self.counts['frames'] += 1
        self.files['frames'].flush()

    def finish(self, chunks: int, status: str, video: dict):
        if self.closed:
            return self.meta
        if status == 'complete':
            if chunks < 1:
                raise ValueError('没有收到视频，不能标记完成')
            parts = [self.path / 'chunks' / f'{i:08d}.part' for i in range(chunks)]
            if not all(p.is_file() for p in parts):
                raise ValueError('视频分块缺失，请重试保存')
            suffix = 'mp4' if video.get('mime', '').startswith('video/mp4') else 'webm'
            target = self.path / f'video.{suffix}'
            with target.with_suffix('.tmp').open('wb') as out:
                for part in parts:
                    with part.open('rb') as src:
                        while block := src.read(1024*1024):
                            out.write(block)
            target.with_suffix('.tmp').replace(target)
            self.meta['video_file'] = target.name
        self.server_event('session_end', {'status': status})
        self.closed = True
        for f in self.files.values():
            f.close()
        self.meta.update(status=status, ended_utc=datetime.now(timezone.utc).isoformat(),
                         duration_ms=time.perf_counter()*1000-self.start_ms,
                         counts=self.counts, video=video, chunks=chunks)
        atomic_json(self.path / 'session.json', self.meta)
        if status == 'complete':
            for part in (self.path / 'chunks').glob('*.part'):
                part.unlink()
        return self.meta
