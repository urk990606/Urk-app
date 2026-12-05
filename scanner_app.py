import io
import time

import numpy as np
import pandas as pd
import requests
import streamlit as st
import yfinance as yf
from streamlit_autorefresh import st_autorefresh


def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """df: 5-min candles with columns Open, High, Low, Close, Volume and a datetime index."""
    df = df.copy()
    c, h, l, v = df["Close"], df["High"], df["Low"], df["Volume"]

    # Moving averages
    df["ma20"] = c.rolling(20).mean()
    df["ma50"] = c.rolling(50).mean()
    df["ema9"] = c.ewm(span=9, adjust=False).mean()

    # VWAP (resets every day)
    tp = (h + l + c) / 3
    day = df.index.date
    df["vwap"] = (tp * v).groupby(day).cumsum() / v.groupby(day).cumsum()

    # Bollinger Bands (20, 2) and band width
    sd = c.rolling(20).std()
    df["bb_up"] = df["ma20"] + 2 * sd
    df["bb_lo"] = df["ma20"] - 2 * sd
    df["bbw"] = (df["bb_up"] - df["bb_lo"]) / df["ma20"]

    # RSI (14)
    d = c.diff()
    gain = d.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-d.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    df["rsi"] = 100 - 100 / (1 + gain / loss.replace(0, np.nan))

    # ADX (14), +DI, -DI
    up, dn = h.diff(), -l.diff()
    plus_dm = np.where((up > dn) & (up > 0), up, 0.0)
    minus_dm = np.where((dn > up) & (dn > 0), dn, 0.0)
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / 14, adjust=False).mean()
    df["pdi"] = 100 * pd.Series(plus_dm, index=df.index).ewm(alpha=1 / 14, adjust=False).mean() / atr
    df["mdi"] = 100 * pd.Series(minus_dm, index=df.index).ewm(alpha=1 / 14, adjust=False).mean() / atr
    dx = 100 * (df["pdi"] - df["mdi"]).abs() / (df["pdi"] + df["mdi"])
    df["adx"] = dx.ewm(alpha=1 / 14, adjust=False).mean()

    df["vol_avg"] = v.rolling(20).mean()
    return df


def upside_signal(df: pd.DataFrame) -> dict:
    """Checks the LAST closed candle. Returns each condition and the final result."""
    df = add_indicators(df)
    if len(df) < 120:
        return {"signal": False}
    now, prev = df.iloc[-1], df.iloc[-2]

    # BB squeeze: in the last 12 candles, band width was in the lowest 20% of the last 100
    thresh = df["bbw"].iloc[-100:].quantile(0.20)
    squeeze = bool((df["bbw"].iloc[-12:] <= thresh).any())

    conds = {
        "ma20_below_ma50": now.ma20 < now.ma50,
        "cross_above_ma20": prev.Close <= prev.ma20 and now.Close > now.ma20,
        "above_vwap": now.Close > now.vwap,
        "above_ema9": now.Close > now.ema9,
        "ema9_rising": now.ema9 > prev.ema9,
        "ema9_above_ma20": now.ema9 > now.ma20,
        "rsi_above_50": now.rsi > 50,
        "squeeze_recent": squeeze,
        "adx_rising_above_20": now.adx > 20 and now.adx > prev.adx,
        "pdi_above_mdi": now.pdi > now.mdi,
        "volume_spike": now.Volume > 1.5 * now.vol_avg,
    }
    conds = {k: bool(v) for k, v in conds.items()}
    conds["signal"] = all(conds.values())
    return conds


BASE = "https://nsearchives.nseindia.com/content/indices/"
FILES = {"Nifty 50": "ind_nifty50list.csv",
         "Nifty 100": "ind_nifty100list.csv",
         "Nifty 200": "ind_nifty200list.csv"}
HEADERS = {"User-Agent": "Mozilla/5.0"}


def load_symbols(index_name: str) -> list[str]:
    """Official NSE list; falls back to a local file like nifty200.csv (column: Symbol)."""
    try:
        r = requests.get(BASE + FILES[index_name], headers=HEADERS, timeout=15)
        r.raise_for_status()
        df = pd.read_csv(io.StringIO(r.text))
    except Exception:
        df = pd.read_csv(FILES[index_name].replace("ind_", "").replace("list", ""))
    return [s.strip() + ".NS" for s in df["Symbol"]]


LABELS = {
    "ma20_below_ma50": "20 MA below 50 MA",
    "cross_above_ma20": "Price crosses above 20 MA",
    "above_vwap": "Price above VWAP",
    "above_ema9": "Price above 9 EMA",
    "ema9_rising": "9 EMA rising",
    "ema9_above_ma20": "9 EMA above 20 MA",
    "rsi_above_50": "RSI above 50",
    "squeeze_recent": "Recent BB squeeze",
    "adx_rising_above_20": "ADX above 20 and rising",
    "pdi_above_mdi": "+DI above -DI",
    "volume_spike": "Volume 1.5x average",
}


def scan(index_name: str = "Nifty 200"):
    syms = load_symbols(index_name)
    rows, ok = [], 0
    for i in range(0, len(syms), 40):
        chunk = syms[i:i + 40]
        try:
            data = yf.download(chunk, interval="5m", period="5d", group_by="ticker",
                               progress=False, auto_adjust=False, threads=True)
        except Exception:
            continue
        for s in chunk:
            try:
                res = upside_signal(data[s].dropna())
                if "ma20_below_ma50" not in res:
                    continue
                ok += 1
                row = {"Symbol": s.replace(".NS", "")}
                row.update({k: bool(res[k]) for k in LABELS})
                rows.append(row)
            except Exception:
                pass
    return rows, ok, len(syms)


@st.cache_data(ttl=290, show_spinner=False)
def scan_cached(index_name: str):
    return scan(index_name)


@st.cache_resource
def sent_store():
    return set()


def send_telegram(text: str):
    """Optional. Needs TELEGRAM_TOKEN and TELEGRAM_CHAT_IDS (list) in Streamlit Secrets."""
    try:
        token = st.secrets["TELEGRAM_TOKEN"]
        chat_ids = st.secrets["TELEGRAM_CHAT_IDS"]
    except Exception:
        return
    for cid in chat_ids:
        try:
            requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          data={"chat_id": cid, "text": text}, timeout=10)
        except Exception:
            pass


st.set_page_config(page_title="5m Scanner", layout="wide")
st.title("5-min Upside Scanner")
index_name = st.selectbox("Index", ["Nifty 50", "Nifty 100", "Nifty 200"], index=2)
auto = st.checkbox("Auto refresh every 5 min", value=True)
if auto:
    st_autorefresh(interval=300000, key="auto_refresh")
if st.button("Scan now"):
    scan_cached.clear()

st.subheader("Conditions (tick the ones you want)")
selected = []
cols = st.columns(2)
for i, (key, label) in enumerate(LABELS.items()):
    if cols[i % 2].checkbox(label, value=True, key="c_" + key):
        selected.append(key)

with st.spinner("Scanning..."):
    rows, ok, total = scan_cached(index_name)

st.caption(f"Data: yfinance (about 15 min delayed). Data received for {ok} of {total} stocks.")
if ok == 0:
    st.error("No stock data received. Check the internet/yfinance, or the NSE list download.")

df = pd.DataFrame(rows)
if not df.empty:
    if selected:
        mask = df[selected].all(axis=1)
    else:
        mask = pd.Series(True, index=df.index)
    hits = df[mask]
    if hits.empty:
        st.info("No stock matches the ticked conditions. Untick one or two and check again.")
    else:
        st.success(f"{len(hits)} stock(s) match the ticked conditions")
        show = hits[["Symbol"]].copy()
        show["Conditions passed"] = hits[list(LABELS)].sum(axis=1)
        st.dataframe(show.sort_values("Conditions passed", ascending=False),
                     use_container_width=True)
        today = pd.Timestamp.now(tz="Asia/Kolkata").date()
        new = [h for h in hits["Symbol"] if (h, today) not in sent_store()]
        if new:
            send_telegram("5m upside signal (" + index_name + "): " + ", ".join(new))
            for h in new:
                sent_store().add((h, today))
