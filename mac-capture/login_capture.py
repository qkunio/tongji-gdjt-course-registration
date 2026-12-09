"""Scoped mitmproxy addon: only two lecture cookies, no credentials or raw traffic logs."""
import json
import os
import time
from pathlib import Path
from http.cookies import SimpleCookie

ROOT=Path(__file__).resolve().parent
NAMES={'PG.ASP.Session.ID':'pg_asp_session_id','PG.ASP.WeiXinCode.ID':'pg_asp_weixin_code_id'}


def server_connect(data):
    # Use addresses resolved on the deployment host for this capture session only.
    # Preserve the original hostname/SNI and normal TLS certificate verification.
    mapping = ROOT/'login-dns.json'
    if not mapping.exists(): return
    addresses = json.loads(mapping.read_text())
    host, port = data.server.address
    if host in addresses:
        data.server.address = (addresses[host], port)


def private_write(path, value):
    tmp=path.with_suffix('.tmp')
    fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
    with os.fdopen(fd,'w') as f: json.dump(value,f)
    os.chmod(tmp,0o600)
    os.replace(tmp,path)


def response(flow):
    if flow.request.pretty_host!='lecture.tongji.edu.cn': return
    path=flow.request.path.split('?')[0]
    private_write(ROOT/'login-capture-status.json',{'seen_at':time.time(),'path':path,'http':flow.response.status_code})
    if '/studentwx/' not in path: return
    try: body=json.loads(flow.response.text)
    except Exception: return
    if not isinstance(body,dict) or body.get('state')!='success': return
    values={NAMES[k]:v for k,v in flow.request.cookies.items() if k in NAMES}
    for h in flow.response.headers.get_all('set-cookie'):
        cookie=SimpleCookie(); cookie.load(h)
        for k,item in cookie.items():
            if k in NAMES and item.value: values[NAMES[k]]=item.value
    if values.get('pg_asp_session_id'):
        private_write(ROOT/'login-candidate.json',{'session':values,'captured_at':time.time()})
