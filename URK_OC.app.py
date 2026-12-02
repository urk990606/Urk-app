import streamlit as st
import requests
import pandas as pd
import plotly.graph_objects as go
import time, io, wave, math
from datetime import datetime

st.set_page_config(page_title="URK EMA Pullback Paper Bot", page_icon="📈", layout="wide")
st.title("📈 BTCUSDT — EMA 9/21 Pullback Paper Bot")
st.caption("Paper trading only | Pullback + RSI50 | SL + candle TSL + 1.5R target")

KLINES_URL = "https://data-api.binance.vision/api/v3/klines"
PRICE_URL = "https://data-api.binance.vision/api/v3/ticker/price"
TIMEFRAMES = {"1 minute":"1m", "3 minutes":"3m", "5 minutes":"5m", "15 minutes":"15m"}


def fetch_candles(interval, limit=500):
    r=requests.get(KLINES_URL,params={"symbol":"BTCUSDT","interval":interval,"limit":limit},timeout=15)
    r.raise_for_status()
    rows=r.json()
    cols=["open_time","open","high","low","close","volume","close_time","qv","trades","tb","tq","ignore"]
    d=pd.DataFrame(rows,columns=cols)
    for c in ["open","high","low","close","volume"]: d[c]=pd.to_numeric(d[c],errors="coerce")
    d["open_time"]=pd.to_datetime(d["open_time"],unit="ms",utc=True)
    d["close_time"]=pd.to_datetime(d["close_time"],unit="ms",utc=True)
    return d.set_index("open_time").sort_index()[["open","high","low","close","volume","close_time"]]


def indicators(d):
    d=d.copy()
    d["ema9"]=d.close.ewm(span=9,adjust=False).mean()
    d["ema21"]=d.close.ewm(span=21,adjust=False).mean()
    delta=d.close.diff()
    gain=delta.clip(lower=0).ewm(alpha=1/14,adjust=False).mean()
    loss=(-delta.clip(upper=0)).ewm(alpha=1/14,adjust=False).mean()
    rs=gain/loss.replace(0,float("nan"))
    d["rsi"]=(100-(100/(1+rs))).fillna(50)
    return d


def make_wav(freq=880,dur=.25):
    sr=22050; raw=bytearray()
    for i in range(int(sr*dur)):
        v=int(10000*math.sin(2*math.pi*freq*i/sr)); raw.extend(v.to_bytes(2,"little",signed=True))
    buf=io.BytesIO()
    with wave.open(buf,"wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr); w.writeframes(raw)
    return buf.getvalue()


def beep(freq):
    st.audio(make_wav(freq),format="audio/wav",autoplay=True)

# Session state
for k,v in {"bot_running":False,"position":None,"trades":[],"last_entry_key":None,"last_trail_key":None,"last_processed_signal_key":None}.items():
    if k not in st.session_state: st.session_state[k]=v

with st.sidebar:
    st.header("Bot settings")
    timeframe_label=st.selectbox("Timeframe",list(TIMEFRAMES.keys()),index=0)
    interval=TIMEFRAMES[timeframe_label]
    target_r=st.selectbox("Target (R multiple)",[1.0,1.5,2.0,3.0],index=1)
    refresh=st.select_slider("Refresh seconds",options=[2,3,5,10],value=3)
    st.caption("BUY: trend above EMA9/21, pullback touches EMA9, green confirmation closes above EMA9, RSI > 50.")
    st.caption("SELL: reverse setup, red confirmation below EMA9, RSI < 50.")

b1,b2=st.columns(2)
with b1:
    if st.button("▶️ Bot Start",use_container_width=True): st.session_state.bot_running=True
with b2:
    if st.button("⏹ Bot Stop",use_container_width=True): st.session_state.bot_running=False
st.write("Bot status:","🟢 RUNNING" if st.session_state.bot_running else "🔴 STOPPED")

try:
    raw=fetch_candles(interval)
    now=pd.Timestamp.now(tz="UTC")
    closed=raw[raw.close_time < now].copy()
    d=indicators(closed)
    pr=requests.get(PRICE_URL,params={"symbol":"BTCUSDT"},timeout=10); pr.raise_for_status()
    live_price=float(pr.json()["price"])
    if len(d)<40: st.warning("Indicator warm-up; need more candles."); st.stop()
    # Latest fully closed candle is the confirmation candle; preceding candle is pullback reference.
    prev=d.iloc[-2]; cur=d.iloc[-1]
    prevkey=str(d.index[-2]); curkey=str(d.index[-1])
    c1,c2,c3,c4=st.columns(4)
    c1.metric("BTCUSDT",f"${live_price:,.2f}")
    c2.metric("EMA 9",f"${cur.ema9:,.2f}")
    c3.metric("EMA 21",f"${cur.ema21:,.2f}")
    c4.metric("RSI 14",f"{cur.rsi:.1f}")

    # Pullback-touch criteria applied to a completed confirmation candle and its preceding candle.
    long_setup=(cur.ema9>cur.ema21 and cur.close>cur.ema9 and cur.close>cur.ema21 and cur.open<cur.close and cur.rsi>50 and prev.low<=prev.ema9)
    short_setup=(cur.ema9<cur.ema21 and cur.close<cur.ema9 and cur.close<cur.ema21 and cur.open>cur.close and cur.rsi<50 and prev.high>=prev.ema9)

    # Only one entry evaluation per completed candle, and only when flat.
    if st.session_state.bot_running and st.session_state.position is None and st.session_state.last_processed_signal_key!=curkey:
        st.session_state.last_processed_signal_key=curkey
        if long_setup:
            entry=float(cur.close); stop=float(prev.low); risk=entry-stop
            if risk>0:
                st.session_state.position={"side":"LONG","entry":entry,"entry_time":str(d.index[-1]),"stop":stop,"initial_stop":stop,"target":entry+risk*target_r,"risk":risk,"last_trail_key":curkey}
                beep(1050)
        elif short_setup:
            entry=float(cur.close); stop=float(prev.high); risk=stop-entry
            if risk>0:
                st.session_state.position={"side":"SHORT","entry":entry,"entry_time":str(d.index[-1]),"stop":stop,"initial_stop":stop,"target":entry-risk*target_r,"risk":risk,"last_trail_key":curkey}
                beep(550)

    pos=st.session_state.position
    exit_reason=None
    if pos and st.session_state.bot_running:
        # Advance candle-based trailing only once per newly completed candle after entry.
        latest_key=str(d.index[-1])
        if latest_key!=pos.get("last_trail_key") and latest_key!=pos.get("entry_time"):
            trail_ref=d.iloc[-1]
            if pos["side"]=="LONG": pos["stop"]=max(float(pos["stop"]),float(trail_ref.low))
            else: pos["stop"]=min(float(pos["stop"]),float(trail_ref.high))
            pos["last_trail_key"]=latest_key
        if pos["side"]=="LONG":
            if live_price<=pos["stop"]: exit_reason="SL / TSL"
            elif live_price>=pos["target"]: exit_reason="Target"
        else:
            if live_price>=pos["stop"]: exit_reason="SL / TSL"
            elif live_price<=pos["target"]: exit_reason="Target"
        if exit_reason:
            exit_price=live_price
            pnl=(exit_price-pos["entry"]) if pos["side"]=="LONG" else (pos["entry"]-exit_price)
            st.session_state.trades.append({"Side":pos["side"],"Entry time":pos["entry_time"],"Exit time":str(now),"Entry":pos["entry"],"Exit":exit_price,"Initial SL":pos["initial_stop"],"Final SL/TSL":pos["stop"],"Target":pos["target"],"P&L USDT":pnl,"Exit reason":exit_reason,"Timeframe":interval})
            st.session_state.position=None; beep(450); pos=None

    # Chart
    chart=d.tail(250)
    fig=go.Figure()
    fig.add_trace(go.Candlestick(x=chart.index,open=chart.open,high=chart.high,low=chart.low,close=chart.close,name="Candles",increasing_line_color="#00C853",increasing_fillcolor="#00C853",decreasing_line_color="#FF5252",decreasing_fillcolor="#FF5252"))
    fig.add_trace(go.Scatter(x=chart.index,y=chart.ema9,name="EMA 9",mode="lines",line=dict(color="#2196F3",width=2)))
    fig.add_trace(go.Scatter(x=chart.index,y=chart.ema21,name="EMA 21",mode="lines",line=dict(color="#FFFFFF",width=2)))
    fig.add_hline(y=live_price,line_dash="dot",annotation_text="Live price")
    if st.session_state.position:
        p=st.session_state.position
        fig.add_hline(y=p["stop"],line_dash="dash",annotation_text="SL / TSL")
        fig.add_hline(y=p["target"],line_dash="dash",annotation_text="Target")
        fig.add_hline(y=p["entry"],line_dash="dash",annotation_text="Entry")
    fig.update_layout(height=600,template="plotly_dark",xaxis_rangeslider_visible=False,margin=dict(l=10,r=10,t=30,b=10),yaxis=dict(side="right"),legend=dict(orientation="h"))
    st.plotly_chart(fig,use_container_width=True)

    st.subheader("Setup status")
    st.write("BUY setup:","🟢 READY" if long_setup else "⚪ Not confirmed")
    st.write("SELL setup:","🔴 READY" if short_setup else "⚪ Not confirmed")
    if st.session_state.position:
        p=st.session_state.position; side=p["side"]
        pnl=(live_price-p["entry"]) if side=="LONG" else (p["entry"]-live_price)
        a,b,c,dcol=st.columns(4)
        a.metric("Position",side); b.metric("Entry",f"${p['entry']:,.2f}"); c.metric("Live P&L",f"${pnl:,.2f}"); dcol.metric("Stop / TSL",f"${p['stop']:,.2f}")
        st.metric("Target",f"${p['target']:,.2f}")
        if st.button("🚪 Manual Exit",type="primary"):
            ex=live_price; pnl=(ex-p["entry"]) if side=="LONG" else (p["entry"]-ex)
            st.session_state.trades.append({"Side":side,"Entry time":p["entry_time"],"Exit time":str(now),"Entry":p["entry"],"Exit":ex,"Initial SL":p["initial_stop"],"Final SL/TSL":p["stop"],"Target":p["target"],"P&L USDT":pnl,"Exit reason":"Manual","Timeframe":interval})
            st.session_state.position=None; beep(450); st.rerun()
    else: st.info("No open paper position.")

    if st.session_state.trades:
        trades=pd.DataFrame(st.session_state.trades)
        st.subheader("Trade results")
        st.dataframe(trades,use_container_width=True)
        st.metric("Total closed P&L (USDT)",f"{trades['P&L USDT'].sum():,.2f}")
        st.download_button("Download trades CSV",trades.to_csv(index=False),"paper_trades.csv","text/csv")
    st.caption(f"Refresh: {datetime.now().strftime('%H:%M:%S')} | Data timeframe: {interval}")
    if st.session_state.bot_running: time.sleep(refresh); st.rerun()
except requests.exceptions.RequestException as e:
    st.error(f"Market data error: {e}")
except Exception as e:
    st.error(f"App error: {e}")

