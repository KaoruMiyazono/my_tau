"""Synthetic local child only: no imports of real collector, accounts or network APIs."""

import asyncio
import json

from tau_personal.runtime.collector_settings import CollectorSettings

SCRIPT = r"""
import csv,json,os,signal,sys,time
from datetime import datetime,timezone,timedelta
from pathlib import Path
cfg=json.loads(Path(sys.argv[3]).read_text())
trace=Path(cfg['trace']);trace.mkdir(exist_ok=True)
command=sys.argv[1];stopping=False

def mark(name):
    (trace/name).write_text(str(os.getpid()))

def stop(*_):
    global stopping
    stopping=True
    mark(command+'_signal')

signal.signal(signal.SIGINT,stop)
signal.signal(signal.SIGTERM,stop)
mark(command+'_started')
if command=='check':
    mode=cfg.get('check_mode','ok')
    if mode=='hang':
        while not stopping:time.sleep(.01)
    elif mode=='large':
        sys.stdout.write('SYNTHETIC_SECRET'*10000);sys.stdout.flush()
        while not stopping:time.sleep(.01)
    elif mode=='bad':print('SYNTHETIC_SECRET not JSON')
    elif mode=='fail':
        print('SYNTHETIC_SECRET',file=sys.stderr);sys.exit(2)
    else:
        reply=dict(configuration_valid=True,devices=1,raw_enabled=0,output_directory=cfg['root'])
        reply.update(cfg.get('reply',{}))
        text=json.dumps(reply)
        if mode=='chunked':
            for part in (text[:5],text[5:20],text[20:]):
                sys.stdout.write(part);sys.stdout.flush();time.sleep(.01)
        else:print(text)
    mark('check_exited');sys.exit(0)
if command!='run':sys.exit(3)
root=Path(cfg['root']);(root/'state').mkdir(parents=True,exist_ok=True)
folder=root/'users'/'u1'/'2026-12-04'/'health';folder.mkdir(parents=True,exist_ok=True)
path=folder/'08.csv'
fields=['user_id','received_local','valid_fields','heart','spo2','step','calorie',
        'battery','celsius','stress','hrv','systolic','diastolic']
started=time.monotonic();i=0
with path.open('w',encoding='utf-8-sig',newline='') as f:
    writer=csv.DictWriter(f,fieldnames=fields);writer.writeheader()
    while not stopping:
        if (trace/'exit_requested').exists():break
        if cfg.get('run_seconds') is not None and time.monotonic()-started>cfg['run_seconds']:break
        received=datetime(2026,12,4,8)+timedelta(seconds=i)
        row=dict(user_id='u1',received_local=received.isoformat(),
                 valid_fields=json.dumps(dict(heart=True,spo2=True,step=True)),heart=72,spo2=98,
                 step=1,calorie=1,battery=90,celsius=36.5,stress=10,hrv=40,systolic=120,diastolic=80)
        writer.writerow(row);f.flush();i+=1
        (root/'state'/'process.json').write_text(json.dumps(dict(
            state='running',pid=os.getpid(),heartbeat_utc=datetime.now(timezone.utc).isoformat())))
        (root/'state'/'u1.json').write_text(json.dumps(dict(
            state='receiving',messages=i,updated_utc=datetime.now(timezone.utc).isoformat())))
        mark('run_ready');time.sleep(.03)
time.sleep(cfg.get('stop_delay',0))
mark('run_exited')
"""


def fake_collector(tmp_path, **options):
    tmp_path.mkdir(parents=True, exist_ok=True)
    entry = tmp_path / "fake collector ; literal.py"
    entry.write_text(SCRIPT)
    root = tmp_path / "watch"
    config = tmp_path / "fake-settings.json"
    trace = tmp_path / "trace"
    config.write_text(json.dumps(dict(root=str(root), trace=str(trace), **options)))
    return CollectorSettings(entry, config, root), trace


async def until(predicate, timeout=4):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)
