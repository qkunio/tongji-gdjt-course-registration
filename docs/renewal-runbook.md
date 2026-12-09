# 续期操作手册（renewal runbook）

学校会话有效期约 24~75 小时（实测分布），到期后必须重新走一次微信 OAuth。这是微信的强制授权墙，任何自动重试都过不去——**人工点一次微信是不可消除的，本手册把它压缩到 2 分钟**。

## 原理

- 会话 = 两个 Cookie：`PG.ASP.Session.ID`（约 256 bit 随机）+ `PG.ASP.WeiXinCode.ID`（32 位 hex）
- 它们在 OAuth 回调里由学校服务器生成，经 `Set-Cookie` 响应头发给浏览器；浏览器 JS 不参与生成，所以无法从旧会话推导新会话，也无法"服务器欺骗"（会话表在服务端）
- 微信 `code` 一次性、短时有效，只能从已登录的微信客户端领取
- 续期本质：真人完成一次微信授权 → 抓包拿到服务器新下发的 Cookie → 更新服务器 config → 重启服务

## 判断失效

服务器上：

```bash
python3 -B session_check.py    # 输出「✗」即失效
# 或看 logs/autobook-status.json 四要素：scan=error / authentication=expired
```

注意：会话有效期与是否活跃无关（本服务每 5 分钟扫描一次照样过期），是固定 TTL。

## 修复流程（Mac + Linux）

1. **Mac 前置检查**
   ```bash
   curl -sS --max-time 8 -o /dev/null -w "%{http_code}" https://lecture.tongji.edu.cn/   # 须 200（校园网或 MotionPro）
   networksetup -getautoproxyurl Wi-Fi   # Enabled 须为 No，否则说明上次抓包没恢复
   lsof -nP -iTCP:8080 -sTCP:LISTEN      # 须空闲（常见占用：本地 next/dev server）
   ```

2. **启动抓包**（10 分钟窗口，只劫持学校域名，其余流量走原代理或直连）
   ```bash
   cd mac-capture
   rm -f login-capture-stop login-candidate.json
   python3 capture_pac_runner.py    # 等 PAC_CAPTURE_READY
   ```

3. **人工一步**：Mac 微信 →「同济大学研究生院」公众号 → 讲堂入口 → 有确认页点确认 → 列表加载完成

4. **停止抓包并恢复**
   ```bash
   touch login-capture-stop
   # 日志须见 PAC_DISABLED_AND_ORIGINAL_PROXY_RETAINED
   scutil --proxy   # 确认 PAC 已关、原代理已恢复
   ```

5. **发布到服务器**
   ```bash
   scp login-candidate.json your-server:/tmp/
   ssh your-server
   python3 - <<'EOF'
   import json,urllib.request,gzip
   d=json.load(open("/tmp/login-candidate.json"))["session"]
   sid,wxid=d["pg_asp_session_id"],d["pg_asp_weixin_code_id"]
   req=urllib.request.Request(
     "https://lecture.tongji.edu.cn/api/gj/studentwx/studentapi/GetLectureHallNum",
     headers={"Cookie":f"PG.ASP.Session.ID={sid}; PG.ASP.WeiXinCode.ID={wxid}",
              "Accept-Encoding":"gzip","User-Agent":"Mozilla/5.0"})
   r=urllib.request.urlopen(req,timeout=15);body=r.read()
   if r.headers.get("Content-Encoding")=="gzip":body=gzip.decompress(body)
   assert json.loads(body).get("state")=="success"   # 验证失败就别覆盖配置
   import shutil,os,time
   ts=time.strftime("%Y%m%d-%H%M%S")
   shutil.copy2("config.json",f"backups/config-{ts}.json")
   cfg=json.load(open("config.json"))
   cfg["session"]["pg_asp_session_id"]=sid
   cfg["session"]["pg_asp_weixin_code_id"]=wxid
   tmp=f".config.tmp.{os.getpid()}"
   with open(tmp,"w") as f:json.dump(cfg,f,ensure_ascii=False,indent=2)
   os.chmod(tmp,0o600);os.replace(tmp,"config.json")
   print("published, backup:",ts)
   EOF
   systemctl --user restart gdjt-autobook.service
   sleep 50 && python3 -B session_check.py   # 须输出「✓ 会话有效」
   ```

6. **收尾**：删除 Mac 和服务器的 `login-candidate.json`（含会话凭证），确认 Mac 代理恢复如初。

## 已知坑

| 现象 | 原因 | 处理 |
|---|---|---|
| `Need matching existing proxies` | 旧版抓包脚本要求系统代理存在 | 用本仓库版本，已支持直连模式 |
| `Connectivity preflight failed` | 8080 被本地 dev server 占用 | `lsof -iTCP:8080` 找到并结束 |
| 学校域名解析超时 | MotionPro 掉了 / 不在校园网 | 连校园网或重连 MotionPro |
| 抓包后 google 不通 | PAC 没恢复 | `networksetup -setautoproxystate Wi-Fi off` |

## 会话寿命观测记录

历次实测：24h / 31h / 40h / 75h / 29h / 43h / 27h / 69h / 33h。规律不明显，**建议养成每天固定时间看一眼 `autobook-status.json` 的习惯**，或让 agent 定时检查四要素。
