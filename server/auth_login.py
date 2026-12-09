"""Normal IAM login with persistent browser cookies and explicit MFA handling."""
import json
import os
import socket
import secrets
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode,urlsplit
from gdjt_client import CLIENT_AUTH

AUTH_DIR=Path.home()/'.config/gdjt'


class AuthenticationFailed(RuntimeError):
    pass


class AuthenticationTransient(RuntimeError):
    pass


class AuthenticationDeferred(AuthenticationTransient):
    def __init__(self,retry_at):
        self.retry_at=retry_at
        super().__init__('认证将在下一时段自动重试')


class AuthenticationNeedsInteraction(AuthenticationFailed):
    def __init__(self,method='unknown'):
        self.method=method
        super().__init__('学校要求额外身份验证：'+method)


def private_write(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(prefix='.auth-',dir=path.parent)
    try:
        with os.fdopen(fd,'w') as f:
            json.dump(value,f,ensure_ascii=False);f.flush();os.fsync(f.fileno())
        os.chmod(tmp,0o600);os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)


def check_iam_result(data):
    if data.get('view')=='biometrics':
        raise AuthenticationNeedsInteraction(data.get('authList') or 'unknown')
    if data.get('loginFailed') not in (None,False,'false',''):
        raise AuthenticationFailed('统一认证未通过；停止自动提交密码')


def lecture_session(cookies):
    names={'PG.ASP.Session.ID':'pg_asp_session_id','PG.ASP.WeiXinCode.ID':'pg_asp_weixin_code_id'}
    result={}
    for item in cookies:
        if item.get('domain','').lstrip('.')!='lecture.tongji.edu.cn':continue
        expiry=item.get('expires',-1)
        if expiry not in (-1,None) and expiry<=time.time():continue
        if item.get('name') in names and item.get('value'):
            result[names[item['name']]]=item['value']
    if not result.get('pg_asp_session_id'):raise AuthenticationFailed('未取得有效的讲堂业务会话')
    result.setdefault('pg_asp_weixin_code_id','')
    return result


@contextmanager
def campus_proxy(auth):
    setting=auth.get('campus')
    if not setting:
        yield None
        return
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    command=['ssh','-NT','-D',f'127.0.0.1:{port}','-p',str(setting['port']),'-i',setting['key'],
             '-o','ControlMaster=no','-o','ControlPath=none','-o','ConnectTimeout=6',
             '-o','BatchMode=yes','-o','ExitOnForwardFailure=yes','-o','StrictHostKeyChecking=yes',
             '-o','ServerAliveInterval=15','-o','ServerAliveCountMax=2',
             '-o','UserKnownHostsFile='+setting['known_hosts'],setting['user']+'@'+setting['host']]
    process=subprocess.Popen(command,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        deadline=time.monotonic()+8
        while time.monotonic()<deadline:
            if process.poll() is not None:raise AuthenticationTransient('认证连接不可用')
            try:
                with socket.create_connection(('127.0.0.1',port),timeout=.2):pass
                break
            except OSError:time.sleep(.1)
        else:raise AuthenticationTransient('认证连接建立超时')
        yield {'server':f'socks5://127.0.0.1:{port}'}
    finally:
        process.terminate()
        try:process.wait(timeout=3)
        except subprocess.TimeoutExpired:process.kill();process.wait()


def authenticate(old_session):
    auth_file=AUTH_DIR/'auth.json'
    if not auth_file.exists():raise AuthenticationFailed('缺少私有认证配置')
    if auth_file.stat().st_mode & 0o077:raise AuthenticationFailed('私有认证配置权限必须为 600')
    auth=json.loads(auth_file.read_text())
    if auth.get('reuse_valid_business_session'):
        from session_manager import _probe
        from gdjt_client import SessionExpired
        try:
            checked=_probe(old_session)
            (AUTH_DIR/'blocked.json').unlink(missing_ok=True)
            return checked
        except SessionExpired:pass
    # 票据库优先：历史票据也许仍被学校接受。重建是最后手段，不是第一手段。
    try:
        from session_vault import SessionVault
        from session_manager import _probe as _vault_probe
        vault=SessionVault(AUTH_DIR/'vault')
        vault.put(old_session,source='authenticate-entry',note='before rebuild attempt')
        for candidate in vault.candidates(limit=20):
            if candidate.get('pg_asp_session_id')==old_session.get('pg_asp_session_id'):continue
            try:
                adopted=_vault_probe(candidate)
            except Exception:
                continue
            vault.put(adopted,source='vault-restore',note='adopted during authenticate')
            (AUTH_DIR/'blocked.json').unlink(missing_ok=True)
            return adopted
    except Exception:
        pass
    blocked=AUTH_DIR/'blocked.json'
    if blocked.exists():
        state=json.loads(blocked.read_text())
        retry_at=state.get('retry_at',state.get('checked_at',0)+300)
        if state.get('credential_version')==auth_file.stat().st_mtime_ns and time.time()<retry_at:
            raise AuthenticationDeferred(retry_at)

    try:
        try:
            result=_authenticate_browser(auth,old_session)
        except AuthenticationNeedsInteraction:
            if not (AUTH_DIR/'sms-client.json').exists():raise
            from auth_interactive import interactive_authenticate
            result=interactive_authenticate(auth,old_session,automatic=True)
        blocked.unlink(missing_ok=True)
        return result
    except Exception as error:
        private_write(blocked,{'credential_version':auth_file.stat().st_mtime_ns,
                               'method':getattr(error,'method',None),'checked_at':time.time(),'retry_at':time.time()+300,'error_type':type(error).__name__})
        raise


def _authenticate_browser(auth,old_session):
    # 重建前先落库：这一路会清掉讲堂 Cookie，清掉前必须留证。
    try:
        from session_vault import SessionVault
        SessionVault(AUTH_DIR/'vault').put(old_session,source='pre-rebuild',
                                           note='_authenticate_browser is about to clear lecture cookies')
    except Exception:
        pass
    from playwright.sync_api import sync_playwright
    entry=auth['oauth_entry'].copy()
    if entry.get('redirect_uri')!='https://lecture.tongji.edu.cn/' or entry.get('response_type')!='code':
        raise AuthenticationFailed('认证回调配置不正确')
    entry['state']=secrets.token_urlsafe(24)
    storage_path=AUTH_DIR/'browser-state.json'
    storage=json.loads(storage_path.read_text()) if storage_path.exists() else {'cookies':[],'origins':[]}
    # The business session must be recreated; preserve valid IAM cookies.
    storage['cookies']=[x for x in storage.get('cookies',[]) if not
                        (x.get('domain','').lstrip('.')=='lecture.tongji.edu.cn' and x.get('name')=='PG.ASP.Session.ID')]
    storage['cookies']=[x for x in storage['cookies'] if x.get('name')!='PG.ASP.WeiXinCode.ID']
    with campus_proxy(auth) as proxy, sync_playwright() as p:
        browser=p.chromium.launch(headless=True,proxy=proxy,executable_path=auth.get('chromium_executable'))
        try:
            context=browser.new_context(storage_state=storage)
            page=context.new_page();iam_results=[];password_submitted=False
            def response_seen(response):
                u=urlsplit(response.url)
                if u.hostname=='iam.tongji.edu.cn' and u.path.endswith('/ActionAuthChain') and response.request.method=='POST':
                    try:
                        data=response.json()
                        if isinstance(data,dict):iam_results.append(data)
                    except Exception:pass
            page.on('response',response_seen)
            page.goto('https://iam.tongji.edu.cn/idp/oauth2/authorize?'+urlencode(entry),wait_until='networkidle',timeout=30000)
            if urlsplit(page.url).hostname=='iam.tongji.edu.cn' and page.locator('#j_username').count():
                if (AUTH_DIR/'sms-client.json').exists():raise AuthenticationNeedsInteraction('normal_login')
                captcha=page.locator('#j_checkcode')
                if captcha.count() and captcha.is_visible():raise AuthenticationNeedsInteraction('图形验证码')
                password_submitted=True
                page.locator('#j_username').fill(auth['username'])
                page.locator('#j_password').fill(auth['password'])
                button=page.locator('#loginButton')
                if button.count():button.click()
                else:page.locator('#j_password').press('Enter')
            deadline=time.monotonic()+30
            while time.monotonic()<deadline:
                if iam_results:
                    data=iam_results[-1]
                    try:check_iam_result(data)
                    except AuthenticationNeedsInteraction:
                        private_write(AUTH_DIR/'pending-state.json',{'storage':context.storage_state(),'url':page.url,
                                     'created_at':time.time(),'method':data.get('authList','unknown')})
                        raise
                if urlsplit(page.url).hostname=='lecture.tongji.edu.cn':
                    reply=context.request.get('https://lecture.tongji.edu.cn/api/gj/studentwx/studentapi/StudentInfo',
                                              headers={'Authorization':CLIENT_AUTH},timeout=10000)
                    data=reply.json()
                    if data.get('state')=='success':
                        if str((data.get('data') or {}).get('StudentId',''))!=auth['username']:
                            raise AuthenticationFailed('登录后身份与配置账号不匹配')
                        session=lecture_session(context.cookies())
                        private_write(storage_path,context.storage_state())
                        private_write(AUTH_DIR/'last-auth-result.json',{'checked_at':time.time(),'password_submitted':password_submitted,
                                     'business_cookie_cleared':True,'weixin_binding_used':False,'identity_verified':True})
                        return session
                page.wait_for_timeout(500)
            raise AuthenticationTransient('未完成讲堂认证回调')
        finally:browser.close()
