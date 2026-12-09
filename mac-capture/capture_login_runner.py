"""Temporarily chain the existing Wi-Fi proxy; always restore it after capture."""
import json
import signal
import socket
import subprocess
import time
from pathlib import Path

ROOT=Path(__file__).resolve().parent
SERVICE='Wi-Fi'
PORT=8080


def settings(kind):
    out=subprocess.check_output(['networksetup','-get'+kind+'proxy',SERVICE],text=True)
    return dict(x.split(': ',1) for x in out.splitlines() if ': ' in x)


def set_proxy(kind, value):
    subprocess.run(['networksetup','-set'+kind+'proxy',SERVICE,value['Server'],value['Port']],check=True,capture_output=True)
    subprocess.run(['networksetup','-set'+kind+'proxystate',SERVICE,'on' if value['Enabled']=='Yes' else 'off'],check=True,capture_output=True)


def upstream_mode(old):
    values=list(old.values())
    if not all(v.get('Enabled')=='Yes' for v in values):
        raise RuntimeError('Existing upstream proxy must be enabled for both protocols')
    endpoints={(v.get('Server'),v.get('Port')) for v in values}
    if len(endpoints)!=1:raise RuntimeError('Different upstream proxies cannot be safely chained')
    host,port=endpoints.pop()
    if not host or not str(port).isdigit() or int(port)==PORT:raise RuntimeError('Invalid upstream proxy')
    return 'upstream:http://'+host+':'+port


def main():
    old={kind:settings(kind) for kind in ('web','secureweb')}
    if any(x.get('Authenticated Proxy Enabled')!='0' for x in old.values()):
        raise RuntimeError('Cannot safely restore an authenticated proxy automatically')
    proc=subprocess.Popen(['mitmdump','-q','--listen-host','127.0.0.1','-p',str(PORT),
        '--mode',upstream_mode(old),'--set',r'allow_hosts=^lecture\.tongji\.edu\.cn(?::443)?$',
        '-s',str(ROOT/'login_capture.py')],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    stop=ROOT/'login-capture-stop'
    if stop.exists(): stop.unlink()
    ended=False
    def on_signal(*args):
        nonlocal ended
        ended=True
    signal.signal(signal.SIGTERM,on_signal); signal.signal(signal.SIGINT,on_signal)
    changed=False
    try:
        for _ in range(50):
            if proc.poll() is not None: raise RuntimeError('Capture process failed to start')
            try:
                with socket.create_connection(('127.0.0.1',PORT),timeout=.2): pass
                break
            except OSError: time.sleep(.1)
        else: raise RuntimeError('Capture listener unavailable')
        # Verify foreign traffic still reaches the existing upstream before changing system settings.
        result=subprocess.run(['curl','--silent','--show-error','--max-time','12','--proxy',
            f'http://127.0.0.1:{PORT}','--output','/dev/null','--write-out','%{http_code}',
            'https://www.google.com/generate_204'],capture_output=True,text=True)
        if result.returncode or result.stdout.strip()!='204':raise RuntimeError('Upstream connectivity preflight failed; system proxy unchanged')
        changed=True
        for kind in old: set_proxy(kind,{'Server':'127.0.0.1','Port':str(PORT),'Enabled':'Yes'})
        print('CAPTURE_READY: only lecture.tongji.edu.cn; 10-minute timeout',flush=True)
        deadline=time.monotonic()+600
        while not ended and not stop.exists() and time.monotonic()<deadline and proc.poll() is None: time.sleep(1)
    finally:
        if changed:
            for kind,value in old.items(): set_proxy(kind,value)
        proc.terminate()
        try: proc.wait(timeout=5)
        except subprocess.TimeoutExpired: proc.kill(); proc.wait()
        restored=all(settings(k)==v for k,v in old.items())
        (ROOT/'login-proxy-status.json').write_text(json.dumps({'proxy_restored':restored,'checked_at':time.time()}))
        print('PROXY_RESTORED='+str(restored),flush=True)


if __name__=='__main__': main()
