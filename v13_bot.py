import os, time, math, json, csv
from pathlib import Path
import pandas as pd
import requests

ROOT=Path(__file__).resolve().parent
STATE=ROOT/'v13_state.json'
API=os.environ.get('API_KEY'); TOKEN=os.environ.get('BOT_TOKEN'); CHAT=os.environ.get('CHAT_ID')
TICK=0.01

def notify(msg):
    channel = os.environ.get('CHANNEL_ID')
    for destination in [CHAT, channel]:
        if not destination:
            continue

        text = msg
        if destination == channel:
            text = "RB FX | V13\nPaper trading - delayed alert\n\n" + msg

        r = requests.post(
            f'https://api.telegram.org/bot{TOKEN}/sendMessage',
            json={'chat_id': destination, 'text': text},
            timeout=20
        )

        if not r.json().get('ok'):
            raise RuntimeError('Telegram delivery failed')

def fetch(interval,n):
    j=requests.get('https://api.twelvedata.com/time_series',params={'symbol':'XAU/USD','interval':interval,'outputsize':n,'timezone':'UTC','apikey':API},timeout=30).json()
    if j.get('status')!='ok': raise RuntimeError('Data API: '+str(j.get('code','error')))
    d=pd.DataFrame(j['values']); d.index=pd.to_datetime(d.pop('datetime'),utc=True)
    return d[['open','high','low','close']].astype(float).sort_index()

def atr(d):
    tr=pd.concat([d.high-d.low,(d.high-d.close.shift()).abs(),(d.low-d.close.shift()).abs()],axis=1).max(axis=1)
    a=tr.copy()*float('nan')
    if len(tr)>=14:
        a.iloc[13]=tr.iloc[:14].mean()
        for i in range(14,len(tr)): a.iloc[i]=(a.iloc[i-1]*13+tr.iloc[i])/14
    return a

def indicators(d):
    d=d.copy(); d['atr']=atr(d); d['fast']=d.close.ewm(span=20,adjust=False).mean(); d['slow']=d.close.ewm(span=50,adjust=False).mean()
    d['trend']=0; d.loc[(d.close>d.fast)&(d.fast>d.slow),'trend']=1; d.loc[(d.close<d.fast)&(d.fast<d.slow),'trend']=-1
    for col,fn in [('high','max'),('low','min')]:
        center=d[col].shift(3); extreme=getattr(d[col].rolling(7),fn)(); d['p'+col]=center.where(center==extreme); d['last'+col]=d['p'+col].ffill()
    return d

def aggregate(d,rule):
    return d.resample(rule).agg({'open':'first','high':'max','low':'min','close':'last'}).dropna()

def prepare(d):
    x=indicators(d); x['localLow']=x.low.rolling(5).min(); x['localHigh']=x.high.rolling(5).max()
    for rule,prefix in [('15min','m'),('1h','h'),('4h','q')]:
        h=indicators(aggregate(d,rule)); h.index=h.index+pd.Timedelta(rule)
        for col in ['trend','lasthigh','lastlow','atr']: x[prefix+col]=h[col].reindex(x.index,method='ffill')
    for rule,prefix,delta in [('1D','d','1D'),('W-MON','w','7D')]:
        h=d.resample(rule,label='left',closed='left').agg({'high':'max','low':'min'}).dropna(); h.index+=pd.Timedelta(delta)
        for col in ['high','low']: x[prefix+col]=h[col].reindex(x.index,method='ffill')
    return x

def initial():
    return dict(i=0,day='',daily=0,dailyR=0,lastExit=-100000,swingH=None,swingL=None,brokenH=False,brokenL=False,prev=None,bz=None,sz=None,bs=None,ss=None,trade=None,last=None)

def step(s,t,r):
    events=[]; s['i']+=1; i=s['i']; day=str(t.date()); c,o,h,l,a=map(float,[r.close,r.open,r.high,r.low,r.atr]); prev=s['prev']; s['prev']=c
    if day!=s['day']: s.update(day=day,daily=0,dailyR=0)
    closed=False; tr=s['trade']
    if tr:
        side=tr['side']; stop=tr['stop']; target=tr['tp2']; path=[o,h,l,c] if abs(o-h)<abs(o-l) else [o,l,h,c]; exitp=None; reason=None
        for p in path:
            if side*(p-stop)<=0: exitp=(min(o,stop) if side==1 else max(o,stop)) if p==o else stop; reason='BE' if tr['be'] else 'SL'; break
            if side*(p-target)>=0: exitp=(max(o,target) if side==1 else min(o,target)) if p==o else target; reason='TP2'; break
        if exitp is not None:
            rr=side*(exitp-tr['fill'])/tr['risk']; s['dailyR']+=rr; s['lastExit']=i; s['trade']=None; closed=True
            events.append(('EXIT',f'{reason} | XAUUSD | Exit {exitp:.2f} | {rr:.2f}R',dict(tr,exit=exitp,result=rr,reason=reason,exit_time=str(t))))
        elif not tr['be'] and (h>=tr['tp1'] if side==1 else l<=tr['tp1']):
            tr['be']=True; tr['stop']=tr['fill']; events.append(('BE',f'TP1 reached | Move simulated SL to {tr["stop"]:.2f}',None))
    ph,pl=s['swingH'],s['swingL']; bull=ph is not None and prev is not None and not s['brokenH'] and c>ph>=prev; bear=pl is not None and prev is not None and not s['brokenL'] and c<pl<=prev
    if bull:s['brokenH']=True
    if bear:s['brokenL']=True
    if pd.notna(r.phigh):s.update(swingH=float(r.phigh),brokenH=False)
    if pd.notna(r.plow):s.update(swingL=float(r.plow),brokenL=False)
    if pl is not None and l<pl<c:s['bs']=[i,l]
    if ph is not None and h>ph>c:s['ss']=[i,h]
    if not math.isfinite(a):return events
    zones=[]
    for p,strength in [('m',2),('h',3),('q',4),('d',4),('w',5)]:
        aa=r[p+'atr'] if p in 'mhq' else r['hatr' if p=='d' else 'qatr']; w=max(.75,min(4,float(aa)*.15)) if pd.notna(aa) else float('nan')
        for k in ['high','low']:
            z=r[p+('last' if p in 'mhq' else '')+k]
            if pd.notna(z) and math.isfinite(w) and l<=z+w+a*.30 and h>=z-w-a*.30:zones.append((strength*3-abs(c-z)/max(a,TICK),float(z),w))
    for key,side in [('bz',1),('sz',-1)]:
        candidates=[z for z in zones if side*(c-z[1])>=0]
        if candidates:
            _,z,w=max(candidates,key=lambda z:z[0]); s[key]=[i,z,w]
    def recent(key):return s[key] is not None and i-s[key][0]<=24
    ht,qt=r.htrend,r.qtrend
    if pd.isna(ht) or pd.isna(qt):return events
    regime=ht if ht==qt and ht!=0 else 0
    direction=0; base=None
    for side,bos,zk,sk,level in [(1,bull,'bz','bs',ph),(-1,bear,'sz','ss',pl)]:
        if not bos or not recent(zk) or not recent(sk):continue
        _,z,w=s[zk]
        if side*(c-z)<-w or not (ht!=-side or qt==side) or regime not in (0,side):continue
        if not (side*(c-r.fast)>0 and side*(r.fast-r.slow)>0 and side*(c-o)>0 and abs(c-o)>=a*.65 and abs(c-o)/max(h-l,TICK)>=.55 and side*(c-level)<=a):continue
        direction=side; base=min(r.localLow,s[sk][1]) if side==1 else max(r.localHigh,s[sk][1]); break
    if direction and not s['trade'] and not closed and s['daily']<3 and s['dailyR']>-2 and i-s['lastExit']>=6:
        risk=max(10,direction*(c-base)+a*.15); raw=c-direction*risk; sl=(math.floor(raw/TICK) if direction==1 else math.ceil(raw/TICK))*TICK; risk=direction*(c-sl)
        if 10-1e-6<=risk<=15+1e-6:
            tick=lambda p:math.floor(p/TICK+.5)*TICK
            tr=dict(side=direction,entry=c,fill=c+direction*2*TICK,stop=sl,initialSL=sl,risk=risk,tp1=tick(c+direction*risk),tp2=tick(c+direction*risk*2),tp3=tick(c+direction*risk*3),be=False,time=str(t)); s['trade']=tr; s['daily']+=1
            for key in ['bz','sz','bs','ss']:s[key]=None
            events.append(('ENTRY',f'{"BUY" if direction==1 else "SELL"} XAUUSD M5 | V13 MOMENTUM\nEntry: {c:.2f}\nSL: {sl:.2f}\nTP1: {tr["tp1"]:.2f}\nTP2: {tr["tp2"]:.2f}\nTP3 reference: {tr["tp3"]:.2f}\nRisk: {risk/.1:.1f} pips\nPaper signal | {t} UTC candle',None))
    return events

def save(s):
    tmp=STATE.with_suffix('.tmp'); tmp.write_text(json.dumps(s,allow_nan=False)); tmp.replace(STATE)

def main():
    if not all([API,TOKEN,CHAT]):
        raise SystemExit('Missing repository secrets')
    s=json.loads(STATE.read_text()) if STATE.exists() else initial()
    first=s['last'] is None
    now=pd.Timestamp.now(tz='UTC')
    x=prepare(fetch('5min',5000))
    x=x[x.index+pd.Timedelta(minutes=5)<=now-pd.Timedelta(seconds=10)]
    if x.empty: raise RuntimeError('No closed candles')
    if s['last'] and pd.Timestamp(s['last'])<x.index[0]:
        raise RuntimeError('State is older than available history')
    for t,r in x.iterrows():
        if s['last'] and t<=pd.Timestamp(s['last']): continue
        events=step(s,t,r); s['last']=str(t)
        if not first:
            for kind,msg,record in events:
                if record:
                    p=ROOT/'v13_trades.csv'; exists=p.exists()
                    with p.open('a',newline='') as f:
                        w=csv.DictWriter(f,fieldnames=list(record))
                        if not exists: w.writeheader()
                        w.writerow(record)
                if now-(t+pd.Timedelta(minutes=5))<=pd.Timedelta(minutes=45):
                    notify(msg)
        save(s)
    if first:
        notify('V13 GitHub paper monitor initialized. Historical signals suppressed.')

    if os.environ.get("TEST_NOTIFICATION") == "1":
        notify("V13 Bot - Channel Connection Test")

    print('Last closed candle:',s['last'],'| daily trades:',s['daily'],flush=True)

if __name__=='__main__':
    try:
        main()
    except Exception as e:
        raise SystemExit('Bot failed: '+type(e).__name__) from None
