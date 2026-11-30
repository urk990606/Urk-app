import streamlit as st
import requests
import pandas as pd
import numpy as np
import plotly.graph_objects as go
import time, io, wave, math
from datetime import datetime

st.set_page_config(page_title="BTC 1-Min EMA Crossover Paper Bot", page_icon="📈", layout="wide")
st.title("📈 BTCUSDT — EMA 9/21 Crossover Paper Bot")
st.caption("Paper trading only. Long on bullish EMA9/EMA21 cross; short on bearish cross. Stop = crossover candle low/high. Chart zoom/pan should persist across refresh.")

KLINES_URL = "https://data-api.binance.vision/api/v3/klines"
PRICE_URL = "https://data-api.binance.vision/api/v3/ticker/price"

def fetch_candles(interval="1m", limit=500):
    r = requests.get(KLINES_URL, params={"symbol":"BTCUSDT","interval":interval,"limit":limit}, timeout=15)
    r.raise_for_status()
    rows = r.json()
    cols = ["open_time","open","high","low","close","volume","close_time","qv","trades","tb","tq","ignore"]
    d = pd.DataFrame(rows, columns=cols)
    for c in ["open","high","low","close","volume"]:
        d[c] = pd.to_numeric(d[c])
    d["open_time"] = pd.to_datetime(d["open_time"], unit="ms", utc=True)
    d["close_time"] = pd.to_datetime(d["close_time"], unit="ms", utc=True)
    return d.set_index("open_time").sort_index()[["open","high","low","close","volume","close_time"]]

def beep_wav(freq=880, dur=.25):
    sr=22050
    raw=bytearray()
    for i in range(int(sr*dur)):
        v=int(11000*math.sin(2*math.pi*freq*i/sr))
        raw.extend(v.to_bytes(2,"little",signed=True))
    buf=io.BytesIO()
    with wave.open(buf,"wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr); w.writeframes(raw)
    return buf.getvalue()

def beep(freq):
    st.audio(beep_wav(freq), format="audio/wav", autoplay=True)

if "bot_running" not in st.session_state: st.session_state.bot_running=False
if "position" not in st.session_state: st.session_state.position=None
if "trades" not in st.session_state: st.session_state.trades=[]
if "last_signal_key" not in st.session_state: st.session_state.last_signal_key=None

x,y=st.columns(2)
with x:
    if st.button("▶️ Bot Start", use_container_width=True): st.session_state.bot_running=True
with y:
    if st.button("⏹ Bot Stop", use_container_width=True): st.session_state.bot_running=False
st.write("Bot status:", "🟢 RUNNING" if st.session_state.bot_running else "🔴 STOPPED")
refresh=st.select_slider("Refresh (seconds)", options=[2,3,5,10], value=3)
interval_label=st.selectbox("Timeframe", ["1m","3m","5m","15m"], index=0)
interval=interval_label

try:
    d=fetch_candles(interval,500)
    px_resp=requests.get(PRICE_URL, params={"symbol":"BTCUSDT"}, timeout=10); px_resp.raise_for_status()
    live_price=float(px_resp.json()["price"])
    now=pd.Timestamp.now(tz="UTC")
    # Only use fully closed 1-min candles for crossover and stop calculation.
    closed=d[d["close_time"] < now].copy()
    closed["ema9"]=closed["close"].ewm(span=9,adjust=False).mean()
    closed["ema21"]=closed["close"].ewm(span=21,adjust=False).mean()
    if len(closed)<30: st.warning("Indicator warm-up"); st.stop()

    prev=closed.iloc[-2]; cur=closed.iloc[-1]
    prev_up=prev["ema9"] > prev["ema21"]
    cur_up=cur["ema9"] > cur["ema21"]
    bullish_cross=(not prev_up) and cur_up
    bearish_cross=prev_up and (not cur_up)
    crossover_key=f"{interval}-{closed.index[-1]}"
    c1,c2,c3=st.columns(3)
    c1.metric("BTCUSDT",f"${live_price:,.2f}")
    c2.metric("EMA 9",f"${cur['ema9']:,.2f}")
    c3.metric("EMA 21",f"${cur['ema21']:,.2f}")

    # Process each closed crossover candle once, while bot is active and flat.
    if st.session_state.bot_running and st.session_state.position is None and st.session_state.last_signal_key != crossover_key:
        if bullish_cross:
            st.session_state.position={"side":"LONG","entry":live_price,"entry_time":now,
                                      "stop":float(cur["low"]),"cross_time":closed.index[-1]}
            st.session_state.last_signal_key=crossover_key
            beep(1050)
        elif bearish_cross:
            st.session_state.position={"side":"SHORT","entry":live_price,"entry_time":now,
                                      "stop":float(cur["high"]),"cross_time":closed.index[-1]}
            st.session_state.last_signal_key=crossover_key
            beep(550)
        elif not (bullish_cross or bearish_cross):
            st.session_state.last_signal_key=crossover_key

    pos=st.session_state.position
    if pos and st.session_state.bot_running:
        # stop is fixed at the crossover candle low (long) / high (short) per requested rule.
        hit=(live_price <= pos["stop"]) if pos["side"]=="LONG" else (live_price >= pos["stop"])
        if hit:
            exit_price=live_price
            pnl=(exit_price-pos["entry"]) if pos["side"]=="LONG" else (pos["entry"]-exit_price)
            st.session_state.trades.append({"Side":pos["side"],"Entry time":str(pos["entry_time"]),
                "Exit time":str(now),"Entry":pos["entry"],"Exit":exit_price,"Stop":pos["stop"],
                "P&L USDT":pnl,"Exit reason":"Crossover candle SL"})
            st.session_state.position=None
            beep(450)
            pos=None

    # Display live candle chart with green/red, blue EMA9, white EMA21
    chart=closed.tail(250)
    fig=go.Figure()
    fig.add_trace(go.Candlestick(x=chart.index,open=chart["open"],high=chart["high"],low=chart["low"],close=chart["close"],
        name="BTC candles",increasing_line_color="#00C853",increasing_fillcolor="#00C853",
        decreasing_line_color="#FF5252",decreasing_fillcolor="#FF5252"))
    fig.add_trace(go.Scatter(x=chart.index,y=chart["ema9"],name="EMA 9",mode="lines",line=dict(color="#2196F3",width=2)))
    fig.add_trace(go.Scatter(x=chart.index,y=chart["ema21"],name="EMA 21",mode="lines",line=dict(color="#FFFFFF",width=2)))
    fig.add_hline(y=live_price,line_dash="dot",annotation_text="Live price")
    if st.session_state.position:
        p=st.session_state.position
        fig.add_hline(y=p["stop"],line_dash="dash",annotation_text=f"{p['side']} SL")
        fig.add_hline(y=p["entry"],line_dash="dash",annotation_text="Entry")
    fig.update_layout(height=620,template="plotly_dark",xaxis_rangeslider_visible=False,
        margin=dict(l=10,r=10,t=30,b=10),yaxis=dict(side="right"),legend=dict(orientation="h"),
        uirevision=f"BTCUSDT-{interval}")
    fig.update_xaxes(uirevision=f"BTCUSDT-{interval}")
    st.plotly_chart(fig,use_container_width=True, key=f"btc_chart_{interval}")

    st.subheader("Crossover")
    st.write("Bullish EMA9 crossing above EMA21:", "🟢" if bullish_cross else "⚪")
    st.write("Bearish EMA9 crossing below EMA21:", "🔴" if bearish_cross else "⚪")
    if st.session_state.position:
        p=st.session_state.position
        side=p["side"]
        pnl=(live_price-p["entry"]) if side=="LONG" else (p["entry"]-live_price)
        a,b,c=st.columns(3)
        a.metric("Position",side)
        b.metric("Entry",f"${p['entry']:,.2f}")
        c.metric("P&L (USDT)",f"${pnl:,.2f}")
        st.metric("Stop (crossover candle)",f"${p['stop']:,.2f}")
        if st.button("🚪 Manual Exit",type="primary"):
            ex=live_price
            pnl=(ex-p["entry"]) if side=="LONG" else (p["entry"]-ex)
            st.session_state.trades.append({"Side":side,"Entry time":str(p["entry_time"]),
                "Exit time":str(now),"Entry":p["entry"],"Exit":ex,"Stop":p["stop"],
                "P&L USDT":pnl,"Exit reason":"Manual"})
            st.session_state.position=None
            beep(450)
            st.rerun()
    else:
        st.info("No open paper position.")

    if st.session_state.trades:
        trades=pd.DataFrame(st.session_state.trades)
        st.subheader("Paper trade history")
        st.dataframe(trades,use_container_width=True)
        st.metric("Total closed P&L (USDT)",f"{trades['P&L USDT'].sum():,.2f}")
        st.download_button("Download CSV",trades.to_csv(index=False),"paper_trades.csv","text/csv")
    st.caption(f"Timeframe: {interval_label} | Refresh time: {datetime.now().strftime('%H:%M:%S')}")
    if st.session_state.bot_running:
        time.sleep(refresh)
        st.rerun()
except requests.exceptions.RequestException as e:
    st.error(f"Live data error: {e}")
except Exception as e:
    st.error(f"App error: {e}")
