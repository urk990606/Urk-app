"""
Streamlit scanner (upside / CE side) - 15 minute candles
Rule: EMA 20 below EMA 50 by at least 10 points, price crosses above EMA 20
(previous close <= EMA 20, latest close > EMA 20), and RSI(14) above 50

Universe: choose Nifty 50 / 100 / 200 on the page.
Symbol lists are read, in this order, from:
  1. a CSV file in the repo (ind_nifty100list.csv / ind_nifty200list.csv / ind_nifty50list.csv)
  2. the NSE website (auto, always the latest constituents)
  3. built-in Nifty 50 list (only for Nifty 50)

Data: yfinance (free, NSE data is delayed ~15 min). Swap get_data() later for Fyers/Dhan.
Telegram (optional): add BOT_TOKEN and CHAT_ID in Streamlit "Secrets".
"""
import io
import os

import pandas as pd
import requests
import streamlit as st
import yfinance as yf
from streamlit_autorefresh import st_autorefresh

FAST, SLOW = 20, 50
INTERVAL = "15m"
CANDLE_MIN = 15
RSI_LEN, RSI_MIN = 14, 50
CHUNK = 50  # tickers per yfinance request

INDEX_FILES = {
    "Nifty 50": "ind_nifty50list.csv",
    "Nifty 100": "ind_nifty100list.csv",
    "Nifty 200": "ind_nifty200list.csv",
}
URLS = [
    "https://nsearchives.nseindia.com/content/indices/{f}",
    "https://www.niftyindices.com/IndexConstituent/{f}",
]
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "text/csv,*/*",
    "Referer": "https://www.niftyindices.com/",
}

# Built-in fallback (Nifty 50) - constituents change, so prefer the CSV / NSE list
NIFTY50_FALLBACK = [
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


def secret(name):
    try:
        return st.secrets[name]
    except Exception:
        return os.getenv(name, "")


BOT_TOKEN = secret("BOT_TOKEN")
CHAT_ID = secret("CHAT_ID")


def rsi(close, length=RSI_LEN):
    """Wilder RSI"""
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / length, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / length, adjust=False).mean()
    rs = gain / loss.replace(0, float("nan"))
    return 100 - 100 / (1 + rs)


def symbols_from_df(df):
    col = next((c for c in df.columns if c.strip().lower() == "symbol"), None)
    if col is None:
        return []
    return [s.strip() for s in df[col].dropna().astype(str)]


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def load_symbols(index_name):
    """returns (symbols, source)"""
    f = INDEX_FILES[index_name]
    if os.path.exists(f):
        syms = symbols_from_df(pd.read_csv(f))
        if syms:
            return syms, f"{f} (repo file)"
    for u in URLS:
        try:
            r = requests.get(u.format(f=f), headers=HEADERS, timeout=20)
            r.raise_for_status()
            syms = symbols_from_df(pd.read_csv(io.StringIO(r.text)))
            if syms:
                return syms, "NSE website"
        except Exception:
            continue
    if index_name == "Nifty 50":
        return NIFTY50_FALLBACK, "built-in list"
    return [], ""


@st.cache_resource
def sent_alerts():
    return set()  # remembers which (stock, candle time) alerts were already sent


def get_data(tickers):
    """Replace this function when the Fyers / Dhan feed is ready. Returns {ticker: DataFrame}."""
    out = {}
    for i in range(0, len(tickers), CHUNK):
        part = tickers[i:i + CHUNK]
        try:
            data = yf.download(
                part, period="10d", interval=INTERVAL, group_by="ticker",
                progress=False, auto_adjust=False, threads=True,
            )
        except Exception:
            continue
        for t in part:
            try:
                out[t] = data[t].dropna(subset=["Close"])
            except KeyError:
                continue
    return out


@st.cache_data(ttl=240, show_spinner="Scanning...")
def scan(symbols):
    tickers = [s + ".NS" for s in symbols]
    data = get_data(tickers)
    hits, checked = [], 0
    for sym, t in zip(symbols, tickers):
        df = data.get(t)
        if df is None or len(df) < SLOW + 3:
            continue
        checked += 1

        start = df.index[-1]  # ignore the candle that is still forming
        if start + pd.Timedelta(minutes=CANDLE_MIN) > pd.Timestamp.now(tz=start.tz):
            df = df.iloc[:-1]

        close = df["Close"]
        ema20 = close.ewm(span=FAST, adjust=False).mean()
        ema50 = close.ewm(span=SLOW, adjust=False).mean()
        rsi_now = rsi(close).iloc[-1]

        # Required trend separation: EMA 50 must be at least 10 price points
        # above EMA 20. This also enforces EMA 20 < EMA 50.
        ema_gap = float(ema50.iloc[-1] - ema20.iloc[-1])
        trend_ok = ema_gap >= 10
        crossed_up = close.iloc[-2] <= ema20.iloc[-2] and close.iloc[-1] > ema20.iloc[-1]
        rsi_ok = rsi_now > RSI_MIN
        if trend_ok and crossed_up and rsi_ok:
            hits.append({
                "Stock": sym,
                "Candle": df.index[-1].strftime("%d %b %H:%M"),
                "Price": round(float(close.iloc[-1]), 2),
                "20 EMA": round(float(ema20.iloc[-1]), 2),
                "50 EMA": round(float(ema50.iloc[-1]), 2),
                "EMA Gap": round(ema_gap, 2),
                "RSI": round(float(rsi_now), 1),
            })
    return hits, checked


def telegram_send_text(message):
    """Send a Telegram message and verify Telegram's API response."""
    if not BOT_TOKEN or not CHAT_ID:
        return False, "BOT_TOKEN or CHAT_ID is missing from Streamlit Secrets."
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            data={"chat_id": CHAT_ID, "text": message},
            timeout=20,
        )
        response.raise_for_status()
        result = response.json()
        if result.get("ok") is True:
            return True, "Telegram message delivered."
        return False, result.get("description", "Telegram API rejected the message.")
    except requests.RequestException as exc:
        return False, f"Telegram connection failed: {type(exc).__name__}: {exc}"


def send_telegram(hits):
    if not BOT_TOKEN or not CHAT_ID:
        return False, "BOT_TOKEN or CHAT_ID is missing."
    done = sent_alerts()
    new = [h for h in hits if (h["Stock"], h["Candle"]) not in done]
    if not new:
        return False, "These candle alerts were already sent."

    lines = [
        f"URK Screener | {INTERVAL}",
        f"Rule: EMA 20 below EMA 50 by >= 10 points + close crossed above EMA 20 + RSI > {RSI_MIN}",
        "",
    ]
    for h in new:
        lines.append(
            f"{h['Stock']} | {h['Candle']} | Price {h['Price']} | "
            f"20EMA {h['20 EMA']} | 50EMA {h['50 EMA']} | "
            f"Gap {h['EMA Gap']} | RSI {h['RSI']}"
        )

    batches, current = [], ""
    for line in lines:
        candidate = current + "\n" + line if current else line
        if len(candidate) > 3500 and current:
            batches.append(current)
            current = line
        else:
            current = candidate
    if current:
        batches.append(current)

    for batch in batches:
        ok, detail = telegram_send_text(batch)
        if not ok:
            return False, detail

    done.update((h["Stock"], h["Candle"]) for h in new)
    return True, f"{len(new)} signal(s) sent to Telegram."


def test_telegram():
    return telegram_send_text(
        "URK Screener: Telegram connection test successful. "
        "This is a test message; stock alerts will appear here."
    )


st.set_page_config(page_title="15m Scanner", layout="wide")
st_autorefresh(interval=5 * 60 * 1000, key="refresh")  # reload every 5 minutes

st.title("Intraday Scanner - 15m")
st.caption("EMA 20 below EMA 50 by at least 10 points, price crosses above EMA 20, RSI above 50. Data: yfinance (about 15 min delayed).")

index_name = st.radio("Stocks", list(INDEX_FILES), index=2, horizontal=True)

if st.button("Scan now"):
    scan.clear()

symbols, source = load_symbols(index_name)
if not symbols:
    st.error(
        f"{index_name} list could not be loaded from the NSE website. "
        f"Download the list (CSV) from niftyindices.com, save it as {INDEX_FILES[index_name]} "
        "in your GitHub repo (same folder as this app), and reboot the app."
    )
    st.stop()

st.caption(f"{index_name}: {len(symbols)} stocks (list from {source})")

with st.expander("Telegram connection", expanded=False):
    if BOT_TOKEN and CHAT_ID:
        st.success("BOT_TOKEN and CHAT_ID are configured.")
        if st.button("Send Telegram test message"):
            ok, detail = test_telegram()
            if ok:
                st.success(detail)
            else:
                st.error(detail)
    else:
        st.warning("Add BOT_TOKEN and CHAT_ID in Streamlit Secrets before enabling Telegram alerts.")
    st.caption(
        "For a private channel, add the bot as an administrator and allow it to post messages. "
        "CHAT_ID must be the private channel's numeric ID (often starts with -100)."
    )


try:
    hits, checked = scan(tuple(symbols))
    st.write(f"Stocks checked: {checked} of {len(symbols)}")
    if hits:
        st.dataframe(pd.DataFrame(hits), use_container_width=True, hide_index=True)
        sent, detail = send_telegram(hits)
        if sent:
            st.success(detail)
        elif "already" not in detail:
            st.warning(f"Telegram alert not sent: {detail}")
    else:
        st.info("No stocks match right now.")
except Exception as e:
    st.error(f"Scan failed: {e}")
