"""
Intraday scanner (upside / CE side) - 5 minute candles
Rule:
  1. 20 MA is below 50 MA
  2. Price crosses 20 MA upward (previous close <= 20 MA, latest close > 20 MA)

Data: yfinance (free, NSE data is delayed ~15 min). Swap get_data() later for Fyers/Dhan.

Run once:        python scanner.py
Run every 5 min: python scanner.py --loop
Telegram:        set BOT_TOKEN and CHAT_ID (env vars) or fill the two values below.
"""
import os
import sys
import time
from datetime import datetime

import pandas as pd
import requests
import yfinance as yf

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

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
CHAT_ID = os.getenv("CHAT_ID", "")

FAST, SLOW = 20, 50
INTERVAL = "5m"


def get_data(tickers):
    """Replace this function when the Fyers / Dhan feed is ready."""
    return yf.download(
        tickers,
        period="5d",
        interval=INTERVAL,
        group_by="ticker",
        progress=False,
        auto_adjust=False,
        threads=True,
    )


def scan():
    tickers = [s + ".NS" for s in SYMBOLS]
    data = get_data(tickers)
    hits = []
    for sym, t in zip(SYMBOLS, tickers):
        try:
            df = data[t].dropna(subset=["Close"])
        except KeyError:
            continue
        if len(df) < SLOW + 3:
            continue

        # ignore the candle that is still forming
        start = df.index[-1]
        if start + pd.Timedelta(minutes=5) > pd.Timestamp.now(tz=start.tz):
            df = df.iloc[:-1]

        close = df["Close"]
        ma20 = close.rolling(FAST).mean()
        ma50 = close.rolling(SLOW).mean()

        trend_ok = ma20.iloc[-1] < ma50.iloc[-1]
        crossed_up = close.iloc[-2] <= ma20.iloc[-2] and close.iloc[-1] > ma20.iloc[-1]
        if trend_ok and crossed_up:
            hits.append(
                {
                    "stock": sym,
                    "time": df.index[-1].strftime("%H:%M"),
                    "price": round(float(close.iloc[-1]), 2),
                    "ma20": round(float(ma20.iloc[-1]), 2),
                    "ma50": round(float(ma50.iloc[-1]), 2),
                }
            )
    return hits


def format_hits(hits):
    if not hits:
        return "No stocks match right now."
    lines = ["Scanner (5m): price crossed above 20 MA, 20 MA below 50 MA"]
    for h in hits:
        lines.append(
            f"{h['stock']}  {h['time']}  Price {h['price']}  20MA {h['ma20']}  50MA {h['ma50']}"
        )
    return "\n".join(lines)


def send_telegram(text):
    if not BOT_TOKEN or not CHAT_ID:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            data={"chat_id": CHAT_ID, "text": text},
            timeout=15,
        )
    except requests.RequestException as e:
        print("Telegram error:", e)


def run_once():
    hits = scan()
    text = format_hits(hits)
    print(datetime.now().strftime("%H:%M:%S"), "\n" + text + "\n")
    if hits:  # only alert when something matches
        send_telegram(text)


def seconds_to_next_candle():
    now = time.time()
    return 300 - (now % 300) + 10  # 10 sec after each 5-min mark


if __name__ == "__main__":
    run_once()
    if "--loop" in sys.argv:
        while True:
            time.sleep(seconds_to_next_candle())
            run_once()
