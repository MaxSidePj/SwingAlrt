"""Independent, experimental BTC position ideas. Completed candles only.

No orders, no dependence on the normal bot's open trade, and no market-data
requests. The host supplies candles and delivers returned notifications.
"""
import bisect
import calendar
from datetime import datetime, timezone

DAY=86_400_000
DEFAULTS=dict(enabled=True,range_days=60,edge_fraction=.25,stop_atr=2.,max_stop_pct=12.,
              min_objective_r=2.,cooldown_days=21,max_hold_days=120,account_risk_pct=1.)
BIG_MOVE_DEFAULTS=dict(enabled=False,lookback_days=60,extreme_days=14,min_move_pct=20.,max_retrace_atr=3.)
STRUCTURE_DEFAULTS=dict(enabled=False,reference_months=6,low_room_atr=1.,level_touch_atr=.5,slope_days=5)


def ema(xs,n):
    out=[];v=None
    for x in xs:
        v=x if v is None else v+(x-v)*2/(n+1);out.append(v)
    return out


def atr(cs,n=14):
    v=None
    for i,c in enumerate(cs):
        tr=c['h']-c['l'] if i==0 else max(c['h']-c['l'],abs(c['h']-cs[i-1]['c']),abs(c['l']-cs[i-1]['c']))
        v=tr if v is None else (v*(n-1)+tr)/n
    return v


def weeks(ds):
    groups={}
    for c in ds:
        dt=datetime.fromtimestamp(c['t']/1000,timezone.utc)
        start=c['t']-dt.weekday()*DAY
        groups.setdefault(start,[]).append(c)
    return [dict(t=t,close_t=t+7*DAY-1,o=g[0]['o'],h=max(c['h'] for c in g),
                 l=min(c['l'] for c in g),c=g[-1]['c']) for t,g in sorted(groups.items())
            if len(g)==7 and g[0]['t']==t and g[-1]['close_t']==t+7*DAY-1]


def big_move_context(frame,side,settings=None):
    """Measure a prior directional impulse and how far price has already retraced.

    The anchor must precede the extreme candle, so an unordered high/low pair
    cannot manufacture an impulse. All inputs are already closed by the caller.
    """
    cfg=dict(BIG_MOVE_DEFAULTS,**(settings or {}));ds,hs=frame['ds'],frame['hs']
    if frame['atr']<=0:return dict(allowed=False,reason='No positive daily volatility estimate')
    now=hs[-1]['close_t']+1;price=hs[-1]['c'];sg=1 if side=='long' else -1
    candles=[c for c in ds if c['t']>=now-cfg['extreme_days']*DAY]
    last_daily=ds[-1]['close_t'] if ds else -1
    candles += [c for c in hs if c['close_t']>last_daily]
    if not candles:return dict(allowed=False,reason='No recent extreme')
    extreme=min(candles,key=lambda c:c['l']) if sg==1 else max(candles,key=lambda c:c['h'])
    before=[c for c in ds if now-cfg['lookback_days']*DAY<=c['t'] and c['close_t']<extreme['t']]
    if not before:return dict(allowed=False,reason='No earlier anchor for the move')
    anchor=max(c['h'] for c in before) if sg==1 else min(c['l'] for c in before)
    if anchor<=0:return dict(allowed=False,reason='Invalid price anchor')
    level=extreme['l'] if sg==1 else extreme['h']
    move=100*(anchor-level)/anchor if sg==1 else 100*(level-anchor)/anchor
    retrace=max(0.,sg*(price-level))/frame['atr']
    allowed=move>=cfg['min_move_pct'] and retrace<=cfg['max_retrace_atr']
    reason=(f"Prior {'drop' if sg==1 else 'rally'} only {move:.1f}% (<{cfg['min_move_pct']:g}%)" if move<cfg['min_move_pct'] else
            f"Entry already {retrace:.1f} daily ATR from the extreme (>{cfg['max_retrace_atr']:g})" if retrace>cfg['max_retrace_atr'] else
            f"After a {move:.1f}% {'drop' if sg==1 else 'rally'}; entry {retrace:.1f} daily ATR from the extreme")
    return dict(allowed=allowed,move_pct=move,retrace_atr=retrace,anchor=anchor,extreme=level,
                extreme_t=extreme['t'],reason=reason)


def monthly_levels(ds,now):
    """Only complete, already closed calendar months; never a future monthly extreme."""
    groups={};current=datetime.fromtimestamp(now/1000,timezone.utc)
    for c in ds:
        d=datetime.fromtimestamp(c['t']/1000,timezone.utc)
        if (d.year,d.month)>=(current.year,current.month):continue
        groups.setdefault((d.year,d.month),[]).append(c)
    result=[]
    for (year,month),g in sorted(groups.items()):
        n=calendar.monthrange(year,month)[1]
        first=int(datetime(year,month,1,tzinfo=timezone.utc).timestamp()*1000)
        if len(g)!=n or g[0]['t']!=first or g[-1]['close_t']!=first+n*DAY-1:continue
        result.append(dict(month=f'{year}-{month:02d}',age=(current.year-year)*12+current.month-month,
                           high=max(c['h'] for c in g),low=min(c['l'] for c in g),end=g[-1]['close_t']+1))
    return result


def structure_context(frame,side,settings=None):
    """Prior monthly liquidity and faster daily recovery, independent of lagging weekly labels."""
    cfg=dict(STRUCTURE_DEFAULTS,**(settings or {}));ds,hs=frame['ds'],frame['hs']
    if not hs or len(ds)<cfg['slope_days']+1 or frame['atr']<=0:
        return dict(allowed=False,reason='Insufficient structure history')
    price=hs[-1]['c'];now=hs[-1]['close_t']+1;closes=[c['c'] for c in ds]
    e20=ema(closes,20);e50=ema(closes,50);back=cfg['slope_days']+1
    rising=price>e20[-1] and price>e50[-1] and e20[-1]>e20[-back] and e50[-1]>e50[-back]
    falling=price<e20[-1] and price<e50[-1] and e20[-1]<e20[-back] and e50[-1]<e50[-back]
    levels=monthly_levels(ds,now);previous=next((x for x in levels if x['age']==1),None)
    major=[x for x in levels if 1<=x['age']<=cfg['reference_months']]
    support=min(levels,key=lambda x:x['low']) if levels else None
    resistance=max(major,key=lambda x:x['high']) if major else None
    allowed=True;reason='Monthly structure check passed'
    if side=='long' and frame['regime']=='bearish' and not rising and previous:
        if price>previous['low']+cfg['low_room_atr']*frame['atr']:
            allowed=False;reason=f"Bearish context: entry above {previous['month']} low {previous['low']:,.0f} without a confirmed daily recovery"
    if side=='short' and rising and resistance:
        recent_high=max(c['h'] for c in hs[-3:])
        if recent_high<resistance['high']-cfg['level_touch_atr']*frame['atr']:
            allowed=False;reason=f"Daily recovery is rising; prior {resistance['month']} high {resistance['high']:,.0f} has not been tested by this setup"
    return dict(allowed=allowed,reason=reason,daily_direction='rising' if rising else 'falling' if falling else 'mixed',
                previous_month=previous,major_support=support,major_resistance=resistance)


class Model:
    def __init__(self,data,cfg=None):
        self.cfg=dict(DEFAULTS,**(cfg or {}))
        self.ds=data['1d'];self.hs=data['4h']
        self.dt=[c['close_t'] for c in self.ds];self.ht=[c['close_t'] for c in self.hs]

    def frame(self,T):
        # Match the live fetch windows rather than anchoring indicators at the start of a backtest.
        nd=bisect.bisect_right(self.dt,T);nh=bisect.bisect_right(self.ht,T)
        ds=[c for c in self.ds[max(0,nd-401):nd] if c['t']>=T+1-400*DAY]
        hs=self.hs[max(0,nh-120):nh]
        if len(ds)<240 or len(hs)<20:return None
        ws=weeks(ds)
        if len(ws)<30:return None
        closes=[c['c'] for c in ds];e20=ema(closes,20);e50=ema(closes,50);e200=ema(closes,200)
        wc=[c['c'] for c in ws];w10=ema(wc,10)[-1];w30=ema(wc,30)[-1]
        bull=closes[-1]>e200[-1] and e50[-1]>e200[-1] and wc[-1]>w30 and w10>w30
        bear=closes[-1]<e200[-1] and e50[-1]<e200[-1] and wc[-1]<w30 and w10<w30
        return dict(ds=ds,hs=hs,regime='bullish' if bull else 'bearish' if bear else 'mixed',
                    ema20=e20[-1],ema50=e50[-1],ema200=e200[-1],weekly_ema30=w30,
                    atr=atr(ds),confirmed_t=hs[-1]['close_t']+1)

    def evaluate(self,T):
        f=self.frame(T)
        if not f:return dict(ready=False,regime='insufficient history',signals=[])
        ds,hs,cfg=f['ds'],f['hs'],self.cfg;c=hs[-1];price=c['c']
        prior=ds[-cfg['range_days']-1:-1]
        low=min(x['l'] for x in prior);high=max(x['h'] for x in prior);width=high-low
        if width<=0:return dict(ready=False,regime=f['regime'],signals=[])
        reference=hs[-15:-3];recent=hs[-3:];signals=[];rejected=[]
        for side,sg in [('long',1),('short',-1)]:
            at_edge=price<=low+cfg['edge_fraction']*width if sg==1 else price>=high-cfg['edge_fraction']*width
            aligned=f['regime']==('bullish' if sg==1 else 'bearish')
            at_pullback=aligned and abs(price-f['ema20'])<=f['atr']
            level=min(x['l'] for x in reference) if sg==1 else max(x['h'] for x in reference)
            extreme=min(x['l'] for x in recent) if sg==1 else max(x['h'] for x in recent)
            rng=max(c['h']-c['l'],1e-9)
            close_location=(price-c['l'])/rng if sg==1 else (c['h']-price)/rng
            sweep=sg*(extreme-level)<0 and sg*(price-level)>0
            confirmation=sweep and sg*(price-c['o'])>0 and close_location>=.6
            if not (at_edge or at_pullback) or not confirmation:continue
            # Reversals need a local structure break as well as a wick, rather than a macro label alone.
            structure=price>max(x['h'] for x in hs[-4:-1]) if sg==1 else price<min(x['l'] for x in hs[-4:-1])
            if not aligned and not structure:continue
            structural=min(x['l'] for x in ds[-7:]+recent) if sg==1 else max(x['h'] for x in ds[-7:]+recent)
            risk=max(sg*(price-structural)+.25*f['atr'],cfg['stop_atr']*f['atr'],price*.015)
            if risk/price*100>cfg['max_stop_pct']:continue
            objective=high if sg==1 else low
            objective_r=sg*(objective-price)/risk
            if objective_r<cfg['min_objective_r']:continue
            move=big_move_context(f,side,cfg.get('big_move_filter'))
            monthly=structure_context(f,side,cfg.get('structure_filter'))
            if cfg.get('big_move_filter',{}).get('enabled',False) and not move['allowed']:
                rejected.append(dict(side=side,signal_t=c['close_t']+1,reason=move['reason'],big_move=move))
                continue
            if cfg.get('structure_filter',{}).get('enabled',False) and not monthly['allowed']:
                rejected.append(dict(side=side,signal_t=c['close_t']+1,reason=monthly['reason'],monthly_structure=monthly))
                continue
            why=[f"Completed daily/weekly context: {f['regime']}",
                 f"{'Lower' if sg==1 else 'Upper'} part of the prior {cfg['range_days']}-day range" if at_edge else 'Pullback near the daily 20 EMA within the larger trend',
                 'Confirmed 4h liquidity sweep and reclaim' if sg==1 else 'Confirmed 4h liquidity sweep and rejection',
                 '4h structure break confirmed' if structure else 'Entry agrees with the daily/weekly trend']
            if cfg.get('big_move_filter',{}).get('enabled',False):why.append(move['reason'])
            if cfg.get('structure_filter',{}).get('enabled',False):why.append(monthly['reason'])
            signals.append(dict(side=side,entry=price,stop=price-sg*risk,risk=risk,
                review=price+sg*2*risk,objective=objective,objective_r=objective_r,
                signal_t=c['close_t']+1,regime=f['regime'],kind='trend pullback' if aligned else 'range reversal',big_move=move,monthly_structure=monthly,
                why=why))
        return dict(ready=True,regime=f['regime'],signals=signals,confirmed_t=f['confirmed_t'],
                    range_low=low,range_high=high,ema50=f['ema50'],ema200=f['ema200'],rejected=rejected)

    def step(self,tr,c):
        """Manage one 4h bar; stop first on ambiguity. Trailing changes apply next bar."""
        sg=1 if tr['side']=='long' else -1;events=[]
        adverse=c['l'] if sg==1 else c['h'];favorable=c['h'] if sg==1 else c['l']
        if sg*(adverse-tr['stop'])<=0:
            fill=min(c['o'],tr['stop']) if sg==1 else max(c['o'],tr['stop'])
            self.close(tr,fill,c['close_t']+1,'structural stop')
            return ['exit']
        if not tr['reviewed'] and sg*(favorable-tr['review'])>=0:
            tr['realized']+=.25*sg*(tr['review']-tr['entry'])/tr['risk']
            tr['remaining']=.75;tr['reviewed']=True;tr['stop']=tr['entry'];events.append('review')
            if sg*(adverse-tr['stop'])<=0:
                self.close(tr,tr['stop'],c['close_t']+1,'break-even after review')
                return events+['exit']
        if c['close_t']+1-tr['signal_t']>=self.cfg['max_hold_days']*DAY:
            self.close(tr,c['c'],c['close_t']+1,'time review');return events+['exit']
        if tr['reviewed']:
            nd=bisect.bisect_right(self.dt,c['close_t'])
            trailing=self.ds[max(0,nd-20):nd]
            if len(trailing)==20:
                level=min(x['l'] for x in trailing) if sg==1 else max(x['h'] for x in trailing)
                tr['stop']=max(tr['stop'],level) if sg==1 else min(tr['stop'],level)
        return events

    @staticmethod
    def close(tr,price,t,reason):
        sg=1 if tr['side']=='long' else -1
        tr['realized']+=tr['remaining']*sg*(price-tr['entry'])/tr['risk']
        tr.update(remaining=0.,status='closed',exit_t=t,exit_price=price,exit_reason=reason)


def open_idea(sig):
    return dict(sig,initial_stop=sig['stop'],remaining=1.,realized=0.,reviewed=False,status='open')


def message(event,tr,cfg):
    if event=='entry':
        stop_pct=tr['risk']/tr['entry']*100;exposure=cfg['account_risk_pct']/stop_pct
        move=tr.get('big_move',{})
        move_text=(f"Big-move context: {move['move_pct']:.1f}% {'drop' if tr['side']=='long' else 'rally'}; entry {move['retrace_atr']:.1f} daily ATR from the recent extreme."
                   if 'move_pct' in move else 'Big-move context unavailable.')
        monthly=tr.get('monthly_structure',{});levels=[]
        if monthly.get('daily_direction'):levels.append('Faster daily direction: '+monthly['daily_direction']+'.')
        if monthly.get('allowed') is False:levels.append('Structure caution: '+monthly['reason'])
        if tr['side']=='long':
            for key,label in [('previous_month','Previous-month low'),('major_support','Lowest prior completed-month low')]:
                level=monthly.get(key)
                if level:levels.append(f"{label}: {level['low']:,.0f} ({level['month']}).")
        else:
            level=monthly.get('major_resistance')
            if level:levels.append(f"Prior major monthly high: {level['high']:,.0f} ({level['month']}).")
        title=f"POSITION {tr['side'].upper()} candidate · weeks/months"
        body='\n'.join([f"BTC reference entry {tr['entry']:,.0f}; structural invalidation {tr['initial_stop']:,.0f} ({stop_pct:.1f}%).",
            f"Context: {tr['regime']}; {tr['kind']}.",
            move_text,
            *levels,
            f"First review {tr['review']:,.0f}: model reduces 25% and moves the rest to break-even.",
            f"Larger range objective {tr['objective']:,.0f}; remaining 75% can run for weeks/months with a structural trail.",
            f"At {cfg['account_risk_pct']:g}% account risk, position notional is about {exposure:.2f}x account equity before costs. Keep liquidation beyond invalidation.",
            'Separate from your normal trade; check combined exposure. No automatic order.',
            'Experimental technical setup; not a prediction of the global economy or a guarantee.',
            '',*tr['why']])
    elif event=='review':
        title=f"POSITION {tr['side'].upper()} · first review reached"
        body=f"From {tr['entry']:,.0f}: model reduced 25% at {tr['review']:,.0f}; stop on the remainder moved to break-even. Runner uses a 20-day structural trail."
    else:
        title=f"POSITION {tr['side'].upper()} · idea closed"
        body=f"From {tr['entry']:,.0f}: {tr['exit_reason']} at {tr['exit_price']:,.0f}. Model result {tr['realized']:+.2f}R before costs."
    return dict(title=title,body=body,tags=['compass'],priority=3)


def advance(model,state,T,bootstrap=False):
    """Pure state transition shared by live delivery and historical replay."""
    events=[];cfg=model.cfg
    if not cfg['enabled']:return events
    end=bisect.bisect_right(model.ht,T)
    if not end:return events
    latest=model.hs[end-1]['close_t']
    start=bisect.bisect_right(model.ht,state.get('last_bar_t',latest-1))
    for c in model.hs[start:end]:
        stamp=c['close_t'];tr=state.get('open')
        if tr:
            for kind in model.step(tr,c):events.append(dict(t=stamp+1,event=kind,idea=dict(tr)))
            if tr['status']=='closed':
                state.setdefault('history',[]).append(tr);state['history']=state['history'][-100:];state['open']=None
        # Live catch-up manages existing positions, but never invents missed historical entries.
        if bootstrap and stamp!=latest:
            state['last_bar_t']=stamp;continue
        evaluation=model.evaluate(stamp);state['context']={k:v for k,v in evaluation.items() if k!='signals'}
        if not state.get('open'):
            for sig in evaluation['signals']:
                last=state.setdefault('last_entry_t',{}).get(sig['side'],0)
                if sig['signal_t']-last<cfg['cooldown_days']*DAY:continue
                tr=open_idea(sig);state['open']=tr;state['last_entry_t'][sig['side']]=sig['signal_t']
                events.append(dict(t=stamp+1,event='entry',idea=dict(tr)));break
        state['last_bar_t']=stamp
    return events
