import io
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from email.utils import parsedate_to_datetime

import numpy as np
import pandas as pd
import requests
import streamlit as st
import yfinance as yf
from streamlit_autorefresh import st_autorefresh

# timeframe -> (yfinance interval, period, resample rule or None)
TIMEFRAMES = {
    "3m": ("1m", "5d", "3min"),   # yfinance has no 3m, so build it from 1m
    "5m": ("5m", "5d", None),
    "15m": ("15m", "10d", None),
}


def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    c, h, l, v = df["Close"], df["High"], df["Low"], df["Volume"]

    df["ma20"] = c.rolling(20).mean()
    df["ma50"] = c.rolling(50).mean()
    df["ema9"] = c.ewm(span=9, adjust=False).mean()

    tp = (h + l + c) / 3
    day = df.index.date
    df["vwap"] = (tp * v).groupby(day).cumsum() / v.groupby(day).cumsum()

    d = c.diff()
    gain = d.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-d.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    df["rsi"] = 100 - 100 / (1 + gain / loss.replace(0, np.nan))

    up, dn = h.diff(), -l.diff()
    plus_dm = np.where((up > dn) & (up > 0), up, 0.0)
    minus_dm = np.where((dn > up) & (dn > 0), dn, 0.0)
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / 14, adjust=False).mean()
    df["atr"] = atr
    df["atr_pct"] = (atr / c) * 100
    df["pdi"] = 100 * pd.Series(plus_dm, index=df.index).ewm(alpha=1 / 14, adjust=False).mean() / atr
    df["mdi"] = 100 * pd.Series(minus_dm, index=df.index).ewm(alpha=1 / 14, adjust=False).mean() / atr
    dx = 100 * (df["pdi"] - df["mdi"]).abs() / (df["pdi"] + df["mdi"])
    df["adx"] = dx.ewm(alpha=1 / 14, adjust=False).mean()

    sd = c.rolling(20).std()
    df["bbw"] = 4 * sd / df["ma20"]
    df["vol_avg"] = v.rolling(20).mean()
    df["prev_high20"] = h.shift(1).rolling(20).max()
    return df


def buy_signals(df: pd.DataFrame, atr_min_pct: float, volume_multiplier: float) -> dict:
    """BUY side only. Checks the last COMPLETED candle (the forming one is dropped).
    Returns conditions of BOTH strategies (reversal + momentum)."""
    df = df.iloc[:-1]
    df = add_indicators(df)
    if len(df) < 120:
        return {}
    now, prev = df.iloc[-1], df.iloc[-2]
    thresh = df["bbw"].iloc[-100:].quantile(0.20)
    squeeze = bool((df["bbw"].iloc[-12:] <= thresh).any())
    conds = {
        # --- original reversal / squeeze breakout ---
        "ma20_below_ma50": now.ma20 < now.ma50,
        "cross_above_ma20": prev.Close <= prev.ma20 and now.Close > now.ma20,
        "above_ema9": now.Close > now.ema9,
        "ema9_above_ma20": now.ema9 > now.ma20,
        "squeeze_recent": squeeze,
        # --- momentum ---
        "ema_stack": now.ema9 > now.ma20 > now.ma50,
        "rsi_above_60": now.rsi > 60 and now.rsi > prev.rsi,
        "breakout_20": now.Close > now.prev_high20,
        # --- common to both ---
        "above_vwap": now.Close > now.vwap,
        "ema9_rising": now.ema9 > prev.ema9,
        "adx_rising_above_20": now.adx > 20 and now.adx > prev.adx,
        "pdi_above_mdi": now.pdi > now.mdi,
        "volume_spike": now.Volume > volume_multiplier * now.vol_avg,
        # ATR% avoids very quiet stocks; threshold is configurable below.
        "atr_active": now.atr_pct >= atr_min_pct,
    }
    return {k: bool(v) for k, v in conds.items()}


LABELS = {
    "ma20_below_ma50": "20 MA below 50 MA",
    "cross_above_ma20": "Price crosses above 20 MA",
    "above_ema9": "Price above 9 EMA",
    "ema9_above_ma20": "9 EMA above 20 MA",
    "squeeze_recent": "Recent BB squeeze",
    "ema_stack": "9 EMA > 20 MA > 50 MA",
    "rsi_above_60": "RSI above 60 and rising",
    "breakout_20": "Breaks previous 20-candle high",
    "above_vwap": "Price above VWAP",
    "ema9_rising": "9 EMA rising",
    "adx_rising_above_20": "ADX above 20 and rising",
    "pdi_above_mdi": "+DI above -DI",
    "volume_spike": "Volume 1.5x average",
    "atr_active": "ATR volatility active (ATR % of price)",
}

STRATEGIES = {
    "Momentum": ["above_vwap", "ema_stack", "ema9_rising", "rsi_above_60",
                 "adx_rising_above_20", "pdi_above_mdi", "breakout_20", "volume_spike", "atr_active"],
    "Reversal + squeeze (original)": ["ma20_below_ma50", "cross_above_ma20", "above_vwap",
                 "above_ema9", "ema9_rising", "ema9_above_ma20",
                 "squeeze_recent", "adx_rising_above_20", "pdi_above_mdi", "volume_spike", "atr_active"],
}

BASE = "https://nsearchives.nseindia.com/content/indices/"
FILES = {"Nifty 50": "ind_nifty50list.csv",
         "Nifty 100": "ind_nifty100list.csv",
         "Nifty 200": "ind_nifty200list.csv"}
HEADERS = {"User-Agent": "Mozilla/5.0"}


def load_symbols(index_name: str) -> list[str]:
    try:
        r = requests.get(BASE + FILES[index_name], headers=HEADERS, timeout=15)
        r.raise_for_status()
        df = pd.read_csv(io.StringIO(r.text))
    except Exception:
        df = pd.read_csv(FILES[index_name].replace("ind_", "").replace("list", ""))
    return [s.strip() + ".NS" for s in df["Symbol"]]



@st.cache_data(ttl=900, show_spinner=False)
def fetch_company_news(symbol: str, days: int = 7) -> list[dict]:
    """Fetch Google News RSS items for one NSE ticker within the requested day window."""
    ticker = symbol.replace(".NS", "").strip()
    query = requests.utils.quote(f'"{ticker}" NSE stock')
    url = (
        "https://news.google.com/rss/search?q="
        f"{query}%20when%3A{int(days)}d&hl=en-IN&gl=IN&ceid=IN%3Aen"
    )
    try:
        response = requests.get(url, headers=HEADERS, timeout=12)
        response.raise_for_status()
        root = ET.fromstring(response.content)
        cutoff = datetime.now(timezone.utc) - timedelta(days=int(days))
        items = []
        for item in root.findall(".//item"):
            title = item.findtext("title", default="").strip()
            link = item.findtext("link", default="").strip()
            pub_text = item.findtext("pubDate", default="").strip()
            source_node = item.find("source")
            source = source_node.text.strip() if source_node is not None and source_node.text else "Google News"
            if not title or not link or not pub_text:
                continue
            try:
                published = parsedate_to_datetime(pub_text)
                if published.tzinfo is None:
                    published = published.replace(tzinfo=timezone.utc)
                published = published.astimezone(timezone.utc)
            except (TypeError, ValueError, OverflowError):
                continue
            if published < cutoff:
                continue

            text = title.lower()
            if any(word in text for word in ("dividend", "interim dividend", "final dividend")):
                category = "Dividend"
            elif any(word in text for word in ("stock split", "share split", "sub-division", "subdivision")):
                category = "Stock Split"
            elif any(word in text for word in ("bonus share", "bonus issue")):
                category = "Bonus"
            elif any(word in text for word in ("quarterly results", "financial results", " Q1 ", " Q2 ", " Q3 ", " Q4 ", "earnings")):
                category = "Results"
            elif any(word in text for word in ("order", "contract", "project", "work order")):
                category = "Order / Contract"
            else:
                category = "Other News"

            items.append({
                "title": title,
                "link": link,
                "source": source,
                "published": published,
                "date": published.astimezone().strftime("%d %b %Y, %I:%M %p"),
                "category": category,
            })
        # Remove duplicate headlines from different outlets.
        seen_titles = set()
        unique_items = []
        for article in items:
            normalized = re.sub(r"[^a-z0-9]+", " ", article["title"].lower()).strip()
            if normalized in seen_titles:
                continue
            seen_titles.add(normalized)
            unique_items.append(article)

        # RSS has no verified readership counts. Prioritize important corporate
        # announcements, then sort by publication time (newest first).
        priority_terms = (
            "major order", "new order", "work order", "contract", "dividend",
            "stock split", "bonus", "quarterly results", "financial results",
            "acquisition", "merger", "fundraising", "capacity expansion"
        )
        for article in unique_items:
            headline = article["title"].lower()
            article["priority_score"] = sum(term in headline for term in priority_terms)

        unique_items.sort(
            key=lambda x: (x["published"], x["priority_score"]),
            reverse=True
        )
        return unique_items[:3]
    except Exception:
        return []



def resample_ohlcv(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    out = df.resample(rule, origin="start_day").agg(
        {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"})
    return out.dropna(subset=["Open"])


def scan(index_name: str, tf: str, atr_min_pct: float, volume_multiplier: float):
    interval, period, rule = TIMEFRAMES[tf]
    syms = load_symbols(index_name)
    rows, ok = [], 0
    for i in range(0, len(syms), 40):
        chunk = syms[i:i + 40]
        try:
            data = yf.download(chunk, interval=interval, period=period, group_by="ticker",
                               progress=False, auto_adjust=False, threads=True)
        except Exception:
            continue
        for s in chunk:
            try:
                d = data[s].dropna()
                if rule:
                    d = resample_ohlcv(d, rule)
                res = buy_signals(d, atr_min_pct, volume_multiplier)
                if not res:
                    continue
                ok += 1
                row = {"Symbol": s.replace(".NS", "")}
                row.update(res)
                rows.append(row)
            except Exception:
                pass
    return rows, ok, len(syms)


@st.cache_data(ttl=170, show_spinner=False)
def scan_cached(index_name: str, tf: str, atr_min_pct: float, volume_multiplier: float):
    return scan(index_name, tf, atr_min_pct, volume_multiplier)


# -------------------- PAGE 1: SMA 20 / SMA 50 CROSSOVER SCANNER --------------------
@st.cache_data(ttl=50, show_spinner=False)
def scan_sma_crossover(index_name: str, tf: str):
    """Find SMA20/SMA50 crosses and display timeframe-matched indicators."""
    interval, period, rule = TIMEFRAMES[tf]
    symbols = load_symbols(index_name)
    results, received = [], 0

    for start in range(0, len(symbols), 40):
        batch = symbols[start:start + 40]
        try:
            downloaded = yf.download(
                batch, interval=interval, period=period, group_by="ticker",
                progress=False, auto_adjust=False, threads=True
            )
        except Exception:
            continue

        for ticker in batch:
            try:
                frame = _extract_ticker_frame(downloaded, ticker, len(batch))
                frame = frame.dropna(subset=["Open", "High", "Low", "Close", "Volume"])
                if rule:
                    frame = resample_ohlcv(frame, rule)
                if len(frame) < 60:
                    continue

                # Evaluate only completed candles.
                completed = add_indicators(frame.iloc[:-1].copy())
                if len(completed) < 51:
                    continue
                now, prev = completed.iloc[-1], completed.iloc[-2]
                required = [now.Close, now.ma20, now.ma50, now.rsi, now.atr,
                            now.Volume, prev.ma20, prev.ma50]
                if any(pd.isna(value) for value in required):
                    continue

                received += 1
                signal = None
                if prev.ma20 <= prev.ma50 and now.ma20 > now.ma50:
                    signal = "BULLISH"
                elif prev.ma20 >= prev.ma50 and now.ma20 < now.ma50:
                    signal = "BEARISH"
                if not signal:
                    continue

                # Supertrend (ATR 10, multiplier 3) on the selected timeframe.
                st_period = 10
                high, low, close = completed["High"], completed["Low"], completed["Close"]
                tr = pd.concat([
                    high - low,
                    (high - close.shift()).abs(),
                    (low - close.shift()).abs()
                ], axis=1).max(axis=1)
                st_atr = tr.ewm(alpha=1 / st_period, adjust=False).mean()
                hl2 = (high + low) / 2
                upper = hl2 + 3.0 * st_atr
                lower = hl2 - 3.0 * st_atr
                final_upper = upper.copy()
                final_lower = lower.copy()
                for j in range(1, len(completed)):
                    if close.iloc[j-1] <= final_upper.iloc[j-1]:
                        final_upper.iloc[j] = min(upper.iloc[j], final_upper.iloc[j-1])
                    if close.iloc[j-1] >= final_lower.iloc[j-1]:
                        final_lower.iloc[j] = max(lower.iloc[j], final_lower.iloc[j-1])
                trend_up = close.iloc[-1] >= final_lower.iloc[-1]
                supertrend = "Bullish" if trend_up else "Bearish"

                # ORB: first completed candle of the current trading day for the
                # selected timeframe. HIGH/LOW means price has closed beyond its range.
                dates = pd.Index(completed.index.date)
                today_mask = dates == dates[-1]
                today = completed.loc[today_mask]
                if today.empty:
                    orb_state = "WAIT"
                else:
                    orb_high = float(today["High"].iloc[0])
                    orb_low = float(today["Low"].iloc[0])
                    last_close = float(now.Close)
                    if last_close > orb_high:
                        orb_state = "HIGH"
                    elif last_close < orb_low:
                        orb_state = "LOW"
                    else:
                        orb_state = "WAIT"

                results.append({
                    "Symbol": ticker.replace(".NS", ""),
                    "Signal": signal,
                    "Volume (x Avg)": round(float(now.Volume / now.vol_avg), 2) if pd.notna(now.vol_avg) and float(now.vol_avg) > 0 else None,
                    "RSI": round(float(now.rsi), 1),
                    "Supertrend": supertrend,
                    "ORB": orb_state,
                    "ATR": round(float(now.atr), 2),
                })
            except Exception:
                continue

    results.sort(key=lambda row: (row["Signal"] != "BULLISH", row["Symbol"]))
    return results, received, len(symbols)






# -------------------- SHARED PAGE 2 / PAGE 3 HELPERS --------------------
IST = ZoneInfo("Asia/Kolkata")


def _extract_ticker_frame(downloaded: pd.DataFrame, ticker: str, batch_size: int) -> pd.DataFrame:
    """Handle yfinance's single- and multi-ticker column layouts."""
    if downloaded is None or downloaded.empty:
        return pd.DataFrame()
    if isinstance(downloaded.columns, pd.MultiIndex):
        try:
            return downloaded[ticker].copy()
        except Exception:
            try:
                return downloaded.xs(ticker, axis=1, level=1).copy()
            except Exception:
                return pd.DataFrame()
    return downloaded.copy() if batch_size == 1 else pd.DataFrame()


def _previous_close(daily: pd.DataFrame):
    """Return the previous trading session close, excluding today's daily candle."""
    if daily is None or daily.empty or "Close" not in daily:
        return None
    d = daily.dropna(subset=["Close"]).copy()
    if d.empty:
        return None
    today_ist = datetime.now(IST).date()
    try:
        last_date = pd.Timestamp(d.index[-1]).date()
        if last_date >= today_ist and len(d) >= 2:
            return float(d["Close"].iloc[-2])
        return float(d["Close"].iloc[-1])
    except Exception:
        return float(d["Close"].iloc[-2]) if len(d) >= 2 else None


def daily_change_pct(current_price: float, previous_close: float):
    if previous_close is None or previous_close <= 0:
        return None
    return (float(current_price) / float(previous_close) - 1.0) * 100.0


def daily_change_pass(change_pct, direction="up"):
    """Page 2 and bullish CE candidates: +0.5% to +4%; bearish PE: -4% to -0.5%."""
    if change_pct is None:
        return False
    if direction == "down":
        return -4.0 <= change_pct <= -0.5
    return 0.5 <= change_pct <= 4.0


def _quality_score(condition_map: dict) -> int:
    return int(sum(bool(v) for v in condition_map.values()))


def _supertrend_direction(data: pd.DataFrame, period: int = 10, multiplier: float = 3.0) -> str:
    """Return the latest Supertrend direction using ATR(10) and multiplier 3."""
    if data is None or len(data) < period + 2:
        return "N/A"
    high, low, close = data["High"], data["Low"], data["Close"]
    prev_close = close.shift(1)
    tr = pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    midpoint = (high + low) / 2
    basic_upper = midpoint + multiplier * atr
    basic_lower = midpoint - multiplier * atr
    final_upper = basic_upper.copy()
    final_lower = basic_lower.copy()
    direction = pd.Series(index=data.index, dtype="object")
    for i in range(1, len(data)):
        if pd.isna(basic_upper.iloc[i]) or pd.isna(basic_lower.iloc[i]):
            continue
        prev_fu, prev_fl = final_upper.iloc[i - 1], final_lower.iloc[i - 1]
        if pd.notna(prev_fu) and (basic_upper.iloc[i] < prev_fu or close.iloc[i - 1] > prev_fu):
            final_upper.iloc[i] = basic_upper.iloc[i]
        elif pd.notna(prev_fu):
            final_upper.iloc[i] = prev_fu
        if pd.notna(prev_fl) and (basic_lower.iloc[i] > prev_fl or close.iloc[i - 1] < prev_fl):
            final_lower.iloc[i] = basic_lower.iloc[i]
        elif pd.notna(prev_fl):
            final_lower.iloc[i] = prev_fl
        prev_direction = direction.iloc[i - 1]
        if prev_direction == "UP":
            direction.iloc[i] = "DOWN" if close.iloc[i] < final_lower.iloc[i] else "UP"
        elif prev_direction == "DOWN":
            direction.iloc[i] = "UP" if close.iloc[i] > final_upper.iloc[i] else "DOWN"
        else:
            direction.iloc[i] = "UP" if close.iloc[i] >= midpoint.iloc[i] else "DOWN"
    last = direction.iloc[-1]
    return last if last in ("UP", "DOWN") else "N/A"


def _orb_status(raw: pd.DataFrame, last_close: float) -> str:
    """15-minute opening-range status for the latest trading session."""
    if raw is None or raw.empty:
        return "N/A"
    try:
        idx = pd.DatetimeIndex(raw.index)
        if idx.tz is None:
            idx = idx.tz_localize("UTC").tz_convert(IST)
        else:
            idx = idx.tz_convert(IST)
        session = raw.copy()
        session.index = idx
        latest_day = idx[-1].date()
        session = session[session.index.date == latest_day]
        opening = session[(session.index.time >= datetime.strptime("09:15", "%H:%M").time()) &
                          (session.index.time < datetime.strptime("09:30", "%H:%M").time())]
        if opening.empty:
            return "N/A"
        orb_high = float(opening["High"].max())
        orb_low = float(opening["Low"].min())
        if last_close > orb_high:
            return "BREAKOUT"
        if last_close < orb_low:
            return "BREAKDOWN"
        if last_close >= orb_high * 0.995:
            return "NEAR HIGH"
        return "WAIT"
    except Exception:
        return "N/A"


def _orb_status_5m(raw: pd.DataFrame, last_close: float) -> str:
    """First NSE 5-minute candle (09:15–09:20) opening-range status."""
    if raw is None or raw.empty:
        return "N/A"
    try:
        now = datetime.now(IST)
        if now.time() < datetime.strptime("09:20", "%H:%M").time():
            return "WAIT FOR 09:20"
        idx = pd.DatetimeIndex(raw.index)
        if idx.tz is None:
            idx = idx.tz_localize("UTC").tz_convert(IST)
        else:
            idx = idx.tz_convert(IST)
        session = raw.copy()
        session.index = idx
        latest_day = idx[-1].date()
        session = session[session.index.date == latest_day]
        opening = session[(session.index.time >= datetime.strptime("09:15", "%H:%M").time()) &
                          (session.index.time < datetime.strptime("09:20", "%H:%M").time())]
        if opening.empty:
            return "WAIT FOR 09:20"
        orb_high = float(opening["High"].max())
        orb_low = float(opening["Low"].min())
        if last_close > orb_high:
            return "5M BREAKOUT"
        if last_close < orb_low:
            return "5M BREAKDOWN"
        if last_close >= orb_high * 0.995:
            return "NEAR 5M HIGH"
        return "WAIT"
    except Exception:
        return "N/A"


def _market_bias(raw: pd.DataFrame) -> dict:
    """Indicators for completed candles only; shared by the two new scanners."""
    if raw is None or raw.empty or len(raw) < 80:
        return {}
    d = add_indicators(raw.iloc[:-1].copy())
    if len(d) < 55:
        return {}
    c = d["Close"]
    e21 = c.ewm(span=21, adjust=False).mean()
    macd = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
    macd_signal = macd.ewm(span=9, adjust=False).mean()
    mid = c.rolling(20).mean()
    sd = c.rolling(20).std()
    upper, lower = mid + 2 * sd, mid - 2 * sd
    now, prev = d.iloc[-1], d.iloc[-2]
    needed = [now.Close, now.ma20, now.ma50, now.ema9, now.vwap, now.rsi,
              now.adx, now.pdi, now.mdi, now.atr, now.atr_pct, now.vol_avg,
              now.prev_high20, prev.ema9, prev.atr, prev.adx,
              macd.iloc[-1], macd_signal.iloc[-1], upper.iloc[-1], lower.iloc[-1]]
    if any(pd.isna(x) for x in needed) or now.vol_avg <= 0:
        return {}
    return {
        "data": d, "now": now, "prev": prev,
        "ema21": float(e21.iloc[-1]),
        "macd": float(macd.iloc[-1]), "macd_signal": float(macd_signal.iloc[-1]),
        "bb_upper": float(upper.iloc[-1]), "bb_lower": float(lower.iloc[-1]),
        "bb_width": float((upper.iloc[-1] - lower.iloc[-1]) / mid.iloc[-1] * 100),
        "bb_width_prev": float((upper.iloc[-2] - lower.iloc[-2]) / mid.iloc[-2] * 100)
            if pd.notna(upper.iloc[-2]) and pd.notna(lower.iloc[-2]) and mid.iloc[-2] else np.nan,
        "prev_low20": float(d["Low"].shift(1).rolling(20).min().iloc[-1]),
        "supertrend": _supertrend_direction(d, period=10, multiplier=3.0),
    }


def page2_rank_signal(raw: pd.DataFrame, prev_close, volume_multiplier=1.5, atr_min_pct=0.25):
    """Rank pre-breakout and confirmed breakout setups using completed candles."""
    m = _market_bias(raw)
    if not m:
        return {}
    n, p = m["now"], m["prev"]
    change = daily_change_pct(n.Close, prev_close)
    if not daily_change_pass(change, "up"):
        return {}

    dist = (n.prev_high20 - n.Close) / n.prev_high20 * 100 if n.prev_high20 else np.nan
    near_resistance = -0.05 <= dist <= 3.0
    volume_ratio = float(n.Volume / n.vol_avg) if n.vol_avg else 0.0

    checks = {
        "Price above VWAP": n.Close > n.vwap,
        "SMA20 above SMA50": n.ma20 > n.ma50,
        "EMA9 above EMA21": n.ema9 > m["ema21"],
        "EMA9 rising": n.ema9 > p.ema9,
        "RSI 50–70 and rising": 50 <= n.rsi <= 70 and n.rsi > p.rsi,
        "ADX above 20": n.adx > 20,
        "+DI above -DI": n.pdi > n.mdi,
        "Bullish MACD": m["macd"] > m["macd_signal"],
        "ATR active": n.atr_pct >= atr_min_pct,
        f"Volume at least {volume_multiplier:.1f}x": volume_ratio >= volume_multiplier,
    }
    score = _quality_score(checks)
    # Confirmed breakout uses the essential price/volume/market-structure checks.
    # The remaining indicators contribute to Quality Score but do not hide a valid breakout.
    breakout_trigger = (
        n.Close > n.prev_high20
        and volume_ratio >= 2.5
        and n.Close > n.vwap
        and n.ema9 > m["ema21"]
    )
    if breakout_trigger:
        category, rank = "CONFIRMED BREAKOUT — 100% conditions passed", 3
    elif near_resistance and score >= 6:
        category, rank = "NEAR BREAKOUT — high probability setup", 2
    elif score >= 5:
        category, rank = "PRE-BREAKOUT — watchlist", 1
    else:
        return {}

    extended = n.rsi > 70 or (n.Close - n.ema9) / n.ema9 * 100 > 2.0
    if extended and rank != 3:
        category, rank = "EXTENDED — avoid late entry", 0

    all_passed = _quality_score(checks)
    return {
        "Symbol": "", "Category": category,
        "Volume / Avg": round(volume_ratio, 2),
        "RSI": round(float(n.rsi), 1),
        "ATR %": round(float(n.atr_pct), 2),
        "Daily Change %": round(float(change), 2),
        "CMP": round(float(n.Close), 2),
        "Resistance": round(float(n.prev_high20), 2),
        "Distance to Resistance %": round(float(dist), 2),
        "ORB": _orb_status(raw, float(n.Close)),
        "Supertrend": m["supertrend"],
        "ADX": round(float(n.adx), 1),
        "Quality Score": all_passed,
        "Conditions Passed": f"{all_passed}/{len(checks)}",
        "Conditions": ", ".join(k for k, v in checks.items() if v),
        "_rank": rank,
    }


def page3_options_signal(raw: pd.DataFrame, prev_close, volume_multiplier=1.5, atr_min_pct=0.25):
    """Underlying-stock directional setup for CE/PE watch; does not read option-chain OI."""
    m = _market_bias(raw)
    if not m:
        return {}
    n, p = m["now"], m["prev"]
    change = daily_change_pct(n.Close, prev_close)
    if change is None:
        return {}
    bullish = daily_change_pass(change, "up")
    bearish = daily_change_pass(change, "down")
    if not (bullish or bearish):
        return {}
    is_ce = bullish
    if is_ce:
        checks = {
            "Daily change +0.5% to +4%": True,
            "Price above VWAP": n.Close > n.vwap,
            "SMA20 above SMA50": n.ma20 > n.ma50,
            "EMA9 above EMA21": n.ema9 > m["ema21"],
            "EMA9 rising": n.ema9 > p.ema9,
            "Bullish MACD": m["macd"] > m["macd_signal"],
            "RSI 55–70 and rising": 55 <= n.rsi <= 70 and n.rsi > p.rsi,
            "ADX above 20 and +DI > -DI": n.adx > 20 and n.pdi > n.mdi,
            "Volume spike": n.Volume >= volume_multiplier * n.vol_avg,
            "ATR active and rising": n.atr_pct >= atr_min_pct and n.atr > p.atr,
            "Resistance breakout / near high": n.Close >= n.prev_high20 * 0.998,
            "Higher high": n.High > p.High,
        }
        direction = "CE BUY"
    else:
        checks = {
            "Daily change -0.5% to -4%": True,
            "Price below VWAP": n.Close < n.vwap,
            "SMA20 below SMA50": n.ma20 < n.ma50,
            "EMA9 below EMA21": n.ema9 < m["ema21"],
            "EMA9 falling": n.ema9 < p.ema9,
            "Bearish MACD": m["macd"] < m["macd_signal"],
            "RSI 30–45 and falling": 30 <= n.rsi <= 45 and n.rsi < p.rsi,
            "ADX above 20 and -DI > +DI": n.adx > 20 and n.mdi > n.pdi,
            "Volume spike": n.Volume >= volume_multiplier * n.vol_avg,
            "ATR active and rising": n.atr_pct >= atr_min_pct and n.atr > p.atr,
            "Support breakdown": n.Close < m["prev_low20"],
            "Lower low": n.Low < p.Low,
        }
        direction = "PE BUY"
    score = _quality_score(checks)
    # Priority tiers are condition-count tiers, not statistical win probabilities.
    if score == len(checks):
        tier, rank = "CONFIRMED — all conditions", 3
    elif score >= len(checks) - 1:
        tier, rank = "NEAR — high condition match", 2
    elif score >= len(checks) - 3:
        tier, rank = "PRE — watchlist", 1
    else:
        return {}
    return {
        "Symbol": "", "Option Side": direction, "Tier": tier,
        "CMP": round(float(n.Close), 2), "Daily Change %": round(float(change), 2),
        "RSI": round(float(n.rsi), 1), "Volume / Avg": round(float(n.Volume / n.vol_avg), 2),
        "ATR %": round(float(n.atr_pct), 2),
        "Quality Score": score, "Conditions Passed": f"{score}/{len(checks)}",
        "Conditions": ", ".join(k for k, v in checks.items() if v),
        "_rank": rank,
    }


def _remember_page2_timeframe():
    """Keep Page 2 timeframe when its selectbox is temporarily unmounted."""
    st.session_state["p2_tf_saved"] = st.session_state["p2_tf"]


def _add_page2_volume_momentum(records: list[dict], tf: str) -> list[dict]:
    """Compare each stock's existing Volume / Avg ratio with its previous Page 2 scan."""
    snapshots = st.session_state.get("p2_vm_snapshots", {})
    previous = snapshots.get(tf, {})
    current = {}
    output = []
    for original in records:
        row = dict(original)
        symbol = row.get("Symbol", "")
        ratio = row.get("Volume / Avg")
        if symbol and ratio is not None and pd.notna(ratio):
            ratio = float(ratio)
            current[symbol] = ratio
            old_ratio = previous.get(symbol)
            if old_ratio is None:
                row["VM"] = "—"
            elif ratio > float(old_ratio):
                row["VM"] = "↑ Increasing"
            elif ratio < float(old_ratio):
                row["VM"] = "↓ Decreasing"
            else:
                row["VM"] = "→ Stable"
        else:
            row["VM"] = "—"
        output.append(row)
    snapshots[tf] = current
    st.session_state["p2_vm_snapshots"] = snapshots
    return output


@st.cache_data(ttl=170, show_spinner=False)
def scan_ranked_page(tf: str, volume_multiplier: float, atr_min_pct: float, page: int, orb_5m: bool = False):
    interval, period = PREBREAKOUT_TIMEFRAMES[tf]
    symbols = load_symbols("Nifty 50")
    results, received = [], 0
    for start in range(0, len(symbols), 25):
        batch = symbols[start:start + 25]
        try:
            intraday = yf.download(batch, interval=interval, period=period, group_by="ticker",
                                   progress=False, auto_adjust=False, threads=True)
            daily = yf.download(batch, interval="1d", period="5d", group_by="ticker",
                                progress=False, auto_adjust=False, threads=True)
        except Exception:
            continue
        for ticker in batch:
            try:
                raw = _extract_ticker_frame(intraday, ticker, len(batch))
                day = _extract_ticker_frame(daily, ticker, len(batch))
                raw = raw.dropna(subset=["Open", "High", "Low", "Close", "Volume"])
                if raw.empty:
                    continue
                if tf == "3m":
                    # Aggregate Yahoo 1-minute data into NSE-session-aligned 3-minute candles.
                    raw = raw.resample("3min", origin="start_day", offset="15min").agg({
                        "Open": "first", "High": "max", "Low": "min",
                        "Close": "last", "Adj Close": "last", "Volume": "sum"
                    }).dropna(subset=["Open", "High", "Low", "Close", "Volume"])
                signal = (page2_rank_signal(raw, _previous_close(day), volume_multiplier, atr_min_pct)
                          if page == 2 else
                          page3_options_signal(raw, _previous_close(day), volume_multiplier, atr_min_pct))
                if signal:
                    if page == 2 and orb_5m:
                        signal["ORB"] = _orb_status_5m(raw, float(signal["CMP"]))
                    signal["Symbol"] = ticker.replace(".NS", "")
                    results.append(signal)
                received += 1
            except Exception:
                continue
    results.sort(key=lambda x: (x["_rank"], x.get("Volume / Avg", 0), x["Quality Score"]),
                 reverse=True)
    return results, received, len(symbols)


def _add_page4_volume_momentum(records: list[dict]) -> list[dict]:
    """Page 4 VM compares the existing Volume / Avg ratio across Page 4 scans."""
    previous = st.session_state.get("p4_vm_snapshots", {})
    current, output = {}, []
    for original in records:
        row = dict(original)
        symbol, ratio = row.get("Symbol", ""), row.get("Volume / Avg")
        if symbol and ratio is not None and pd.notna(ratio):
            ratio = float(ratio)
            current[symbol] = ratio
            old = previous.get(symbol)
            row["VM"] = ("—" if old is None else "↑ Increasing" if ratio > float(old)
                         else "↓ Decreasing" if ratio < float(old) else "→ Stable")
        else:
            row["VM"] = "—"
        output.append(row)
    st.session_state["p4_vm_snapshots"] = current
    return output


# -------------------- PAGE 2: PRE-BREAKOUT SCANNER --------------------
PREBREAKOUT_TIMEFRAMES = {
    # 1-minute option removed from the UI; 3m is still aggregated from 1m source candles.
    "3m": ("1m", "5d"),
    "5m": ("5m", "5d"),
    "15m": ("15m", "10d"),
}


def momentum_scan_signals(raw: pd.DataFrame, volume_multiplier: float = 1.2,
                           atr_min_pct: float = 0.25) -> dict:
    """Evaluate only the latest completed candle; never use the live forming candle."""
    if raw is None or raw.empty or len(raw) < 125:
        return {}
    data = add_indicators(raw.iloc[:-1].copy())
    if len(data) < 60:
        return {}
    now, prev = data.iloc[-1], data.iloc[-2]
    vals = [now.Close, now.ema9, now.ma20, now.ma50, now.rsi, now.vwap,
            now.atr_pct, now.vol_avg, now.prev_high20, prev.ema9, prev.rsi,
            prev.atr, now.atr, now.adx, prev.adx, now.pdi, now.mdi]
    if any(pd.isna(x) for x in vals) or now.prev_high20 <= 0 or now.vol_avg <= 0:
        return {}

    distance_to_high_pct = (now.prev_high20 - now.Close) / now.prev_high20 * 100
    pre_conditions = {
        "Below 20-candle high": now.Close < now.prev_high20,
        "Within 0.5% of breakout": 0 < distance_to_high_pct <= 0.5,
        "Price above EMA9": now.Close > now.ema9,
        "EMA9 rising": now.ema9 > prev.ema9,
        "RSI 50–60 and rising": 50 <= now.rsi <= 60 and now.rsi > prev.rsi,
        "Volume at least 1.2x": now.Volume >= volume_multiplier * now.vol_avg,
        "ATR rising": now.atr > prev.atr,
        "Above VWAP": now.Close > now.vwap,
    }
    confirmed_conditions = {
        "Closed above 20-candle high": now.Close > now.prev_high20,
        "EMA9 > MA20 > MA50": now.ema9 > now.ma20 > now.ma50,
        "RSI above 60 and rising": now.rsi > 60 and now.rsi > prev.rsi,
        "ADX above 20 and rising": now.adx > 20 and now.adx > prev.adx,
        "+DI above -DI": now.pdi > now.mdi,
        "Volume at least 1.5x": now.Volume >= 1.5 * now.vol_avg,
        "Above VWAP": now.Close > now.vwap,
        "ATR active": now.atr_pct >= atr_min_pct,
    }
    # Early signal requires the core pre-breakout structure; other checks add quality.
    pre_core = all(pre_conditions[k] for k in (
        "Below 20-candle high", "Within 0.5% of breakout", "Price above EMA9",
        "EMA9 rising", "RSI 50–60 and rising", "Volume at least 1.2x"))
    confirmed = all(confirmed_conditions.values())
    return {
        "CMP": round(float(now.Close), 2),
        "Previous 20 High": round(float(now.prev_high20), 2),
        "Distance to breakout %": round(float(distance_to_high_pct), 3),
        "RSI": round(float(now.rsi), 1),
        "Volume / Avg": round(float(now.Volume / now.vol_avg), 2),
        "ATR %": round(float(now.atr_pct), 3),
        "Pre-Breakout": bool(pre_core),
        "Pre conditions passed": int(sum(pre_conditions.values())),
        "Pre conditions": ", ".join(k for k, v in pre_conditions.items() if v),
        "Confirmed Momentum": bool(confirmed),
        "Confirmed conditions passed": int(sum(confirmed_conditions.values())),
        "Confirmed conditions": ", ".join(k for k, v in confirmed_conditions.items() if v),
    }


@st.cache_data(ttl=170, show_spinner=False)
def scan_prebreakout(tf: str, volume_multiplier: float, atr_min_pct: float):
    interval, period = PREBREAKOUT_TIMEFRAMES[tf]
    symbols = load_symbols("Nifty 50")
    results, received = [], 0
    for start in range(0, len(symbols), 25):
        batch = symbols[start:start + 25]
        try:
            downloaded = yf.download(batch, interval=interval, period=period,
                                     group_by="ticker", progress=False,
                                     auto_adjust=False, threads=True)
        except Exception:
            continue
        for ticker in batch:
            try:
                if len(batch) == 1:
                    frame = downloaded.copy()
                else:
                    frame = downloaded[ticker].copy()
                frame = frame.dropna(subset=["Open", "High", "Low", "Close", "Volume"])
                signal = momentum_scan_signals(frame, volume_multiplier, atr_min_pct)
                if signal:
                    received += 1
                    signal["Symbol"] = ticker.replace(".NS", "")
                    results.append(signal)
            except Exception:
                continue
    return results, received, len(symbols)




# -------------------- PAGE 4: BTST SCANNER --------------------
def _btst_completed_daily(raw: pd.DataFrame) -> pd.DataFrame:
    """Use only a completed NSE daily candle; never use today's forming candle."""
    if raw is None or raw.empty:
        return pd.DataFrame()
    d = raw.dropna(subset=["Open", "High", "Low", "Close", "Volume"]).copy()
    now = datetime.now(IST)
    if not d.empty:
        last_date = pd.Timestamp(d.index[-1]).date()
        # Keep today's candle only after the regular NSE session is safely over.
        if last_date >= now.date() and now.time() < datetime.strptime("15:45", "%H:%M").time():
            d = d.iloc[:-1]
    return d


def _btst_last_hour_metrics(intraday: pd.DataFrame, session_date):
    """Summarise the final four 15-minute candles of the selected completed session."""
    empty = {"Last Hour %": None, "Last Hour Green": None, "Last Hour Vol x": None,
             "Last Hour Strong": False}
    if intraday is None or intraday.empty:
        return empty
    x = intraday.dropna(subset=["Open", "High", "Low", "Close", "Volume"]).copy()
    if x.empty:
        return empty
    try:
        if getattr(x.index, "tz", None) is not None:
            x.index = x.index.tz_convert(IST)
        session = x[x.index.date == pd.Timestamp(session_date).date()].sort_index()
        if len(session) < 4:
            return empty
        last4 = session.tail(4)
        first_open = float(last4["Open"].iloc[0])
        last_close = float(last4["Close"].iloc[-1])
        if first_open <= 0:
            return empty
        last_hour_pct = (last_close / first_open - 1) * 100
        green_count = int((last4["Close"] > last4["Open"]).sum())
        target_vol = float(last4["Volume"].sum())
        prior_hours = []
        for day in sorted(set(x.index.date)):
            if day >= pd.Timestamp(session_date).date():
                continue
            day_frame = x[x.index.date == day].sort_index()
            if len(day_frame) >= 4:
                prior_hours.append(float(day_frame.tail(4)["Volume"].sum()))
        vol_x = target_vol / float(np.median(prior_hours)) if prior_hours and np.median(prior_hours) > 0 else None
        strong = bool(last_hour_pct >= 0.25 and green_count >= 3 and (vol_x is None or vol_x >= 0.90))
        return {"Last Hour %": round(last_hour_pct, 2), "Last Hour Green": f"{green_count}/4",
                "Last Hour Vol x": round(vol_x, 2) if vol_x is not None else None,
                "Last Hour Strong": strong}
    except Exception:
        return empty


def btst_daily_signal(raw: pd.DataFrame, volume_multiplier: float = 1.5,
                      intraday: pd.DataFrame = None):
    """Rank prior-session candidates for next-session opening momentum."""
    d = _btst_completed_daily(raw)
    if len(d) < 65:
        return {}
    ind = add_indicators(d)
    ind["ema21"] = ind["Close"].ewm(span=21, adjust=False).mean()
    ind["macd"] = ind["Close"].ewm(span=12, adjust=False).mean() - ind["Close"].ewm(span=26, adjust=False).mean()
    ind["macd_signal"] = ind["macd"].ewm(span=9, adjust=False).mean()
    typical = (ind["High"] + ind["Low"] + ind["Close"]) / 3
    flow = typical * ind["Volume"]
    direction = typical.diff()
    pos = flow.where(direction > 0, 0.0).rolling(14).sum()
    neg = flow.where(direction < 0, 0.0).rolling(14).sum()
    ratio = pos / neg.replace(0, np.nan)
    ind["mfi"] = 100 - 100 / (1 + ratio)
    ind.loc[(neg == 0) & (pos > 0), "mfi"] = 100.0
    n, prev = ind.iloc[-1], ind.iloc[-2]
    needed = [n.Close, n.High, n.Low, n.Volume, n.ema9, n.ema21, n.ma20, n.ma50,
              n.rsi, n.adx, n.pdi, n.mdi, n.vol_avg, n.prev_high20, n.macd,
              n.macd_signal, n.mfi, prev.Close, prev.ema9, prev.ema21]
    if any(pd.isna(v) for v in needed) or n.vol_avg <= 0 or n.prev_high20 <= 0 or n.Low <= 0:
        return {}

    close = float(n.Close)
    high, low = float(n.High), float(n.Low)
    candle_range = max(high - low, 1e-9)
    close_strength = (close - low) / candle_range
    daily_change = (close / float(prev.Close) - 1) * 100 if float(prev.Close) else 0.0
    volume_ratio = float(n.Volume / n.vol_avg)
    resistance = float(n.prev_high20)
    distance_to_resistance = (resistance - close) / resistance * 100
    ma_bullish = bool(n.ema9 > n.ema21 and close > n.ema9)
    trend_bullish = bool(n.ema21 > n.ma20 and n.ma20 > n.ma50)
    macd_bullish = bool(n.macd > n.macd_signal and n.macd > prev.macd)
    mfi_bullish = bool(n.mfi > 50)
    last_hour = _btst_last_hour_metrics(intraday, d.index[-1])

    checks = {
        "Positive daily change (≥0.5%)": daily_change >= 0.5,
        "Strong close in top 30% of daily candle": close_strength >= 0.70,
        "Close near day high (≤1.0% below)": (high - close) / close * 100 <= 1.0,
        "Volume expansion": volume_ratio >= volume_multiplier,
        "EMA9 above EMA21 and price above EMA9": ma_bullish,
        "Bullish EMA21 / SMA20 / SMA50 trend": trend_bullish,
        "RSI in momentum zone (55–75)": 55 <= n.rsi <= 75,
        "ADX > 18 and +DI > -DI": n.adx > 18 and n.pdi > n.mdi,
        "MACD bullish and improving": macd_bullish,
        "MFI above 50": mfi_bullish,
        "Near / above 20-day resistance (within 2.5%)": -1.0 <= distance_to_resistance <= 2.5,
        "Final 60-min buying strength": bool(last_hour["Last Hour Strong"]),
    }
    score = int(sum(checks.values()))
    # Do not require every indicator: rank a broader, but quality-scored, candidate list.
    if score < 5 or not (daily_change >= 0.25 or close_strength >= 0.78 or last_hour["Last Hour Strong"]):
        return {}
    if score >= 9 and close_strength >= 0.70 and (ma_bullish or last_hour["Last Hour Strong"]):
        category, rank = "A — STRONG NEXT-OPEN", 3
    elif score >= 7:
        category, rank = "B — MOMENTUM BTST", 2
    else:
        category, rank = "C — BREAKOUT WATCH", 1

    return {
        "Symbol": "", "Category": category, "CMP": round(close, 2),
        "Daily Change %": round(daily_change, 2), "Volume / Avg": round(volume_ratio, 2),
        "Close Strength %": round(close_strength * 100, 1),
        "Last Hour %": last_hour["Last Hour %"], "Last Hour Green": last_hour["Last Hour Green"],
        "Last Hour Vol x": last_hour["Last Hour Vol x"],
        "Resistance": round(resistance, 2),
        "Distance to Resistance %": round(distance_to_resistance, 2),
        "RSI": round(float(n.rsi), 1), "ADX": round(float(n.adx), 1),
        "MFI": round(float(n.mfi), 1), "MACD Bullish": "Yes" if macd_bullish else "No",
        "Quality Score": score, "Conditions Passed": f"{score}/{len(checks)}",
        "Conditions": ", ".join(k for k, v in checks.items() if v), "_rank": rank,
    }


@st.cache_data(ttl=300, show_spinner=False)
def scan_btst(volume_multiplier: float):
    symbols = load_symbols("Nifty 50")
    results, received = [], 0
    for start in range(0, len(symbols), 25):
        batch = symbols[start:start + 25]
        try:
            daily = yf.download(batch, interval="1d", period="1y", group_by="ticker",
                                progress=False, auto_adjust=False, threads=True)
            intraday = yf.download(batch, interval="15m", period="5d", group_by="ticker",
                                   progress=False, auto_adjust=False, threads=True)
        except Exception:
            continue
        for ticker in batch:
            try:
                dframe = _extract_ticker_frame(daily, ticker, len(batch))
                iframe = _extract_ticker_frame(intraday, ticker, len(batch))
                signal = btst_daily_signal(dframe, volume_multiplier, iframe)
                if signal:
                    signal["Symbol"] = ticker.replace(".NS", "")
                    results.append(signal)
                if not dframe.empty:
                    received += 1
            except Exception:
                continue
    unique = {}
    for row in results:
        old = unique.get(row["Symbol"])
        if old is None or row["_rank"] > old["_rank"]:
            unique[row["Symbol"]] = row
    results = list(unique.values())
    results.sort(key=lambda x: (x["_rank"], x["Quality Score"], x["Daily Change %"], x["Volume / Avg"]), reverse=True)
    return results, received, len(symbols)


# -------------------- PAGE 5: BTST HISTORICAL BACKTEST --------------------
@st.cache_data(ttl=3600, show_spinner=False)
def run_btst_backtest(months: int = 3, volume_multiplier: float = 1.5):
    """
    Historical daily-bar simulation of the existing Page 4 BTST A/B selection logic.
    Signal is calculated after session close; entry is the next session open.
    Exit/mark is the next session close. Daily high/low show the intraday excursion.
    """
    symbols = load_symbols("Nifty 50")
    # One year gives the 65-session indicator warm-up plus the requested test window.
    frames = {}
    received = 0
    for start in range(0, len(symbols), 20):
        batch = symbols[start:start + 20]
        try:
            downloaded = yf.download(
                batch, interval="1d", period="1y", group_by="ticker",
                progress=False, auto_adjust=False, threads=True
            )
        except Exception:
            continue
        for ticker in batch:
            try:
                frame = _extract_ticker_frame(downloaded, ticker, len(batch))
                frame = frame.dropna(subset=["Open", "High", "Low", "Close", "Volume"]).copy()
                if len(frame) >= 70:
                    frames[ticker] = frame
                    received += 1
            except Exception:
                continue

    if not frames:
        return pd.DataFrame(), received, len(symbols)

    # Calendar-date cutoff; keep a longer warm-up history before it.
    latest_date = max(pd.Timestamp(f.index[-1]).date() for f in frames.values())
    cutoff = (pd.Timestamp(latest_date) - pd.DateOffset(months=months)).date()
    trades = []

    for ticker, frame in frames.items():
        frame = frame.sort_index()
        dates = list(frame.index)
        for i in range(65, len(frame) - 1):
            signal_date = pd.Timestamp(dates[i]).date()
            if signal_date < cutoff:
                continue
            history = frame.iloc[:i + 1].copy()
            signal = btst_daily_signal(history, volume_multiplier, intraday=None)
            if not signal or signal.get("Category", "").startswith("C —"):
                continue
            category = signal.get("Category", "")
            if not (category.startswith("A —") or category.startswith("B —")):
                continue

            next_bar = frame.iloc[i + 1]
            entry = float(next_bar["Open"])
            if entry <= 0:
                continue
            next_close = float(next_bar["Close"])
            next_high = float(next_bar["High"])
            next_low = float(next_bar["Low"])
            previous_close = float(frame.iloc[i]["Close"])
            trades.append({
                "Signal Date": signal_date.strftime("%Y-%m-%d"),
                "Next Day": pd.Timestamp(dates[i + 1]).strftime("%Y-%m-%d"),
                "Symbol": ticker.replace(".NS", ""),
                "BTST Grade": "A" if category.startswith("A —") else "B",
                "Quality Score": int(signal.get("Quality Score", 0)),
                "Previous Close": round(previous_close, 2),
                "Next Open (Entry)": round(entry, 2),
                "Gap %": round((entry / previous_close - 1) * 100, 2) if previous_close else None,
                "Next Day High": round(next_high, 2),
                "Next Day Low": round(next_low, 2),
                "Next Close (Exit)": round(next_close, 2),
                "Open to High %": round((next_high / entry - 1) * 100, 2),
                "Open to Low %": round((next_low / entry - 1) * 100, 2),
                "Open to Close %": round((next_close / entry - 1) * 100, 2),
            })

    result = pd.DataFrame(trades)
    if not result.empty:
        result = result.sort_values(["Signal Date", "BTST Grade", "Quality Score"],
                                    ascending=[False, True, False]).reset_index(drop=True)
    return result, received, len(symbols)


def show_btst_backtest_summary(trades: pd.DataFrame, grade: str):
    subset = trades[trades["BTST Grade"] == grade].copy()
    if subset.empty:
        st.info(f"No {grade}-grade trades found in this historical period.")
        return
    returns = pd.to_numeric(subset["Open to Close %"], errors="coerce").dropna()
    wins = int((returns > 0).sum())
    c1, c2, c3, c4 = st.columns(4)
    c1.metric(f"{grade} trades", len(subset))
    c2.metric("Win rate", f"{wins / len(returns) * 100:.1f}%" if len(returns) else "N/A")
    c3.metric("Average next-day return", f"{returns.mean():.2f}%" if len(returns) else "N/A")
    c4.metric("Best / Worst", f"{returns.max():.2f}% / {returns.min():.2f}%" if len(returns) else "N/A")
    st.dataframe(subset, use_container_width=True, hide_index=True)


st.set_page_config(page_title="URK BUY + Breakout Scanner", layout="wide")
st.title("URK Scanner")
page = st.radio(
    "Select Scanner Page",
    ["Page 1 — SMA 20/50 Crossover", "Page 2 — Pre-Breakout Ranking", "Page 3 — Options Breakout", "Page 4 — BTST Scanner", "Page 5 — BTST Backtest"],
    horizontal=True, key="scanner_page"
)

def _column_resize_hint():
    """Explain Streamlit's built-in manual column resizing for result tables."""
    st.caption("Column width: drag the right edge of any column heading left or right to adjust it manually.")


if page == "Page 1 — SMA 20/50 Crossover":
    st.markdown(
        """
        <div style="background:linear-gradient(110deg,#07152f,#020817);padding:18px 22px;border:1px solid #1769aa;border-radius:18px;margin-bottom:12px;">
          <div style="font-size:34px;font-weight:800;color:#ffe600;">URK Scanner — Page 1</div>
          <div style="font-size:25px;font-weight:700;color:#55e6f2;">SMA 20 / SMA 50 Crossover Scanner</div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    c1, c2 = st.columns([1, 2])
    cross_index_name = c1.selectbox(
        "Index", ["Nifty 50", "Nifty 100", "Nifty 200"], index=2,
        key="p1_cross_index"
    )
    cross_tf = c2.selectbox(
        "Timeframe", list(TIMEFRAMES), index=list(TIMEFRAMES).index("5m"),
        key="p1_cross_timeframe"
    )
    st.markdown(
        """
        <div style="background:#031326;border:1px solid #2876a8;border-radius:12px;padding:12px 16px;margin:8px 0 14px 0;">
          <span style="color:#00e640;font-weight:800;font-size:20px;">● Live Scan — 1 Min Refresh</span>
          <span style="float:right;color:#ffffff;font-weight:700;">SMA 20 / 50 Crossover → Signal</span>
        </div>
        """,
        unsafe_allow_html=True,
    )
    if st.checkbox("Auto refresh every 1 min", value=True, key="p1_cross_auto"):
        st_autorefresh(interval=60000, key="p1_cross_refresh")
    if st.button("Scan Page 1 now", key="p1_cross_scan"):
        scan_sma_crossover.clear()

    st.caption(
        f"All indicators use the selected {cross_tf} timeframe. "
        "Signal is generated only when SMA20 crosses SMA50 on a completed candle."
    )
    st.subheader("SMA 20 / SMA 50 Crossover Signals")
    with st.spinner(f"Scanning NIFTY stocks on {cross_tf}..."):
        records, received, total = scan_sma_crossover(cross_index_name, cross_tf)
    st.caption(f"Yahoo Finance intraday data may be delayed · usable stocks: {received}/{total}")

    if records:
        # VM compares the Volume (x Avg) ratio with the previous scan for this timeframe.
        vm_snapshots = st.session_state.get("p1_vm_snapshots", {})
        previous_vm = vm_snapshots.get(cross_tf, {})
        current_vm = {}
        for row in records:
            symbol = row.get("Symbol", "")
            ratio = row.get("Volume (x Avg)")
            if symbol and ratio is not None and pd.notna(ratio):
                ratio = float(ratio)
                current_vm[symbol] = ratio
                old_ratio = previous_vm.get(symbol)
                if old_ratio is None:
                    row["VM"] = "—"
                elif ratio > float(old_ratio):
                    row["VM"] = "↑ Increasing"
                elif ratio < float(old_ratio):
                    row["VM"] = "↓ Decreasing"
                else:
                    row["VM"] = "→ Stable"
            else:
                row["VM"] = "—"
        vm_snapshots[cross_tf] = current_vm
        st.session_state["p1_vm_snapshots"] = vm_snapshots

        result = pd.DataFrame(records)
        _column_resize_hint()

        def _style_p1_cells(column):
            styles = []
            for value in column:
                if column.name == "Signal":
                    styles.append(
                        "background-color:#00c853;color:#001b0a;font-weight:800;"
                        if value == "BULLISH" else
                        "background-color:#e31b23;color:#ffffff;font-weight:800;"
                    )
                elif column.name == "VM":
                    styles.append(
                        "color:#00e640;font-weight:800;" if "Increasing" in str(value)
                        else "color:#ff3b30;font-weight:800;" if "Decreasing" in str(value)
                        else "color:#f8fafc;font-weight:700;"
                    )
                elif column.name == "Supertrend":
                    styles.append(
                        "color:#00e640;font-weight:800;" if value == "Bullish"
                        else "color:#ff3b30;font-weight:800;"
                    )
                elif column.name == "ORB":
                    styles.append(
                        "background-color:#00c853;color:#001b0a;font-weight:800;"
                        if value == "HIGH" else
                        "background-color:#e31b23;color:#ffffff;font-weight:800;"
                        if value == "LOW" else
                        "background-color:#ffffff;color:#111827;font-weight:800;"
                    )
                else:
                    styles.append("color:#f8fafc;")
            return styles

        styled_result = result.style.apply(_style_p1_cells, axis=0)
        st.dataframe(
            styled_result,
            use_container_width=True,
            hide_index=True,
            column_config={
                "Symbol": st.column_config.TextColumn("Symbol"),
                "Signal": st.column_config.TextColumn("Signal"),
                "Volume (x Avg)": st.column_config.NumberColumn(f"Volume (x Avg) ({cross_tf})", format="%.2fx"),
                "VM": st.column_config.TextColumn("VM"),
                "RSI": st.column_config.NumberColumn(f"RSI ({cross_tf})", format="%.1f"),
                "Supertrend": st.column_config.TextColumn(f"Supertrend ({cross_tf})"),
                "ORB": st.column_config.TextColumn(f"ORB ({cross_tf})"),
                "ATR": st.column_config.NumberColumn(f"ATR ({cross_tf})", format="%.2f"),
            },
        )
    else:
        st.info("ఈ timeframeలో ప్రస్తుతం కొత్త SMA20/SMA50 crossover signal లేదు.")

elif page == "Page 2 — Pre-Breakout Ranking":
    st.title("URK Page 2 — Pre-Breakout / High-Quality BUY Ranking")
    st.caption("NIFTY 50 · Yahoo Finance · completed candles only")
    c1, c2, c3 = st.columns(3)
    p2_timeframes = list(PREBREAKOUT_TIMEFRAMES)
    if "p2_tf" not in st.session_state:
        st.session_state["p2_tf"] = st.session_state.get("p2_tf_saved", "3m")
    saved_tf = st.session_state.get("p2_tf_saved", "3m")
    tf = c1.selectbox(
        "Timeframe", p2_timeframes, index=p2_timeframes.index(saved_tf),
        key="p2_tf", on_change=_remember_page2_timeframe
    )
    st.session_state["p2_tf_saved"] = tf
    vol = c2.selectbox("Minimum volume", ["1.5x", "2.0x"], index=0, key="p2_vol")
    atr = c3.selectbox("Minimum ATR %", ["0.25", "0.40", "0.50"], index=0, key="p2_atr")
    volume_multiplier = float(vol.replace("x", ""))
    atr_min_pct = float(atr)
    if st.checkbox("Auto refresh every 3 min", value=True, key="p2_auto"):
        st_autorefresh(interval=180000, key="p2_refresh")
    if st.button("Scan Page 2 now", key="p2_scan"):
        scan_ranked_page.clear()
    st.info(
        "Daily change filter: +0.5% to +4.0% inclusive. Stocks already above +4% are excluded. "
        "100% label requires a completed candle close above 20-candle resistance, at least 2.5x volume, price above VWAP and EMA9 above EMA21. Other indicators contribute to Quality Score. Within each stage, higher Volume/Avg appears first. Existing Volume/Avg values of 3.00x or higher colour the stock name green; no volume calculation is changed. CE BUY from Page 3 is marked beside the stock name. Labels are setup conditions, not win probabilities."
    )
    with st.spinner("Ranking NIFTY 50 stocks and checking Page 3 CE BUY signals..."):
        records, received, total = scan_ranked_page(tf, volume_multiplier, atr_min_pct, 2)
        records = _add_page2_volume_momentum(records, tf)
        # Use Page 3's exact CE signal logic, with the same timeframe and scanner settings.
        ce_records, _, _ = scan_ranked_page(tf, volume_multiplier, atr_min_pct, 3)
    st.caption(f"Yahoo Finance · usable intraday data: {received}/{total}. Data may be delayed.")
    if records:
        frame = pd.DataFrame(records)
        ce_buy_symbols = {
            row.get("Symbol") for row in ce_records
            if row.get("Option Side") == "CE BUY" and row.get("Symbol")
        }
        frame["CE BUY"] = frame["Symbol"].isin(ce_buy_symbols)

        # Add only the newest headline published in the last 24 hours for each result.
        news_cache = {}
        for symbol in frame["Symbol"].dropna().unique():
            articles = fetch_company_news(symbol + ".NS", days=1)
            news_cache[symbol] = articles[0] if articles else None

        frame["Latest News (1 Day)"] = frame["Symbol"].map(
            lambda symbol: news_cache[symbol]["title"] if news_cache.get(symbol)
            else "No news in last 24 hours"
        )
        frame["News URL"] = frame["Symbol"].map(
            lambda symbol: news_cache[symbol]["link"] if news_cache.get(symbol) else ""
        )

        for label in ["CONFIRMED BREAKOUT — 100% conditions passed",
                      "NEAR BREAKOUT — high probability setup",
                      "PRE-BREAKOUT — watchlist",
                      "EXTENDED — avoid late entry"]:
            subset = frame[frame["Category"] == label].copy()
            if not subset.empty:
                st.subheader(f"{label} · {len(subset)}")
                display_cols = [
                    "Symbol", "CMP", "Resistance", "Volume / Avg", "VM", "ORB", "Supertrend",
                    "Daily Change %", "RSI", "ADX", "Quality Score", "Conditions Passed",
                    "Conditions", "Latest News (1 Day)", "News URL"
                ]
                available_cols = [col for col in display_cols if col in subset.columns]
                # Keep the existing Volume / Avg calculation unchanged. Only colour the
                # stock-name cell green when that existing ratio is 3.00x or higher.
                subset["Symbol"] = subset.apply(
                    lambda row: f"{row['Symbol']}  🟢 CE BUY" if row.get("CE BUY", False)
                    else row["Symbol"], axis=1
                )
                styled = subset[available_cols].style.apply(
                    lambda row: [
                        "color: #16a34a; font-weight: 700"
                        if col == "Symbol" and pd.notna(row.get("Volume / Avg"))
                        and float(row.get("Volume / Avg")) >= 3.0
                        else ""
                        for col in row.index
                    ], axis=1
                )
                _column_resize_hint()
                st.dataframe(
                    styled,
                    use_container_width=True, hide_index=True,
                    column_config={
                        "Volume / Avg": st.column_config.NumberColumn("Volume (x Avg)", format="%.2fx"),
                        "RSI": st.column_config.NumberColumn("RSI", format="%.1f"),
                        "ADX": st.column_config.NumberColumn("ADX", format="%.1f"),
                        "CMP": st.column_config.NumberColumn("CMP", format="%.2f"),
                        "Resistance": st.column_config.NumberColumn("Resistance", format="%.2f"),
                        "MFI": st.column_config.NumberColumn("MFI", format="%.1f"),
                        "MACD": st.column_config.NumberColumn("MACD", format="%.3f"),
                        "MACD Signal": st.column_config.NumberColumn("MACD Signal", format="%.3f"),
                        "News URL": st.column_config.LinkColumn("News link", display_text="Open"),
                    }
                )
    else:
        st.warning(
            f"No candidates passed the Page 2 filters. Usable data: {received}/{total} stocks. "
            "If usable data is 0, Yahoo Finance did not return intraday candles. "
            "If usable data is above 0, no stocks currently meet the +0.5% to +4% daily-change "
            "range and minimum setup score. Try 5m/15m or check during NSE market hours."
        )

elif page == "Page 3 — Options Breakout":
    st.title("URK Page 3 — Options Breakout Scanner")
    st.caption("NIFTY 50 underlying stocks · Yahoo Finance first · CE/PE directional watchlist")
    c1, c2, c3 = st.columns(3)
    tf = c1.selectbox("Timeframe", list(PREBREAKOUT_TIMEFRAMES), index=0, key="p3_tf")
    vol = c2.selectbox("Minimum volume", ["1.5x", "2.0x"], index=0, key="p3_vol")
    atr = c3.selectbox("Minimum ATR %", ["0.25", "0.40", "0.50"], index=0, key="p3_atr")
    volume_multiplier = float(vol.replace("x", ""))
    atr_min_pct = float(atr)
    if st.checkbox("Auto refresh every 3 min", value=True, key="p3_auto"):
        st_autorefresh(interval=180000, key="p3_refresh")
    if st.button("Scan Page 3 now", key="p3_scan"):
        scan_ranked_page.clear()
    st.info(
        "CE BUY setups use bullish underlying conditions and +0.5% to +4.0% daily change. "
        "PE BUY setups use inverse bearish conditions and -0.5% to -4.0% daily change. "
        "This YFinance version does not yet read option-chain premium, Change in OI, OI, PCR or option volume; "
        "check F&O eligibility and the actual CE/PE contract before any trade."
    )
    with st.spinner("Scanning NIFTY 50 underlying stocks..."):
        records, received, total = scan_ranked_page(tf, volume_multiplier, atr_min_pct, 3)
    st.caption(f"Yahoo Finance · usable intraday data: {received}/{total}. Data may be delayed.")
    if records:
        frame = pd.DataFrame(records)
        for side in ["CE BUY", "PE BUY"]:
            subset = frame[frame["Option Side"] == side].copy()
            if not subset.empty:
                st.subheader(f"{side} candidates · {len(subset)}")
                subset = subset.sort_values(["_rank", "Quality Score", "Volume / Avg"], ascending=False)
                _column_resize_hint()
                st.dataframe(subset.drop(columns=["_rank"]), use_container_width=True, hide_index=True)
        with st.expander("All ranked Page 3 candidates"):
            _column_resize_hint()
            st.dataframe(frame.drop(columns=["_rank"]), use_container_width=True, hide_index=True)
    else:
        st.warning("No CE/PE directional candidates passed the filters at this scan.")


elif page == "Page 4 — BTST Scanner":
    st.title("URK Page 4 — BTST 5-Minute Scanner")
    st.caption("NIFTY 50 · Page 2 conditions · fixed 5-minute candles · first 5-minute ORB")
    c1, c2 = st.columns(2)
    vol = c1.selectbox("Minimum volume", ["1.5x", "2.0x"], index=0, key="p4_vol")
    atr = c2.selectbox("Minimum ATR %", ["0.25", "0.40", "0.50"], index=0, key="p4_atr")
    volume_multiplier = float(vol.replace("x", ""))
    atr_min_pct = float(atr)
    if st.checkbox("Auto refresh every 3 min", value=True, key="p4_auto"):
        st_autorefresh(interval=180000, key="p4_refresh")
    if st.button("Scan Page 4 now", key="p4_scan"):
        scan_ranked_page.clear()
    st.info(
        "Page 4 uses the same Page 2 daily-change filter (+0.5% to +4.0%), VWAP, SMA20/SMA50, "
        "EMA9/EMA21, RSI, ADX, +DI/-DI, MACD, ATR and volume conditions. The timeframe is fixed at 5 minutes. "
        "ORB is calculated from the first completed 09:15–09:20 candle only. Page 2 itself is unchanged. "
        "Signals are screening candidates, not guaranteed next-day gap-ups or profits."
    )
    with st.spinner("Scanning NIFTY 50 stocks using Page 2 conditions on 5-minute candles..."):
        records, received, total = scan_ranked_page("5m", volume_multiplier, atr_min_pct, 2, orb_5m=True)
        records = _add_page4_volume_momentum(records)
        # Keep the same Page 2 CE BUY confirmation and news columns.
        ce_records, _, _ = scan_ranked_page("5m", volume_multiplier, atr_min_pct, 3)
    st.caption(f"Yahoo Finance · fixed 5-minute timeframe · usable data: {received}/{total}. Data may be delayed.")
    if records:
        frame = pd.DataFrame(records)
        ce_buy_symbols = {row.get("Symbol") for row in ce_records
                          if row.get("Option Side") == "CE BUY" and row.get("Symbol")}
        frame["CE BUY"] = frame["Symbol"].isin(ce_buy_symbols)
        news_cache = {}
        for symbol in frame["Symbol"].dropna().unique():
            articles = fetch_company_news(symbol + ".NS", days=1)
            news_cache[symbol] = articles[0] if articles else None
        frame["Latest News (1 Day)"] = frame["Symbol"].map(
            lambda symbol: news_cache[symbol]["title"] if news_cache.get(symbol) else "No news in last 24 hours"
        )
        frame["News URL"] = frame["Symbol"].map(
            lambda symbol: news_cache[symbol]["link"] if news_cache.get(symbol) else ""
        )
        for label in ["CONFIRMED BREAKOUT — 100% conditions passed",
                      "NEAR BREAKOUT — high probability setup",
                      "PRE-BREAKOUT — watchlist",
                      "EXTENDED — avoid late entry"]:
            subset = frame[frame["Category"] == label].copy()
            if subset.empty:
                continue
            st.subheader(f"{label} · {len(subset)}")
            display_cols = ["Symbol", "CMP", "Resistance", "Volume / Avg", "VM", "ORB", "Supertrend",
                            "Daily Change %", "RSI", "ADX", "Quality Score", "Conditions Passed",
                            "Conditions", "Latest News (1 Day)", "News URL"]
            available_cols = [col for col in display_cols if col in subset.columns]
            subset["Symbol"] = subset.apply(
                lambda row: f"{row['Symbol']}  🟢 CE BUY" if row.get("CE BUY", False) else row["Symbol"], axis=1
            )
            styled = subset[available_cols].style.apply(
                lambda row: ["color: #16a34a; font-weight: 700"
                             if col == "Symbol" and pd.notna(row.get("Volume / Avg"))
                             and float(row.get("Volume / Avg")) >= 3.0 else "" for col in row.index], axis=1
            )
            _column_resize_hint()
            st.dataframe(styled, use_container_width=True, hide_index=True, column_config={
                "Volume / Avg": st.column_config.NumberColumn("Volume (x Avg)", format="%.2fx"),
                "RSI": st.column_config.NumberColumn("RSI", format="%.1f"),
                "ADX": st.column_config.NumberColumn("ADX", format="%.1f"),
                "CMP": st.column_config.NumberColumn("CMP", format="%.2f"),
                "Resistance": st.column_config.NumberColumn("Resistance", format="%.2f"),
                "News URL": st.column_config.LinkColumn("News link", display_text="Open"),
            })
    else:
        st.warning(
            f"No candidates passed the Page 2 conditions on 5-minute data. Usable data: {received}/{total}. "
            "Try again during NSE market hours."
        )


elif page == "Page 5 — BTST Backtest":
    st.title("URK Page 5 — BTST A/B Historical Backtest")
    st.caption("NIFTY 50 · Yahoo Finance daily candles · signal after close, entry at next trading day's open")
    c1, c2 = st.columns(2)
    months = c1.selectbox("Backtest period", [3, 6], index=0, format_func=lambda x: f"Last {x} months",
                          key="p5_months")
    vol = c2.selectbox("Minimum volume", ["1.5x", "2.0x"], index=0, key="p5_vol")
    volume_multiplier = float(vol.replace("x", ""))
    st.warning(
        "Important: this is a historical simulation, not a live recommendation. "
        "It reuses Page 4's daily BTST A/B signal conditions. Because this test uses daily Yahoo Finance candles, "
        "it cannot verify the first 15-minute high or the final-hour intraday condition. "
        "Brokerage, taxes, slippage and gaps during execution are not included."
    )
    if st.button("Run Page 5 Backtest", key="p5_run"):
        run_btst_backtest.clear()
        st.session_state["p5_backtest_run"] = True
    if st.session_state.get("p5_backtest_run", False):
        with st.spinner("Downloading NIFTY 50 historical data and testing BTST A/B..."):
            btst_trades, received, total = run_btst_backtest(months, volume_multiplier)
        st.caption(f"Yahoo Finance daily data · usable stocks: {received}/{total} · period: {months} months")
        if btst_trades.empty:
            st.warning("No A/B trades were found, or Yahoo Finance returned insufficient data. Try again later.")
        else:
            st.subheader("A — STRONG NEXT-OPEN")
            show_btst_backtest_summary(btst_trades, "A")
            st.subheader("B — MOMENTUM BTST")
            show_btst_backtest_summary(btst_trades, "B")
            st.subheader("Combined A + B")
            combined_returns = pd.to_numeric(btst_trades["Open to Close %"], errors="coerce").dropna()
            if len(combined_returns):
                m1, m2, m3 = st.columns(3)
                m1.metric("Total A+B trades", len(btst_trades))
                m2.metric("Combined win rate", f"{(combined_returns > 0).mean() * 100:.1f}%")
                m3.metric("Combined average return", f"{combined_returns.mean():.2f}%")
            st.download_button(
                "Download all A+B trades (CSV)",
                data=btst_trades.to_csv(index=False).encode("utf-8"),
                file_name="URK_BTST_AB_Backtest.csv",
                mime="text/csv",
                key="p5_download"
            )
            st.caption(
                "Interpretation: Open to Close % is the simulated next-session return from next day's open to close. "
                "Open to High/Low % show the day's range from the entry price; they are not booked profits/losses."
            )
