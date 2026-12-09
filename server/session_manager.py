"""Recover a lecture session once, validate it, then atomically publish it."""
import fcntl
import json
import os
from pathlib import Path
from gdjt_client import GdjtClient, SessionExpired
from session_store import save_session

AUTH_FILE=Path.home()/'.config/gdjt/auth.json'


def _probe(session):
    client=GdjtClient(session['pg_asp_session_id'],session.get('pg_asp_weixin_code_id',''))
    data=client._request('GET','/api/gj/studentwx/studentapi/StudentInfo')
    if data.get('state')!='success':raise SessionExpired('讲堂个人接口未通过认证')
    if AUTH_FILE.exists():
        username=json.loads(AUTH_FILE.read_text())['username']
        if str((data.get('data') or {}).get('StudentId',''))!=username:
            raise RuntimeError('认证身份与配置账号不匹配')
    if client.get_lecture_num().get('state')!='success':
        raise SessionExpired('讲堂统计接口未通过认证')
    return {'pg_asp_session_id':client.session_id,'pg_asp_weixin_code_id':client.weixin_code_id}


def ensure_session(config_path,probe=None,login=None,force=False,observed_session=None):
    path=Path(config_path).resolve()
    probe=probe or _probe
    if login is None:
        from auth_login import authenticate
        login=authenticate
    fd=os.open(path.with_name('.auth.lock'),os.O_CREAT|os.O_RDWR,0o600)
    with os.fdopen(fd,'w') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        current=json.loads(path.read_text())['session'].copy()
        changed=observed_session is not None and any(current.get(k,'')!=observed_session.get(k,'') for k in ('pg_asp_session_id','pg_asp_weixin_code_id'))
        if not force or changed:
            try:
                checked=probe(current) or current
                if any(current.get(k,'')!=v for k,v in checked.items()):save_session(path,checked,expected=current)
                return checked
            except SessionExpired:pass
        new=login(current)
        new=probe(new) or new
        if not save_session(path,new,expected=current):
            latest=json.loads(path.read_text())['session'].copy()
            probe(latest)
            return latest
        return new


class RenewingGdjtClient(GdjtClient):
    def __init__(self,*args,config_path,**kwargs):
        super().__init__(*args,**kwargs)
        self.config_path=Path(config_path)

    def _request(self,*args,**kwargs):
        observed={'pg_asp_session_id':self.session_id,'pg_asp_weixin_code_id':self.weixin_code_id}
        try:return super()._request(*args,**kwargs)
        except SessionExpired:
            new=ensure_session(self.config_path,force=True,observed_session=observed)
            self.session_id=new['pg_asp_session_id']
            self.weixin_code_id=new.get('pg_asp_weixin_code_id','')
            return super()._request(*args,**kwargs)
