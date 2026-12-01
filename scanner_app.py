"""
Streamlit scanner (upside / CE side) - 15 minute candles
Rule: 20 MA below 50 MA, price crosses above 20 MA (previous close <= 20 MA, latest close > 20 MA),
and RSI(14) above 50

Data: yfinance (free, NSE data is delayed ~15 min). Swap get_data() later for Fyers/Dhan.
Telegram (optional): add BOT_TOKEN and CHAT_ID in Streamlit "Secrets".
"""
import os

import pandas as pd
import requests
import streamlit as st
import yfinance as yf
from streamlit_autorefresh import st_autorefresh

# ---- Edit this list: Nifty 50 (verify current constituents), add Nifty 100 later ----
SYMBOLS = [
    "ADANIENT", "ADANIPORTS", "APOLLOHOSP", "ASIANPAINT", "AXISBANK",
    "BAJAJ-AUTO", "BAJFINANCE", "BAJAJFINSV", "BEL", "BHARTIARTL",
    "CIPLA", "COALINDIA", "DRREDDY", "EICHERMOT", "ETERNAL",
    "GRASIM", "HCLTECH", "HDFCBANK", "HDFCLIFE", "HINDALCO",
    "HINDUNILVR", "ICICIBANK", "INFY", "ITC", "JIOFIN",
    "JSWSTEEL", "KOTAKBANK", "LT", "M&M", "MARUTI",
    "NESTLEIND", "NTPC", "ONGC", "POWERGRID", "RELIANCE",
    "SBILIFE", "SBIN", "SHRIRAMFIN", "SUNPHARMA", "TATACONSUMER",
    "TATASTEEL", "TCS", "TECHM", "TITAN", "TRENT",
    "ULTRACEMCO", "WIPRO",
]

FAST, SLOW = 20, 50
INTERVAL = "15m"
CANDLE_MIN = 15
RSI_LEN, RSI_MIN = 14, 50


def rsi(close, length=RSI_LEN):
    """Wilder RSI"""
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / length, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / length, adjust=False).mean()
    rs = gain / loss.replace(0, float("nan"))
    return 100 - 100 / (1 + rs)


def secret(name):
    try:
        return st.secrets[name]
    except Exception:
        return os.getenv(name, "")


BOT_TOKEN = secret("BOT_TOKEN")
CHAT_ID = secret("CHAT_ID")


@st.cache_resource
def sent_alerts():
    return set()  # remembers which (stock, candle time) alerts were already sent


def get_data(tickers):
    """Replace this function when the Fyers / Dhan feed is ready."""
    return yf.download(
        tickers, period="10d", interval=INTERVAL, group_by="ticker",
        progress=False, auto_adjust=False, threads=True,
    )


@st.cache_data(ttl=240, show_spinner="Scanning...")
def scan():
    tickers = [s + ".NS" for s in SYMBOLS]
    data = get_data(tickers)
    hits, checked = [], 0
    for sym, t in zip(SYMBOLS, tickers):
        try:
            df = data[t].dropna(subset=["Close"])
        except KeyError:
            continue
        if len(df) < SLOW + 3:
            continue
        checked += 1

        start = df.index[-1]  # ignore the candle that is still forming
        if start + pd.Timedelta(minutes=CANDLE_MIN) > pd.Timestamp.now(tz=start.tz):
            df = df.iloc[:-1]

        close = df["Close"]
        ma20 = close.rolling(FAST).mean()
        ma50 = close.rolling(SLOW).mean()
        rsi_now = rsi(close).iloc[-1]
        trend_ok = ma20.iloc[-1] < ma50.iloc[-1]
        crossed_up = close.iloc[-2] <= ma20.iloc[-2] and close.iloc[-1] > ma20.iloc[-1]
        rsi_ok = rsi_now > RSI_MIN
        if trend_ok and crossed_up and rsi_ok:
            hits.append({
                "Stock": sym,
                "Candle": df.index[-1].strftime("%d %b %H:%M"),
                "Price": round(float(close.iloc[-1]), 2),
                "20 MA": round(float(ma20.iloc[-1]), 2),
                "50 MA": round(float(ma50.iloc[-1]), 2),
                "RSI": round(float(rsi_now), 1),
            })
    return hits, checked


def send_telegram(hits):
    if not BOT_TOKEN or not CHAT_ID:
        return False
    done = sent_alerts()
    new = [h for h in hits if (h["Stock"], h["Candle"]) not in done]
    if not new:
        return False
    lines = [f"Scanner ({INTERVAL}): price crossed above 20 MA, 20 MA below 50 MA, RSI above {RSI_MIN}"]
    for h in new:
        lines.append(f"{h['Stock']}  {h['Candle']}  Price {h['Price']}  20MA {h['20 MA']}  50MA {h['50 MA']}  RSI {h['RSI']}")
    try:
        requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            data={"chat_id": CHAT_ID, "text": "\n".join(lines)}, timeout=15,
        )
        done.update((h["Stock"], h["Candle"]) for h in new)
        return True
    except requests.RequestException:
        return False


st.set_page_config(page_title="15m Scanner", layout="wide")
st_autorefresh(interval=5 * 60 * 1000, key="refresh")  # reload every 5 minutes

st.title("Intraday Scanner - 15m")
st.caption("20 MA below 50 MA, price crosses above 20 MA, RSI above 50. Data: yfinance (about 15 min delayed).")

if st.button("Scan now"):
    scan.clear()

try:
    hits, checked = scan()
    st.write(f"Stocks checked: {checked} of {len(SYMBOLS)}")
    if hits:
        st.dataframe(pd.DataFrame(hits), use_container_width=True, hide_index=True)
        if send_telegram(hits):
            st.success("Telegram alert sent")
    else:
        st.info("No stocks match right now.")
except Exception as e:
    st.error(f"Scan failed: {e}")
