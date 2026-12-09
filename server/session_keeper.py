"""Periodic session validation/recovery; emit logs only when state changes."""
import json
import sys
from datetime import datetime,timezone
from pathlib import Path
from session_manager import ensure_session
from auth_login import AUTH_DIR,AuthenticationNeedsInteraction,AuthenticationFailed,private_write


def main():
    root=Path(__file__).resolve().parent
    state_path=root/'logs/auth-status.json'
    previous=json.loads(state_path.read_text()) if state_path.exists() else {}
    now=datetime.now(timezone.utc).isoformat()
    state={'checked_at':now,'first_checked_at':previous.get('first_checked_at',now),
           'session_updates':previous.get('session_updates',0),'last_session_update_at':previous.get('last_session_update_at')}
    before=json.loads((root/'config.json').read_text())['session']
    blocked=AUTH_DIR/'blocked.json'
    auth_file=AUTH_DIR/'auth.json'
    state['renewal_status']='not_verified'
    if blocked.exists() and auth_file.exists():
        blocking=json.loads(blocked.read_text())
        if blocking.get('credential_version')==auth_file.stat().st_mtime_ns:
            state['renewal_status']='needs_verification' if blocking.get('method') else 'auth_failed'
            if blocking.get('method'):state['verification_method']=blocking['method']
    try:
        after=ensure_session(root/'config.json')
        state['status']='valid'
        changed_ids=any(before.get(k,'')!=after.get(k,'') for k in ('pg_asp_session_id','pg_asp_weixin_code_id'))
        state['session_updates']=previous.get('session_updates',0)+int(changed_ids)
        state['last_session_update_at']=now if changed_ids else previous.get('last_session_update_at')
        rc=0
    except AuthenticationNeedsInteraction as e:
        state.update(status='needs_verification',verification_method=e.method);rc=4
    except AuthenticationFailed:
        state['status']='auth_failed';rc=5
    except Exception as e:
        state.update(status='network_or_runtime_error',error_type=type(e).__name__);rc=1
    changed=any(state.get(k)!=previous.get(k) for k in ['status','renewal_status','verification_method','error_type'])
    private_write(state_path,state)
    if changed:
        with (root/'logs/auth-events.jsonl').open('a') as f:f.write(json.dumps(state,ensure_ascii=False)+'\n')
        print(now,state['status'])
    return rc


if __name__=='__main__':sys.exit(main())
