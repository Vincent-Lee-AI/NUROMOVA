"""Read-only raw replay index and revisioned annotation storage."""
from __future__ import annotations
import csv
import json
import math
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from recorder import atomic_json

INDEX_LOCK = threading.Lock()


def estimate_duration(path):
    latest = 0.0
    for name,column in [('eeg.csv',0),('imu.csv',0),('events.csv',1)]:
        p=path/name
        if not p.is_file():continue
        with p.open('rb') as f:
            f.seek(max(0,p.stat().st_size-8192))
            lines=f.read().decode('utf-8',errors='ignore').splitlines()
        for line in reversed(lines):
            try:
                value=float(next(csv.reader([line]))[column])
                if math.isfinite(value):latest=max(latest,value)
                break
            except (ValueError,IndexError,StopIteration):
                continue
    return max(1,latest)


def read_events(path):
    with (path/'events.csv').open(encoding='utf-8', newline='') as f:
        events = list(csv.DictReader(f))
    for e in events:
        e['session_ms'] = float(e['session_ms'])
        try:
            e['detail'] = json.loads(e['detail'])
        except ValueError:
            e['detail'] = {}
    return sorted(events, key=lambda e: e['session_ms'])


def original_annotations(events):
    """Cue intervals only; never imply these are measured movement onsets."""
    invalid = {e['trial'] for e in events if e['type']=='trial_invalid'}
    pending = {}
    intervals = []
    for e in events:
        trial = e['trial']
        if e['type']=='phase_start' and e['phase']=='action':
            pending[trial] = e
        elif e['type']=='phase_end' and trial in pending and e['phase']=='action':
            start = pending.pop(trial)
            if e['session_ms'] <= start['session_ms']:
                continue
            intervals.append(dict(id=start['id'], trial=trial, action=start['action'],
                start_ms=max(0,start['session_ms']), end_ms=e['session_ms'],
                valid=trial not in invalid and not e['detail'].get('interrupted',False),
                note='由提示阶段生成；尚未人工复核', origin='cue'))
    return intervals


def load_review(path):
    meta = json.loads((path/'session.json').read_text(encoding='utf-8'))
    if 'duration_ms' not in meta:
        meta['duration_ms'] = estimate_duration(path)
    events = read_events(path)
    original = original_annotations(events)
    current = dict(revision=0, reviewer='', intervals=original,
                   video_offset_ms=meta.get('video',{}).get('start_session_ms',0),
                   alignment_note='录像 start 事件估计，未进行人工校正', saved_utc=None)
    revision_dir = path/'reviews'
    revisions = sorted(revision_dir.glob('*.json')) if revision_dir.is_dir() else []
    if revisions:
        current = json.loads(revisions[-1].read_text(encoding='utf-8'))
    return dict(session=meta, events=events, original=original, review=current)


def save_review(path, payload):
    current = load_review(path)['review']
    if payload['revision'] != current['revision']:
        raise ValueError('该会话已被其他页面修改，请重新加载后再编辑')
    saved = dict(payload, revision=current['revision']+1,
                 saved_utc=datetime.now(timezone.utc).isoformat())
    revisions = path/'reviews'
    revisions.mkdir(exist_ok=True)
    # Each immutable revision is also the source of truth; no dual-file commit.
    atomic_json(revisions/f'{saved["revision"]:06d}.json', saved)
    return saved


def index_for(path):
    target = path/'replay.sqlite3'
    sources = [path/'eeg.csv',path/'imu.csv']
    stamp = json.dumps([(p.name,p.stat().st_size,p.stat().st_mtime_ns) for p in sources])
    with INDEX_LOCK:
        if target.exists():
            with closing(sqlite3.connect(target)) as db:
                if db.execute('SELECT stamp FROM metadata').fetchone()[0] == stamp:
                    return target
        tmp = path/'replay.tmp.sqlite3'
        if tmp.exists():
            tmp.unlink()
        try:
            with closing(sqlite3.connect(tmp)) as db:
                db.execute('CREATE TABLE metadata(stamp TEXT)')
                db.execute('INSERT INTO metadata VALUES (?)',(stamp,))
                db.execute('CREATE TABLE samples(kind TEXT,t REAL,segment INTEGER,v1 REAL,v2 REAL,v3 REAL,v4 REAL,v5 REAL,v6 REAL)')
                for kind,keys in [('eeg',['ch1_uv','ch2_uv']),('imu',['ax_mg','ay_mg','az_mg','gx_mdps','gy_mdps','gz_mdps'])]:
                    with (path/f'{kind}.csv').open(encoding='utf-8',newline='') as f:
                        batch=[]
                        for row in csv.DictReader(f):
                            values=[float(row[k]) if row[k] else None for k in keys]
                            values=[v if v is None or math.isfinite(v) else None for v in values]
                            batch.append([kind,float(row['session_ms']),int(row['segment']),*values,*([None]*(6-len(values)))])
                            if len(batch)>=5000:
                                db.executemany('INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?)',batch);batch=[]
                        if batch:db.executemany('INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?)',batch)
                db.execute('CREATE INDEX sample_time ON samples(kind,t)')
                db.commit()
            tmp.replace(target)
        except BaseException:
            if tmp.exists():tmp.unlink()
            raise
    return target


def envelope(rows, maximum, channels):
    if len(rows)<=maximum:return rows
    groups=max(1,maximum//(2+2*channels))
    size=math.ceil(len(rows)/groups)
    selected=[]
    for offset in range(0,len(rows),size):
        bucket=rows[offset:offset+size]
        indices={0,len(bucket)-1}
        for col in range(1,channels+1):
            finite=[i for i,r in enumerate(bucket) if r[col] is not None]
            if finite:
                indices.add(min(finite,key=lambda i:bucket[i][col]))
                indices.add(max(finite,key=lambda i:bucket[i][col]))
        selected.extend(bucket[i] for i in sorted(indices))
    return selected


def signal_window(path,start,end,maximum):
    target=index_for(path)
    result={}
    with closing(sqlite3.connect(target)) as db:
        for kind,channels in [('eeg',2),('imu',6)]:
            cols=','.join(f'v{i+1}' for i in range(channels))
            rows=db.execute(f'SELECT t,{cols},segment FROM samples WHERE kind=? AND t>=? AND t<=? ORDER BY t',
                            (kind,start,end)).fetchall()
            result[kind]=envelope(rows,maximum,channels)
    return result
