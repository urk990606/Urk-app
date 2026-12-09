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
def scan_ranked_page(tf: str, volume_multiplier: float, atr_min_pct: float, page: int):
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
                    signal["Symbol"] = ticker.replace(".NS", "")
                    results.append(signal)
                received += 1
            except Exception:
                continue
    results.sort(key=lambda x: (x["_rank"], x.get("Volume / Avg", 0), x["Quality Score"]),
                 reverse=True)
    return results, received, len(symbols)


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
def btst_daily_signal(raw: pd.DataFrame, volume_multiplier: float = 1.5):
    """Daily BTST setup using the latest available daily candle (may still be forming)."""
    if raw is None or raw.empty or len(raw) < 65:
        return {}
    d = raw.dropna(subset=["Open", "High", "Low", "Close", "Volume"]).copy()
    if len(d) < 60:
        return {}
    # Do not drop the latest row: during NSE hours it represents today's developing session.
    ind = add_indicators(d)
    ind["ema21"] = ind["Close"].ewm(span=21, adjust=False).mean()
    # MACD (12, 26, 9)
    ind["macd"] = ind["Close"].ewm(span=12, adjust=False).mean() - ind["Close"].ewm(span=26, adjust=False).mean()
    ind["macd_signal"] = ind["macd"].ewm(span=9, adjust=False).mean()
    # Money Flow Index (14)
    typical = (ind["High"] + ind["Low"] + ind["Close"]) / 3
    raw_flow = typical * ind["Volume"]
    direction = typical.diff()
    positive_flow = raw_flow.where(direction > 0, 0.0).rolling(14).sum()
    negative_flow = raw_flow.where(direction < 0, 0.0).rolling(14).sum()
    money_ratio = positive_flow / negative_flow.replace(0, np.nan)
    ind["mfi"] = 100 - (100 / (1 + money_ratio))
    ind.loc[(negative_flow == 0) & (positive_flow > 0), "mfi"] = 100.0
    ind.loc[(positive_flow == 0) & (negative_flow > 0), "mfi"] = 0.0
    n, prev = ind.iloc[-1], ind.iloc[-2]
    required = [n.Close, n.High, n.Low, n.Volume, n.ema9, n.ema21, n.ma20, n.ma50,
                n.rsi, n.adx, n.pdi, n.mdi, n.vol_avg, n.prev_high20,
                n.macd, n.macd_signal, n.mfi, prev.mfi, prev.macd,
                prev.ema9, prev.ema21]
    if any(pd.isna(x) for x in required) or n.vol_avg <= 0 or n.prev_high20 <= 0:
        return {}

    mas = [float(n.ema9), float(n.ema21), float(n.ma20), float(n.ma50)]
    ma_spread_pct = (max(mas) - min(mas)) / float(n.Close) * 100
    ma_compressed = ma_spread_pct <= 2.5
    ma_spread_series = (ind[["ema9", "ema21", "ma20", "ma50"]].max(axis=1) -
                        ind[["ema9", "ema21", "ma20", "ma50"]].min(axis=1)) / ind["Close"] * 100
    recent_compression = bool((ma_spread_series.iloc[-11:-1] <= 2.5).any())
    ma_turning_up = (n.ema9 > prev.ema9 and n.ema21 > prev.ema21)
    macd_bullish = n.macd > n.macd_signal
    macd_improving = n.macd > prev.macd
    mfi_rising = n.mfi > prev.mfi
    base_high = float(d["High"].iloc[-11:-1].max())
    base_low = float(d["Low"].iloc[-11:-1].min())
    base_range_pct = (base_high - base_low) / base_low * 100 if base_low > 0 else 999
    base_formed = base_range_pct <= 7.0
    resistance = float(n.prev_high20)
    distance_to_resistance = (resistance - float(n.Close)) / resistance * 100
    volume_ratio = float(n.Volume / n.vol_avg)
    close_strength = (float(n.Close) - float(n.Low)) / max(float(n.High) - float(n.Low), 1e-9)
    daily_change = (float(n.Close) / float(prev.Close) - 1) * 100 if prev.Close else 0.0

    # Circled chart pattern: four moving averages tighten together under/near price,
    # the base contracts, and short averages begin curling upward toward resistance.
    early_checks = {
        "EMA9 / EMA21 / SMA20 / SMA50 compressed (≤2.5%)": ma_compressed,
        "Base formation (last 10 sessions ≤7% range)": base_formed,
        "EMA9 and EMA21 turning upward": ma_turning_up,
        "Price above EMA9": n.Close > n.ema9,
        "Near 20-day resistance (within 3%)": 0 <= distance_to_resistance <= 3.0,
        "RSI 50–68": 50 <= n.rsi <= 68,
        "Volume at least 1.0x average": volume_ratio >= 1.0,
        "MACD bullish or improving": macd_bullish or macd_improving,
        "MFI above 50 and rising": n.mfi > 50 and mfi_rising,
    }
    early_core = all(early_checks[k] for k in (
        "EMA9 / EMA21 / SMA20 / SMA50 compressed (≤2.5%)",
        "Base formation (last 10 sessions ≤7% range)",
        "EMA9 and EMA21 turning upward",
        "Near 20-day resistance (within 3%)"))

    confirmed_checks = {
        "Recent MA compression before bullish expansion": recent_compression,
        "Close above previous 20-day resistance": n.Close > resistance,
        f"Volume at least {volume_multiplier:.1f}x average": volume_ratio >= volume_multiplier,
        "EMA9 > EMA21": n.ema9 > n.ema21,
        "EMA21 > SMA20": n.ema21 > n.ma20,
        "SMA20 > SMA50": n.ma20 > n.ma50,
        "RSI 55–72": 55 <= n.rsi <= 72,
        "MACD bullish": macd_bullish,
        "MFI above 60 and rising": n.mfi > 60 and mfi_rising,
        "ADX above 20 and +DI > -DI": n.adx > 20 and n.pdi > n.mdi,
        "Strong daily close (top 30% of candle)": close_strength >= 0.70,
    }
    confirmed = all(confirmed_checks.values())
    if confirmed:
        category, checks, rank = "DARK GREEN — CONFIRMED BTST", confirmed_checks, 2
    elif early_core and sum(early_checks.values()) >= 5:
        category, checks, rank = "LIGHT GREEN — EARLY BTST (MA COMPRESSION)", early_checks, 1
    else:
        return {}

    return {
        "Symbol": "", "Category": category,
        "CMP": round(float(n.Close), 2),
        "Resistance": round(resistance, 2),
        "Distance to Resistance %": round(float(distance_to_resistance), 2),
        "Daily Change %": round(float(daily_change), 2),
        "Volume / Avg": round(volume_ratio, 2),
        "RSI": round(float(n.rsi), 1), "ADX": round(float(n.adx), 1),
        "MACD": round(float(n.macd), 3), "MACD Signal": round(float(n.macd_signal), 3),
        "MFI": round(float(n.mfi), 1),
        "Recent Compression": "Yes" if recent_compression else "No",
        "MA Compression %": round(float(ma_spread_pct), 2),
        "Base Range %": round(float(base_range_pct), 2),
        "Quality Score": int(sum(checks.values())),
        "Conditions Passed": f"{sum(checks.values())}/{len(checks)}",
        "Conditions": ", ".join(k for k, v in checks.items() if v),
        "_rank": rank,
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
        except Exception:
            continue
        for ticker in batch:
            try:
                frame = _extract_ticker_frame(daily, ticker, len(batch))
                signal = btst_daily_signal(frame, volume_multiplier)
                if signal:
                    signal["Symbol"] = ticker.replace(".NS", "")
                    results.append(signal)
                if not frame.empty:
                    received += 1
            except Exception:
                continue
    # A symbol is assigned to exactly one tier: confirmed takes priority over early.
    unique = {}
    for row in results:
        old = unique.get(row["Symbol"])
        if old is None or row["_rank"] > old["_rank"]:
            unique[row["Symbol"]] = row
    results = list(unique.values())
    results.sort(key=lambda x: (x["_rank"], x["Quality Score"], x["Volume / Avg"]), reverse=True)
    return results, received, len(symbols)


st.set_page_config(page_title="URK BUY + Breakout Scanner", layout="wide")
st.title("URK Scanner")
page = st.radio(
    "Select Scanner Page",
    ["Page 1 — URK BUY Scanner", "Page 2 — Pre-Breakout Ranking", "Page 3 — Options Breakout", "Page 4 — BTST Scanner"],
    horizontal=True, key="scanner_page"
)

def _column_resize_hint():
    """Explain Streamlit's built-in manual column resizing for result tables."""
    st.caption("Column width: drag the right edge of any column heading left or right to adjust it manually.")


if page == "Page 1 — URK BUY Scanner":
    st.title("BUY Scanner (Momentum + Reversal)")
    strategy = st.radio("Strategy", list(STRATEGIES), horizontal=True)
    c1, c2 = st.columns(2)
    index_name = c1.selectbox("Index", ["Nifty 50", "Nifty 100", "Nifty 200"], index=2)
    tfs = c2.multiselect("Timeframes", list(TIMEFRAMES), default=["5m"])
    if st.checkbox("Auto refresh every 3 min", value=True):
        st_autorefresh(interval=180000, key="auto_refresh")
    if st.button("Scan now"):
        scan_cached.clear()

    st.subheader("ATR Volatility Filter")
    atr_choice = st.selectbox(
        "Minimum ATR (14) as % of stock price", ["0.25%", "0.40%", "0.50%"],
        index=0, help="Higher values select stocks with greater recent movement."
    )
    atr_min_pct = float(atr_choice.replace("%", ""))
    volume_choice = st.selectbox(
        "Volume spike threshold", ["1.5x average volume", "2x average volume"], index=0
    )
    volume_multiplier = 1.5 if volume_choice.startswith("1.5x") else 2.0
    st.subheader("Conditions (tick the ones you want)")
    selected = []
    cols = st.columns(2)
    for i, (key, label) in enumerate(LABELS.items()):
        if cols[i % 2].checkbox(label, value=key in STRATEGIES[strategy],
                                key=f"c_{strategy}_{key}"):
            selected.append(key)
    for tf in tfs:
        st.markdown(f"### {tf} candles")
        with st.spinner(f"Scanning {tf}..."):
            rows, ok, total = scan_cached(index_name, tf, atr_min_pct, volume_multiplier)
        st.caption(f"yfinance data (about 15 min delayed). Received {ok} of {total} stocks.")
        if ok == 0:
            st.error("No data received. Check internet/yfinance or the NSE list download.")
            continue
        df = pd.DataFrame(rows)
        mask = df[selected].all(axis=1) if selected else pd.Series(True, index=df.index)
        hits = df[mask]
        if hits.empty:
            st.info("No stock matches. Untick one or two conditions.")
            continue
        show = hits[["Symbol"]].copy()
        show["Conditions passed"] = hits[selected].sum(axis=1) if selected else 0
        news_by_symbol = {}
        with st.spinner("Loading latest 7-day company news for BUY candidates..."):
            for symbol in show["Symbol"].tolist():
                news_by_symbol[symbol] = fetch_company_news(symbol + ".NS")
        show["Top News (7 Days)"] = show["Symbol"].map(
            lambda symbol: f'{news_by_symbol[symbol][0]["category"]}: {news_by_symbol[symbol][0]["title"]}'
            if news_by_symbol.get(symbol) else "No Recent News"
        )
        show = show.sort_values("Conditions passed", ascending=False)
        _column_resize_hint()
        st.dataframe(show, use_container_width=True, hide_index=True)
        st.subheader("Top Company News & Corporate Actions — Last 7 Days")
        st.caption("Up to 3 unique recent headlines per stock, newest first.")
        for symbol in show["Symbol"].tolist():
            items = news_by_symbol.get(symbol, [])
            with st.expander(f"{symbol} — Top {len(items)} news item(s)"):
                if not items:
                    st.info("No Recent News found in the last 7 days.")
                else:
                    for item in items:
                        st.markdown(
                            f'**{item["category"]} · {item["date"]}**  \n'
                            f'[{item["title"]}]({item["link"]})  \n'
                            f'<small>Source: {item["source"]}</small>',
                            unsafe_allow_html=True,
                        )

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


else:
    st.title("URK Page 4 — BTST Scanner")
    st.caption("NIFTY 50 · Daily candles · Yahoo Finance · latest daily candle may still be forming during market hours")
    volume_choice = st.selectbox("Confirmed BTST minimum volume", ["1.5x", "2.0x"], index=1, key="p4_vol")
    volume_multiplier = float(volume_choice.replace("x", ""))
    if st.checkbox("Auto refresh every 5 min", value=True, key="p4_auto"):
        st_autorefresh(interval=300000, key="p4_refresh")
    if st.button("Scan Page 4 now", key="p4_scan"):
        scan_btst.clear()
    st.info(
        "DARK GREEN: completed breakout above 20-day resistance, recent circled-style MA compression "
        "followed by bullish expansion, selected volume, bullish MA stack, MACD, MFI, RSI/ADX and strong close. "
        "LIGHT GREEN: EMA/SMA compression, 10-session base formation, upward MA turn, MACD improving "
        "and MFI above 50 and rising near resistance. No Watch category. "
        "A live daily candle can change before market close; these are screening setups, not guaranteed BTST outcomes."
    )
    with st.spinner("Scanning NIFTY 50 daily charts for BTST setups..."):
        records, received, total = scan_btst(volume_multiplier)
    st.caption(f"Yahoo Finance daily data · usable data: {received}/{total}. Data may be delayed.")
    if records:
        frame = pd.DataFrame(records)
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
        for label in ["DARK GREEN — CONFIRMED BTST", "LIGHT GREEN — EARLY BTST (MA COMPRESSION)"]:
            subset = frame[frame["Category"] == label].copy()
            if not subset.empty:
                st.subheader(f"{label} · {len(subset)}")
                _column_resize_hint()
                st.dataframe(
                    subset.drop(columns=["_rank", "Category"]),
                    use_container_width=True, hide_index=True,
                    column_config={
                        "Volume / Avg": st.column_config.NumberColumn("Volume (x Avg)", format="%.2fx"),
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
            f"No BTST stocks matched the two Page 4 categories. Usable daily data: {received}/{total}. "
            "Only Dark Green confirmed and Light Green early MA-compression setups are displayed; "
            "all other stocks are excluded."
        )
