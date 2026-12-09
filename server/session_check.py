#!/usr/bin/env python3
"""Read-only health check; stores status without credential values."""
import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from grab import load_config, make_client, log, validate_session
from gdjt_client import SessionExpired
from auth_login import AuthenticationNeedsInteraction


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--config', default='config.json')
    ap.add_argument('--state', default='logs/session-status.json')
    args=ap.parse_args()
    state={'checked_at':datetime.now(timezone.utc).isoformat(), 'status':'error'}
    rc=1
    try:
        c=make_client(load_config(args.config))
        validate_session(c)
        num=c.get_lecture_num()
        if num.get('state')!='success': raise RuntimeError('个人接口未通过检查')
        state['status']='valid'
        log('✓ 会话有效')
        rc=0
    except AuthenticationNeedsInteraction as e:
        state['status']='needs_verification'
        state['verification_method']=e.method
        log('✗ 学校要求额外身份验证，自动密码提交已暂停')
        rc=4
    except SessionExpired:
        state['status']='expired'
        log('✗ 会话已失效，需要正常重新登录')
        rc=2
    except Exception as e:
        state['error_type']=type(e).__name__
        log(f'✗ 体检异常: {type(e).__name__}')
    p=Path(args.state)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state,ensure_ascii=False,indent=2)+'\n')
    return rc


if __name__=='__main__': raise SystemExit(main())
