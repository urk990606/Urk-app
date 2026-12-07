import io
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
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
def fetch_company_news(symbol: str) -> list[dict]:
    """Fetch Google News RSS items for one NSE ticker, limited to the last 7 days."""
    ticker = symbol.replace(".NS", "").strip()
    query = requests.utils.quote(f'"{ticker}" NSE stock')
    url = (
        "https://news.google.com/rss/search?q="
        f"{query}%20when%3A7d&hl=en-IN&gl=IN&ceid=IN%3Aen"
    )
    try:
        response = requests.get(url, headers=HEADERS, timeout=12)
        response.raise_for_status()
        root = ET.fromstring(response.content)
        cutoff = datetime.now(timezone.utc) - timedelta(days=7)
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




# -------------------- PAGE 2: PRE-BREAKOUT SCANNER --------------------
PREBREAKOUT_TIMEFRAMES = {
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



st.set_page_config(page_title="URK BUY + Pre-Breakout Scanner", layout="wide")
st.title("URK Scanner")
page = st.radio("Select Scanner Page", ["Page 1 — URK BUY Scanner", "Page 2 — Pre-Breakout Scanner"], horizontal=True, key="scanner_page")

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
        "Minimum ATR (14) as % of stock price",
        ["0.25%", "0.40%", "0.50%"],
        index=0,
        help="Higher values select stocks with greater recent movement. Test each setting; a higher ATR does not mean a BUY signal is safer."
    )
    atr_min_pct = float(atr_choice.replace("%", ""))

    volume_choice = st.selectbox(
        "Volume spike threshold",
        ["1.5x average volume", "2x average volume"],
        index=0,
        help="Choose how much the latest completed candle's volume must exceed its 20-candle average."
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
        st.success(f"{len(hits)} BUY candidate(s)")
        show = hits[["Symbol"]].copy()
        show["Conditions passed"] = hits[selected].sum(axis=1) if selected else 0

        # Fetch news only for stocks that passed the selected scanner conditions.
        news_by_symbol = {}
        with st.spinner("Loading latest 7-day company news for BUY candidates..."):
            for symbol in show["Symbol"].tolist():
                news_by_symbol[symbol] = fetch_company_news(symbol + ".NS")

        def latest_news_title(symbol):
            items = news_by_symbol.get(symbol, [])
            return f'{items[0]["category"]}: {items[0]["title"]}' if items else "No Recent News"

        show["Top News (7 Days)"] = show["Symbol"].map(latest_news_title)
        show = show.sort_values("Conditions passed", ascending=False)
        st.dataframe(show, use_container_width=True, hide_index=True)

        st.subheader("Top Company News & Corporate Actions — Last 7 Days")
        st.caption("Up to 3 unique recent headlines per stock, newest first. RSS does not provide verified readership counts; material corporate announcements are prioritized.")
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

else:
    st.title("URK Pre-Breakout Scanner")
    st.caption("Separate scanner page · NIFTY 50 · Yahoo Finance data (may be delayed)")
    p1, p2, p3 = st.columns(3)
    tf_choice = p1.multiselect("Timeframes", list(PREBREAKOUT_TIMEFRAMES), default=["5m", "15m"], key="pre_tf")
    early_volume = p2.selectbox("Pre-Breakout volume", ["1.2x", "1.5x"], index=0, key="pre_vol")
    atr_choice2 = p3.selectbox("Minimum ATR %", ["0.25", "0.40", "0.50"], index=0, key="pre_atr")
    early_mult = float(early_volume.replace("x", ""))
    atr_min2 = float(atr_choice2)
    if st.checkbox("Auto refresh every 3 min", value=True, key="pre_auto"):
        st_autorefresh(interval=180000, key="pre_auto_refresh")
    if st.button("Scan Pre-Breakout now", key="pre_scan_now"):
        scan_prebreakout.clear()

    st.info("Pre-Breakout requires the completed candle to remain below the previous 20-candle high and within 0.5% of it. Confirmed Momentum requires a completed close above that high. These are screening signals, not trade instructions.")
    for tf in tf_choice:
        st.markdown(f"## {tf} scan")
        with st.spinner(f"Scanning NIFTY 50 on {tf}..."):
            records, received, total = scan_prebreakout(tf, early_mult, atr_min2)
        st.caption(f"Yahoo Finance · received usable data for {received} of {total} symbols. Intraday data can be delayed or unavailable.")
        if not records:
            st.warning("No usable data or no indicators available for this timeframe. Try again during market hours.")
            continue
        frame = pd.DataFrame(records)
        early = frame[frame["Pre-Breakout"]].copy()
        confirmed = frame[frame["Confirmed Momentum"]].copy()

        st.subheader(f"Pre-Breakout — {len(early)} stock(s)")
        if early.empty:
            st.info("No Pre-Breakout candidates at this scan.")
        else:
            early = early.sort_values(["Pre conditions passed", "Distance to breakout %"], ascending=[False, True])
            st.dataframe(early[["Symbol", "CMP", "Previous 20 High", "Distance to breakout %", "RSI", "Volume / Avg", "ATR %", "Pre conditions passed", "Pre conditions"]], use_container_width=True, hide_index=True)

        st.subheader(f"Confirmed Momentum — {len(confirmed)} stock(s)")
        if confirmed.empty:
            st.info("No Confirmed Momentum candidates at this scan.")
        else:
            confirmed = confirmed.sort_values("Confirmed conditions passed", ascending=False)
            st.dataframe(confirmed[["Symbol", "CMP", "Previous 20 High", "RSI", "Volume / Avg", "ATR %", "Confirmed conditions passed", "Confirmed conditions"]], use_container_width=True, hide_index=True)

        with st.expander(f"All scanned NIFTY 50 stocks — {tf}"):
            st.dataframe(frame[["Symbol", "CMP", "Pre-Breakout", "Pre conditions passed", "Confirmed Momentum", "Confirmed conditions passed"]].sort_values("Symbol"), use_container_width=True, hide_index=True)
