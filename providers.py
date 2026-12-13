from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from typing import Optional
import httpx

USER_AGENT = "Mozilla/5.0"

KNOWN_CRYPTOS = {
    "BTC": ("bitcoin", "Bitcoin"),
    "ETH": ("ethereum", "Ethereum"),
    "SOL": ("solana", "Solana"),
    "BNB": ("binancecoin", "BNB"),
    "XRP": ("ripple", "XRP"),
    "DOGE": ("dogecoin", "Dogecoin"),
    "ADA": ("cardano", "Cardano"),
    "TRX": ("tron", "TRON"),
    "TON": ("the-open-network", "Toncoin"),
    "AVAX": ("avalanche-2", "Avalanche"),
    "SHIB": ("shiba-inu", "Shiba Inu"),
    "DOT": ("polkadot", "Polkadot"),
    "LINK": ("chainlink", "Chainlink"),
    "SUI": ("sui", "Sui"),
    "PEPE": ("pepe", "Pepe"),
    "NEAR": ("near", "NEAR Protocol"),
    "LTC": ("litecoin", "Litecoin"),
    "BCH": ("bitcoin-cash", "Bitcoin Cash"),
    "UNI": ("uniswap", "Uniswap"),
    "APT": ("aptos", "Aptos"),
    "ARB": ("arbitrum", "Arbitrum"),
    "OP": ("optimism", "Optimism"),
    "AAVE": ("aave", "Aave"),
    "WIF": ("dogwifcoin", "dogwifhat"),
    "BONK": ("bonk", "Bonk"),
    "FIL": ("filecoin", "Filecoin"),
    "ATOM": ("cosmos", "Cosmos"),
    "ETC": ("ethereum-classic", "Ethereum Classic"),
    "ICP": ("internet-computer", "Internet Computer"),
    "RENDER": ("render-token", "Render"),
    "FET": ("fetch-ai", "Artificial Superintelligence Alliance"),
    "INJ": ("injective-protocol", "Injective"),
    "SEI": ("sei-network", "Sei"),
    "TIA": ("celestia", "Celestia"),
    "HYPE": ("hyperliquid", "Hyperliquid"),
    "OKB": ("okb", "OKB (X Layer)"),
    "MNT": ("mantle", "Mantle"),
    "CRO": ("crypto-com-chain", "Cronos"),
    "GT": ("gatetoken", "GateToken"),
    "BERA": ("berachain-bera", "Berachain"),
    "MON": ("monad", "Monad"),
    "XLM": ("stellar", "Stellar"),
    "HBAR": ("hedera-hashgraph", "Hedera"),
    "POL": ("polygon-ecosystem-token", "POL (ex-MATIC)"),
    "MATIC": ("matic-network", "Polygon"),
}


@dataclass
class Quote:
    symbol: str
    asset_type: str  # "stock" or "crypto"
    name: str
    price: float
    currency: str
    change_pct: Optional[float] = None
    change_abs: Optional[float] = None
    high: Optional[float] = None
    low: Optional[float] = None
    ext_label: Optional[str] = None  # "盘前" or "盘后"
    ext_price: Optional[float] = None
    ext_change_pct: Optional[float] = None
    source: str = ""
    fetched_at: float = 0.0


@dataclass
class RawCandle:
    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass
class ChainGasInfo:
    btc_fastest: Optional[float] = None
    btc_half_hour: Optional[float] = None
    btc_hour: Optional[float] = None
    btc_min: Optional[float] = None
    btc_tx_usd: Optional[float] = None
    eth_gwei: Optional[float] = None
    eth_base_gwei: Optional[float] = None
    eth_send_usd: Optional[float] = None
    eth_swap_usd: Optional[float] = None
    bsc_gwei: Optional[float] = None
    base_gwei: Optional[float] = None
    arb_gwei: Optional[float] = None
    fetched_at: float = 0.0


def compute_change_abs(
    price: float,
    change_pct: Optional[float],
    prev_close: Optional[float] = None,
) -> Optional[float]:
    if prev_close is not None and prev_close > 0:
        return price - prev_close
    if change_pct is not None and (100.0 + change_pct) > 0:
        prev = price / (1.0 + change_pct / 100.0)
        return price - prev
    return None


def format_signed_delta(delta: float, currency: str = "USD") -> str:
    sign = "+" if delta >= 0 else "-"
    return f"{sign}{format_price(abs(delta), currency)}"


def format_price(price: float, currency: str = "USD") -> str:
    prefix = {
        "USD": "$",
        "USDT": "$",
        "HKD": "HK$",
        "CNY": "¥",
        "EUR": "€",
        "GBP": "£",
        "JPY": "¥",
    }.get(currency.upper(), f"{currency} ")

    abs_p = abs(price)
    if abs_p == 0:
        num = "0.00"
    elif abs_p >= 1000:
        num = f"{price:,.2f}"
    elif abs_p >= 1:
        num = f"{price:,.4f}".rstrip("0").rstrip(".")
        if "." not in num:
            num += ".00"
        elif len(num.split(".")[1]) == 1:
            num += "0"
    elif abs_p >= 0.01:
        num = f"{price:.5f}".rstrip("0").rstrip(".")
    else:
        num = f"{price:.8f}".rstrip("0").rstrip(".")
    return f"{prefix}{num}"


def normalize_stock_symbol(raw: str) -> str:
    s = raw.strip().upper()
    # Prefixed Chinese / HK formats: sh600519, sz000001, hk00700
    m_cn = re.match(r"^(SH|SS)(\d{6})$", s)
    if m_cn:
        return f"{m_cn.group(2)}.SS"
    m_sz = re.match(r"^SZ(\d{6})$", s)
    if m_sz:
        return f"{m_sz.group(1)}.SZ"
    m_bj = re.match(r"^BJ(\d{6})$", s)
    if m_bj:
        return f"{m_bj.group(1)}.BJ"
    m_hk = re.match(r"^HK(\d{1,5})$", s)
    if m_hk:
        code = m_hk.group(1).lstrip("0") or "0"
        return f"{int(code):04d}.HK"

    # Explicit .HK normalization (e.g. 700.HK or 00700.HK -> 0700.HK, unless 5-digit warrant/ETF like 82800.HK)
    m_hk_dot = re.match(r"^(\d{1,5})\.HK$", s)
    if m_hk_dot:
        digits = m_hk_dot.group(1)
        if len(digits) == 5 and not digits.startswith("0"):
            return f"{digits}.HK"
        return f"{int(digits):04d}.HK"

    # Pure 6-digit A-share codes
    if re.match(r"^\d{6}$", s):
        if s.startswith(("6", "5", "9")):
            return f"{s}.SS"
        if s.startswith(("0", "1", "2", "3")):
            return f"{s}.SZ"
        if s.startswith(("4", "8")):
            return f"{s}.BJ"

    # Pure 4-5 digit HK stock code (e.g. 0700 or 00700 or 9988)
    if re.match(r"^\d{4,5}$", s):
        if len(s) == 5 and not s.startswith("0"):
            return f"{s}.HK"
        return f"{int(s):04d}.HK"

    # Replace '.' with '-' only for US class shares like BRK.B -> BRK-B when suffix isn't an exchange
    if "." in s:
        base, suffix = s.rsplit(".", 1)
        known_exchanges = {
            "SS", "SZ", "HK", "BJ", "TW", "TWO", "T", "L", "TO", "V",
            "AX", "DE", "PA", "AS", "MI", "SW", "KS", "KQ", "SI", "NS", "BO",
        }
        if len(suffix) == 1 and suffix.isalpha() and suffix not in known_exchanges:
            return f"{base}-{suffix}"

    return s


def normalize_crypto_symbol(raw: str) -> str:
    s = raw.strip().upper()
    for sep in ("/", "-", "_"):
        if sep in s:
            left, right = s.split(sep, 1)
            if right in ("USDT", "USD", "USDC", "FDUSD", "PERP"):
                return left
    for quote in ("USDT", "USDC", "FDUSD"):
        if s.endswith(quote) and len(s) > len(quote):
            return s[: -len(quote)]
    if s.endswith("USD") and len(s) > 4 and s[:-3] in KNOWN_CRYPTOS:
        return s[:-3]
    return s


def guess_asset_type(raw: str) -> tuple[str, str]:
    s = raw.strip().upper()
    # Explicit pair indicators for crypto
    if any(s.endswith(suf) for suf in ("USDT", "/USDT", "-USDT", "_USDT", "/USD", "-USD")):
        return "crypto", normalize_crypto_symbol(s)
    # Explicit stock indicators
    if (
        re.match(r"^(SH|SS|SZ|BJ|HK)?\d{4,6}$", s)
        or re.search(r"\.(SS|SZ|HK|BJ|TW|T|L|TO|DE|AX)$", s)
        or s.startswith("^")
        or "=" in s
    ):
        return "stock", normalize_stock_symbol(s)
    if s in KNOWN_CRYPTOS:
        return "crypto", s
    return "auto", s


class MarketDataEngine:
    def __init__(self, proxy: Optional[str] = None, cache_ttl: float = 20.0) -> None:
        self._proxy = proxy
        self._cache_ttl = cache_ttl
        self._cache: dict[tuple[str, str], Quote] = {}
        self._client: Optional[httpx.AsyncClient] = None
        self._sem = asyncio.Semaphore(20)

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(8.0, connect=5.0),
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                proxy=self._proxy,
                follow_redirects=True,
            )
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    async def resolve_and_fetch(
        self, raw_symbol: str, asset_type: Optional[str] = None, use_cache: bool = False
    ) -> Optional[Quote]:
        """Resolve user input into canonical (asset_type, symbol) and return live Quote."""
        if asset_type in ("stock", "crypto"):
            if asset_type == "stock":
                norm = normalize_stock_symbol(raw_symbol)
                return await self.get_quote(norm, "stock", use_cache=use_cache)
            norm = normalize_crypto_symbol(raw_symbol)
            return await self.get_quote(norm, "crypto", use_cache=use_cache)

        guessed_type, norm = guess_asset_type(raw_symbol)
        if guessed_type == "crypto":
            q = await self.get_quote(norm, "crypto", use_cache=use_cache)
            if q:
                return q
            return await self.get_quote(normalize_stock_symbol(raw_symbol), "stock", use_cache=use_cache)

        if guessed_type == "stock":
            return await self.get_quote(norm, "stock", use_cache=use_cache)

        # "auto": try stock first, then crypto
        q_stock = await self.get_quote(normalize_stock_symbol(norm), "stock", use_cache=use_cache)
        if q_stock:
            return q_stock
        return await self.get_quote(normalize_crypto_symbol(norm), "crypto", use_cache=use_cache)

    async def get_quote(
        self, symbol: str, asset_type: str, use_cache: bool = True
    ) -> Optional[Quote]:
        key = (asset_type, symbol.upper())
        now = time.time()
        if use_cache and key in self._cache:
            cached = self._cache[key]
            if now - cached.fetched_at <= self._cache_ttl:
                return cached

        async with self._sem:
            if asset_type == "crypto":
                quote = await self._fetch_crypto(symbol.upper())
            else:
                quote = await self._fetch_stock(symbol.upper())

        if quote is not None:
            self._cache[key] = quote
        return quote

    async def fetch_batch(
        self, items: list[tuple[str, str]], use_cache: bool = True
    ) -> dict[tuple[str, str], Optional[Quote]]:
        """Fetch quotes concurrently for unique (asset_type, symbol) pairs."""
        unique = list(dict.fromkeys((atype, sym.upper()) for atype, sym in items))
        tasks = [self.get_quote(sym, atype, use_cache=use_cache) for atype, sym in unique]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        out: dict[tuple[str, str], Optional[Quote]] = {}
        for pair, res in zip(unique, results):
            out[pair] = None if isinstance(res, Exception) else res
        return out

    async def _fetch_stock(self, symbol: str) -> Optional[Quote]:
        # For CN/HK stocks, try Tencent Finance first (fast, zero rate-limit, native Chinese names)
        if symbol.endswith((".SS", ".SZ", ".BJ", ".HK")):
            q_tx = await self._fetch_stock_tencent(symbol)
            if q_tx:
                return q_tx

        q_yf = await self._fetch_stock_yahoo(symbol)
        if q_yf:
            return q_yf

        # Fallback to Tencent Finance for US stocks (e.g. AAPL, NVDA, BRK.B)
        if not symbol.endswith((".SS", ".SZ", ".BJ", ".HK")):
            q_tx = await self._fetch_stock_tencent(symbol)
            if q_tx:
                return q_tx

        return None

    async def _fetch_stock_tencent(self, symbol: str) -> Optional[Quote]:
        s = symbol.upper()
        currency = "USD"
        if s.endswith(".SS"):
            tx_code = f"sh{s[:-3]}"
            currency = "CNY"
        elif s.endswith(".SZ"):
            tx_code = f"sz{s[:-3]}"
            currency = "CNY"
        elif s.endswith(".BJ"):
            tx_code = f"bj{s[:-3]}"
            currency = "CNY"
        elif s.endswith(".HK"):
            digits = s[:-3]
            tx_code = f"hk{int(digits):05d}" if digits.isdigit() else f"hk{digits}"
            currency = "HKD"
        elif re.match(r"^[A-Z]{1,6}(-[A-Z])?$", s):
            tx_code = f"us{s.replace('-', '.')}"
            currency = "USD"
        else:
            return None

        client = await self._get_client()
        try:
            resp = await client.get(f"https://qt.gtimg.cn/q={tx_code}")
            if resp.status_code != 200:
                return None
            text = resp.content.decode("gbk", errors="ignore").strip()
            if '="' not in text:
                return None
            payload = text.split('="', 1)[1].split('"', 1)[0]
            parts = payload.split("~")
            if len(parts) < 35 or not parts[3]:
                return None
            price_f = float(parts[3])
            if price_f <= 0:
                return None
            name = parts[1].strip() or s
            prev_f = float(parts[4]) if parts[4] else None
            chg_abs = float(parts[31]) if len(parts) > 31 and parts[31] else None
            chg_pct = float(parts[32]) if parts[32] else None
            if chg_pct is None and prev_f and prev_f > 0:
                chg_pct = (price_f - prev_f) / prev_f * 100.0
            if chg_abs is None:
                chg_abs = compute_change_abs(price_f, chg_pct, prev_f)
            high = float(parts[33]) if parts[33] else None
            low = float(parts[34]) if parts[34] else None
            return Quote(
                symbol=s,
                asset_type="stock",
                name=name,
                price=price_f,
                currency=currency,
                change_pct=chg_pct,
                change_abs=chg_abs,
                high=high,
                low=low,
                source="Tencent Finance",
                fetched_at=time.time(),
            )
        except Exception:
            return None

    async def _fetch_stock_yahoo(self, symbol: str) -> Optional[Quote]:
        client = await self._get_client()
        hosts = ["query1.finance.yahoo.com", "query2.finance.yahoo.com"]
        for host in hosts:
            url = f"https://{host}/v8/finance/chart/{symbol}"
            try:
                resp = await client.get(
                    url,
                    params={"interval": "5m", "range": "1d", "includePrePost": "true"},
                )
                if resp.status_code != 200:
                    continue
                data = resp.json()
                results = (data.get("chart") or {}).get("result")
                if not results:
                    continue
                res0 = results[0]
                meta = res0.get("meta") or {}
                price = meta.get("regularMarketPrice")
                if price is None:
                    continue
                price_f = float(price)
                prev = meta.get("chartPreviousClose") or meta.get("previousClose")
                prev_f = float(prev) if prev else None
                chg_pct = meta.get("regularMarketChangePercent")
                if chg_pct is None and prev_f and prev_f > 0:
                    chg_pct = (price_f - prev_f) / prev_f * 100.0
                elif chg_pct is not None:
                    chg_pct = float(chg_pct)
                chg_abs = compute_change_abs(price_f, chg_pct, prev_f)

                # Detect US Pre-Market / Post-Market tick from currentTradingPeriod
                ext_label: Optional[str] = None
                ext_price: Optional[float] = None
                ext_chg_pct: Optional[float] = None
                if meta.get("hasPrePostMarketData"):
                    ctp = meta.get("currentTradingPeriod") or {}
                    ts_arr = res0.get("timestamp") or []
                    q_arr = ((res0.get("indicators") or {}).get("quote") or [{}])[0]
                    cl_arr = q_arr.get("close") or []
                    last_ts, last_c = None, None
                    for t_v, c_v in zip(reversed(ts_arr), reversed(cl_arr)):
                        if c_v is not None and t_v is not None:
                            last_ts, last_c = int(t_v), float(c_v)
                            break
                    if last_ts is not None and last_c is not None and price_f > 0:
                        post_p = ctp.get("post") or {}
                        pre_p = ctp.get("pre") or {}
                        reg_p = ctp.get("regular") or {}
                        if post_p.get("start") and last_ts >= int(post_p["start"]):
                            ext_label = "盘后"
                            ext_price = last_c
                            ext_chg_pct = (last_c - price_f) / price_f * 100.0
                        elif (
                            pre_p.get("start")
                            and reg_p.get("start")
                            and int(pre_p["start"]) <= last_ts < int(reg_p["start"])
                        ):
                            ext_label = "盘前"
                            ext_price = last_c
                            ext_chg_pct = (last_c - price_f) / price_f * 100.0

                name = (
                    meta.get("shortName")
                    or meta.get("longName")
                    or meta.get("symbol")
                    or symbol
                )
                high = meta.get("regularMarketDayHigh")
                low = meta.get("regularMarketDayLow")
                currency = meta.get("currency") or "USD"

                return Quote(
                    symbol=meta.get("symbol") or symbol,
                    asset_type="stock",
                    name=str(name),
                    price=price_f,
                    currency=str(currency),
                    change_pct=chg_pct,
                    change_abs=chg_abs,
                    high=float(high) if high is not None else None,
                    low=float(low) if low is not None else None,
                    ext_label=ext_label,
                    ext_price=ext_price,
                    ext_change_pct=ext_chg_pct,
                    source="Yahoo Finance",
                    fetched_at=time.time(),
                )
            except Exception:
                continue
        return None

    async def _fetch_crypto(self, symbol: str) -> Optional[Quote]:
        base = normalize_crypto_symbol(symbol)
        display_name = "Sonic" if base == "S" else KNOWN_CRYPTOS.get(base, (None, base))[1]
        client = await self._get_client()

        # 1. Gate.io Spot API (fast, rich 24h stats, thousands of coins, no US IP block)
        try:
            resp = await client.get(
                "https://api.gateio.ws/api/v4/spot/tickers",
                params={"currency_pair": f"{base}_USDT"},
            )
            if resp.status_code == 200:
                arr = resp.json()
                if isinstance(arr, list) and arr:
                    item = arr[0]
                    last = item.get("last")
                    if last is not None:
                        price_f = float(last)
                        chg = item.get("change_percentage")
                        chg_f = float(chg) if chg not in (None, "") else None
                        high = item.get("high_24h")
                        low = item.get("low_24h")
                        return Quote(
                            symbol=base,
                            asset_type="crypto",
                            name=display_name,
                            price=price_f,
                            currency="USDT",
                            change_pct=chg_f,
                            change_abs=compute_change_abs(price_f, chg_f),
                            high=float(high) if high not in (None, "") else None,
                            low=float(low) if low not in (None, "") else None,
                            source="Gate.io",
                            fetched_at=time.time(),
                        )
        except Exception:
            pass

        # 2. Binance.US 24hr Ticker API
        try:
            resp = await client.get(
                "https://api.binance.us/api/v3/ticker/24hr",
                params={"symbol": f"{base}USDT"},
            )
            if resp.status_code == 200:
                item = resp.json()
                last = item.get("lastPrice")
                if last is not None and float(last) > 0:
                    price_f = float(last)
                    chg = item.get("priceChangePercent")
                    chg_f = float(chg) if chg is not None else None
                    chg_abs = float(item["priceChange"]) if item.get("priceChange") is not None else compute_change_abs(price_f, chg_f)
                    high = item.get("highPrice")
                    low = item.get("lowPrice")
                    return Quote(
                        symbol=base,
                        asset_type="crypto",
                        name=display_name,
                        price=price_f,
                        currency="USDT",
                        change_pct=chg_f,
                        change_abs=chg_abs,
                        high=float(high) if high is not None else None,
                        low=float(low) if low is not None else None,
                        source="Binance.US",
                        fetched_at=time.time(),
                    )
        except Exception:
            pass

        # 3. Coinbase Exchange Stats API
        try:
            resp = await client.get(f"https://api.exchange.coinbase.com/products/{base}-USD/stats")
            if resp.status_code == 200:
                item = resp.json()
                last = item.get("last")
                if last is not None:
                    last_f = float(last)
                    open_p = float(item["open"]) if item.get("open") else None
                    chg = ((last_f - open_p) / open_p * 100.0) if (open_p and open_p > 0) else None
                    return Quote(
                        symbol=base,
                        asset_type="crypto",
                        name=display_name,
                        price=last_f,
                        currency="USD",
                        change_pct=chg,
                        change_abs=compute_change_abs(last_f, chg, open_p),
                        high=float(item["high"]) if item.get("high") else None,
                        low=float(item["low"]) if item.get("low") else None,
                        source="Coinbase",
                        fetched_at=time.time(),
                    )
        except Exception:
            pass

        # 4. CoinGecko fallback (known ID or search)
        try:
            cg_id = KNOWN_CRYPTOS.get(base, (None, None))[0]
            cg_name = display_name
            if not cg_id:
                s_resp = await client.get(
                    "https://api.coingecko.com/api/v3/search", params={"query": base}
                )
                if s_resp.status_code == 200:
                    coins = s_resp.json().get("coins") or []
                    for c in coins:
                        if str(c.get("symbol", "")).upper() == base:
                            cg_id = c.get("id")
                            cg_name = c.get("name") or base
                            break
            if cg_id:
                p_resp = await client.get(
                    "https://api.coingecko.com/api/v3/simple/price",
                    params={
                        "ids": cg_id,
                        "vs_currencies": "usd",
                        "include_24hr_change": "true",
                    },
                )
                if p_resp.status_code == 200:
                    entry = p_resp.json().get(cg_id)
                    if entry and entry.get("usd") is not None:
                        price_f = float(entry["usd"])
                        chg = entry.get("usd_24h_change")
                        chg_f = float(chg) if chg is not None else None
                        return Quote(
                            symbol=base,
                            asset_type="crypto",
                            name=str(cg_name),
                            price=price_f,
                            currency="USD",
                            change_pct=chg_f,
                            change_abs=compute_change_abs(price_f, chg_f),
                            source="CoinGecko",
                            fetched_at=time.time(),
                        )
        except Exception:
            pass

        # 5. Yahoo Finance CRYPTO-USD fallback
        q_yf = await self._fetch_stock(f"{base}-USD")
        if q_yf:
            q_yf.symbol = base
            q_yf.asset_type = "crypto"
            return q_yf

        return None

    # === OHLCV Candlestick Fetching (Stocks & Crypto) ===

    async def fetch_candles(
        self, symbol: str, asset_type: str, interval: str = "1d"
    ) -> list[RawCandle]:
        """
        interval in ('15m', '1h', '1d', '1wk')
        """
        if asset_type == "crypto":
            return await self._fetch_crypto_candles(symbol.upper(), interval)
        return await self._fetch_stock_candles(symbol.upper(), interval)

    async def _fetch_stock_candles(self, symbol: str, interval: str) -> list[RawCandle]:
        yf_map = {
            "15m": ("5m", "1d"),
            "1h": ("60m", "1mo"),
            "1d": ("1d", "6mo"),
            "1wk": ("1wk", "2y"),
        }
        yf_int, yf_rng = yf_map.get(interval, ("1d", "6mo"))
        client = await self._get_client()
        for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
            try:
                resp = await client.get(
                    f"https://{host}/v8/finance/chart/{symbol}",
                    params={"interval": yf_int, "range": yf_rng, "includePrePost": "false"},
                )
                if resp.status_code != 200:
                    continue
                results = (resp.json().get("chart") or {}).get("result")
                if not results:
                    continue
                res0 = results[0]
                ts_list = res0.get("timestamp") or []
                q0 = ((res0.get("indicators") or {}).get("quote") or [{}])[0]
                opens = q0.get("open") or []
                highs = q0.get("high") or []
                lows = q0.get("low") or []
                closes = q0.get("close") or []
                vols = q0.get("volume") or []
                candles: list[RawCandle] = []
                for i, ts in enumerate(ts_list):
                    o = opens[i] if i < len(opens) else None
                    h = highs[i] if i < len(highs) else None
                    l = lows[i] if i < len(lows) else None
                    c = closes[i] if i < len(closes) else None
                    v = vols[i] if (i < len(vols) and vols[i] is not None) else 0
                    if None in (ts, o, h, l, c):
                        continue
                    candles.append(
                        RawCandle(
                            ts=int(ts),
                            open=float(o),
                            high=float(h),
                            low=float(l),
                            close=float(c),
                            volume=float(v),
                        )
                    )
                if candles:
                    return candles[-80:]
            except Exception:
                continue
        return []

    async def _fetch_crypto_candles(self, symbol: str, interval: str) -> list[RawCandle]:
        base = normalize_crypto_symbol(symbol)
        gate_int = {"15m": "15m", "1h": "1h", "1d": "1d", "1wk": "7d"}.get(interval, "1d")
        client = await self._get_client()

        # 1. Gate.io candlesticks: [ts, quote_vol, close, high, low, open, base_vol, closed]
        try:
            resp = await client.get(
                "https://api.gateio.ws/api/v4/spot/candlesticks",
                params={"currency_pair": f"{base}_USDT", "interval": gate_int, "limit": "80"},
            )
            if resp.status_code == 200:
                arr = resp.json()
                if isinstance(arr, list) and arr:
                    out: list[RawCandle] = []
                    for row in arr:
                        if len(row) >= 7:
                            out.append(
                                RawCandle(
                                    ts=int(row[0]),
                                    open=float(row[5]),
                                    high=float(row[3]),
                                    low=float(row[4]),
                                    close=float(row[2]),
                                    volume=float(row[6]),
                                )
                            )
                    if out:
                        return out[-80:]
        except Exception:
            pass

        # 2. Coinbase fallback: [time, low, high, open, close, volume] descending
        cb_gran = {"15m": 900, "1h": 3600, "1d": 86400, "1wk": 86400}.get(interval, 86400)
        try:
            resp = await client.get(
                f"https://api.exchange.coinbase.com/products/{base}-USD/candles",
                params={"granularity": str(cb_gran)},
            )
            if resp.status_code == 200:
                arr = resp.json()
                if isinstance(arr, list) and arr:
                    out = [
                        RawCandle(
                            ts=int(r[0]),
                            open=float(r[3]),
                            high=float(r[2]),
                            low=float(r[1]),
                            close=float(r[4]),
                            volume=float(r[5]),
                        )
                        for r in reversed(arr)
                        if len(r) >= 6
                    ]
                    if out:
                        return out[-80:]
        except Exception:
            pass

        # 3. Yahoo CRYPTO-USD fallback
        return await self._fetch_stock_candles(f"{base}-USD", interval)

    # === Real-Time On-Chain Gas Monitor (BTC sat/vB & ETH/L2/BSC Gwei) ===

    async def fetch_onchain_gas(self) -> ChainGasInfo:
        client = await self._get_client()
        info = ChainGasInfo(fetched_at=time.time())

        async def _get_btc_fees() -> None:
            for ep in (
                "https://mempool.space/api/v1/fees/precise",
                "https://mempool.space/api/v1/fees/recommended",
            ):
                try:
                    r = await client.get(ep)
                    if r.status_code == 200:
                        d = r.json()
                        info.btc_fastest = float(d.get("fastestFee", 0))
                        info.btc_half_hour = float(d.get("halfHourFee", 0))
                        info.btc_hour = float(d.get("hourFee", 0))
                        info.btc_min = float(d.get("minimumFee", 0))
                        break
                except Exception:
                    continue

        async def _rpc_gwei(url: str) -> Optional[float]:
            try:
                r = await client.post(
                    url,
                    json={"jsonrpc": "2.0", "method": "eth_gasPrice", "params": [], "id": 1},
                )
                if r.status_code == 200:
                    hex_v = r.json().get("result")
                    if hex_v:
                        return int(hex_v, 16) / 1e9
            except Exception:
                pass
            return None

        async def _get_eth_fees() -> None:
            for rpc in ("https://ethereum-rpc.publicnode.com", "https://eth.llamarpc.com"):
                gwei = await _rpc_gwei(rpc)
                if gwei is not None:
                    info.eth_gwei = gwei
                    try:
                        rb = await client.post(
                            rpc,
                            json={
                                "jsonrpc": "2.0",
                                "method": "eth_getBlockByNumber",
                                "params": ["latest", False],
                                "id": 2,
                            },
                        )
                        if rb.status_code == 200:
                            bf_hex = (rb.json().get("result") or {}).get("baseFeePerGas")
                            if bf_hex:
                                info.eth_base_gwei = int(bf_hex, 16) / 1e9
                    except Exception:
                        pass
                    break

        async def _get_other_evm() -> None:
            bsc, base, arb = await asyncio.gather(
                _rpc_gwei("https://bsc-rpc.publicnode.com"),
                _rpc_gwei("https://base-rpc.publicnode.com"),
                _rpc_gwei("https://arbitrum-one-rpc.publicnode.com"),
            )
            info.bsc_gwei = bsc
            info.base_gwei = base
            info.arb_gwei = arb

        btc_q_task = self.get_quote("BTC", "crypto", use_cache=True)
        eth_q_task = self.get_quote("ETH", "crypto", use_cache=True)
        _, _, _, btc_q, eth_q = await asyncio.gather(
            _get_btc_fees(),
            _get_eth_fees(),
            _get_other_evm(),
            btc_q_task,
            eth_q_task,
        )

        if info.btc_fastest is not None and btc_q and btc_q.price > 0:
            # Native SegWit P2WPKH ~140 vBytes; 1 BTC = 1e8 sats
            info.btc_tx_usd = (info.btc_fastest * 140.0 / 1e8) * btc_q.price

        if info.eth_gwei is not None and eth_q and eth_q.price > 0:
            info.eth_send_usd = (info.eth_gwei * 21_000.0 / 1e9) * eth_q.price
            info.eth_swap_usd = (info.eth_gwei * 130_000.0 / 1e9) * eth_q.price

        return info
