# tongji-gdjt-autobook

同济大学研究生「高等讲堂」自动抢课系统。一台 Linux 服务器常驻盯梢 + 抢课，Mac 工具负责微信授权续期。实战战绩：累计抢中 **18 场**，含开抢瞬抢与满员捡漏。

## 为什么选择这个项目

- **开抢瞬抢**：开抢前 3 分钟线程驻留，与学校服务器时钟对齐（自动补偿本机时差），开抢窗口以 200ms 级精度等待，开窗即提交
- **满员捡漏**：已满讲座自动周期重试，有人退课立即补上（实战中多次捡漏成功）
- **校区/级别自由组合**：嘉定 / 四平路 / 沪西任选，校级 / 院级任选，一行配置搞定
- **结果对账**：每次提交后向学校端二次确认，重启后自动 reconcile，网络抖动不误报
- **会话持久化**：Cookie 自动保存、服务端续期自动回写；失效后 Mac 一键抓包续期，人工只需在微信里点一次
- **抓包不干扰日常网络**：PAC 只把学校域名导进本地抓包口，其余流量照常走你的代理或直连，10 分钟自动恢复
- **健康四要素**：`logs/autobook-status.json` 实时输出 mode / scan / auth / renewal 状态，AI agent 读取即可判断系统健康并自动修复
- **零第三方依赖**：服务端只用 Python 标准库，任何 Linux 机器 `python3` 即可跑

## 架构

```
┌─────────────────────────┐         ┌──────────────────────────┐
│  Linux 服务器 (server/)  │  SSH    │  Mac (mac-capture/)       │
│  autobook.py 常驻服务    │ ◄────── │  capture_pac_runner.py    │
│  扫描→筛选→排队→抢→确认  │  新会话  │  微信授权抓包（10 分钟窗口）│
└───────────┬─────────────┘         └──────────────────────────┘
            │ HTTPS (Cookie 认证)
            ▼
   lecture.tongji.edu.cn 学校接口
```

学校会话有效期约 1~3 天，到期必须重新走一次微信 OAuth（微信强制，无法绕过）。本项目的解法是把这个动作压缩到一次点击：Mac 上跑抓包工具 → 微信里点开讲堂入口 → 新会话自动捕获 → scp 到服务器更新 config → 服务重启恢复。

## 快速开始

### 1. 服务端（Linux）

```bash
cd server
cp ../config.example.json config.json
# 编辑 config.json 填入会话（见下）并选择校区
python3 autobook.py            # 常驻运行
python3 session_check.py       # 体检：输出「✓ 会话有效」即就绪
```

systemd 常驻（`~/.config/systemd/user/gdjt-autobook.service`）：

```ini
[Unit]
Description=gdjt autobook
After=network-online.target

[Service]
WorkingDirectory=%h/gdjt-bot/server
ExecStart=/usr/bin/python3 -B autobook.py
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
```

```bash
systemctl --user enable --now gdjt-autobook
loginctl enable-linger $USER   # 注销后保持运行
```

### 2. 获取会话（Mac 微信抓包续期）

前置：Mac 已安装 [mitmproxy](https://mitmproxy.org/)（`brew install mitmproxy`），并在登录钥匙串信任其 CA。

```bash
cd mac-capture
python3 capture_pac_runner.py
# 看到 PAC_CAPTURE_READY 后：Mac 微信 →「同济大学研究生院」公众号 → 讲堂入口 → 列表加载
# 生成 login-candidate.json，内含两个会话 Cookie
```

然后发布到服务器：

```bash
scp login-candidate.json your-server:/tmp/
# 在服务器上把 session 两字段写入 config.json，重启服务，跑 session_check.py 验证
```

详细排错与恢复流程见 [docs/renewal-runbook.md](docs/renewal-runbook.md)。

### 3. 选校区和级别

`config.json` 的 `filter` 段：

```json
"filter": {
  "campuses": ["嘉定"],
  "levels": ["院级"]
}
```

- `campuses`：`嘉定` / `四平路` / `沪西`，可多个，如 `["嘉定", "四平路"]`
- `levels`：`校级` / `院级`，可多个

## 状态监控

`logs/autobook-status.json` 四要素：

| 字段 | 健康值 | 异常含义 |
|---|---|---|
| `mode` | `active` | - |
| `scan` | `ok` | `error` = 扫描失败（多为会话失效） |
| `authentication` | `valid` | `expired` / `waiting_retry` = 需要微信续期 |
| `renewal_status` | `verified` / `healthy` | 其他 = 续期失败 |

配套的 `events.jsonl` 历史可统计会话寿命、失效时间线，便于预测下次续期。

## 测试

```bash
cd tests
PYTHONPATH=../server:../mac-capture python3 -m unittest discover -v
```

60 个测试覆盖：候选筛选、校区/级别过滤、PAC 生成、会话保存、错误分类、对账。

## 工作原理（为什么微信授权绕不过）

会话 Cookie（`PG.ASP.Session.ID` / `PG.ASP.WeiXinCode.ID`）是学校服务器在 OAuth 回调里随机生成后通过 `Set-Cookie` 下发的服务端票据，浏览器 JS 不参与生成；微信 `code` 一次性且只能从腾讯登录态领取。因此**无法从旧会话推导新会话**，续期必须真人点一次微信授权——本项目把这件事的人工成本压到了一次点击。详见 [docs/renewal-runbook.md](docs/renewal-runbook.md) 的「原理」一节。

## 声明

- 本项目仅供本校研究生自动报名本人有权报名的讲座使用，请遵守学校相关规定，勿用于任何商业用途或干扰系统正常运行。
- 使用前请自行评估频率与行为是否符合学校要求，后果自负。

## 原创声明与引用要求

本项目由仓库所有者独立设计并实现（2025-09 起持续迭代，含开抢瞬抢、捡漏重试、结果对账、PAC 定向抓包续期等原创设计）。**二次开发、转载或基于本项目的衍生作品，请在 README 显著位置注明本项目出处（原仓库链接），并保留 MIT 许可证全文。**

## License

[MIT](LICENSE)
