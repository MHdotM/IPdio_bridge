#!/usr/bin/env python3
"""
dnt IPdio mini Hybrid Web-Gateway & Reverse Proxy (Port 80)
-----------------------------------------------------------
- Port 80 einheitliche Weboberflaeche fuer DAB+, Webradio und Standby/RTL-TCP
- DAB+-Modus: 1:1 Reverse Proxy zu AbracaDABraCLI (127.0.0.1:8080) + injizierte Modusleiste
- Webradio-Modus: Einheitliches dunkles IPdio-Design (Tune auf S/PDIF + Browser-Play-Gimmick,
  persoenliche Frontpanel-Liste, Favoriten I-III, Radio-Browser-Suche & eigene Stream-URLs)
- Standby-Modus: Power-Button (weckt in letzten Modus & Sender auf), Direktstart DAB+/Webradio
  und Live-Status des RTL-TCP Servers (Port 1234)
"""

import asyncio
import ipaddress
import json
import logging
import os
import re
import socket
import urllib.parse
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, web

LISTEN_HOST = "0.0.0.0"
LISTEN_PORT = 80
DAB_UPSTREAM = "http://127.0.0.1:8080"
BRIDGE_API = "http://127.0.0.1:8089"
STATIC_DIR = Path("/opt/dab-radio/static")

RADIO_BROWSER_HOSTS = [
    "https://de1.api.radio-browser.info",
    "https://de2.api.radio-browser.info",
    "https://nl1.api.radio-browser.info",
    "https://at1.api.radio-browser.info",
]

logging.basicConfig(level=logging.INFO, format="%(asctime)s [gateway] [%(levelname)s] %(message)s")

STATIC_ICON_MAP = {
    "/favicon.ico": ("favicon.ico", "image/x-icon"),
    "/favicon.png": ("favicon.png", "image/png"),
    "/favicon-32x32.png": ("favicon.png", "image/png"),
    "/favicon-64x64.png": ("favicon.png", "image/png"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
    "/apple-touch-icon-precomposed.png": ("apple-touch-icon.png", "image/png"),
    "/apple-touch-icon-180x180.png": ("apple-touch-icon.png", "image/png"),
    "/apple-touch-icon-152x152.png": ("apple-touch-icon.png", "image/png"),
    "/apple-touch-icon-120x120.png": ("apple-touch-icon.png", "image/png"),
}

MANIFEST_JSON = json.dumps(
    {
        "id": "/",
        "name": "IPdio DAB Tuner",
        "short_name": "IPdio Tuner",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0b1018",
        "theme_color": "#0b1018",
        "icons": [
            {"src": "/apple-touch-icon.png?v=2", "sizes": "180x180", "type": "image/png"},
            {"src": "/favicon.png?v=2", "sizes": "64x64", "type": "image/png"},
        ],
    },
    indent=2,
)

# ==============================================================================
# DAB+ INJECTED MODE BAR (wird sauber oben in die unveraenderte AbracaDABra HTML
# Seite injiziert - keine C++ Aenderung noetig)
# ==============================================================================
DAB_BAR_HEAD_SNIPPET = """<style id="ipdio-gw-style">
#ipdioGwBar{position:sticky;top:0;z-index:9999;margin:-1.25rem -1.25rem 1rem -1.25rem;display:flex;align-items:center;justify-content:space-between;gap:10px;padding:8px 14px;background:rgba(11,16,24,0.96);border-bottom:1px solid rgba(148,163,184,0.18);backdrop-filter:blur(10px);font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:#e2e8f0;}
#ipdioGwBar .gw-brand{display:flex;align-items:center;gap:8px;font-weight:700;font-size:13px;letter-spacing:.03em;color:#f8fafc;white-space:nowrap;}
#ipdioGwBar .gw-dot{width:8px;height:8px;border-radius:50%;background:#22c55e;box-shadow:0 0 8px rgba(34,197,94,.7);}
#ipdioGwBar .gw-actions{display:flex;align-items:center;gap:6px;flex-wrap:wrap;}
#ipdioGwBar button{appearance:none;border:1px solid rgba(148,163,184,0.25);background:#151f2e;color:#cbd5e1;padding:5px 12px;border-radius:8px;font-size:12px;font-weight:600;cursor:pointer;transition:all .15s ease;line-height:1.2;}
#ipdioGwBar button:hover{background:#1e293b;color:#fff;border-color:rgba(148,163,184,0.45);}
#ipdioGwBar button.active{background:#0284c7;border-color:#38bdf8;color:#fff;}
#ipdioGwBar button.pwr{border-color:rgba(248,113,113,0.4);color:#fca5a5;}
#ipdioGwBar button.pwr:hover{background:#7f1d1d;color:#fff;border-color:#f87171;}
@media (max-width:767px){#ipdioGwBar{margin:-0.85rem -0.85rem 0.85rem -0.85rem;}}
@media (max-width:600px){#ipdioGwBar{padding:7px 10px;}#ipdioGwBar .gw-brand span.gw-sub{display:none;}#ipdioGwBar button{padding:5px 9px;font-size:12px;}}
</style>"""

DAB_BAR_BODY_SNIPPET = """<div id="ipdioGwBar">
  <div class="gw-brand"><span class="gw-dot"></span><span>IPdio Tuner</span><span class="gw-sub" style="color:#64748b;font-weight:500;">· HiFi S/PDIF</span></div>
  <div class="gw-actions">
    <button type="button" class="active" onclick="ipdioSwitchMode('dab')">DAB+</button>
    <button type="button" onclick="ipdioSwitchMode('webradio')">Webradio</button>
    <button type="button" class="pwr" onclick="ipdioTogglePower()" title="In Standby schalten (startet RTL-TCP)">&#x23FB; Standby</button>
  </div>
</div>
<script>
async function ipdioSwitchMode(mode){
  try{
    document.querySelectorAll('#ipdioGwBar button').forEach(b=>b.disabled=true);
    await fetch('/gateway/mode',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode})});
    setTimeout(()=>location.replace('/'),350);
  }catch(e){location.reload();}
}
async function ipdioTogglePower(){
  try{
    document.querySelectorAll('#ipdioGwBar button').forEach(b=>b.disabled=true);
    await fetch('/gateway/power',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({powerOn:false})});
    setTimeout(()=>location.replace('/'),350);
  }catch(e){location.reload();}
}
(function(){
  setInterval(async()=>{
    try{
      const r=await fetch('/gateway/status',{cache:'no-store'});
      if(!r.ok)return;
      const st=await r.json();
      if(!st.powerOn || st.mode!=='dab'){location.replace('/');}
    }catch(e){}
  },2500);
})();
</script>"""

# ==============================================================================
# BOOTING / TRANSITION PAGE (waehrend AbracaDABraCLI 2-3s startet)
# ==============================================================================
DAB_STARTING_HTML = """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black">
<meta name="apple-mobile-web-app-title" content="IPdio Tuner">
<meta name="application-name" content="IPdio Tuner">
<meta name="theme-color" content="#0b1018">
<title>IPdio DAB Tuner</title>
<link rel="manifest" href="/manifest.webmanifest">
<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png?v=2">
<link rel="icon" type="image/png" sizes="64x64" href="/favicon.png?v=2">
<link rel="shortcut icon" href="/favicon.ico?v=2">
<style>
*{box-sizing:border-box}
body{margin:0;min-height:100vh;background:#0b1018;color:#e2e8f0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;display:flex;flex-direction:column;}
.bar{display:flex;align-items:center;justify-content:space-between;padding:10px 16px;background:#0f1722;border-bottom:1px solid rgba(148,163,184,0.16);}
.brand{display:flex;align-items:center;gap:8px;font-weight:700;font-size:14px;}
.dot{width:8px;height:8px;border-radius:50%;background:#38bdf8;box-shadow:0 0 8px #38bdf8;}
.wrap{flex:1;display:flex;align-items:center;justify-content:center;padding:24px;}
.card{width:100%;max-width:440px;background:#131b26;border:1px solid rgba(148,163,184,0.16);border-radius:16px;padding:28px 24px;text-align:center;box-shadow:0 16px 40px rgba(0,0,0,.35);}
.spinner{width:38px;height:38px;border:3px solid rgba(56,189,248,.2);border-top-color:#38bdf8;border-radius:50%;margin:0 auto 16px;animation:spin .9s linear infinite;}
@keyframes spin{to{transform:rotate(360deg)}}
h1{margin:0 0 8px;font-size:19px;font-weight:700;color:#f8fafc;}
p{margin:0 0 18px;font-size:14px;color:#94a3b8;line-height:1.5;}
.btns{display:flex;gap:8px;justify-content:center;flex-wrap:wrap;}
button{appearance:none;border:1px solid rgba(148,163,184,0.25);background:#1b2636;color:#e2e8f0;padding:8px 14px;border-radius:10px;font-size:13px;font-weight:600;cursor:pointer;}
button:hover{background:#243347;color:#fff;}
</style>
</head>
<body>
<div class="bar"><div class="brand"><span class="dot"></span>IPdio Tuner</div></div>
<div class="wrap">
  <div class="card">
    <div class="spinner"></div>
    <h1>DAB+ Empf&auml;nger startet&hellip;</h1>
    <p>RTL-SDR und S/PDIF-Ausgabe werden initialisiert. Die Oberfl&auml;che &ouml;ffnet automatisch.</p>
    <div class="btns">
      <button onclick="switchMode('webradio')">Zu Webradio wechseln</button>
      <button onclick="goStandby()">Standby</button>
    </div>
  </div>
</div>
<script>
async function switchMode(mode){await fetch('/gateway/mode',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode})});location.replace('/');}
async function goStandby(){await fetch('/gateway/power',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({powerOn:false})});location.replace('/');}
setInterval(async()=>{
  try{
    const r=await fetch('/gateway/status',{cache:'no-store'});
    if(!r.ok)return;
    const st=await r.json();
    if(!st.powerOn || st.mode!=='dab' || st.dabReady){location.replace('/');}
  }catch(e){}
},1000);
</script>
</body>
</html>"""

# ==============================================================================
# STANDBY & RTL-TCP PAGE
# ==============================================================================
STANDBY_HTML = """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black">
<meta name="apple-mobile-web-app-title" content="IPdio Tuner">
<meta name="application-name" content="IPdio Tuner">
<meta name="theme-color" content="#0b1018">
<title>IPdio DAB Tuner · Standby</title>
<link rel="manifest" href="/manifest.webmanifest">
<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png?v=2">
<link rel="icon" type="image/png" sizes="64x64" href="/favicon.png?v=2">
<link rel="shortcut icon" href="/favicon.ico?v=2">
<style>
*{box-sizing:border-box}
html{font-size:16px}
@media (max-width:767px){html{font-size:14px}}
body{margin:0;min-height:100vh;background:#0b1018;color:#e2e8f0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;display:flex;flex-direction:column;}
.topbar{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:10px 16px;background:rgba(11,16,24,0.96);border-bottom:1px solid rgba(148,163,184,0.16);}
.brand{display:flex;align-items:center;gap:8px;font-weight:700;font-size:0.9rem;color:#f8fafc;}
.dot{width:9px;height:9px;border-radius:50%;background:#ef4444;box-shadow:0 0 8px rgba(239,68,68,.7);}
.nav-btns{display:flex;gap:6px;flex-wrap:wrap;}
.nav-btns button{appearance:none;border:1px solid rgba(148,163,184,0.24);background:#151f2e;color:#cbd5e1;padding:6px 12px;border-radius:8px;font-size:0.8rem;font-weight:600;cursor:pointer;}
.nav-btns button:hover{background:#1e293b;color:#fff;}
.nav-btns button.active{background:#7f1d1d;border-color:#f87171;color:#fff;}
.main{flex:1;display:flex;align-items:center;justify-content:center;padding:24px 16px;}
.stack{width:100%;max-width:520px;display:flex;flex-direction:column;gap:16px;}
.card{background:#131b26;border:1px solid rgba(148,163,184,0.16);border-radius:16px;padding:24px;box-shadow:0 16px 40px rgba(0,0,0,.35);}
.standby-head{text-align:center;margin-bottom:20px;}
.standby-label{font-size:0.75rem;letter-spacing:.12em;text-transform:uppercase;color:#94a3b8;font-weight:700;margin-bottom:6px;}
.standby-title{margin:0;font-size:1.5rem;font-weight:700;color:#f8fafc;}
.pwr-btn{width:100%;display:flex;align-items:center;justify-content:center;gap:12px;padding:16px 20px;border-radius:14px;border:1px solid rgba(56,189,248,0.45);background:linear-gradient(135deg,#0369a1,#0284c7);color:#fff;font-size:1.05rem;font-weight:700;cursor:pointer;transition:transform .12s ease,filter .15s ease;box-shadow:0 10px 26px rgba(2,132,199,.32);}
.pwr-btn:hover{filter:brightness(1.08);}
.pwr-btn:active{transform:scale(0.99);}
.pwr-btn:disabled{opacity:.6;cursor:wait;}
.pwr-sub{text-align:center;margin:10px 0 18px;font-size:0.85rem;color:#94a3b8;}
.direct-row{display:grid;grid-template-columns:1fr 1fr;gap:10px;}
.direct-btn{appearance:none;border:1px solid rgba(148,163,184,0.22);background:#192333;color:#e2e8f0;padding:11px 14px;border-radius:11px;font-size:0.9rem;font-weight:600;cursor:pointer;transition:all .15s ease;}
.direct-btn:hover{background:#223047;border-color:#38bdf8;color:#fff;}
.rtl-head{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:12px;}
.rtl-title{font-size:0.95rem;font-weight:700;color:#f8fafc;}
.badge{font-size:0.75rem;font-weight:700;padding:4px 10px;border-radius:999px;background:#1e293b;color:#94a3b8;border:1px solid rgba(148,163,184,0.2);}
.badge.ok{background:rgba(34,197,94,.14);color:#4ade80;border-color:rgba(34,197,94,.4);}
.badge.busy{background:rgba(56,189,248,.16);color:#38bdf8;border-color:rgba(56,189,248,.45);}
.rtl-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px;}
.kv{background:#0e1520;border:1px solid rgba(148,163,184,0.12);border-radius:10px;padding:10px 12px;}
.kv .k{font-size:0.72rem;text-transform:uppercase;letter-spacing:.06em;color:#64748b;margin-bottom:4px;}
.kv .v{font-size:0.92rem;font-weight:600;color:#f1f5f9;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;word-break:break-all;}
@media (max-width:480px){.rtl-grid{grid-template-columns:1fr;}}
</style>
</head>
<body>
<div class="topbar">
  <div class="brand"><span class="dot"></span>IPdio Tuner · Standby</div>
  <div class="nav-btns">
    <button type="button" onclick="startMode('dab')">DAB+</button>
    <button type="button" onclick="startMode('webradio')">Webradio</button>
    <button type="button" class="active" onclick="wakeLast()">&#x23FB; Standby</button>
  </div>
</div>

<div class="main">
  <div class="stack">
    <div class="card">
      <div class="standby-head">
        <div class="standby-label">HiFi Tuner im Standby</div>
        <h1 class="standby-title">Display &amp; Audio ausgeschaltet</h1>
      </div>
      <button id="wakeBtn" class="pwr-btn" type="button" onclick="wakeLast()">
        <span>&#x23FB;</span><span id="wakeBtnText">Einschalten</span>
      </button>
      <div id="wakeSub" class="pwr-sub">Weckt in den zuletzt geh&ouml;rten Modus &amp; Sender auf</div>
      <div class="direct-row">
        <button class="direct-btn" type="button" onclick="startMode('dab')">Direkt DAB+ starten</button>
        <button class="direct-btn" type="button" onclick="startMode('webradio')">Direkt Webradio starten</button>
      </div>
    </div>

    <div class="card">
      <div class="rtl-head">
        <div class="rtl-title">RTL-TCP Standby-Server</div>
        <span id="rtlBadge" class="badge">Pr&uuml;fe&hellip;</span>
      </div>
      <div class="rtl-grid">
        <div class="kv">
          <div class="k">Server-Adresse (SDR)</div>
          <div class="v" id="rtlAddr">--:1234</div>
        </div>
        <div class="kv">
          <div class="k">Aktiver SDR-Client</div>
          <div class="v" id="rtlClient">Warte auf Verbindung</div>
        </div>
      </div>
    </div>
  </div>
</div>

<script>
function setBusy(v){document.querySelectorAll('button').forEach(b=>b.disabled=v);}
async function wakeLast(){
  setBusy(true);
  try{
    await fetch('/gateway/power',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({powerOn:true})});
    setTimeout(()=>location.replace('/'),450);
  }catch(e){setBusy(false);}
}
async function startMode(mode){
  setBusy(true);
  try{
    await fetch('/gateway/mode',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode})});
    setTimeout(()=>location.replace('/'),450);
  }catch(e){setBusy(false);}
}
async function poll(){
  try{
    const r=await fetch('/gateway/status',{cache:'no-store'});
    if(!r.ok)return;
    const st=await r.json();
    if(st.powerOn){location.replace('/');return;}
    const lm=(st.lastMode==='webradio')?'Webradio':'DAB+';
    const ls=st.lastStationName?(' · '+st.lastStationName):'';
    document.getElementById('wakeBtnText').textContent='Einschalten ('+lm+')';
    document.getElementById('wakeSub').textContent='Letzter Zustand: '+lm+ls;
    const host=st.ip && st.ip!=='--' ? st.ip : location.hostname;
    const rtl=st.rtlTcp||{};
    document.getElementById('rtlAddr').textContent=host+':'+(rtl.port||1234);
    const badge=document.getElementById('rtlBadge');
    const cl=document.getElementById('rtlClient');
    if(rtl.clientIp){
      badge.textContent='Client verbunden';
      badge.className='badge busy';
      cl.textContent=rtl.clientIp;
    }else if(rtl.active){
      badge.textContent='Bereit · Port '+(rtl.port||1234);
      badge.className='badge ok';
      cl.textContent='Kein Client';
    }else{
      badge.textContent='Startet…';
      badge.className='badge';
      cl.textContent='--';
    }
  }catch(e){}
}
poll();
setInterval(poll,2000);
</script>
</body>
</html>"""

# ==============================================================================
# WEBRADIO PAGE (identisches dunkles IPdio-Design, kein Lautstaerkeregler,
# Tune + Browser-Play Gimmick, persoenliche Frontpanel-Liste, Radio-Browser-Suche)
# ==============================================================================
WEBRADIO_HTML = """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black">
<meta name="apple-mobile-web-app-title" content="IPdio Tuner">
<meta name="application-name" content="IPdio Tuner">
<meta name="theme-color" content="#0b1018">
<title>IPdio DAB Tuner · Webradio</title>
<link rel="manifest" href="/manifest.webmanifest">
<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png?v=2">
<link rel="icon" type="image/png" sizes="64x64" href="/favicon.png?v=2">
<link rel="shortcut icon" href="/favicon.ico?v=2">
<style>
*{box-sizing:border-box}
html{font-size:16px;overflow-x:hidden;}
@media (max-width:767px){html{font-size:14px}}
body{margin:0;min-height:100vh;overflow-x:hidden;background:#0b1018;color:#e2e8f0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;}
.topbar{position:sticky;top:0;z-index:100;display:flex;align-items:center;justify-content:space-between;gap:10px;padding:8px 14px;background:rgba(11,16,24,0.96);border-bottom:1px solid rgba(148,163,184,0.18);backdrop-filter:blur(10px);}
.brand{display:flex;align-items:center;gap:8px;font-weight:700;font-size:13px;letter-spacing:.03em;color:#f8fafc;white-space:nowrap;min-width:0;}
.dot{width:8px;height:8px;border-radius:50%;background:#38bdf8;box-shadow:0 0 8px rgba(56,189,248,.75);flex-shrink:0;}
.nav-btns{display:flex;align-items:center;gap:6px;flex-wrap:wrap;justify-content:flex-end;}
.nav-btns button{appearance:none;border:1px solid rgba(148,163,184,0.25);background:#151f2e;color:#cbd5e1;padding:5px 12px;border-radius:8px;font-size:12px;font-weight:600;cursor:pointer;transition:all .15s ease;}
.nav-btns button:hover{background:#1e293b;color:#fff;}
.nav-btns button.active{background:#0284c7;border-color:#38bdf8;color:#fff;}
.nav-btns button.pwr{border-color:rgba(248,113,113,0.4);color:#fca5a5;}
.nav-btns button.pwr:hover{background:#7f1d1d;color:#fff;border-color:#f87171;}
@media (max-width:600px){.brand .sub{display:none;}.nav-btns button{padding:5px 9px;}}

.wrap{max-width:1120px;width:100%;margin:0 auto;padding:18px 16px 40px;display:flex;flex-direction:column;gap:16px;}
.grid-top{display:grid;grid-template-columns:minmax(0,1fr);gap:16px;}
.grid-top.has-stream{grid-template-columns:minmax(0,1.35fr) minmax(0,1fr);}
@media (max-width:860px){.grid-top.has-stream{grid-template-columns:minmax(0,1fr);}}

.card{min-width:0;max-width:100%;background:#131b26;border:1px solid rgba(148,163,184,0.16);border-radius:14px;padding:18px;box-shadow:0 10px 28px rgba(0,0,0,.25);}
.card-head{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:6px 10px;margin-bottom:14px;}
.card-title{margin:0;min-width:0;font-size:0.95rem;font-weight:700;color:#f8fafc;letter-spacing:.01em;}
.pill{flex-shrink:0;white-space:nowrap;font-size:0.74rem;font-weight:600;padding:3px 9px;border-radius:999px;background:#1b2636;color:#94a3b8;border:1px solid rgba(148,163,184,0.18);}
.pill.live{background:rgba(34,197,94,.14);color:#4ade80;border-color:rgba(34,197,94,.38);}
.pill.buf{background:rgba(250,204,21,.14);color:#fde047;border-color:rgba(250,204,21,.35);}
.head-badges{display:flex;align-items:center;gap:7px;flex-wrap:wrap;justify-content:flex-end;}
.wx-wrap{position:relative;display:inline-flex;align-items:center;}
.pill.wx{appearance:none;display:inline-flex;align-items:center;gap:6px;cursor:pointer;background:rgba(56,189,248,.10);color:#bae6fd;border:1px solid rgba(56,189,248,.30);font-variant-numeric:tabular-nums;transition:background .15s ease,border-color .15s ease;}
.pill.wx:hover,.pill.wx[aria-expanded="true"]{background:rgba(56,189,248,.18);border-color:rgba(56,189,248,.55);color:#f0f9ff;}
.wx-dot{width:6px;height:6px;border-radius:50%;background:#38bdf8;flex-shrink:0;display:none;}
.wx-dot.on{display:inline-block;animation:wxPulse 1.3s ease-in-out infinite;}
@keyframes wxPulse{0%,100%{opacity:1;box-shadow:0 0 0 0 rgba(56,189,248,.65);}50%{opacity:.45;box-shadow:0 0 0 4px rgba(56,189,248,0);}}
.wx-tip{display:none;position:absolute;top:calc(100% + 8px);right:0;z-index:200;width:min(330px,calc(100vw - 32px));background:#0c131d;border:1px solid rgba(56,189,248,.34);border-radius:12px;padding:11px 12px;box-shadow:0 16px 40px rgba(0,0,0,.62);text-align:left;color:#e2e8f0;}
.wx-tip.open{display:block;}
.wx-tip-head{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:4px;}
.wx-tip-title{font-size:0.78rem;font-weight:700;color:#7dd3fc;letter-spacing:.02em;}
.wx-tip-meta{font-size:0.71rem;color:#94a3b8;margin-bottom:8px;line-height:1.35;}
.wx-list{display:flex;flex-direction:column;gap:5px;max-height:220px;overflow-y:auto;}
.wx-item{display:flex;align-items:flex-start;justify-content:space-between;gap:8px;padding:5px 7px;border-radius:7px;background:#131d2b;border:1px solid rgba(148,163,184,.12);font-size:0.74rem;line-height:1.3;}
.wx-item.excl{background:rgba(15,23,36,.65);border-color:rgba(248,113,113,.18);color:#94a3b8;}
.wx-item-l{display:flex;align-items:flex-start;gap:6px;min-width:0;flex:1;}
.wx-ind{width:7px;height:7px;border-radius:50%;margin-top:4px;flex-shrink:0;background:#4ade80;}
.wx-item.excl .wx-ind{background:#f59e0b;}
.wx-lbl{font-weight:600;color:#f1f5f9;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.wx-item.excl .wx-lbl{color:#94a3b8;}
.wx-rsn{font-size:0.68rem;color:#fbbf24;margin-top:1px;}
.wx-val{flex-shrink:0;white-space:nowrap;font-weight:600;font-variant-numeric:tabular-nums;color:#e2e8f0;}
.wx-item.excl .wx-val{text-decoration:line-through;color:#64748b;}
.wx-foot{margin-top:8px;padding-top:7px;border-top:1px solid rgba(148,163,184,.12);font-size:0.69rem;color:#64748b;display:flex;justify-content:space-between;gap:8px;}

.np-row{display:flex;align-items:center;gap:16px;min-width:0;}
.logo-box{width:76px;height:76px;border-radius:12px;background:#0e1520;border:1px solid rgba(148,163,184,0.18);display:flex;align-items:center;justify-content:center;overflow:hidden;flex-shrink:0;}
.logo-box img{width:100%;height:100%;object-fit:contain;background:#0e1520;}
.logo-fallback{font-size:1.5rem;font-weight:800;color:#38bdf8;}
.np-meta{min-width:0;flex:1;}
.np-name{font-size:1.35rem;font-weight:700;color:#f8fafc;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-bottom:4px;}
.np-icy{font-size:0.95rem;color:#cbd5e1;line-height:1.4;word-break:break-word;min-height:1.35em;}
.stats-row{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin-top:14px;}
@media (max-width:560px){.stats-row{grid-template-columns:repeat(2,minmax(0,1fr));}.stats-row .stat:last-child{grid-column:1 / -1;}.logo-box{width:58px;height:58px;}.np-row{gap:12px;}.np-name{font-size:1.15rem;}}
.stat{min-width:0;background:#0e1520;border:1px solid rgba(148,163,184,0.12);border-radius:10px;padding:9px 11px;}
.stat .k{font-size:0.7rem;text-transform:uppercase;letter-spacing:.06em;color:#64748b;margin-bottom:3px;}
.stat .v{font-size:0.88rem;font-weight:600;color:#f1f5f9;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}

#webStreamCard{display:none;}
#webStreamCard.open{display:block;}
.stream-info{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:10px;min-width:0;}
.stream-name{font-size:1rem;font-weight:700;color:#f8fafc;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.stream-sub{font-size:0.82rem;color:#94a3b8;margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
audio{display:block;width:100%;max-width:100%;min-width:0;height:40px;margin-top:6px;border-radius:8px;outline:none;}

.list{display:flex;flex-direction:column;gap:8px;min-width:0;}
.row{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:10px 12px;background:#0e1520;border:1px solid rgba(148,163,184,0.12);border-radius:10px;transition:border-color .15s ease,opacity .15s ease;min-width:0;position:relative;}
.row.active{border-color:#38bdf8;background:#122033;}
.row.dragging{opacity:0.42;border-color:#38bdf8;background:#16253a;}
.row.drop-before{box-shadow:0 -3px 0 0 #38bdf8;}
.row.drop-after{box-shadow:0 3px 0 0 #38bdf8;}
.row-left{display:flex;align-items:center;gap:10px;min-width:0;flex:1;}
.row-grip{display:inline-flex;align-items:center;gap:3px;padding:5px 6px 5px 4px;margin-left:-4px;border-radius:7px;cursor:grab;user-select:none;-webkit-user-select:none;touch-action:none;color:#64748b;flex-shrink:0;transition:background .12s ease,color .12s ease;}
.row-grip:hover{background:rgba(56,189,248,.14);color:#bae6fd;}
.row-grip:active{cursor:grabbing;background:rgba(56,189,248,.22);color:#fff;}
.grip-dots{font-size:0.78rem;line-height:1;letter-spacing:-2px;opacity:0.65;}
.row-idx{font-size:0.78rem;font-weight:700;min-width:18px;text-align:right;font-variant-numeric:tabular-nums;}
.row-icon{width:34px;height:34px;border-radius:8px;background:#151f2e;border:1px solid rgba(148,163,184,0.14);display:flex;align-items:center;justify-content:center;overflow:hidden;flex-shrink:0;font-size:0.8rem;font-weight:700;color:#38bdf8;}
.row-icon img{width:100%;height:100%;object-fit:contain;}
.row-text{min-width:0;flex:1;}
.row-name{font-size:0.93rem;font-weight:600;color:#f8fafc;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.row-sub{font-size:0.77rem;color:#94a3b8;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.row-actions{display:flex;align-items:center;gap:5px;flex-wrap:wrap;justify-content:flex-end;flex-shrink:0;}

@media (max-width:720px){
  .wrap{padding:12px 10px 32px;gap:12px;}
  .card{padding:14px 12px;}
  .row{flex-direction:column;align-items:stretch;gap:8px;padding:10px;}
  .row-left{width:100%;}
  .row-actions{width:100%;justify-content:flex-start;padding-top:7px;border-top:1px solid rgba(148,163,184,0.1);gap:6px;}
  .row-actions .btn-sep{display:none;}
  .row-actions .sel-offset{margin-right:auto;}
}

.btn{appearance:none;border:1px solid rgba(148,163,184,0.24);background:#182334;color:#e2e8f0;padding:5px 10px;border-radius:8px;font-size:0.78rem;font-weight:600;cursor:pointer;line-height:1.2;}
.btn:hover{background:#23324a;color:#fff;}
.btn.tune{border-color:rgba(56,189,248,.4);color:#7dd3fc;}
.btn.tune.on{background:#0284c7;border-color:#38bdf8;color:#fff;}
.btn.play{border-color:rgba(34,197,94,.4);color:#86efac;}
.btn.play.on{background:#15803d;border-color:#22c55e;color:#fff;}
.sel-offset{appearance:auto;border:1px solid rgba(148,163,184,0.24);background:#182334;color:#cbd5e1;padding:4px 7px;border-radius:8px;font-size:0.76rem;font-weight:600;cursor:pointer;line-height:1.2;font-variant-numeric:tabular-nums;}
.sel-offset:hover{background:#23324a;color:#fff;}
.sel-offset.att{border-color:rgba(251,191,36,0.48);color:#fde68a;background:rgba(120,53,15,0.32);}
.btn-sep{width:1px;height:18px;background:rgba(148,163,184,0.2);margin:0 3px;}
.btn.icon{padding:5px 8px;color:#94a3b8;display:inline-flex;align-items:center;justify-content:center;}
.btn.edit{border-color:rgba(56,189,248,.28);color:#93c5fd;padding:5px 8px;}
.btn.edit:hover{background:#0369a1;border-color:#38bdf8;color:#fff;}
.btn.del{border-color:rgba(248,113,113,.3);color:#fca5a5;padding:5px 9px;}
.btn.del:hover{background:#7f1d1d;color:#fff;}

.drag-ghost{position:fixed;z-index:500;pointer-events:none;display:none;align-items:center;gap:8px;padding:7px 12px;border-radius:10px;background:rgba(15,25,40,0.95);border:1px solid #38bdf8;color:#f8fafc;font-size:0.84rem;font-weight:700;box-shadow:0 12px 30px rgba(0,0,0,.55);max-width:260px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.drag-ghost.on{display:inline-flex;}

.modal-bg{position:fixed;inset:0;z-index:400;background:rgba(5,10,18,.72);backdrop-filter:blur(4px);display:none;align-items:center;justify-content:center;padding:16px;}
.modal-bg.open{display:flex;}
.modal{width:100%;max-width:480px;background:#131b26;border:1px solid rgba(56,189,248,.34);border-radius:14px;padding:18px;box-shadow:0 20px 50px rgba(0,0,0,.65);}
.modal-head{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:14px;}
.modal-title{margin:0;font-size:0.98rem;font-weight:700;color:#f8fafc;}
.modal-body{display:flex;flex-direction:column;gap:12px;}
.field{display:flex;flex-direction:column;gap:5px;}
.field label{font-size:0.74rem;font-weight:600;text-transform:uppercase;letter-spacing:.05em;color:#94a3b8;}
.field input{width:100%;}
.edit-top{display:flex;align-items:center;gap:12px;}
.edit-prev{width:48px;height:48px;border-radius:10px;background:#0e1520;border:1px solid rgba(148,163,184,0.22);display:flex;align-items:center;justify-content:center;overflow:hidden;flex-shrink:0;font-size:1rem;font-weight:800;color:#38bdf8;}
.edit-prev img{width:100%;height:100%;object-fit:contain;}
.fav-row{display:flex;gap:6px;align-items:center;}
.fav-row input{flex:1;min-width:0;}
.modal-err{font-size:0.78rem;color:#fca5a5;min-height:1.1em;}
.modal-foot{display:flex;align-items:center;justify-content:flex-end;gap:8px;margin-top:6px;}

.search-bar{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px;}
input,select{max-width:100%;background:#0e1520;border:1px solid rgba(148,163,184,0.24);color:#f8fafc;padding:8px 11px;border-radius:9px;font-size:0.88rem;outline:none;}
input:focus,select:focus{border-color:#38bdf8;}
.search-bar input[type="text"]{flex:1;min-width:170px;}
.btn-primary{appearance:none;border:1px solid #38bdf8;background:#0284c7;color:#fff;padding:8px 16px;border-radius:9px;font-size:0.86rem;font-weight:700;cursor:pointer;}
.btn-primary:hover{background:#0369a1;}
.custom-box{margin-top:14px;padding-top:14px;border-top:1px solid rgba(148,163,184,0.14);}
.custom-grid{display:grid;grid-template-columns:1fr 1.6fr auto;gap:8px;margin-top:8px;}
@media (max-width:700px){.custom-grid{grid-template-columns:minmax(0,1fr);}}
.hint{font-size:0.8rem;color:#94a3b8;}
.empty{padding:16px;text-align:center;color:#64748b;font-size:0.88rem;}
</style>
</head>
<body>
<div class="topbar">
  <div class="brand"><span class="dot"></span><span>IPdio Tuner</span><span class="sub" style="color:#64748b;font-weight:500;">· Webradio S/PDIF</span></div>
  <div class="nav-btns">
    <button type="button" onclick="switchMode('dab')">DAB+</button>
    <button type="button" class="active" onclick="switchMode('webradio')">Webradio</button>
    <button type="button" class="pwr" onclick="goStandby()" title="In Standby schalten (startet RTL-TCP)">&#x23FB; Standby</button>
  </div>
</div>

<div class="wrap">
  <div class="grid-top" id="gridTop">
    <div class="card">
      <div class="card-head">
        <h2 class="card-title">Aktueller Sender (Tuner &middot; S/PDIF)</h2>
        <div class="head-badges">
          <div class="wx-wrap" id="wxWrap" style="display:none;" onmouseenter="setWxHover(true)" onmouseleave="setWxHover(false)">
            <button type="button" id="wxBtn" class="pill wx" onclick="toggleWxTip(event)" aria-expanded="false" aria-controls="wxTip" title="ISM 433 MHz Au&szlig;ensensoren (Klick f&uuml;r Details)">
              <span id="wxDot" class="wx-dot"></span><span id="wxText">433 MHz</span>
            </button>
            <div id="wxTip" class="wx-tip" role="dialog" aria-label="433 MHz Wettersensoren"></div>
          </div>
          <span id="npStatus" class="pill">Bereit</span>
        </div>
      </div>
      <div class="np-row">
        <div class="logo-box" id="npLogo"><span class="logo-fallback">WEB</span></div>
        <div class="np-meta">
          <div class="np-name" id="npName">Kein Sender gew&auml;hlt</div>
          <div class="np-icy" id="npIcy">W&auml;hle unten einen Sender per Tune oder am Frontpanel-Drehrad.</div>
        </div>
      </div>
      <div class="stats-row">
        <div class="stat"><div class="k">Audio-Codec</div><div class="v" id="npCodec">--</div></div>
        <div class="stat"><div class="k">Bitrate / Format</div><div class="v" id="npBitrate">--</div></div>
        <div class="stat"><div class="k">Ausgang</div><div class="v" id="npOut">S/PDIF &middot; 0 dB</div></div>
      </div>
    </div>

    <div class="card" id="webStreamCard">
      <div class="card-head">
        <h2 class="card-title">Webstream (Browser-Wiedergabe)</h2>
        <span id="bsBadge" class="pill">Inaktiv</span>
      </div>
      <div class="stream-info">
        <div style="min-width:0;flex:1;">
          <div class="stream-name" id="bsName">Kein Browser-Stream aktiv</div>
          <div class="stream-sub" id="bsSub">Klicke bei einem Sender auf &bdquo;Play&ldquo; (unabh&auml;ngig vom S/PDIF-Tuner)</div>
        </div>
        <button id="bsStopBtn" type="button" class="btn del" style="display:none;" onclick="stopBrowserStream()">Stop</button>
      </div>
      <audio id="webAudio" controls preload="none"></audio>
    </div>
  </div>

  <div class="card">
    <div class="card-head">
      <h2 class="card-title">Meine Webradio-Sender (Frontpanel-Drehrad)</h2>
      <span id="listCount" class="pill">0 Sender</span>
    </div>
    <div id="myList" class="list"></div>
  </div>

  <div class="card">
    <div class="card-head">
      <h2 class="card-title">Sender suchen (Radio-Browser) &amp; hinzuf&uuml;gen</h2>
      <span class="pill">40.000+ Streams</span>
    </div>
    <form class="search-bar" onsubmit="doSearch(event)">
      <input type="text" id="qInput" placeholder="Sendername oder Genre (z. B. Deutschlandfunk, ByteFM, Jazz, FLAC)">
      <select id="qCountry">
        <option value="DE">Deutschland (DE)</option>
        <option value="AT">&Ouml;sterreich (AT)</option>
        <option value="CH">Schweiz (CH)</option>
        <option value="GB">UK (GB)</option>
        <option value="FR">Frankreich (FR)</option>
        <option value="US">USA (US)</option>
        <option value="">Alle L&auml;nder</option>
      </select>
      <button type="submit" class="btn-primary">Suchen</button>
    </form>
    <div id="searchResults" class="list"><div class="hint">Suche einen Sender &ndash; du kannst ihn direkt mit &bdquo;Play&ldquo; im Browser vorh&ouml;ren oder mit &bdquo;+ Liste&ldquo; ans Frontpanel-Drehrad &uuml;bernehmen.</div></div>

    <div class="custom-box">
      <div class="hint" style="font-weight:600;color:#cbd5e1;">Eigene Stream-URL manuell hinzuf&uuml;gen</div>
      <form class="custom-grid" onsubmit="addCustomStation(event)">
        <input type="text" id="cName" placeholder="Sendername" required>
        <input type="url" id="cUrl" placeholder="https://... (MP3, AAC, FLAC, OGG, M3U, PLS)" required>
        <button type="submit" class="btn-primary">+ Hinzuf&uuml;gen</button>
      </form>
    </div>
  </div>
</div>

<div id="dragGhost" class="drag-ghost" aria-hidden="true"></div>

<div id="editModal" class="modal-bg" role="dialog" aria-modal="true" aria-labelledby="editModalTitle" onclick="if(event.target===this)closeEditModal()">
  <div class="modal">
    <div class="modal-head">
      <h3 class="modal-title" id="editModalTitle">Sender bearbeiten</h3>
      <button type="button" class="btn icon" onclick="closeEditModal()" aria-label="Schlie&szlig;en">&times;</button>
    </div>
    <form class="modal-body" onsubmit="saveEditStation(event)">
      <div class="edit-top">
        <div id="editIconPrev" class="edit-prev">WEB</div>
        <div class="field" style="flex:1;min-width:0;">
          <label for="editName">Sendername</label>
          <input type="text" id="editName" maxlength="64" required oninput="updateEditIconPreview()">
        </div>
      </div>
      <div class="field">
        <label for="editUrl">Stream-URL</label>
        <input type="url" id="editUrl" placeholder="https://... (MP3, AAC, FLAC, OGG, M3U, PLS)" required>
      </div>
      <div class="field">
        <label for="editFavicon">Icon-URL (optional)</label>
        <div class="fav-row">
          <input type="url" id="editFavicon" placeholder="https://.../logo.png (leer = Initialen)" oninput="updateEditIconPreview()">
          <button type="button" class="btn" onclick="clearEditFavicon()" title="Icon entfernen">Leeren</button>
        </div>
      </div>
      <div id="editErr" class="modal-err"></div>
      <div class="modal-foot">
        <button type="button" class="btn" onclick="closeEditModal()">Abbrechen</button>
        <button type="submit" id="editSaveBtn" class="btn-primary">Speichern</button>
      </div>
    </form>
  </div>
</div>

<script>
let stateData = null;
let lastStationsJson = '';
let browserPlayKey = '';
let lastSearchItems = [];
let wxPinned = false;
let wxHover = false;
let dragState = null;
let editingStationId = '';

const PENCIL_SVG = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 1 1 3 3L7 19l-4 1 1-4Z"/></svg>';

function esc(s){return String(s||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}

function updateWxTipVisibility(){
  const tip = document.getElementById('wxTip');
  const btn = document.getElementById('wxBtn');
  if(!tip || !btn) return;
  const open = wxPinned || wxHover;
  tip.classList.toggle('open', open);
  btn.setAttribute('aria-expanded', open ? 'true' : 'false');
}
function toggleWxTip(ev){
  if(ev) ev.stopPropagation();
  wxPinned = !wxPinned;
  if(!wxPinned) wxHover = false;
  updateWxTipVisibility();
}
function setWxHover(v){
  if(window.matchMedia && window.matchMedia('(hover: none)').matches) return;
  wxHover = v;
  updateWxTipVisibility();
}
document.addEventListener('click', (ev)=>{
  const wrap = document.getElementById('wxWrap');
  if(wxPinned && wrap && !wrap.contains(ev.target)){
    wxPinned = false;
    wxHover = false;
    updateWxTipVisibility();
  }
});
document.addEventListener('keydown', (ev)=>{
  if(ev.key === 'Escape'){
    if(editingStationId){
      closeEditModal();
      return;
    }
    if(dragState){
      cancelRowDrag();
      return;
    }
    if(wxPinned || wxHover){
      wxPinned = false;
      wxHover = false;
      updateWxTipVisibility();
    }
  }
});

function fmtTemp(v){
  if(v === null || v === undefined || Number.isNaN(Number(v))) return '--';
  return Number(v).toFixed(1).replace('.', ',') + ' °C';
}
function fmtAge(ts){
  if(!ts) return '';
  const diff = Math.max(0, Math.floor(Date.now()/1000 - ts));
  if(diff < 60) return 'gerade eben';
  const mins = Math.floor(diff / 60);
  if(mins < 60) return 'vor ' + mins + ' Min.';
  const hrs = Math.floor(mins / 60);
  return 'vor ' + hrs + ' Std. ' + (mins % 60) + ' Min.';
}

function renderIsmWeather(wx){
  const wrap = document.getElementById('wxWrap');
  const textEl = document.getElementById('wxText');
  const dotEl = document.getElementById('wxDot');
  const tipEl = document.getElementById('wxTip');
  if(!wrap || !textEl || !dotEl || !tipEl) return;

  if(!wx || !wx.available){
    wrap.style.display = 'none';
    return;
  }
  const hasVal = (wx.tempC !== null && wx.tempC !== undefined);
  if(!hasVal && !wx.scanning && !(wx.totalSensors > 0)){
    wrap.style.display = 'none';
    return;
  }

  wrap.style.display = 'inline-flex';
  dotEl.className = 'wx-dot' + (wx.scanning ? ' on' : '');

  if(hasVal){
    const parts = [fmtTemp(wx.tempC)];
    if(wx.humidity !== null && wx.humidity !== undefined) parts.push(wx.humidity + '%');
    const cnt = wx.usedTempCount || 0;
    textEl.textContent = parts.join(' · ') + (cnt > 0 ? (' (' + cnt + ')') : '');
  }else if(wx.scanning){
    textEl.textContent = '433 MHz Scan…';
  }else{
    textEl.textContent = '433 MHz · --';
  }

  const metaParts = [];
  if(wx.scanning){
    metaParts.push('Scannt 433,92 MHz… ' + (wx.scanElapsedSec || 0) + '/' + (wx.scanDurationSec || 180) + ' s');
  }else{
    const age = fmtAge(wx.updatedAt);
    if(age) metaParts.push('Stand: ' + age);
    if(wx.nextScanInSec > 0){
      const nm = Math.max(1, Math.ceil(wx.nextScanInSec / 60));
      metaParts.push('nächster Scan in ' + nm + ' Min.');
    }
  }

  const sensors = Array.isArray(wx.sensors) ? wx.sensors : [];
  let listHtml = '';
  if(sensors.length){
    listHtml = '<div class="wx-list">' + sensors.map(s=>{
      const vParts = [];
      if(s.tempC !== null && s.tempC !== undefined) vParts.push(fmtTemp(s.tempC));
      if(s.humidity !== null && s.humidity !== undefined) vParts.push(s.humidity + '%');
      const rsnHtml = (!s.used && s.reason) ? ('<div class="wx-rsn">' + esc(s.reason) + '</div>')
        : (s.used && !s.humUsed && s.reason ? ('<div class="wx-rsn">' + esc(s.reason) + '</div>') : '');
      return '<div class="wx-item' + (s.used ? '' : ' excl') + '">'
        + '<div class="wx-item-l"><span class="wx-ind"></span><div style="min-width:0;">'
        + '<div class="wx-lbl">' + esc(s.label) + '</div>' + rsnHtml
        + '</div></div>'
        + '<div class="wx-val">' + esc(vParts.join(' · ') || '--') + '</div>'
        + '</div>';
    }).join('') + '</div>';
  }else{
    listHtml = '<div class="wx-tip-meta" style="margin-bottom:0;">Lauscht 3 Min. auf 433,92-MHz-Wettersensoren in der Umgebung&hellip;</div>';
  }

  const exclTxt = (wx.excludedCount > 0) ? (wx.excludedCount + ' gefiltert') : 'alle plausibel';
  tipEl.innerHTML = '<div class="wx-tip-head"><span class="wx-tip-title">ISM 433 MHz &middot; Au&szlig;enmittel</span>'
    + '<span style="font-size:0.7rem;color:#94a3b8;">' + (wx.usedTempCount || 0) + '/' + (wx.totalSensors || 0) + ' aktiv</span></div>'
    + '<div class="wx-tip-meta">' + esc(metaParts.join(' · ') || 'Hintergrund-Scan im Webradio-Modus') + '</div>'
    + listHtml
    + '<div class="wx-foot"><span>Median-Ausrei&szlig;erfilter aktiv</span><span>' + esc(exclTxt) + '</span></div>';
}

async function switchMode(mode){
  document.querySelectorAll('.nav-btns button').forEach(b=>b.disabled=true);
  await fetch('/gateway/mode',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode})});
  setTimeout(()=>location.replace('/'),350);
}
async function goStandby(){
  document.querySelectorAll('.nav-btns button').forEach(b=>b.disabled=true);
  await fetch('/gateway/power',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({powerOn:false})});
  setTimeout(()=>location.replace('/'),350);
}

function playInBrowser(station){
  const audio = document.getElementById('webAudio');
  const key = station.id || station.url;
  if(browserPlayKey === key){
    stopBrowserStream();
    return;
  }
  browserPlayKey = key;
  const src = station.id && stateData && (stateData.webradio.stations||[]).some(s=>s.id===station.id)
    ? '/gateway/webradio/browser-stream?id=' + encodeURIComponent(station.id) + '&_=' + Date.now()
    : '/gateway/webradio/browser-stream?url=' + encodeURIComponent(station.url) + '&_=' + Date.now();
  document.getElementById('gridTop').classList.add('has-stream');
  document.getElementById('webStreamCard').classList.add('open');
  document.getElementById('bsName').textContent = station.name || 'Webstream';
  const meta = [station.codec, station.bitrate ? (station.bitrate + ' kbps') : '', station.country].filter(Boolean).join(' · ');
  document.getElementById('bsSub').textContent = meta || station.url;
  document.getElementById('bsBadge').textContent = 'Verbunden';
  document.getElementById('bsBadge').className = 'pill live';
  document.getElementById('bsStopBtn').style.display = 'inline-block';
  audio.src = src;
  audio.play().catch(()=>{});
  renderMyList();
  renderSearchResults();
}

function stopBrowserStream(){
  const audio = document.getElementById('webAudio');
  audio.pause();
  audio.removeAttribute('src');
  audio.load();
  browserPlayKey = '';
  document.getElementById('webStreamCard').classList.remove('open');
  document.getElementById('gridTop').classList.remove('has-stream');
  document.getElementById('bsName').textContent = 'Kein Browser-Stream aktiv';
  document.getElementById('bsSub').textContent = 'Klicke bei einem Sender auf „Play“ (unabhängig vom S/PDIF-Tuner)';
  document.getElementById('bsBadge').textContent = 'Inaktiv';
  document.getElementById('bsBadge').className = 'pill';
  document.getElementById('bsStopBtn').style.display = 'none';
  renderMyList();
  renderSearchResults();
}

async function tuneStation(station){
  await fetch('/gateway/webradio/tune',{
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({id:station.id, url:station.url, name:station.name, favicon:station.favicon||'', country:station.country||'', codec:station.codec||'', bitrate:station.bitrate||0})
  });
  pollStatus();
}

const OFFSET_STEPS = [
  {lvl: 0, db: 0, label: '0 dB'},
  {lvl: 1, db: -3, label: '-3 dB'},
  {lvl: 2, db: -5, label: '-5 dB'},
  {lvl: 3, db: -6, label: '-6 dB'},
  {lvl: 4, db: -9, label: '-9 dB'},
  {lvl: 5, db: -12, label: '-12 dB'},
];

function formatOutputText(lvl, wr){
  const step = OFFSET_STEPS[Math.max(0, Math.min(5, Number(lvl) || 0))];
  const rateLbl = (wr && wr.outRateLabel) ? wr.outRateLabel : '';
  const bits = (wr && wr.outBitDepth) ? (wr.outBitDepth + ' Bit') : '';
  const spdifMeta = [rateLbl, bits].filter(Boolean).join(' / ');
  return 'S/PDIF' + (spdifMeta ? (' ' + spdifMeta) : '') + ' · ' + step.label;
}

async function setOffsetByIdx(idx, val){
  const st = stateData && stateData.webradio && stateData.webradio.stations[idx];
  if(!st) return;
  const lvl = Math.max(0, Math.min(5, parseInt(val, 10) || 0));
  st.volOffset = lvl;
  const cur = stateData.webradio.current;
  if(cur && ((cur.id && cur.id === st.id) || (cur.url && cur.url === st.url))){
    cur.volOffset = lvl;
    document.getElementById('npOut').textContent = formatOutputText(lvl, stateData.webradio);
  }
  renderMyList();
  await fetch('/gateway/webradio/stations',{
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'set_offset', id: st.id, volOffset: lvl})
  });
  pollStatus();
}

function isHttpUrl(u){
  const s = String(u || '').trim().toLowerCase();
  return s.startsWith('http://') || s.startsWith('https://');
}

function editPrevFallback(img){
  const p = img.parentElement;
  if(p){ p.textContent = p.dataset.initials || 'W'; }
}

function updateEditIconPreview(){
  const box = document.getElementById('editIconPrev');
  if(!box) return;
  const fav = (document.getElementById('editFavicon').value || '').trim();
  const name = (document.getElementById('editName').value || 'W').trim();
  const init = (name || 'W').slice(0,2).toUpperCase();
  box.dataset.initials = init;
  if(fav && isHttpUrl(fav)){
    box.innerHTML = '<img src="'+esc(fav)+'" alt="" onerror="editPrevFallback(this)">';
  }else{
    box.textContent = init;
  }
}

function clearEditFavicon(){
  const inp = document.getElementById('editFavicon');
  if(inp){ inp.value = ''; updateEditIconPreview(); }
}

function openEditModal(idx){
  const st = stateData && stateData.webradio && stateData.webradio.stations[idx];
  if(!st) return;
  editingStationId = st.id || '';
  document.getElementById('editName').value = st.name || '';
  document.getElementById('editUrl').value = st.url || '';
  document.getElementById('editFavicon').value = st.favicon || '';
  document.getElementById('editErr').textContent = '';
  document.getElementById('editSaveBtn').disabled = false;
  updateEditIconPreview();
  document.getElementById('editModal').classList.add('open');
  setTimeout(()=>{ const u = document.getElementById('editUrl'); if(u) u.focus(); }, 40);
}

function closeEditModal(){
  editingStationId = '';
  document.getElementById('editModal').classList.remove('open');
}

async function saveEditStation(ev){
  ev.preventDefault();
  if(!editingStationId) return;
  const name = document.getElementById('editName').value.trim();
  const url = document.getElementById('editUrl').value.trim();
  const favicon = document.getElementById('editFavicon').value.trim();
  const errEl = document.getElementById('editErr');
  const saveBtn = document.getElementById('editSaveBtn');
  if(!name || !isHttpUrl(url)){
    errEl.textContent = 'Bitte gültigen Sendernamen und eine http(s):// Stream-URL angeben.';
    return;
  }
  if(favicon && !isHttpUrl(favicon)){
    errEl.textContent = 'Die Icon-URL muss mit http:// oder https:// beginnen (oder leer bleiben).';
    return;
  }
  errEl.textContent = '';
  saveBtn.disabled = true;
  try{
    const r = await fetch('/gateway/webradio/stations',{
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({action:'edit', id: editingStationId, name, url, favicon})
    });
    const res = await r.json();
    if(!r.ok || !res.ok){
      errEl.textContent = 'Speichern fehlgeschlagen (' + (res.error || r.status) + ').';
      saveBtn.disabled = false;
      return;
    }
    closeEditModal();
    lastStationsJson = '';
    pollStatus();
  }catch(e){
    errEl.textContent = 'Verbindungsfehler beim Speichern.';
    saveBtn.disabled = false;
  }
}

function clearDragIndicators(){
  document.querySelectorAll('#myList .row').forEach(r=>{
    r.classList.remove('dragging', 'drop-before', 'drop-after');
  });
  const ghost = document.getElementById('dragGhost');
  if(ghost) ghost.classList.remove('on');
}

function computeInsertSlot(clientY){
  const rows = Array.from(document.querySelectorAll('#myList .row'));
  for(let i = 0; i < rows.length; i++){
    const rect = rows[i].getBoundingClientRect();
    if(clientY < rect.top + rect.height / 2) return i;
  }
  return rows.length;
}

function updateDragVisual(clientX, clientY){
  if(!dragState) return;
  const rows = Array.from(document.querySelectorAll('#myList .row'));
  const slot = computeInsertSlot(clientY);
  dragState.insertSlot = slot;
  rows.forEach(r=>r.classList.remove('drop-before', 'drop-after'));
  if(slot !== dragState.fromIdx && slot !== dragState.fromIdx + 1){
    if(slot < rows.length) rows[slot].classList.add('drop-before');
    else if(rows.length) rows[rows.length - 1].classList.add('drop-after');
  }
  const ghost = document.getElementById('dragGhost');
  if(ghost){
    const gx = Math.min(window.innerWidth - 200, Math.max(12, clientX + 14));
    const gy = Math.min(window.innerHeight - 44, Math.max(12, clientY - 18));
    ghost.style.left = gx + 'px';
    ghost.style.top = gy + 'px';
  }
  if(clientY < 72) window.scrollBy(0, -10);
  else if(clientY > window.innerHeight - 72) window.scrollBy(0, 10);
}

function onDragPointerMove(ev){
  if(!dragState || ev.pointerId !== dragState.pointerId) return;
  ev.preventDefault();
  updateDragVisual(ev.clientX, ev.clientY);
}

async function finishRowDrag(ev){
  if(!dragState || ev.pointerId !== dragState.pointerId) return;
  const ds = dragState;
  dragState = null;
  window.removeEventListener('pointermove', onDragPointerMove);
  window.removeEventListener('pointerup', finishRowDrag);
  window.removeEventListener('pointercancel', cancelRowDrag);
  clearDragIndicators();

  const stations = (stateData && stateData.webradio && stateData.webradio.stations) || [];
  if(ds.fromIdx < 0 || ds.fromIdx >= stations.length) return;
  const slot = ds.insertSlot;
  if(slot === null || slot === undefined || slot === ds.fromIdx || slot === ds.fromIdx + 1) return;
  const toIdx = slot > ds.fromIdx ? (slot - 1) : slot;
  if(toIdx === ds.fromIdx || toIdx < 0 || toIdx >= stations.length) return;

  const moved = stations.splice(ds.fromIdx, 1)[0];
  stations.splice(toIdx, 0, moved);
  lastStationsJson = '';
  renderMyList();

  try{
    await fetch('/gateway/webradio/stations',{
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({action:'reorder', id: moved.id, toIndex: toIdx})
    });
  }catch(e){}
  pollStatus();
}

function cancelRowDrag(){
  if(!dragState) return;
  dragState = null;
  window.removeEventListener('pointermove', onDragPointerMove);
  window.removeEventListener('pointerup', finishRowDrag);
  window.removeEventListener('pointercancel', cancelRowDrag);
  clearDragIndicators();
}

function startRowDrag(ev, fromIdx){
  if(ev.pointerType === 'mouse' && ev.button !== 0) return;
  const stations = (stateData && stateData.webradio && stateData.webradio.stations) || [];
  const st = stations[fromIdx];
  if(!st || stations.length < 2) return;
  ev.preventDefault();

  const rows = Array.from(document.querySelectorAll('#myList .row'));
  if(rows[fromIdx]) rows[fromIdx].classList.add('dragging');
  dragState = {pointerId: ev.pointerId, fromIdx, insertSlot: fromIdx};

  const ghost = document.getElementById('dragGhost');
  if(ghost){
    ghost.textContent = (fromIdx + 1) + ' · ' + (st.name || 'Sender');
    ghost.classList.add('on');
  }
  updateDragVisual(ev.clientX, ev.clientY);

  window.addEventListener('pointermove', onDragPointerMove, {passive: false});
  window.addEventListener('pointerup', finishRowDrag);
  window.addEventListener('pointercancel', cancelRowDrag);
}

async function removeByIdx(idx){
  const st = stateData && stateData.webradio && stateData.webradio.stations[idx];
  if(!st) return;
  await fetch('/gateway/webradio/stations',{
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'delete', id: st.id})
  });
  pollStatus();
}

function logoFallback(img){
  const p = img.parentElement;
  if(p){ p.innerHTML = '<span class="logo-fallback">WEB</span>'; }
}

async function addToList(station){
  await fetch('/gateway/webradio/stations',{
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'add', station})
  });
  pollStatus();
}

async function addCustomStation(ev){
  ev.preventDefault();
  const name = document.getElementById('cName').value.trim();
  const url = document.getElementById('cUrl').value.trim();
  if(!name || !url) return;
  await addToList({name, url, country:'Custom', tags:'Webradio'});
  document.getElementById('cName').value = '';
  document.getElementById('cUrl').value = '';
}

function renderMyList(){
  const el = document.getElementById('myList');
  if(!stateData || !stateData.webradio) return;
  const stations = stateData.webradio.stations || [];
  const cur = stateData.webradio.current || {};
  document.getElementById('listCount').textContent = stations.length + ' Sender';
  if(!stations.length){
    el.innerHTML = '<div class="empty">Noch keine Webradio-Sender gespeichert. Suche unten nach Sendern und f&uuml;ge sie mit &bdquo;+ Liste&ldquo; hinzu.</div>';
    return;
  }
  el.innerHTML = stations.map((st, idx)=>{
    const isTuned = cur && ((cur.id && cur.id === st.id) || (cur.url && cur.url === st.url));
    const isPlaying = browserPlayKey && (browserPlayKey === st.id || browserPlayKey === st.url);
    const meta = [st.codec, st.bitrate ? (st.bitrate+' kbps') : '', st.country, st.tags].filter(Boolean).join(' · ');
    const iconHtml = st.favicon
      ? '<img src="'+esc(st.favicon)+'" alt="" onerror="this.remove()">'
      : esc((st.name||'W').slice(0,2).toUpperCase());
    const offLvl = Math.max(0, Math.min(5, parseInt(st.volOffset, 10) || 0));
    const offOpts = OFFSET_STEPS.map(o=>'<option value="'+o.lvl+'"'+(o.lvl===offLvl?' selected':'')+'>'+o.label+'</option>').join('');
    return '<div class="row'+(isTuned?' active':'')+'" data-idx="'+idx+'">'
      + '<div class="row-left">'
      + '<div class="row-grip" title="Anfassen &amp; ziehen zum Verschieben" aria-label="Sender '+(idx+1)+' verschieben" onpointerdown="startRowDrag(event,'+idx+')">'
      + '<span class="grip-dots" aria-hidden="true">&#x22EE;&#x22EE;</span><span class="row-idx">'+(idx+1)+'</span></div>'
      + '<div class="row-icon">'+iconHtml+'</div>'
      + '<div class="row-text"><div class="row-name">'+esc(st.name)+'</div><div class="row-sub">'+esc(meta||st.url)+'</div></div>'
      + '</div>'
      + '<div class="row-actions">'
      + '<button type="button" class="btn tune'+(isTuned?' on':'')+'" onclick="tuneByIdx('+idx+')">Tune</button>'
      + '<button type="button" class="btn play'+(isPlaying?' on':'')+'" onclick="playByIdx('+idx+')">'+(isPlaying?'Playing':'Play')+'</button>'
      + '<select class="sel-offset'+(offLvl>0?' att':'')+'" title="Volume-Offset (Pegelabsenkung 0 bis -12 dB)" aria-label="Volume-Offset" onchange="setOffsetByIdx('+idx+',this.value)">'+offOpts+'</select>'
      + '<span class="btn-sep"></span>'
      + '<button type="button" class="btn icon edit" title="Bearbeiten (Name, Stream-URL, Icon)" aria-label="Sender bearbeiten" onclick="openEditModal('+idx+')">'+PENCIL_SVG+'</button>'
      + '<button type="button" class="btn del" title="Entfernen" onclick="removeByIdx('+idx+')">&times;</button>'
      + '</div></div>';
  }).join('');
}

function tuneByIdx(idx){const s=stateData.webradio.stations[idx]; if(s) tuneStation(s);}
function playByIdx(idx){const s=stateData.webradio.stations[idx]; if(s) playInBrowser(s);}

function renderSearchResults(){
  const box = document.getElementById('searchResults');
  if(!lastSearchItems.length) return;
  const savedUrls = new Set(((stateData&&stateData.webradio&&stateData.webradio.stations)||[]).map(s=>s.url));
  box.innerHTML = lastSearchItems.map((st, idx)=>{
    const isSaved = savedUrls.has(st.url);
    const isPlaying = browserPlayKey && (browserPlayKey === st.url || browserPlayKey === st.id);
    const meta = [st.codec, st.bitrate ? (st.bitrate+' kbps') : '', st.country, st.tags].filter(Boolean).join(' · ');
    const iconHtml = st.favicon
      ? '<img src="'+esc(st.favicon)+'" alt="" onerror="this.remove()">'
      : esc((st.name||'W').slice(0,2).toUpperCase());
    return '<div class="row">'
      + '<div class="row-left">'
      + '<div class="row-icon">'+iconHtml+'</div>'
      + '<div class="row-text"><div class="row-name">'+esc(st.name)+'</div><div class="row-sub">'+esc(meta)+'</div></div>'
      + '</div>'
      + '<div class="row-actions">'
      + '<button type="button" class="btn tune" onclick="tuneSearch('+idx+')">Tune</button>'
      + '<button type="button" class="btn play'+(isPlaying?' on':'')+'" onclick="playSearch('+idx+')">'+(isPlaying?'Playing':'Play')+'</button>'
      + '<button type="button" class="btn" '+(isSaved?'disabled':'')+' onclick="addSearch('+idx+')">'+(isSaved?'In Liste':'+ Liste')+'</button>'
      + '</div></div>';
  }).join('');
}

function tuneSearch(i){if(lastSearchItems[i]) tuneStation(lastSearchItems[i]);}
function playSearch(i){if(lastSearchItems[i]) playInBrowser(lastSearchItems[i]);}
function addSearch(i){if(lastSearchItems[i]) addToList(lastSearchItems[i]);}

async function doSearch(ev){
  ev.preventDefault();
  const q = document.getElementById('qInput').value.trim();
  const country = document.getElementById('qCountry').value;
  const box = document.getElementById('searchResults');
  box.innerHTML = '<div class="hint">Suche in Radio-Browser&hellip;</div>';
  try{
    const r = await fetch('/gateway/webradio/search?q='+encodeURIComponent(q)+'&country='+encodeURIComponent(country));
    const data = await r.json();
    lastSearchItems = data.results || [];
    if(!lastSearchItems.length){
      box.innerHTML = '<div class="empty">Keine Treffer gefunden.</div>';
      return;
    }
    renderSearchResults();
  }catch(e){
    box.innerHTML = '<div class="empty">Suche fehlgeschlagen (Internetverbindung pr&uuml;fen).</div>';
  }
}

async function pollStatus(){
  try{
    const r = await fetch('/gateway/status',{cache:'no-store'});
    if(!r.ok) return;
    const st = await r.json();
    if(!st.powerOn || st.mode !== 'webradio'){
      location.replace('/');
      return;
    }
    stateData = st;
    const wr = st.webradio || {};
    const cur = wr.current || null;

    document.getElementById('npName').textContent = cur ? cur.name : 'Kein Sender gewählt';
    document.getElementById('npIcy').textContent = wr.icyTitle || (cur ? (cur.tags || cur.country || 'Verbunden') : 'Wähle unten einen Sender per Tune oder am Frontpanel-Drehrad.');

    const logoEl = document.getElementById('npLogo');
    const logoUrl = cur && cur.favicon ? cur.favicon : '';
    if(logoEl.dataset.url !== logoUrl){
      logoEl.dataset.url = logoUrl;
      logoEl.innerHTML = logoUrl
        ? '<img src="'+esc(logoUrl)+'" alt="" onerror="logoFallback(this)">'
        : '<span class="logo-fallback">'+esc(((cur&&cur.name)||'WEB').slice(0,3).toUpperCase())+'</span>';
    }

    const stEl = document.getElementById('npStatus');
    if(wr.playing){
      stEl.textContent = 'Spielt · S/PDIF';
      stEl.className = 'pill live';
    }else if(wr.buffering){
      stEl.textContent = 'Puffert…';
      stEl.className = 'pill buf';
    }else{
      stEl.textContent = 'Bereit';
      stEl.className = 'pill';
    }

    document.getElementById('npCodec').textContent = wr.codec || (cur && cur.codec) || '--';
    const brParts = [];
    if(wr.bitrate) brParts.push(wr.bitrate + ' kbps');
    else if(cur && cur.bitrate) brParts.push(cur.bitrate + ' kbps');
    if(wr.sampleRate) brParts.push(wr.sampleRate);
    document.getElementById('npBitrate').textContent = brParts.join(' · ') || '--';
    const curOff = cur ? (parseInt(cur.volOffset, 10) || 0) : 0;
    document.getElementById('npOut').textContent = formatOutputText(curOff, wr);
    renderIsmWeather(st.ismWeather || null);

    const listSig = JSON.stringify({s: wr.stations, f: wr.favorites, c: cur && cur.id, u: cur && cur.url, o: curOff});
    if(!dragState && listSig !== lastStationsJson){
      lastStationsJson = listSig;
      renderMyList();
      if(lastSearchItems.length) renderSearchResults();
    }
  }catch(e){}
}
pollStatus();
setInterval(pollStatus, 2000);
</script>
</body>
</html>"""


def _is_safe_stream_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        host = parsed.hostname.strip().lower()
        if host in ("localhost", "localhost.localdomain"):
            return False
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_loopback or ip.is_link_local or ip.is_private or ip.is_reserved or ip.is_multicast:
                return False
        return True
    except Exception:
        return False


def _inject_dab_bar(html: str) -> str:
    if 'id="ipdioGwBar"' in html:
        return html
    if "</head>" in html:
        html = html.replace("</head>", DAB_BAR_HEAD_SNIPPET + "\n</head>", 1)
    else:
        html = DAB_BAR_HEAD_SNIPPET + html
    m = re.search(r"<body[^>]*>", html, flags=re.I)
    if m:
        pos = m.end()
        html = html[:pos] + "\n" + DAB_BAR_BODY_SNIPPET + "\n" + html[pos:]
    else:
        html = DAB_BAR_BODY_SNIPPET + html
    return html


async def _fetch_bridge(session: ClientSession, path: str, method: str = "GET", payload=None, timeout_sec: float = 3.0):
    try:
        async with session.request(
            method,
            f"{BRIDGE_API}{path}",
            json=payload if method != "GET" else None,
            timeout=ClientTimeout(total=timeout_sec),
        ) as resp:
            return await resp.json()
    except Exception as e:
        logging.debug(f"Bridge API {path}: {e}")
        return None


async def _is_dab_ready(session: ClientSession) -> bool:
    try:
        async with session.get(f"{DAB_UPSTREAM}/api/status", timeout=ClientTimeout(total=1.2)) as resp:
            return resp.status == 200
    except Exception:
        return False


async def _cache_icons_from_dab(session: ClientSession):
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    for url_path, filename in (
        ("/favicon.ico", "favicon.ico"),
        ("/favicon.png", "favicon.png"),
        ("/apple-touch-icon.png", "apple-touch-icon.png"),
    ):
        dest = STATIC_DIR / filename
        if dest.exists() and dest.stat().st_size > 100:
            continue
        try:
            async with session.get(f"{DAB_UPSTREAM}{url_path}", timeout=ClientTimeout(total=2.0)) as resp:
                if resp.status == 200:
                    data = await resp.read()
                    if len(data) > 100:
                        dest.write_bytes(data)
                        logging.info(f"Icon gecacht: {dest}")
        except Exception:
            pass


async def handle_manifest(request: web.Request) -> web.Response:
    return web.Response(
        text=MANIFEST_JSON,
        content_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


async def handle_static_icon(request: web.Request) -> web.StreamResponse:
    path = request.path
    filename, ctype = STATIC_ICON_MAP[path]
    file_path = STATIC_DIR / filename
    if not file_path.exists():
        await _cache_icons_from_dab(request.app["http"])
    if file_path.exists():
        data = file_path.read_bytes()
        headers = {"Content-Type": ctype, "Cache-Control": "public, max-age=86400"}
        if request.method == "HEAD":
            return web.Response(status=200, headers={**headers, "Content-Length": str(len(data))})
        return web.Response(status=200, body=data, headers=headers)
    return web.Response(status=404)


async def handle_gw_status(request: web.Request) -> web.Response:
    session: ClientSession = request.app["http"]
    st = await _fetch_bridge(session, "/status", "GET", timeout_sec=2.0)
    if not isinstance(st, dict):
        st = {
            "powerOn": True,
            "mode": "dab",
            "lastMode": "dab",
            "lastStationName": "",
            "rtlTcp": {"active": False, "port": 1234, "clientIp": ""},
            "webradio": {"playing": False, "buffering": False, "current": None, "stations": [], "favorites": {}},
            "ismWeather": {"available": False, "scanning": False, "sensors": []},
        }
    st["dabReady"] = await _is_dab_ready(session) if (st.get("powerOn") and st.get("mode") == "dab") else False
    return web.json_response(st)


async def handle_gw_bridge_post(request: web.Request) -> web.Response:
    session: ClientSession = request.app["http"]
    sub = request.path.replace("/gateway", "", 1)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    res = await _fetch_bridge(session, sub, "POST", payload=payload, timeout_sec=6.0)
    if res is None:
        return web.json_response({"ok": False, "error": "bridge_unavailable"}, status=502)
    return web.json_response(res)


async def handle_webradio_search(request: web.Request) -> web.Response:
    session: ClientSession = request.app["http"]
    q = (request.query.get("q") or "").strip()
    country = (request.query.get("country") or "").strip().upper()
    params = {
        "limit": "30",
        "hidebroken": "true",
        "order": "clickcount",
        "reverse": "true",
    }
    if q:
        params["name"] = q
    if country:
        params["countrycode"] = country

    headers = {"User-Agent": "IPdioDABTuner/1.0"}
    items = []
    for base in RADIO_BROWSER_HOSTS:
        try:
            url = f"{base}/json/stations/search?{urllib.parse.urlencode(params)}"
            async with session.get(url, headers=headers, timeout=ClientTimeout(total=6.0)) as resp:
                if resp.status == 200:
                    raw = await resp.json()
                    if isinstance(raw, list):
                        items = raw
                        break
        except Exception:
            continue

    results = []
    seen = set()
    for it in items:
        stream_url = (it.get("url_resolved") or it.get("url") or "").strip()
        name = (it.get("name") or "").strip()
        if not stream_url or not name or stream_url in seen:
            continue
        if not stream_url.startswith(("http://", "https://")):
            continue
        seen.add(stream_url)
        results.append(
            {
                "id": (it.get("stationuuid") or "")[:16] or f"rb_{abs(hash(stream_url)) % 10**8}",
                "name": name[:64],
                "url": stream_url,
                "favicon": (it.get("favicon") or "").strip(),
                "country": (it.get("countrycode") or "").strip().upper(),
                "tags": ", ".join([t.strip() for t in (it.get("tags") or "").split(",") if t.strip()][:3]),
                "codec": (it.get("codec") or "").strip().upper(),
                "bitrate": int(it.get("bitrate") or 0),
            }
        )
    return web.json_response({"ok": True, "results": results})


async def _resolve_playlist_url(session: ClientSession, url: str) -> str:
    low = url.lower().split("?", 1)[0]
    if not low.endswith((".m3u", ".pls")):
        return url
    try:
        async with session.get(url, headers={"User-Agent": "IPdioDABTuner/1.0"}, timeout=ClientTimeout(total=5.0)) as resp:
            if resp.status != 200:
                return url
            txt = (await resp.text(errors="ignore"))[:16384]
            for line in txt.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.lower().startswith("file") and "=" in line:
                    cand = line.split("=", 1)[1].strip()
                    if cand.startswith(("http://", "https://")):
                        return cand
                elif line.startswith(("http://", "https://")):
                    return line
    except Exception:
        pass
    return url


async def handle_browser_stream(request: web.Request) -> web.StreamResponse:
    session: ClientSession = request.app["http"]
    station_id = (request.query.get("id") or "").strip()
    target_url = (request.query.get("url") or "").strip()

    if station_id and not target_url:
        st = await _fetch_bridge(session, "/status", "GET", timeout_sec=2.0)
        for item in ((st or {}).get("webradio") or {}).get("stations") or []:
            if item.get("id") == station_id:
                target_url = item.get("url") or ""
                break

    if not target_url or not _is_safe_stream_url(target_url):
        return web.Response(status=400, text="Invalid stream URL")

    target_url = await _resolve_playlist_url(session, target_url)
    if not _is_safe_stream_url(target_url):
        return web.Response(status=400, text="Invalid resolved stream URL")

    upstream_headers = {
        "User-Agent": "IPdioDABTuner/1.0",
        "Icy-MetaData": "0",
    }
    try:
        async with session.get(
            target_url,
            headers=upstream_headers,
            timeout=ClientTimeout(total=None, sock_connect=8.0, sock_read=25.0),
        ) as upstream:
            ctype = upstream.headers.get("Content-Type", "audio/mpeg").split(";")[0].strip()
            if ctype in ("", "application/octet-stream", "text/plain"):
                ctype = "audio/mpeg"
            resp = web.StreamResponse(
                status=200,
                headers={
                    "Content-Type": ctype,
                    "Cache-Control": "no-store, no-cache",
                    "X-Accel-Buffering": "no",
                },
            )
            await resp.prepare(request)
            async for chunk in upstream.content.iter_chunked(16384):
                if not chunk:
                    break
                try:
                    await resp.write(chunk)
                except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
                    break
            return resp
    except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
        return web.Response(status=499)
    except Exception as e:
        logging.warning(f"Browser-Stream Fehler ({target_url}): {e}")
        return web.Response(status=502, text="Stream nicht erreichbar")


async def proxy_to_dab(request: web.Request) -> web.StreamResponse:
    session: ClientSession = request.app["http"]
    qs = f"?{request.query_string}" if request.query_string else ""
    url = f"{DAB_UPSTREAM}{request.path}{qs}"

    body = await request.read() if request.method in ("POST", "PUT", "PATCH") else None
    fwd_headers = {}
    for k, v in request.headers.items():
        lk = k.lower()
        if lk in ("host", "connection", "content-length", "accept-encoding"):
            continue
        fwd_headers[k] = v

    is_stream = request.path.startswith("/stream")
    timeout = ClientTimeout(total=None, sock_connect=3.0, sock_read=None) if is_stream else ClientTimeout(total=15.0)

    try:
        async with session.request(
            request.method,
            url,
            data=body,
            headers=fwd_headers,
            timeout=timeout,
            allow_redirects=False,
        ) as upstream:
            ctype = upstream.headers.get("Content-Type", "")
            if request.path == "/" and request.method == "GET" and "text/html" in ctype.lower():
                raw_html = await upstream.text(errors="replace")
                patched = _inject_dab_bar(raw_html)
                return web.Response(
                    status=upstream.status,
                    text=patched,
                    content_type="text/html",
                    charset="utf-8",
                    headers={"Cache-Control": "no-store"},
                )

            out_headers = {}
            for k, v in upstream.headers.items():
                lk = k.lower()
                if lk in ("transfer-encoding", "connection", "content-encoding", "content-length"):
                    continue
                out_headers[k] = v

            if is_stream:
                resp = web.StreamResponse(status=upstream.status, headers=out_headers)
                await resp.prepare(request)
                async for chunk in upstream.content.iter_chunked(8192):
                    if not chunk:
                        break
                    try:
                        await resp.write(chunk)
                    except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
                        break
                return resp

            data = await upstream.read()
            return web.Response(status=upstream.status, body=data, headers=out_headers)
    except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
        return web.Response(status=499)
    except Exception:
        if request.path == "/" and request.method == "GET":
            return web.Response(text=DAB_STARTING_HTML, content_type="text/html", charset="utf-8")
        return web.json_response({"ok": False, "error": "dab_starting"}, status=503)


async def handle_catchall(request: web.Request) -> web.StreamResponse:
    session: ClientSession = request.app["http"]
    st = await _fetch_bridge(session, "/status", "GET", timeout_sec=1.5)
    power_on = True if st is None else bool(st.get("powerOn", True))
    mode = "dab" if st is None else str(st.get("mode", "dab"))

    if request.path == "/" and request.method == "GET":
        if not power_on:
            return web.Response(
                text=STANDBY_HTML,
                content_type="text/html",
                charset="utf-8",
                headers={"Cache-Control": "no-store"},
            )
        if mode == "webradio":
            return web.Response(
                text=WEBRADIO_HTML,
                content_type="text/html",
                charset="utf-8",
                headers={"Cache-Control": "no-store"},
            )
        asyncio.create_task(_cache_icons_from_dab(session))
        return await proxy_to_dab(request)

    if power_on and mode == "dab":
        return await proxy_to_dab(request)

    return web.Response(status=404, text="Not found in current mode")


async def on_startup(app: web.Application):
    app["http"] = ClientSession()
    asyncio.create_task(_cache_icons_from_dab(app["http"]))


async def on_cleanup(app: web.Application):
    await app["http"].close()


def main():
    app = web.Application()
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    app.router.add_get("/manifest.webmanifest", handle_manifest)
    for icon_path in STATIC_ICON_MAP:
        app.router.add_route("GET", icon_path, handle_static_icon)
        app.router.add_route("HEAD", icon_path, handle_static_icon)

    app.router.add_get("/gateway/status", handle_gw_status)
    app.router.add_post("/gateway/power", handle_gw_bridge_post)
    app.router.add_post("/gateway/mode", handle_gw_bridge_post)
    app.router.add_post("/gateway/webradio/tune", handle_gw_bridge_post)
    app.router.add_post("/gateway/webradio/stations", handle_gw_bridge_post)
    app.router.add_post("/gateway/webradio/favorite", handle_gw_bridge_post)
    app.router.add_get("/gateway/webradio/search", handle_webradio_search)
    app.router.add_get("/gateway/webradio/browser-stream", handle_browser_stream)

    app.router.add_route("*", "/{tail:.*}", handle_catchall)

    logging.info(f"Starte IPdio Hybrid Gateway auf http://{LISTEN_HOST}:{LISTEN_PORT} ...")
    web.run_app(app, host=LISTEN_HOST, port=LISTEN_PORT, access_log=None)


if __name__ == "__main__":
    main()
