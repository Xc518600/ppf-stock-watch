# ppf-stock-watch

PPFlight（ppflight.com）VPS 补货监控脚本：监听 [StockPing](https://stockping.meowvps.com) 公开 API 的 `restock` / `soldout` 事件，把补货卡片推送到 Telegram 频道，售罄时**编辑原消息**而不是补发新通知。

## 功能

- 数据源为 StockPing 公开 API（`merchant=ppf`），不直接抓官网（官网有 Cloudflare 人机验证）
- 只推补货 / 新上架；补货后有 60 秒防抖，复查仍 `in_stock` 才推送
- 售罄只编辑原消息（`in_stock` → `sold_out` 状态与时间），编辑失败只记日志
- 状态持久化在 `STATE_FILE`（`since` 游标、待推送 `pending`、已发消息 `messages`），重启不丢进度
- 卡片：套餐名、地区、CPU/内存/硬盘/网络、线路（去程/回程/计费/限速）、价格、库存状态、时间
- 线路静态信息表 `LINE_INFO`、按套餐限速覆盖表 `PRODUCT_THROTTLE`、静态兜底表 `STATIC_PRODUCT`
- 按钮「查看套餐」的链接可带推广参数（`PPF_AFF_CODE`，默认 `1315`）

## 依赖

- Python 3.8+，仅使用标准库（`urllib`、`json`、`datetime`）
- 一个 Telegram bot 及目标频道/会话

## 快速开始

```bash
# 1. 放脚本
sudo mkdir -p /opt/ppf-stock-watch /var/lib/ppf-stock-watch
sudo cp ppf_watch.py /opt/ppf-stock-watch/
sudo chmod +x /opt/ppf-stock-watch/ppf_watch.py

# 2. 建 unit 并填自己的 bot token / chat id
sudo cp ppf-stock-watch.service.example /etc/systemd/system/ppf-stock-watch.service
sudo vi /etc/systemd/system/ppf-stock-watch.service

# 3. 启动
sudo systemctl daemon-reload
sudo systemctl enable --now ppf-stock-watch
systemctl status ppf-stock-watch
journalctl -u ppf-stock-watch -f
```

## 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `TG_BOT_TOKEN` | （必填） | Telegram bot token |
| `TG_CHAT_ID` | （必填） | 目标频道 / 会话 id |
| `STATE_FILE` | `/var/lib/ppf-stock-watch/state.json` | 状态文件 |
| `STOCKPING_API` | `https://stockping.meowvps.com` | 数据源 API |
| `PPF_MERCHANT` | `ppf` | StockPing merchant |
| `PPF_AFF_CODE` | `1315` | 推广参数 aff 值，留空/改值自动生效 |
| `DEBOUNCE_SECONDS` | `60` | 补货防抖秒数 |
| `HTTPS_PROXY` | 空 | 需要代理时设置，如 `http://127.0.0.1:7890` |

## 自定义

- **线路去程/回程/计费/限速**：`LINE_INFO` 按 `line` 字段取值
- **单个套餐限速**：`PRODUCT_THROTTLE`（优先于线路默认值），例如 `"US.LAX02 PLUS L2": "达量后限速 3 Mbps"`
- **数据源缺 spec/price 的套餐**：`STATIC_PRODUCT` 兜底
- 新增套餐档位时建议先对照官网实页，不要跨档位推断限速

## 目录

- `ppf_watch.py` — 主脚本
- `ppf-stock-watch.service.example` — systemd 单元示例（token 已脱敏，自行替换）

## License

MIT
