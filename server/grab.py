#!/usr/bin/env python3
"""
同济高等讲堂自动抢课器 (狙击模式)
=================================
用法:
  python3 grab.py                      # 按 config.json 的 targets 自动抢
  python3 grab.py --data-id <id>       # 抢指定讲座
  python3 grab.py --keyword "地球"     # 按标题关键词匹配
  python3 grab.py --now                # 对当前可报(state=1)的匹配目标立即报名 ( dry-run 测试请加 --dry-run )

流程 (与微信前端完全一致, 见 docs/ANALYSIS.md):
  1. 提前 T-3min  获取讲座详情 + SetCredentials 领取凭证码 code
  2. 持续同步服务器时钟 (list/credentials 响应里的 nowtime/time 字段)
  3. 到报名开放时间 (服务器时间) 立即调用 SginInLectureHallCredentials(code)
  4. 轮询 GetSginInTime 确认 state==1 (成功) / -1 (失败)
  5. 两个目标各自提前准备并在开放时提交；服务端返回冷却时等待后重试

退出码: 0=抢到, 1=没抢到/失败, 2=会话失效, 3=参数或配置错误
"""
import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from gdjt_client import GdjtClient, SessionExpired


def log(msg: str):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]}] {msg}", flush=True)


# 报名失败的"终态"关键词: 出现这些就别再重试了 (占了名额/没资格/触发限制)
TERMINAL_KEYWORDS = ("满", "已报名", "存在", "不能", "无权", "人脸", "超过", "频繁", "无效时间")


def classify_signup_error(msg: str) -> str:
    """分类报名错误: 'terminal'=终态止损, 'retryable'=网络/未开始类可重试"""
    low = (msg or "").lower()
    if "冷却" in low:
        return "cooldown"
    return "terminal" if any(k in low for k in TERMINAL_KEYWORDS) else "retryable"


def load_config(path="config.json"):
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
        cfg['_config_path'] = str(Path(path).resolve())
        return cfg


def make_client(cfg) -> GdjtClient:
    c = cfg["session"]
    from session_manager import AUTH_FILE, RenewingGdjtClient
    kwargs={'session_id':c['pg_asp_session_id'],'weixin_code_id':c.get('pg_asp_weixin_code_id','')}
    client = (RenewingGdjtClient(**kwargs,config_path=cfg['_config_path'])
              if cfg.get('_config_path') and AUTH_FILE.exists() else GdjtClient(**kwargs))
    if cfg.get('_config_path'):
        from session_store import save_session
        client.cookie_update_callback = lambda old, new: save_session(cfg['_config_path'], new, expected=old)
    return client


def validate_session(client: GdjtClient):
    """Check the API's business status, not just its HTTP status."""
    d = client.get_lecture_list(page=1, page_size=1)
    if d.get("state") != "success":
        raise SessionExpired(f"讲座列表未通过认证: {d.get('state')}: {d.get('msg', '')}")
    return d


def find_targets(client: GdjtClient, cfg):
    """按 config 的 targets 配置从列表里找目标讲座"""
    targets_cfg = cfg["targets"]
    wanted = [(t.get("data_id"), t.get("keyword", "")) for t in targets_cfg]
    found = {}
    for status in (1, 3):   # 有余位 + 未开启报名
        page = 1
        while page <= 5:
            d = client.get_lecture_list(page=page, page_size=50, status=status)
            rows = d.get("data", {}).get("row", [])
            for r in rows:
                for data_id, kw in wanted:
                    if data_id and r["DataId"] == data_id:
                        found[r["DataId"]] = r
                    elif kw and kw in r.get("Cathedra", ""):
                        found[r["DataId"]] = r
            if len(rows) < 50:
                break
            page += 1
    # 按 config 顺序输出
    ordered = []
    for t in targets_cfg:
        for did, row in found.items():
            if t.get("data_id") == did or (t.get("keyword") and t.get("keyword") in row.get("Cathedra", "")):
                if did not in [x["DataId"] for x in ordered]:
                    ordered.append(row)
    return ordered


def grab_one(client: GdjtClient, lecture: dict, dry_run=False,
             retry_interval=0.35, max_retry=200, confirm_timeout=20,
             max_wait_hours=6, cooldown_seconds=181) -> bool:
    """对单个讲座执行完整报名流。返回 True=成功
    max_wait_hours: 距开放超过该小时数则跳过 (防止 cron 提前几天运行时傻等)"""
    data_id = lecture["DataId"]
    title = lecture.get("Cathedra", "")
    log(f"目标: 《{title}》 DataId={data_id}")
    log(f"  报名开放: {lecture.get('TimeSigningUp')}  容量: {lecture.get('Capacity')} 状态: {lecture.get('LectureHallStatusName')}")

    # ---------- 1. 详情 + 领凭证码 ----------
    det = client.get_lecture_detail(data_id)
    if det.get("state") != "success":
        log(f"  ✗ 获取详情失败: {det}")
        return False
    open_time_str = det["data"].get("TimeSigningUp") or lecture.get("TimeSigningUp")
    if det["data"].get("XSSigningUp"):
        log("  ✓ 已报名过该讲座")
        return True
    if det["data"].get("LectureHallStatus") == 2:
        log("  ✗ 该讲座已报满")
        return False

    sc = client.set_credentials(data_id)
    if sc.get("state") != "success":
        log(f"  ✗ SetCredentials 失败: {sc.get('msg', sc)}")
        return False
    code = sc["data"]["code"]
    log("  ✓ 已领取报名凭证码")

    # ---------- 2. 用服务器时钟等到开放 ----------
    open_ts = GdjtClient._parse_server_time(open_time_str)
    remain0 = open_ts - client.server_now()
    if remain0 > max_wait_hours * 3600:
        log(f"  距开放还有 {remain0/3600:.1f}h > {max_wait_hours}h, 本次跳过 (等 cron 当天再跑)")
        return False
    if dry_run:
        log(f"  [dry-run] 距开放还有 {remain0:.1f}s, 跳过等待, 不发报名请求")
        return False
    while True:
        now = client.server_now()
        remain = open_ts - now
        if remain <= 0:
            break
        if remain > 3:
            sys.stdout.write(f"\r  等待开放... {remain:.1f}s (服务器时间已同步)   ")
            sys.stdout.flush()
            time.sleep(min(1.0, remain - 2.5))
        else:
            time.sleep(0.05)
    log(f"  ⏰ 到点! 服务器时间 {datetime.fromtimestamp(client.server_now()).strftime('%H:%M:%S.%f')[:-3]}")

    # ---------- 3. 点! (带重试) ----------
    if dry_run:
        log("  [dry-run] 不发送真实报名请求")
        return False

    last_err = ""
    cooldown_used = False
    for i in range(max_retry):
        try:
            r = client.signup(code)
        except SessionExpired:
            raise
        except Exception as e:
            last_err = str(e)
            time.sleep(retry_interval)
            continue
        if r.get("state") == "success":
            log(f"  ✓ 报名请求成功 (第{i+1}次)")
            break
        msg = str(r.get("msg", r))
        last_err = msg
        if "未登录" in msg or "登录失效" in msg or "登录过期" in msg:
            raise SessionExpired(msg)
        kind = classify_signup_error(msg)
        if kind == "terminal":
            log(f"  ✗ 报名失败(终态): {msg}")
            return False
        if kind == "cooldown":
            if cooldown_used:
                log(f"  ✗ 冷却后仍无法报名: {msg}")
                return False
            cooldown_used = True
            log(f"  服务端要求冷却，等待 {cooldown_seconds}s 后再试")
            time.sleep(cooldown_seconds)
            continue
        time.sleep(retry_interval)
    else:
        log(f"  ✗ 重试 {max_retry} 次仍失败: {last_err}")
        return False

    # ---------- 4. 确认结果 ----------
    deadline = time.time() + confirm_timeout
    while time.time() < deadline:
        st = client.get_signin_time(data_id)
        state = (st.get("data") or {}).get("state")
        if state == 1:
            sign_up_time = (st["data"] or {}).get("signUpTime")
            log(f"  🎉 报名成功! 报名时间: {sign_up_time}")
            return True
        if state == -1:
            log("  ✗ 服务端确认报名失败 (state=-1)")
            return False
        time.sleep(1.0)
    log("  ⚠ 确认超时, 请手动在「我的」里核对")
    return False


def run_targets(cfg, targets, dry_run=False, retry_interval=0.35,
                max_wait_hours=6, server_offset=0.0):
    """Prepare and attempt each target independently so equal opening times do not serialize."""
    def worker(lecture):
        client = make_client(cfg)
        client.server_offset = server_offset
        try:
            return grab_one(
                client, lecture, dry_run=dry_run, retry_interval=retry_interval,
                max_retry=cfg.get("grab", {}).get("max_retry", 200),
                confirm_timeout=cfg.get("grab", {}).get("confirm_timeout_seconds", 20),
                cooldown_seconds=cfg.get("grab", {}).get("cooldown_between_targets_seconds", 181),
                max_wait_hours=max_wait_hours,
            )
        except SessionExpired as e:
            log(f"✗ 目标 {lecture['DataId']} 会话失效: {e}")
            return False
        except Exception as e:
            log(f"✗ 目标 {lecture['DataId']} 执行异常: {type(e).__name__}: {e}")
            return False

    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        futures = {pool.submit(worker, lec): lec["DataId"] for lec in targets}
        completed = {futures[f]: f.result() for f in as_completed(futures)}
    return {lec["DataId"]: completed[lec["DataId"]] for lec in targets}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--data-id", help="直接指定讲座 DataId")
    ap.add_argument("--keyword", help="按标题关键词匹配目标")
    ap.add_argument("--now", action="store_true", help="匹配当前可报名的目标立即抢")
    ap.add_argument("--dry-run", action="store_true", help="只跑流程不发报名")
    ap.add_argument("--retry-interval", type=float, default=0.35)
    ap.add_argument("--max-wait-hours", type=float, default=6.0,
                    help="距开放超过该小时数的目标跳过不抢 (cron 场景用)")
    args = ap.parse_args()

    try:
        cfg = load_config(args.config)
    except Exception as e:
        log(f"配置读取失败: {e}")
        sys.exit(3)

    client = make_client(cfg)
    try:
        # 会话体检
        validate_session(client)  # 触发一次时钟同步+验证会话
        if not client.is_finish_face():
            log("✗ 未完成人脸采集, 无法报名。请先在微信里完成。")
            sys.exit(3)
        log(f"✓ 会话有效, 服务器时钟偏差: {client.server_offset:+.3f}s")
    except SessionExpired as e:
        log(f"✗ 会话已失效, 请重新抓包更新 config.json: {e}")
        sys.exit(2)

    # 组装目标
    if args.data_id or args.keyword:
        cfg["targets"] = [{"data_id": args.data_id} if args.data_id else {"keyword": args.keyword}]
    targets = find_targets(client, cfg)
    if not targets:
        log("✗ 没有找到匹配的讲座 (检查 data_id / 关键词, 或讲座还没上架)")
        sys.exit(3)

    log(f"匹配到 {len(targets)} 个目标")
    results = run_targets(cfg, targets, dry_run=args.dry_run,
                          retry_interval=args.retry_interval,
                          max_wait_hours=args.max_wait_hours,
                          server_offset=client.server_offset)
    if args.dry_run:
        log("dry-run 完成 (流程验证通过, 未发送真实报名)")
        sys.exit(0)
    won = sum(results.values())
    log(f"任务结束: 成功 {won}/{len(results)} 门")
    sys.exit(0 if won == len(results) else 1)


if __name__ == "__main__":
    main()
