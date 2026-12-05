import io
import time

import numpy as np
import pandas as pd
import requests
import yfinance as yf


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


def scan(index_name: str = "Nifty 200"):
    hits = []
    for sym in load_symbols(index_name):
        try:
            df = yf.download(sym, interval="5m", period="5d", progress=False, auto_adjust=False)
            df.columns = df.columns.get_level_values(0)
            res = upside_signal(df.dropna())
            if res.get("signal"):
                hits.append(sym)
        except Exception as e:
            print("skip", sym, e)
        time.sleep(0.2)
    return hits


if __name__ == "__main__":
    for name in ["Nifty 50", "Nifty 100", "Nifty 200"]:
        print(name, scan(name))
