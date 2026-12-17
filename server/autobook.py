"""Persistent campus lecture discovery, qualification, scheduling and confirmation."""
import argparse
import fcntl
import json
import os
import socket
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timezone,timedelta
from pathlib import Path
from auth_login import AUTH_DIR,private_write,AuthenticationNeedsInteraction,AuthenticationDeferred
from gdjt_client import GdjtClient,SessionExpired
from grab import load_config,make_client,classify_signup_error
from session_manager import ensure_session

CST=timezone(timedelta(hours=8))

def timestamp(value):
    d=datetime.fromisoformat(str(value).strip())
    return (d if d.tzinfo else d.replace(tzinfo=CST)).timestamp()

LEVEL_CODES={'校级':'1','院级':'2'}

def campus_allowed(row,campuses):
    name=str(row.get('CampusCodeName','')).strip().replace('校区','')
    return name in {str(c).strip().replace('校区','') for c in campuses}

def allowed_level_codes(cfg):
    names=cfg.get('filter',{}).get('levels',['院级'])
    return tuple(LEVEL_CODES.get(str(n).strip(),str(n).strip()) for n in names) or ('2',)

def parse_min_lecture_time(value):
    if value is None:return None
    text=str(value).strip()
    if not text:return None
    if len(text)==10 and text[4]=='-' and text[7]=='-':
        text+=' 00:00:00'
    return timestamp(text)

def lecture_time_allowed(row,min_lecture_time):
    if min_lecture_time is None:return True
    start=row.get('LectureTimeStart')
    if not start:return False
    try:return timestamp(start)>=min_lecture_time
    except (ValueError,TypeError):return False

def candidate(row,now=None,levels=('2',),min_lecture_time=None):
    now=time.time() if now is None else now
    try:
        return (str(row.get('ClassLevel')) in levels and int(row.get('LectureHallStatus',0)) in (1,3)
                and timestamp(row['LectureTimeEnd'])>now and timestamp(row['TimeSigningUp'])>0
                and lecture_time_allowed(row,min_lecture_time))
    except (ValueError,TypeError,KeyError):return False

def retry_delay(row, now=None):
    now=time.time() if now is None else now
    try:return 10 if timestamp(row['TimeSigningUp'])-now<=180 else 60
    except (KeyError,ValueError,TypeError):return 60

class Ledger:
    def __init__(self,path):
        path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(path)
        os.chmod(path,0o600)
        self.db.execute('CREATE TABLE IF NOT EXISTS lectures (id TEXT PRIMARY KEY,row TEXT,state TEXT,reason TEXT,updated REAL,next_check REAL)')
        self.db.execute("UPDATE lectures SET state='uncertain',reason='restart_reconcile',next_check=0 WHERE state='inflight'")
        self.db.execute('CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY,value TEXT)')
        version=self.db.execute("SELECT value FROM metadata WHERE key='policy_version'").fetchone()
        if not version or version[0]!='policy-v4-min-lecture-time':
            self.db.execute("UPDATE lectures SET next_check=0 WHERE state NOT IN ('won','inflight','uncertain')")
            self.db.execute("INSERT OR REPLACE INTO metadata VALUES ('policy_version','policy-v4-min-lecture-time')")
        self.db.commit()
    def put(self,row,state,reason='',next_check=0):
        self.db.execute('INSERT OR REPLACE INTO lectures VALUES (?,?,?,?,?,?)',(row['DataId'],json.dumps(row,ensure_ascii=False),state,reason,time.time(),next_check));self.db.commit()
    def get(self,did):
        r=self.db.execute('SELECT row,state,reason,updated,next_check FROM lectures WHERE id=?',(did,)).fetchone()
        return dict(row=json.loads(r[0]),state=r[1],reason=r[2],updated=r[3],next_check=r[4]) if r else None
    def rows(self):return [dict(id=r[0],row=json.loads(r[1]),state=r[2],reason=r[3],updated=r[4],next_check=r[5]) for r in self.db.execute('SELECT * FROM lectures ORDER BY updated DESC')]
    def close(self):self.db.close()

def qualification(client,did):
    r=client.set_credentials(did);code=(r.get('data') or {}).get('code')
    if r.get('state')=='success' and code:return 'eligible',code
    msg=str(r.get('msg',''))
    if any(x in msg for x in ('资格','无权','权限','人脸','超过报名次数','超过报名上限')):return 'ineligible','school_denied_qualification'
    if '满' in msg:return 'full','capacity_full'
    return 'retry','credential_not_ready'

def attempt(client,row,sleep=time.sleep,confirm_attempts=30,campuses=('嘉定',),levels=('2',),min_lecture_time=None):
    did=row['DataId'];d=client.get_lecture_detail(did)
    if d.get('state')!='success':return {'state':'retry','reason':'detail_unavailable'}
    detail=d.get('data') or {}
    if detail.get('ClassLevel') is not None and str(detail['ClassLevel']) not in levels:
        return {'state':'excluded','reason':'level_not_selected'}
    if not str(detail.get('CampusCodeName') or '').strip():return {'state':'retry','reason':'campus_temporarily_unavailable'}
    if not campus_allowed(detail,campuses):return {'state':'excluded','reason':'campus_not_selected'}
    if min_lecture_time is not None and not lecture_time_allowed({'LectureTimeStart':detail.get('LectureTimeStart') or row.get('LectureTimeStart')},min_lecture_time):
        return {'state':'excluded','reason':'before_min_lecture_time'}
    if detail.get('XSSigningUp'):return {'state':'won','reason':'already_registered'}
    if str(detail.get('LectureHallStatus')) in ('2','4'):return {'state':'full','reason':'full_or_ended'}
    state,code=qualification(client,did)
    if state!='eligible':return {'state':state,'reason':code}
    opening=timestamp(detail.get('TimeSigningUp') or row['TimeSigningUp'])
    if opening-client.server_now()>190:return {'state':'queued','reason':'opening_changed','opens_at':detail.get('TimeSigningUp')}
    while opening>client.server_now():sleep(min(.2,max(.01,opening-client.server_now())))
    for _ in range(20):
        try:r=client.signup(code)
        except (SessionExpired,AuthenticationNeedsInteraction):raise
        except Exception:return {'state':'uncertain','reason':'submission_network_unknown'}
        if r.get('state')=='success':break
        msg=str(r.get('msg',''));kind=classify_signup_error(msg)
        if '资格' in msg:return {'state':'ineligible','reason':'school_denied_qualification'}
        if kind=='cooldown':return {'state':'cooldown','reason':'school_cooldown'}
        if kind=='terminal':
            if any(x in msg for x in ('已报名','存在')):break
            return {'state':'full' if '满' in msg else 'ineligible','reason':'school_denied_submission'}
        sleep(.5)
    else:return {'state':'retry','reason':'submission_not_accepted'}
    for _ in range(confirm_attempts):
        try:r=client.get_signin_time(did)
        except Exception:return {'state':'uncertain','reason':'confirmation_unavailable'}
        state=(r.get('data') or {}).get('state')
        if r.get('state')=='success' and state==1:return {'state':'won','reason':'school_confirmed'}
        if state==-1:return {'state':'retry','reason':'school_confirmed_failure'}
        sleep(1)
    return {'state':'uncertain','reason':'confirmation_pending'}

class Runner:
    def __init__(self,root,execute=True):
        self.root=Path(root);self.config=self.root/'config.json';self.execute=execute
        self.ledger=Ledger(self.root/'state/lectures.db');self.pool=ThreadPoolExecutor(max_workers=32)
        self.auth_pool=ThreadPoolExecutor(max_workers=1);self.renewal_future=None;self.renewal_forced=False
        self.futures={};self.offset=0;self.last_scan=0;self.last_health=0;self.last_report=0;self.last_renewal=0
        self.campuses=['嘉定'];self.levels=('2',);self.min_lecture_time=None
        self.status={'host':socket.gethostname(),'mode':'active' if execute else 'observe','authentication':'unknown','scan':'not_started'}
    def load_filter(self):
        try:
            cfg=load_config(self.config);f=cfg.get('filter',{})
            self.campuses=list(f.get('campuses',['嘉定']))
            self.levels=allowed_level_codes(cfg)
            self.min_lecture_time=parse_min_lecture_time(f.get('min_lecture_time'))
        except Exception:pass
    def client(self,recover=True):
        cfg=load_config(self.config)
        session=cfg["session"]
        c=make_client(cfg) if recover else GdjtClient(session["pg_asp_session_id"],session.get("pg_asp_weixin_code_id",""))
        if not recover:
            from session_store import save_session
            c.cookie_update_callback=lambda old,new:save_session(self.config,new,expected=old)
        c.server_offset=self.offset;return c
    def scan(self):
        self.load_filter()
        client=self.client(recover=False);rows={}
        for status in (1,3,2):
            for page in range(1,101):
                r=client.get_lecture_list(page=page,page_size=50,status=status)
                if r.get('state')!='success':raise RuntimeError('list_not_authenticated')
                batch=(r.get('data') or {}).get('row',[])
                for x in batch:rows.setdefault(x['DataId'],x)
                if len(batch)<50:break
            else:raise RuntimeError('pagination_limit')
        self.offset=client.server_offset
        now=time.time();self.status.update(scan='ok',last_scan_at=now,discovered=len(rows))
        for row in rows.values():
            # List responses omit LectureTimeEnd. Apply the complete policy only after fetching detail.
            if str(row.get('ClassLevel')) not in self.levels:continue
            if str(row.get('LectureHallStatus')) not in ('1','2','3'):continue
            if row.get('LectureTimeStart') and not lecture_time_allowed(row,self.min_lecture_time):continue
            old=self.ledger.get(row['DataId'])
            if old and old['state'] in ('won','inflight','uncertain'):continue
            reopened=old and old['state']=='full' and str(row.get('LectureHallStatus'))=='1'
            if old and old['next_check']>now and not reopened:continue
            try:detail=client.get_lecture_detail(row['DataId'])
            except OSError:continue
            if detail.get('state')!='success':continue
            detail_data=detail.get('data') or {}
            row.update({k:detail_data[k] for k in ('CampusCode','CampusCodeName','Venue','LectureTimeStart','LectureTimeEnd','TimeSigningUp','ClassLevel','ClassLevelName','LectureHallStatus') if k in detail_data})
            if not str(row.get('CampusCodeName') or '').strip():
                self.ledger.put(row,'retry','campus_temporarily_unavailable',now+retry_delay(row,now));continue
            if not campus_allowed(row,self.campuses):
                self.ledger.put(row,'excluded','campus_not_selected',now+3600);continue
            if str(row.get('ClassLevel')) not in self.levels:
                self.ledger.put(row,'excluded','level_not_selected',now+3600);continue
            if not lecture_time_allowed(row,self.min_lecture_time):
                self.ledger.put(row,'excluded','before_min_lecture_time',now+3600);continue
            if detail_data.get('XSSigningUp'):
                self.ledger.put(row,'won','already_registered');continue
            if str(row.get('LectureHallStatus'))=='2':
                self.ledger.put(row,'full','capacity_full',now+900);continue
            if not row.get('LectureTimeEnd'):
                self.ledger.put(row,'excluded','missing_end_time',now+30);continue
            if not candidate(row,now,self.levels,self.min_lecture_time):
                state='full' if str(row.get('LectureHallStatus')) in ('2','4') else 'excluded'
                self.ledger.put(row,state,'full_or_ended' if state=='full' else 'no_longer_active',now+60);continue
            if timestamp(row['TimeSigningUp'])-now-self.offset>180:
                self.ledger.put(row,'queued','awaiting_opening');continue
            try:state,reason=qualification(client,row['DataId'])
            except OSError as error:
                self.ledger.put(row,'retry','qualification_'+type(error).__name__+'_'+str(getattr(error,'code','network')),now+retry_delay(row,now));continue
            self.ledger.put(row,'queued' if state=='eligible' else state,'' if state=='eligible' else reason,
                            0 if state=='eligible' else now+(3600 if state=='ineligible' else retry_delay(row,now)))
    def reconcile(self):
        now=time.time()
        for rec in self.ledger.rows():
            if rec['state']!='uncertain' or rec['next_check']>now:continue
            r=self.client(recover=False).get_signin_time(rec['id']);state=(r.get('data') or {}).get('state')
            if r.get('state')=='success' and state==1:self.ledger.put(rec['row'],'won','school_confirmed_after_reconcile')
            elif r.get('state')=='success' and state==-1:self.ledger.put(rec['row'],'retry','school_confirmed_failure',now+60)
            elif now-rec['updated']>300 and r.get('state')=='success' and state==0:self.ledger.put(rec['row'],'retry','school_confirmed_not_registered',now+60)
            else:
                self.ledger.db.execute('UPDATE lectures SET next_check=? WHERE id=?',(now+60,rec['id']));self.ledger.db.commit()
    def schedule(self):
        now=time.time()+self.offset
        for rec in self.ledger.rows():
            if rec['state'] not in ('queued','retry','needs_verification','cooldown') or rec['id'] in self.futures:continue
            if not candidate(rec['row'],levels=self.levels,min_lecture_time=self.min_lecture_time):
                state='full' if str(rec['row'].get('LectureHallStatus')) in ('2','4') else 'excluded'
                reason='full_or_ended' if state=='full' else ('before_min_lecture_time' if not lecture_time_allowed(rec['row'],self.min_lecture_time) else 'no_longer_active')
                self.ledger.put(rec['row'],state,reason);continue
            if rec['next_check']>time.time() or not campus_allowed(rec['row'],self.campuses):continue
            if timestamp(rec['row']['TimeSigningUp'])-now>180:continue
            if not self.execute:continue
            self.ledger.put(rec['row'],'inflight','worker_started')
            self.futures[rec['id']]=(self.pool.submit(self.work,rec['row']),rec['row'])
    def work(self,row):
        try:return attempt(self.client(),row,campuses=self.campuses,levels=self.levels,min_lecture_time=self.min_lecture_time)
        except AuthenticationNeedsInteraction as e:return {'state':'needs_verification','reason':'iam_'+e.method}
        except SessionExpired:return {'state':'retry','reason':'session_expired'}
        except Exception as e:return {'state':'retry','reason':type(e).__name__}
    def complete(self):
        for did,(future,row) in list(self.futures.items()):
            if not future.done():continue
            try:
                result=future.result();state=result['state']
            except Exception as error:
                result={'state':'uncertain','reason':'worker_failed_'+type(error).__name__};state='uncertain'
            if result.get('opens_at'):row['TimeSigningUp']=result['opens_at']
            delay=181 if state=='cooldown' else retry_delay(row)
            self.ledger.put(row,state,result.get('reason',''),time.time()+delay)
            del self.futures[did]
    def snapshot(self):
        rows=self.ledger.rows();counts={}
        for rec in rows:counts[rec['state']]=counts.get(rec['state'],0)+1
        value={**self.status,'checked_at':time.time(),'counts':counts,'workers':len(self.futures),
               'lectures':[{'id':r['id'],'title':r['row'].get('Cathedra',''),'level':r['row'].get('ClassLevelName',''),
                            'opens_at':r['row'].get('TimeSigningUp'),'campus':r['row'].get('CampusCodeName',''),'state':r['state'],'reason':r['reason']} for r in rows[:200]]}
        challenge=AUTH_DIR/'challenge-status.json'
        if challenge.exists():
            try:
                data=json.loads(challenge.read_text())
                value['auth_challenge']=str(data.get('state','unknown'))[:80]
                value['challenge_checked_at']=challenge.stat().st_mtime
            except (OSError,ValueError):pass
        private_write(self.root/'logs/autobook-status.json',value)
        return value
    def report(self,value):
        p=self.root/'report.json'
        if not p.exists():return
        setting=json.loads(p.read_text())
        cmd=['ssh','-T','-i',setting['key'],'-o','IdentitiesOnly=yes','-o','BatchMode=yes','-o','ConnectTimeout=5',
             '-o','StrictHostKeyChecking=yes','-o','UserKnownHostsFile='+setting['known_hosts'],setting['destination']]
        result=subprocess.run(cmd,input=json.dumps(value).encode(),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=10)
        self.status['report']='ok' if result.returncode==0 else 'failed'
    def tick(self):
        now=time.time();self.complete()
        if self.renewal_future and self.renewal_future.done():
            try:
                self.renewal_future.result();self.status['authentication']='valid'
                self.status.pop('renewal_error',None);self.status.pop('retry_at',None)
                self.status['renewal_status']='healthy'
                if self.renewal_forced:
                    self.status['renewal_status']='verified';self.status['last_renewal_at']=now
                    self.status.pop('renewal_error',None);self.status.pop('retry_at',None)
                    private_write(AUTH_DIR/'renewal-proof.json',{'checked_at':now,'automatic_recovery_verified':True})
            except AuthenticationDeferred as error:
                self.status.update(authentication='waiting_retry',renewal_status='waiting_retry',retry_at=error.retry_at)
            except AuthenticationNeedsInteraction:
                self.status.update(authentication='needs_verification',renewal_status='needs_verification')
            except Exception as e:self.status.update(authentication=type(e).__name__,renewal_status='error',renewal_error=type(e).__name__)
            self.renewal_future=None
        if self.renewal_future is None and (now-self.last_health>=300 or now-self.last_renewal>=600):
            forced=now-self.last_renewal>=600
            self.last_health=now
            if forced:self.last_renewal=now
            self.renewal_forced=forced
            cfg=load_config(self.config)
            self.renewal_future=self.auth_pool.submit(ensure_session,self.config,force=forced,observed_session=cfg['session'])
            self.status['renewal_status']='in_progress'
            self.status.pop('renewal_error',None);self.status.pop('retry_at',None)
        self.schedule()
        if now-self.last_scan>=60:
            self.last_scan=now
            try:self.scan();self.reconcile();self.status.pop('error_type',None)
            except SessionExpired:
                self.last_health=0;self.status.update(scan='error',authentication='expired',error_type='SessionExpired')
            except Exception as e:self.status.update(scan='error',error_type=type(e).__name__)
        self.schedule()
        if now-self.last_report>=30:
            self.last_report=now;value=self.snapshot()
            try:self.report(value)
            except Exception:self.status['report']='failed'
    def close(self):self.auth_pool.shutdown(wait=True);self.pool.shutdown(wait=True);self.ledger.close()

def main():
    ap=argparse.ArgumentParser();ap.add_argument('--once',action='store_true');ap.add_argument('--observe',action='store_true');args=ap.parse_args()
    root=Path(__file__).resolve().parent
    lock=open(root/'.autobook.lock','w');os.chmod(root/'.autobook.lock',0o600)
    try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:return 0
    runner=Runner(root,execute=not args.observe)
    try:
        while True:
            runner.tick()
            if args.once:break
            time.sleep(1)
    finally:runner.close()
    return 0

if __name__=='__main__':raise SystemExit(main())
