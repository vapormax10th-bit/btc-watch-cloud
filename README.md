# btc-watch-cloud

电脑关机时也能提醒的“云端盯盘”。GitHub 每 5 分钟运行一次 `check.py`：

- 数据统一来自 Yahoo Finance 公开行情（GitHub 在美国，连不上币安合约）：BTC-USD、ETH-USD、NVDA、ANT、黄金 GC=F
- 美股只在美股交易时段（含盘前盘后）有新数据；黄金用 COMEX 期货价，比现货略高
- 关键位穿越、1 小时急涨急跌 → Telegram，消息前面标 `[云端]`

关键位在 `config.json` 里改。Telegram 的 token 存在仓库 Secrets（`TG_TOKEN`、`TG_CHAT_ID`），不在代码里。

仅供学习看盘，不构成投资建议。
