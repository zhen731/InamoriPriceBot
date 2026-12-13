# InamoriPriceBot

**All-in-One Telegram Stock & Cryptocurrency Price Monitor Bot**  
**Telegram 股票 & 加密货币全能价格监控机器人**

[English](#english) | [中文](#中文)

---

## English

A lightweight, asynchronous Telegram bot (~40 MiB RAM, built with `python-telegram-bot`, `httpx`, `Pillow`, and SQLite WAL) for real-time monitoring of **US stocks (with Pre/Post-Market), HK stocks, China A-shares, ETFs/Indices**, and **Cryptocurrencies**. Includes HD candlestick K-line charts, compact sortable quote tables, live on-chain Gas monitoring, and a built-in TradingView Webhook receiver.

### Features

- **Multi-Market Real-Time Quotes**
  - **Stocks / ETFs / Indices**: US stocks (automatic **Pre-Market / Post-Market** detection), Hong Kong stocks, and China A-shares (auto-normalized `.SS` / `.SZ` / `.HK` tickers), backed by Yahoo Finance + Tencent Finance dual-source failover.
  - **Cryptocurrencies**: Multi-source failover across Gate.io → Binance.US → Coinbase → CoinGecko → Yahoo Finance.
- **Compact Single-Line Table & 10-Way Sorting**
  - Monospace aligned compact table (45 tickers per screen) with one-tap toggle to detailed cards.
  - Sort across all pages by **Gainers (`%↓`) / Losers (`%↑`) / Volatility Absolute (`|%↓`) / Dollar Change Absolute (`|Δ|↓`) / Dollar Change (`Δ↕`) / Price (`↕`) / Alphabetical (`A–Z`) / Default**, plus **All / Crypto / Stock** filters.
- **HD Dark-Theme Candlestick K-Line Charts (`/k`)**
  - Local Pillow-rendered 1200×760 candlestick charts with MA5 / MA10 / MA20 moving averages, volume bars, high/low callouts, and current-price tags. Switch between `15m / 1h / 1d / 1w` in-place via inline buttons.
- **Live On-Chain Gas Monitor (`/gas`)**
  - Real-time BTC mainnet fees (`mempool.space` precise `sat/vB` + SegWit USD cost), ETH mainnet (`Gwei`, `BaseFee`, transfer & DEX swap USD cost), plus Base, Arbitrum, and BNB Chain Gas.
- **Flexible Price & Percentage Alerts (`/alert`)**
  - Price breakout (`>=`), breakdown (`<=`), auto-inferred direction, and intraday/24h percentage moves (`+5%` / `-4%`), supporting both one-shot (with 1-tap re-arm) and repeating cooldown alerts.
- **Customizable Frequencies (`/freq` & `/checkfreq`)**
  - Independently configure background alert check frequency (down to `10s`), global scheduled report interval, and per-ticker push interval.
- **Built-in TradingView Webhook Receiver (`/tv`)**
  - Embedded async HTTP webhook server with secret token authentication; accepts JSON or plain-text TradingView alerts and forwards them to Telegram with 1-tap K-line buttons.

### Quick Deployment

```bash
git clone https://github.com/zhen731/InamoriPriceBot.git
cd InamoriPriceBot

# Install CJK font (for Chinese ticker names in K-line charts) & python venv
sudo apt-get update && sudo apt-get install -y fonts-wqy-microhei python3-venv

# Create virtualenv and install dependencies
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# Configure @BotFather token and start systemd service
chmod +x setup_token.sh
./setup_token.sh "YOUR_TELEGRAM_BOT_TOKEN"
```

### Commands

| Command | Description |
| :--- | :--- |
| `/start` / `/menu` | Open interactive control panel |
| `/p` | View watchlist quotes (supports `/p top`, `/p low`, `/p abs`, `/p BTC NVDA`) |
| `/k NVDA` / `/k BTC 1h` | Generate HD K-line chart (`15m` / `1h` / `1d` / `1w`) |
| `/gas` | View live BTC / ETH / Base / Arbitrum / BSC Gas fees |
| `/tv` | View your TradingView Webhook URL, JSON template & test button |
| `/add BTC AAPL 0700 688795` | Auto-detect and batch-add stocks or crypto (also `/addstock`, `/addcrypto`) |
| `/alert BTC >= 100000` | Create price or `%` alert (append `repeat` for recurring alerts) |
| `/freq 5m` / `/freq BTC 1m` | Set global or per-ticker scheduled report interval (`/freq off` to disable) |
| `/checkfreq 15s` | Set background alert check interval (minimum `10s`) |

---

## 中文

轻量级异步 Telegram 价格监控与预警机器人（常驻内存约 40 MiB，基于 `python-telegram-bot` + `httpx` + `Pillow` + SQLite WAL），支持 **美股（含盘前/盘后）、港股、A股、ETF/指数** 与 **全品类加密货币**，内置高清 K 线图、多维排序紧凑行情表、链上实时 Gas 监控与 TradingView Webhook 接入。

### 核心特性

- **全市场多源行情**
  - **股票 / ETF / 指数**：支持美股（自动识别 **盘前 / 盘后** 价格与涨跌幅）、港股、A 股（自动补全 `.SS`/`.SZ`/`.HK` 并展示中文名称），采用 Yahoo Finance + 腾讯财经双源容灾。
  - **加密货币**：Gate.io → Binance.US → Coinbase → CoinGecko → Yahoo 多级容灾。
- **紧凑单行表格 & 10 维实时排序**
  - 默认紧凑单行表（一屏 45 只标的，中英文等宽对齐，一键切换详细卡片）。
  - 支持按 **涨幅↓ / 跌幅↑ / `|幅度|%` 绝对值异动榜 / `|涨跌额|` 绝对值 / 涨跌额↕ / 价格↕ / 字母 A-Z / 默认分组** 跨页全量排序，并支持 **全部 / 🪙加密 / 📈股票** 一键筛选。
- **高清暗黑系 K 线图卡片（`/k`）**
  - 使用 Pillow 本地毫秒级绘制 1200×760 蜡烛图（含 MA5/MA10/MA20 均线、成交量、高低点标注、现价虚线标签），支持在原图上原地切换 `15m / 1h / 日K / 周K`。
- **实时链上 Gas 费监控（`/gas`）**
  - 实时展示 BTC 主网（`mempool.space` 精确 `sat/vB` 与转账美元成本）、ETH 主网（`Gwei` / `BaseFee` / 转账与 Swap 美元成本）以及 Base / Arbitrum / BNB Chain 实时 Gas。
- **灵活价格与涨跌幅预警（`/alert`）**
  - 支持价格突破 (`>=`)、跌破 (`<=`)、省略符号自动推断、日内涨跌幅 (`+5%` / `-4%`)，支持单次触发（一键重开）与循环冷却提醒。
- **自定义双层频率（`/freq` & `/checkfreq`）**
  - 自由设置后台预警检测频率（最低 `10s`）、全局定时汇总播报频率与单标的独立播报频率。
- **TradingView Webhook 专属接入（`/tv`）**
  - 内置轻量异步 HTTP Webhook 接收端与密钥鉴权，支持 JSON 模板或纯文本警报秒推至 Telegram，并附带一键看 K 线按钮。

### 快速部署

```bash
git clone https://github.com/zhen731/InamoriPriceBot.git
cd InamoriPriceBot

# 安装中文字体（用于高清 K 线图中文名称渲染）
sudo apt-get update && sudo apt-get install -y fonts-wqy-microhei python3-venv

# 创建虚拟环境并安装依赖
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 填入 @BotFather 获取的 Token 并启动 systemd 服务
chmod +x setup_token.sh
./setup_token.sh "你的_TELEGRAM_BOT_TOKEN"
```

### 常用指令

| 指令 | 说明 |
| :--- | :--- |
| `/start` / `/menu` | 打开全中文交互式主菜单面板 |
| `/p` | 查看自选实时行情表（支持 `/p top`、`/p low`、`/p abs`、`/p BTC NVDA`） |
| `/k NVDA` / `/k BTC 1h` | 生成高清 K 线图（支持 `15m` / `1h` / `1d` / `1w`） |
| `/gas` | 查看 BTC / ETH / Base / Arbitrum / BSC 实时链上 Gas 费 |
| `/tv` | 查看专属 TradingView Webhook 接入地址与测试按钮 |
| `/add BTC AAPL 0700 688795` | 自动识别并批量添加标的（也可用 `/addstock`、`/addcrypto`） |
| `/alert BTC >= 100000` | 设置价格/涨跌幅预警（末尾加 `repeat` 开启循环提醒） |
| `/freq 5m` / `/freq BTC 1m` | 设置全局或单标的定时播报频率（`/freq off` 关闭） |
| `/checkfreq 15s` | 设置后台预警检测频率（最低 10 秒） |
