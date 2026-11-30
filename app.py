import streamlit as st
import requests
import pandas as pd
import numpy as np
import plotly.graph_objects as go
from datetime import datetime, timezone
import time
import io
import wave
import math

st.set_page_config(page_title="BTC Live Paper Trading", page_icon="📈", layout="wide")
st.title("📈 BTCUSDT Live Paper Trading")
st.caption("Paper trading only — no real orders. Public BTCUSDT data from Binance market-data endpoint.")

API = "https://data-api.binance.vision/api/v3/klines"
PRICE_API = "https://data-api.binance.vision/api/v3/ticker/price"
TF_OPTIONS = {"1 minute": "1min", "3 minutes": "3min", "5 minutes": "5min", "15 minutes": "15min"}

def get_1m_data(limit=1000):
    r = requests.get(API, params={"symbol":"BTCUSDT", "interval":"1m", "limit":limit}, timeout=12)
    r.raise_for_status()
    raw = r.json()
    cols = ["open_time","open","high","low","close","volume","close_time","quote_volume",
            "trades","taker_base","taker_quote","ignore"]
    df = pd.DataFrame(raw, columns=cols)
    for c in ["open","high","low","close","volume"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["open_time"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
    df["close_time"] = pd.to_datetime(df["close_time"], unit="ms", utc=True)
    df = df.set_index("open_time").sort_index()
    return df[["open","high","low","close","volume","close_time"]]

def resample_data(df, minutes):
    rule = f"{minutes}min"
    out = df.resample(rule, origin="epoch").agg({
        "open":"first", "high":"max", "low":"min", "close":"last",
        "volume":"sum", "close_time":"last"
    }).dropna()
    return out

def add_indicators(df):
    d = df.copy()
    d["ema9"] = d["close"].ewm(span=9, adjust=False).mean()
    d["ema21"] = d["close"].ewm(span=21, adjust=False).mean()
    delta = d["close"].diff()
    gains = delta.clip(lower=0)
    losses = -delta.clip(upper=0)
    avg_gain = gains.ewm(alpha=1/14, min_periods=14, adjust=False).mean()
    avg_loss = losses.ewm(alpha=1/14, min_periods=14, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    d["rsi"] = 100 - (100/(1+rs))
    d.loc[(avg_loss == 0) & (avg_gain > 0), "rsi"] = 100
    d.loc[(avg_gain == 0) & (avg_loss > 0), "rsi"] = 0
    return d

def make_beep(freq=880, dur=0.22):
    sr = 22050
    n = int(sr*dur)
    samples = bytearray()
    for i in range(n):
        v = int(12000 * math.sin(2*math.pi*freq*i/sr))
        samples += int(v).to_bytes(2, byteorder="little", signed=True)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
        w.writeframes(samples)
    return buf.getvalue()

def beep():
    st.audio(make_beep(), format="audio/wav", autoplay=True)

if "bot_running" not in st.session_state:
    st.session_state.bot_running = False
if "position" not in st.session_state:
    st.session_state.position = None
if "trigger" not in st.session_state:
    st.session_state.trigger = None
if "trades" not in st.session_state:
    st.session_state.trades = []
if "last_entry_beep" not in st.session_state:
    st.session_state.last_entry_beep = False
if "last_exit_beep" not in st.session_state:
    st.session_state.last_exit_beep = False

ctrl1, ctrl2 = st.columns(2)
with ctrl1:
    if st.button("▶️ Bot Start", type="primary", use_container_width=True):
        st.session_state.bot_running = True
with ctrl2:
    if st.button("⏹ Bot Stop", use_container_width=True):
        st.session_state.bot_running = False
        st.session_state.trigger = None
st.markdown("**Bot status:** " + ("🟢 RUNNING" if st.session_state.bot_running else "🔴 STOPPED"))

tf_label = st.selectbox("Chart timeframe", list(TF_OPTIONS.keys()), index=1)
minutes = int(TF_OPTIONS[tf_label].replace("min",""))
refresh_seconds = st.select_slider("Refresh interval (seconds)", options=[2,3,5,10], value=3)
st.caption("Signal is evaluated using the most recently completed selected-timeframe candle. Entry trigger is its high. Start enables trading logic; Stop pauses entry and automatic TSL/exit monitoring.")

try:
    df1 = get_1m_data(1000)
    price_data = requests.get(PRICE_API, params={"symbol":"BTCUSDT"}, timeout=10)
    price_data.raise_for_status()
    live_price = float(price_data.json()["price"])
    now_utc = pd.Timestamp.now(tz="UTC")

    # Drop current, still-forming 1m candle for trail calculations.
    closed_1m = df1[df1["close_time"] < now_utc]
    tf_data = resample_data(df1, minutes)
    # Exclude any selected-timeframe candle whose close_time is in the future.
    closed_tf = tf_data[tf_data["close_time"] < now_utc]
    indicators = add_indicators(closed_tf)
    if len(indicators) < 20 or len(closed_1m) < 2:
        st.warning("Indicator data is warming up. Refresh in a moment.")
        st.stop()

    signal_candle = indicators.iloc[-1]
    signal_time = indicators.index[-1]
    is_green = signal_candle["close"] > signal_candle["open"]
    setup_ok = (signal_candle["close"] > signal_candle["ema9"]) and (signal_candle["close"] > signal_candle["ema21"]) and (signal_candle["ema9"] > signal_candle["ema21"]) and (signal_candle["rsi"] > 50) and is_green
    short_setup_ok = (signal_candle["close"] < signal_candle["ema9"]) and (signal_candle["close"] < signal_candle["ema21"]) and (signal_candle["ema9"] < signal_candle["ema21"]) and (signal_candle["rsi"] < 50) and (signal_candle["close"] < signal_candle["open"])

    # Track the current setup from the last closed timeframe candle.
    setup_key = str(signal_time)
    if st.session_state.bot_running and st.session_state.position is None:
        if setup_ok or short_setup_ok:
            direction = "LONG" if setup_ok else "SHORT"
            if st.session_state.trigger is None or st.session_state.trigger.get("key") != setup_key:
                st.session_state.trigger = {"key": setup_key, "high": float(signal_candle["high"]),
                                           "low": float(signal_candle["low"]), "time": signal_time,
                                           "direction": direction}
        else:
            # Only clear if the latest closed candle no longer meets the setup.
            st.session_state.trigger = None

    # Entry on price crossing above the setup candle high.
    if st.session_state.bot_running and st.session_state.position is None and st.session_state.trigger is not None:
        trigger_high = st.session_state.trigger["high"]
        trigger_low = st.session_state.trigger["low"]
        direction = st.session_state.trigger.get("direction", "LONG")
        trigger_condition = live_price > trigger_high if direction == "LONG" else live_price < trigger_low
        if trigger_condition:
            st.session_state.position = {
                "entry": live_price, "entry_time": now_utc,
                "entry_1m_open": closed_1m.index[-1],
                "tsl": None, "setup_high": trigger_high, "setup_low": trigger_low, "tf": minutes,
                "direction": direction
            }
            st.session_state.trigger = None
            beep()
            st.session_state.last_entry_beep = True

    # Update TSL only from completed 1-minute candles that finish after entry.
    pos = st.session_state.position
    exit_now = False
    if pos is not None:
        trail_candidates = closed_1m[closed_1m.index > pos["entry_1m_open"]]
        if len(trail_candidates):
            last_1m = trail_candidates.iloc[-1]
            new_tsl = float(last_1m["low"] if pos.get("direction", "LONG") == "LONG" else last_1m["high"])
            if pos["tsl"] is None:
                pos["tsl"] = new_tsl
            else:
                pos["tsl"] = max(float(pos["tsl"]), new_tsl) if pos.get("direction", "LONG") == "LONG" else min(float(pos["tsl"]), new_tsl)
        stop_hit = False
        if pos["tsl"] is not None:
            stop_hit = (live_price <= pos["tsl"]) if pos.get("direction", "LONG") == "LONG" else (live_price >= pos["tsl"])
        if pos["tsl"] is not None and stop_hit:
            exit_now = True
            exit_price = live_price
            pnl = (exit_price - float(pos["entry"])) if pos.get("direction", "LONG") == "LONG" else (float(pos["entry"]) - exit_price)
            st.session_state.trades.append({
                "Entry time": str(pos["entry_time"]),
                "Exit time": str(now_utc),
                "Entry": float(pos["entry"]),
                "Exit": float(exit_price),
                "TSL": float(pos["tsl"]),
                "P&L (USDT)": float(pnl),
                "TF (min)": int(pos["tf"])
            })
            st.session_state.position = None
            st.session_state.trigger = None
            beep()
            st.session_state.last_exit_beep = True

    # Status metrics
    c1,c2,c3,c4 = st.columns(4)
    c1.metric("BTCUSDT live price", f"${live_price:,.2f}")
    c2.metric("EMA 9 / 21", f"${signal_candle['ema9']:,.2f} / ${signal_candle['ema21']:,.2f}")
    c3.metric("RSI (14)", f"{signal_candle['rsi']:.2f}")
    c4.metric(f"{minutes}-min candle", "GREEN" if is_green else "RED")

    st.subheader("Signal conditions (last completed candle)")
    st.write("Price above EMA9:", "✅" if signal_candle["close"] > signal_candle["ema9"] else "❌")
    st.write("Price above EMA21:", "✅" if signal_candle["close"] > signal_candle["ema21"] else "❌")
    st.write("EMA9 above EMA21 (long):", "✅" if signal_candle["ema9"] > signal_candle["ema21"] else "❌")
    st.write("EMA9 below EMA21 (short):", "✅" if signal_candle["ema9"] < signal_candle["ema21"] else "❌")
    st.write("Short setup ready:", "🟠" if short_setup_ok else "⚪")
    st.write("RSI above 50:", "✅" if signal_candle["rsi"] > 50 else "❌")
    st.write("Green candle:", "✅" if is_green else "❌")
    st.write("Setup ready:", "🟢" if setup_ok else "⚪")
    if st.session_state.trigger:
        st.info(f"Breakout watch: candle high ${st.session_state.trigger['high']:,.2f} — enter on price crossing above this level.")
    elif st.session_state.position is None:
        st.caption("No active breakout setup currently.")

    if st.session_state.position:
        pos = st.session_state.position
        m1,m2,m3 = st.columns(3)
        m1.metric("Paper entry", f"${pos['entry']:,.2f}")
        m2.metric("Trailing SL (1-min)", "Waiting for next completed 1-min candle" if pos["tsl"] is None else f"${pos['tsl']:,.2f}")
        m3.metric("Unrealized P&L", f"${live_price-pos['entry']:,.2f}")
        if st.button("Manual Paper Exit", type="primary"):
            exit_price = live_price
            pnl = (exit_price - float(pos["entry"])) if pos.get("direction", "LONG") == "LONG" else (float(pos["entry"]) - exit_price)
            st.session_state.trades.append({
                "Entry time": str(pos["entry_time"]),
                "Exit time": str(now_utc),
                "Entry": float(pos["entry"]),
                "Exit": float(exit_price),
                "TSL": float(pos["tsl"]) if pos["tsl"] is not None else np.nan,
                "P&L (USDT)": float(pnl),
                "TF (min)": int(pos["tf"]),
                "Exit reason": "Manual"
            })
            st.session_state.position = None
            st.session_state.trigger = None
            beep()
            st.rerun()

    # chart uses timeframe bars with price line and markers
    chart = indicators.tail(180).copy()
    fig = go.Figure()
    fig.add_trace(go.Candlestick(x=chart.index, open=chart["open"], high=chart["high"],
                                low=chart["low"], close=chart["close"], name="BTC candles"))
    fig.add_trace(go.Scatter(x=chart.index, y=chart["ema9"], name="EMA 9", mode="lines"))
    fig.add_trace(go.Scatter(x=chart.index, y=chart["ema21"], name="EMA 21", mode="lines"))
    fig.add_hline(y=live_price, line_dash="dot", annotation_text="Live price")
    if st.session_state.trigger:
        fig.add_hline(y=st.session_state.trigger["high"] if st.session_state.trigger.get("direction", "LONG") == "LONG" else st.session_state.trigger["low"], line_dash="dash", annotation_text="Breakout")
    if st.session_state.position and st.session_state.position["tsl"] is not None:
        fig.add_hline(y=st.session_state.position["tsl"], line_dash="dash", annotation_text="TSL")
    fig.update_layout(height=600, xaxis_rangeslider_visible=False, margin=dict(l=10,r=10,t=35,b=10))
    st.plotly_chart(fig, use_container_width=True)

    if st.session_state.trades:
        st.subheader("Paper trade history")
        trades_df = pd.DataFrame(st.session_state.trades)
        st.dataframe(trades_df, use_container_width=True)
        total_pnl = trades_df["P&L (USDT)"].sum()
        wins = (trades_df["P&L (USDT)"] > 0).sum()
        st.metric("Closed trade P&L (USDT)", f"{total_pnl:,.2f}")
        st.metric("Win rate", f"{(wins/len(trades_df))*100:.1f}%")
        st.download_button("Download trade history CSV", trades_df.to_csv(index=False), "paper_trades.csv", "text/csv")
    else:
        st.caption("No closed paper trades yet.")

    st.caption(f"Last refresh: {datetime.now().strftime('%H:%M:%S')} local app time. Data refreshes automatically.")
    time.sleep(refresh_seconds)
    st.rerun()

except requests.exceptions.RequestException as e:
    st.error(f"Live market data load failed: {e}")
    st.info("If Binance is unavailable in your region, try again later. This app uses the public market-data API.")
except Exception as e:
    st.error(f"App error: {e}")
