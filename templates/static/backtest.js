let RULESET=null, RULESET_EDITED=false, ENTRY_DTE, ENTRY_DELTA, REPLACEMENT_DELTA, ALERT_DELTA, THREAT_DELTA,
  CLOSE_REVIEW_DELTA, VOL_SPIKE_RATIO, ROLL_DTE,
  EARLY_REPOSITION_MIN_DTE, EARLY_REPOSITION_MAX_DTE, LONG_REPOSITION_MIN_DTE,
  LONG_REPOSITION_DELTA, LOW_DELTA_TRIGGER, LOW_DELTA_REPLACE_BELOW,
  VOL_WINDOW, VOL_BASELINE_WINDOW, CONTRACT_MULTIPLIER, SHARES_PER_CONTRACT,
  SINGLE_LEG_KEEP_DELTA_MIN, LOW_DELTA_REPLACEMENT_TARGET;
const $=id=>document.getElementById(id),cdf=x=>.5*(1+erf(x/Math.SQRT2));function erf(x){const s=Math.sign(x),a=Math.abs(x),t=1/(1+.3275911*a);return s*(1-(((((1.061405429*t-1.453152027)*t)+1.421413741)*t-.284496736)*t+.254829592)*t*Math.exp(-a*a))}
const REQUIRED_RULES = ['entry_dte','entry_delta','replacement_delta','alert_delta','threat_delta','close_review_delta','hedge_max_call_delta','hedge_min_untested_delta','hedge_max_untested_delta','hedge_max_hold_days','vol_spike_ratio','roll_dte','early_reposition_min_dte','early_reposition_max_dte','long_reposition_min_dte','low_delta_trigger','low_delta_replace_below','vol_window','vol_baseline_window','contract_multiplier','shares_per_contract','single_leg_keep_delta_min','low_delta_replacement_target'];
const INTEGER_RULES = new Set(['entry_dte','hedge_max_hold_days','roll_dte','early_reposition_min_dte','early_reposition_max_dte','long_reposition_min_dte','vol_window','vol_baseline_window','contract_multiplier','shares_per_contract']);
const RULE_LABELS = {entry_dte:'Entry duration (DTE)',entry_delta:'Entry target absolute delta',replacement_delta:'Replacement target absolute delta',alert_delta:'General action alert delta',threat_delta:'Long-DTE reposition threshold',close_review_delta:'Temporary-close delta',hedge_max_call_delta:'Hedge maximum call delta',hedge_min_untested_delta:'Hedge minimum untested-leg delta',hedge_max_untested_delta:'Hedge maximum untested-leg delta',hedge_max_hold_days:'Maximum hedge holding period (trading bars)',vol_spike_ratio:'Volatility spike ratio',roll_dte:'Roll DTE threshold',early_reposition_min_dte:'Early reposition minimum DTE',early_reposition_max_dte:'Early reposition maximum DTE',long_reposition_min_dte:'Long reposition applies above DTE',low_delta_trigger:'Low-delta reposition trigger',low_delta_replace_below:'Replace legs below this delta',vol_window:'Rolling volatility window (days)',vol_baseline_window:'Volatility baseline window (days)',contract_multiplier:'Option contract multiplier',shares_per_contract:'Shares per option contract',single_leg_keep_delta_min:'Minimum untested-leg absolute delta to keep unchanged',low_delta_replacement_target:'Replacement target for legs below the single-leg floor'};
RULE_LABELS.risk_reposition_delta = 'Risk reposition delta';
RULE_LABELS.risk_roll_delta = 'Risk roll delta';
RULE_LABELS.hedge_min_spot = 'Minimum spot for a stock hedge';
const RULE_GROUPS = [
  {title:'Entry rules', keys:['entry_dte','entry_delta']},
  {title:'Alert levels', keys:['alert_delta','threat_delta','risk_reposition_delta','risk_roll_delta','close_review_delta','roll_dte']},
  {title:'Reposition rules', keys:['early_reposition_min_dte','early_reposition_max_dte','long_reposition_min_dte','low_delta_trigger','single_leg_keep_delta_min']},
  {title:'Replacement rules', keys:['replacement_delta','low_delta_replace_below','low_delta_replacement_target']},
  {title:'Hedge rules', keys:['hedge_min_spot','hedge_max_call_delta','hedge_min_untested_delta','hedge_max_untested_delta']},
  {title:'Volatility parameters', keys:['vol_window','vol_baseline_window','vol_spike_ratio']},
];
const RULE_INFO = {
  risk_reposition_delta:'Absolute delta that triggers a reposition above the roll cutoff. Inside the roll window it triggers a full roll.',
  risk_roll_delta:'Absolute delta on either leg that triggers a roll of both legs to a later monthly expiry.',
  entry_dte:'Target days to expiration for a new strangle. The backtest selects the first standard monthly expiry on or after this target.',
  entry_delta:'Target absolute option delta for each short leg when opening a new strangle.',
  alert_delta:'General short-leg absolute-delta alert used by the roll, hedge eligibility, early reposition, and low-delta rules.',
  threat_delta:'Minimum absolute delta that triggers the long-DTE reposition rule when DTE is above the configured long-reposition boundary.',
  close_review_delta:'Absolute delta threshold for temporary-close review. The backtest closes both legs if this threshold is met with a strike breach or volatility spike.',
  roll_dte:'At or below this DTE, a threatened position is fully rolled; both legs move together to a new monthly expiry.',
  early_reposition_min_dte:'Lower DTE boundary for the early-reposition window, inclusive.',
  early_reposition_max_dte:'Upper DTE boundary for the early-reposition window, inclusive.',
  long_reposition_min_dte:'Long-DTE repositioning applies strictly above this DTE when a leg reaches the threat-delta threshold.',
  low_delta_trigger:'When both legs are below the general alert level, at least one must be below this delta to trigger low-delta tightening.',
  single_leg_keep_delta_min:'During a one-leg reposition, the untested leg is kept only when its absolute delta is at least this value; otherwise both legs are repositioned.',
  replacement_delta:'Target maximum absolute delta for replacement strikes selected during rolls and ordinary repositions.',
  low_delta_replace_below:'In low-delta tightening, only legs below this absolute delta are selected for replacement.',
  low_delta_replacement_target:'Target absolute delta for a replacement selected because its existing delta is below the single-leg keep floor.',
  hedge_min_spot:'The underlying spot must be strictly above this threshold in its quote currency. Set it to zero to allow hedges at any positive spot.',
  hedge_max_call_delta:'A stock hedge is considered only when the short-call absolute delta is above the general alert level and no greater than this limit.',
  hedge_min_untested_delta:'Minimum absolute delta of the untested leg for stock-hedge eligibility, inclusive.',
  hedge_max_untested_delta:'Maximum absolute delta of the untested leg for stock-hedge eligibility, inclusive.',
  hedge_max_hold_days:'Maximum number of daily trading bars to hold a stock hedge before closing it and reassessing the options.',
  vol_window:'Number of daily returns used to estimate current rolling realized volatility for option pricing and risk checks.',
  vol_baseline_window:'Historical window used as the comparison baseline for the volatility-spike check.',
  vol_spike_ratio:'A volatility spike is flagged when current rolling realized volatility reaches this multiple of its baseline.',
};
function validateRuleset(data) {
  const p = data?.parameters;
  if (data?.schema_version !== 1 || !p) throw Error('Unsupported ruleset JSON; expected schema_version 1 and parameters.');
  if (p.single_leg_keep_delta_min === undefined) p.single_leg_keep_delta_min = p.single_leg_untested_delta_max ?? 0.15;
  delete p.single_leg_untested_delta_max;
  if (p.low_delta_replacement_target === undefined) p.low_delta_replacement_target = 0.25;
  if (p.hedge_min_spot === undefined) p.hedge_min_spot = 500;
  if (p.hedge_max_hold_days === undefined) p.hedge_max_hold_days = 3;
  delete p.long_reposition_max_dte;
  delete p.early_reposition_max_delta;
  delete p.early_reposition_max_total_delta;
  for (const key of REQUIRED_RULES) if (!Number.isFinite(p[key])) throw Error(`Ruleset is missing numeric parameter: ${key}`);
  for (const key of INTEGER_RULES) if (!Number.isInteger(p[key]) || p[key] < 1) throw Error(`${RULE_LABELS[key]} must be a positive whole number.`);
  const deltaRules = REQUIRED_RULES.filter(key => key.includes('delta'));
  for (const key of deltaRules) if (p[key] < 0 || p[key] > 1) throw Error(`${RULE_LABELS[key]} must be between 0 and 1.`);
  for (const key of ['risk_reposition_delta', 'risk_roll_delta']) {
    if (Object.hasOwn(p, key) && (!Number.isFinite(p[key]) || p[key] <= 0 || p[key] > 1)) {
      throw Error(`${RULE_LABELS[key]} must be greater than 0 and at most 1.`);
    }
  }
  if (p.vol_spike_ratio <= 0) throw Error('Volatility spike ratio must be greater than zero.');
  if (!Number.isFinite(p.hedge_min_spot) || p.hedge_min_spot < 0) throw Error('Minimum spot for a stock hedge must be a nonnegative number.');
  if (p.hedge_min_untested_delta > p.hedge_max_untested_delta) throw Error('Hedge minimum untested-leg delta cannot exceed its maximum.');
  if (p.early_reposition_min_dte > p.early_reposition_max_dte) throw Error('Early reposition minimum DTE cannot exceed its maximum.');
}
function renderRulesEditor(data) {
  const editor = $('rules-editor');
  const hiddenParameters = new Set(['contract_multiplier','shares_per_contract','hedge_max_hold_days']);
  const renderField = ([key, value]) => {
    const field = document.createElement('label'); field.className = 'rule-field';
    const labelRow = document.createElement('span'); labelRow.className = 'rule-label-row';
    const label = document.createElement('span'); label.textContent = RULE_LABELS[key] || key.replaceAll('_', ' ');
    const info = document.createElement('span'); info.className = 'rule-info'; info.textContent = 'i'; info.title = RULE_INFO[key] || `Strategy setting: ${key.replaceAll('_', ' ')}.`; info.tabIndex = 0; info.setAttribute('role', 'img'); info.setAttribute('aria-label', info.title);
    labelRow.append(label, info);
    const input = document.createElement('input'); input.type = 'number'; input.required = true; input.dataset.ruleKey = key;
    input.defaultValue = String(value);
    input.addEventListener('input', () => {
      input.classList.toggle('rule-changed', input.valueAsNumber !== Number(input.defaultValue));
    });
    if (INTEGER_RULES.has(key)) { input.min = '1'; input.step = '1'; }
    else if (key.includes('delta')) { input.min = '0'; input.max = '1'; input.step = '0.01'; }
    else if (key === 'hedge_min_spot') { input.min = '0'; input.step = 'any'; }
    else input.step = 'any';
    const hint = document.createElement('small'); hint.textContent = key;
    field.append(labelRow, input, hint);
    return field;
  };
  const groups = RULE_GROUPS.map(group => ({...group, keys: group.keys.filter(key => Object.hasOwn(data.parameters, key))})).filter(group => group.keys.length);
  const groupedKeys = new Set(groups.flatMap(group => group.keys));
  const remaining = Object.entries(data.parameters).filter(([key]) => !hiddenParameters.has(key) && !groupedKeys.has(key));
  if (remaining.length) groups.push({title:'Other strategy rules', keys:remaining.map(([key]) => key), entries:remaining});
  editor.replaceChildren(...groups.map(group => {
    const section = document.createElement('section'); section.className = 'rule-group';
    const heading = document.createElement('h3'); heading.textContent = group.title;
    const grid = document.createElement('div'); grid.className = 'rule-grid';
    const entries = group.entries || group.keys.map(key => [key, data.parameters[key]]);
    grid.replaceChildren(...entries.map(renderField));
    section.append(heading, grid);
    return section;
  }));
}
function applyRuleset(data, {renderEditor = true, edited = false} = {}) {
  validateRuleset(data);
  const p = data.parameters;
  ENTRY_DTE=p.entry_dte; ENTRY_DELTA=p.entry_delta; REPLACEMENT_DELTA=p.replacement_delta; ALERT_DELTA=p.alert_delta; THREAT_DELTA=p.threat_delta;
  CLOSE_REVIEW_DELTA=p.close_review_delta;
  VOL_SPIKE_RATIO=p.vol_spike_ratio; ROLL_DTE=p.roll_dte; EARLY_REPOSITION_MIN_DTE=p.early_reposition_min_dte; EARLY_REPOSITION_MAX_DTE=p.early_reposition_max_dte;
  LONG_REPOSITION_MIN_DTE=p.long_reposition_min_dte; LONG_REPOSITION_DELTA=THREAT_DELTA; SINGLE_LEG_KEEP_DELTA_MIN=p.single_leg_keep_delta_min; LOW_DELTA_REPLACEMENT_TARGET=p.low_delta_replacement_target;
  LOW_DELTA_TRIGGER=p.low_delta_trigger; LOW_DELTA_REPLACE_BELOW=p.low_delta_replace_below; VOL_WINDOW=p.vol_window; VOL_BASELINE_WINDOW=p.vol_baseline_window;
  CONTRACT_MULTIPLIER=p.contract_multiplier; SHARES_PER_CONTRACT=p.shares_per_contract; RULESET=data;
  if (renderEditor) { renderRulesEditor(data); $('rules-summary').open = true; RULESET_EDITED = false; }
  else RULESET_EDITED = edited;
  $('rule-distinction').textContent = `These are separate thresholds: the general action alert is ${ALERT_DELTA.toFixed(2)}, while the long-DTE reposition rule uses ${THREAT_DELTA.toFixed(2)} for DTE above ${LONG_REPOSITION_MIN_DTE}.`;
  const list=[`Expiry selection: standard monthly expirations only; entry/roll DTE is a target, using the first monthly expiry on or after it`,`Entry: ${ENTRY_DTE} target DTE, each leg near ${ENTRY_DELTA.toFixed(2)} absolute delta`,`Replacement target: absolute delta <= ${REPLACEMENT_DELTA.toFixed(2)}`,`General action alert threshold: ${ALERT_DELTA.toFixed(2)} absolute delta (used by roll, hedge, low-delta, and early-reposition rules)`,`Roll: DTE <= ${ROLL_DTE} with a threatened leg; replace both legs into one new monthly expiration`,`Reposition: keep the untested leg unchanged when |delta| >= ${SINGLE_LEG_KEEP_DELTA_MIN.toFixed(2)}; if below, reposition it too toward ${LOW_DELTA_REPLACEMENT_TARGET.toFixed(2)}`,`Temporary-close trigger: delta >= ${CLOSE_REVIEW_DELTA.toFixed(2)} and either a strike breach or rolling realized volatility >= baseline x ${VOL_SPIKE_RATIO.toFixed(2)}; backtest buys back both legs at the daily close, realizes PnL, and can enter again on the next eligible bar`,`Stock hedge settings apply to live reviews. This OHLC backtest has no option spreads or account liquidity, so it does not open stock hedges.`,`Low-delta reposition: both legs < ${ALERT_DELTA.toFixed(2)}, one < ${LOW_DELTA_TRIGGER.toFixed(2)}; replace legs < ${LOW_DELTA_REPLACE_BELOW.toFixed(2)} toward ${LOW_DELTA_REPLACEMENT_TARGET.toFixed(2)}`,`Early reposition: ${EARLY_REPOSITION_MIN_DTE}-${EARLY_REPOSITION_MAX_DTE} DTE, triggered at a short leg's |delta| >= ${ALERT_DELTA.toFixed(2)}`,`Long-DTE reposition: DTE > ${LONG_REPOSITION_MIN_DTE}; threatened-leg delta >= ${LONG_REPOSITION_DELTA.toFixed(2)}`,`Rolling-volatility spike: current rolling realized volatility >= baseline x ${VOL_SPIKE_RATIO.toFixed(2)}`];
  if (EARLY_REPOSITION_MAX_DTE < LONG_REPOSITION_MIN_DTE) list.push(`DTE ${EARLY_REPOSITION_MAX_DTE + 1}-${LONG_REPOSITION_MIN_DTE}: no standard early or long reposition rule`);
  if (ROLL_DTE < EARLY_REPOSITION_MIN_DTE - 1) list.push(`DTE ${ROLL_DTE + 1}-${EARLY_REPOSITION_MIN_DTE - 1}: no standard early reposition rule`);
  if (p.risk_reposition_delta !== undefined) list.push(`Risk reposition: |delta| >= ${p.risk_reposition_delta.toFixed(2)} above ${ROLL_DTE} DTE. Roll inside the roll window.`);
  if (p.risk_roll_delta !== undefined) list.push(`Risk roll: either leg at |delta| >= ${p.risk_roll_delta.toFixed(2)} triggers a roll of both legs to a later monthly expiry.`);
  $('rules-list').innerHTML=list.map(x=>`<li>${x}</li>`).join(''); $('rules-summary').hidden=false; $('rules-status').textContent=`${RULESET_EDITED ? 'Edited' : 'Loaded'}: ${data.name||'Short Strangle Strategy'}`;
}
function updateRulesFromEditor() {
  if (!RULESET) throw Error('Load the shared ruleset JSON first.');
  const updated = structuredClone(RULESET);
  let changed = false;
  for (const input of $('rules-editor').querySelectorAll('input[data-rule-key]')) {
    if (!input.checkValidity() || !Number.isFinite(input.valueAsNumber)) throw Error(`Enter a valid value for ${RULE_LABELS[input.dataset.ruleKey] || input.dataset.ruleKey}.`);
    if (input.valueAsNumber !== Number(input.defaultValue)) changed = true;
    updated.parameters[input.dataset.ruleKey] = input.valueAsNumber;
  }
  applyRuleset(updated, {renderEditor: false, edited: changed});
}
function parseCsv(text){const lines=text.trim().split(/\r?\n/),head=lines.shift().split(',').map(x=>x.trim().toLowerCase()),idx=Object.fromEntries(head.map((x,i)=>[x,i]));return lines.map(line=>{const a=line.split(',');return {day:a[idx.timestamp]?.slice(0,10),open:+a[idx.open],high:+a[idx.high],low:+a[idx.low],close:+a[idx.close]}}).filter(x=>x.day&&x.close>0).sort((a,b)=>a.day.localeCompare(b.day))}
function bs(s,k,d,v,r,right){let t=Math.max(d,1)/365;v=Math.max(v,1e-6);let root=Math.sqrt(t),d1=(Math.log(s/k)+(r+v*v/2)*t)/(v*root),d2=d1-v*root,disc=Math.exp(-r*t),pdf=Math.exp(-d1*d1/2)/Math.sqrt(2*Math.PI),ct=-s*pdf*v/(2*root),price,delta,theta;if(right==='C'){price=s*cdf(d1)-k*disc*cdf(d2);delta=cdf(d1);theta=ct-r*k*disc*cdf(d2)}else{price=k*disc*cdf(-d2)-s*cdf(-d1);delta=cdf(d1)-1;theta=ct+r*k*disc*cdf(-d2)}return [price,delta,theta/365]}
function rv(bars,n){if(bars.length<n+1)return null;let x=[];for(let i=bars.length-n;i<bars.length;i++)x.push(Math.log(bars[i].close/bars[i-1].close));let m=x.reduce((a,b)=>a+b,0)/x.length;return Math.sqrt(x.reduce((a,b)=>a+(b-m)**2,0)/(x.length-1)*252)}
const dayAdd=(d,n)=>new Date(Date.parse(d+'T00:00:00Z')+n*86400000).toISOString().slice(0,10),dte=(a,b)=>(Date.parse(b)-Date.parse(a))/86400000;
function easterSunday(year){const a=year%19,b=Math.floor(year/100),c=year%100,d=Math.floor(b/4),e=b%4,f=Math.floor((b+8)/25),g=Math.floor((b-f+1)/3),h=(19*a+b-d-g+15)%30,i=Math.floor(c/4),k=c%4,l=(32+2*e+2*i-h-k)%7,m=Math.floor((a+11*h+22*l)/451),month=Math.floor((h+l-7*m+114)/31),day=(h+l-7*m+114)%31+1;return new Date(Date.UTC(year,month-1,day))}
function monthlyExpiryInMonth(year,monthIndex){const first=new Date(Date.UTC(year,monthIndex,1)),offset=(5-first.getUTCDay()+7)%7;let expiry=new Date(Date.UTC(year,monthIndex,1+offset+14));const easter=easterSunday(year),goodFriday=new Date(easter.getTime()-2*86400000);let closed=expiry.toISOString().slice(0,10)===goodFriday.toISOString().slice(0,10);if(year>=2022){let juneteenth=new Date(Date.UTC(year,5,19));if(juneteenth.getUTCDay()===6)juneteenth=new Date(juneteenth.getTime()-86400000);else if(juneteenth.getUTCDay()===0)juneteenth=new Date(juneteenth.getTime()+86400000);closed=closed||expiry.toISOString().slice(0,10)===juneteenth.toISOString().slice(0,10)}if(closed)expiry=new Date(expiry.getTime()-86400000);return expiry.toISOString().slice(0,10)}
function monthlyExpiryOnOrAfter(day){const target=new Date(day+'T00:00:00Z');let year=target.getUTCFullYear(),month=target.getUTCMonth();for(let n=0;n<24;n++){const expiry=monthlyExpiryInMonth(year,month);if(expiry>=day)return expiry;month++;if(month===12){month=0;year++}}throw Error(`No monthly expiration found on or after ${day}`)}
function strike(s,exp,day,v,target,right,step,rate,cap=true){
  const center=(right==='P'?Math.floor(s/step):Math.ceil(s/step))*step,direction=right==='P'?-1:1;
  const maxOffset=right==='P'?Math.max(0,Math.ceil(center/step)-1):2**52;
  const evaluate=offset=>{const k=center+direction*step*offset;if(k<=0||!Number.isFinite(k))return null;return {k,delta:bs(s,k,dte(day,exp),v,rate,right)[1]}};
  const first=evaluate(0);if(!first)throw Error(`No positive ${right} strike available`);
  let boundary=0;
  if(Math.abs(first.delta)>target){
    let low=0,high=1,found=false;
    while(high<=maxOffset){const q=evaluate(high);if(q&&Math.abs(q.delta)<=target){found=true;break;}low=high;if(high===maxOffset)break;high=Math.min(high*2,maxOffset)}
    if(!found&&cap)throw Error(`No ${right} strike under delta ${target}`);
    if(found){while(high-low>1){const mid=Math.floor((low+high)/2),q=evaluate(mid);if(q&&Math.abs(q.delta)<=target)high=mid;else low=mid;}boundary=high;}
    else boundary=maxOffset;
  }
  const offsets=new Set([boundary]);if(boundary>0)offsets.add(boundary-1);
  const candidates=[];for(const offset of offsets){const q=evaluate(offset);if(q&&(!cap||Math.abs(q.delta)<=target))candidates.push([Math.abs(target-Math.abs(q.delta)),q.k,q.delta]);}
  candidates.sort((a,b)=>a[0]-b[0]||a[1]-b[1]);if(!candidates.length)throw Error(`No ${right} strike under delta ${target}`);return candidates[0].slice(1);
}
function backtest(bars,step,rate){
  const p=RULESET.parameters;
  let trades=[],legs={},expiry='',cash=0;
  for(let i=0;i<bars.length-1;i++){
    const b=bars[i],history=bars.slice(0,i+1),vol=rv(history,p.vol_window);
    if(!vol)continue;
    const base=rv(history,p.vol_baseline_window)||vol,spike=vol>=base*p.vol_spike_ratio;
    const add=(action,right,leg,opening,note)=>{
      const [price,delta]=bs(b.close,leg.k,dte(b.day,leg.exp),vol,rate,right),flow=price*p.contract_multiplier*(opening?1:-1);
      cash+=flow;const nextLegs={...legs};if(opening)nextLegs[right]=leg;else delete nextLegs[right];
      const tDelta=Object.entries(nextLegs).reduce((sum,[r,x])=>sum-bs(b.close,x.k,dte(b.day,x.exp),vol,rate,r)[1],0);
      trades.push({day:b.day,action,leg:right,expiry:leg.exp,strike:leg.k,delta:-delta,tDelta,price,spot:b.close,cashFlow:flow,note});
    };
    if(!legs.P){
      expiry=monthlyExpiryOnOrAfter(dayAdd(b.day,p.entry_dte));
      const newLegs={P:{k:strike(b.close,expiry,b.day,vol,p.entry_delta,'P',step,rate,false)[0],exp:expiry},C:{k:strike(b.close,expiry,b.day,vol,p.entry_delta,'C',step,rate,false)[0],exp:expiry}};
      legs={};for(const r of ['P','C']){legs[r]=newLegs[r];add('ENTRY',r,legs[r],true,'new monthly strangle; target '+p.entry_dte+' DTE');}continue;
    }
    const vals=Object.fromEntries(['P','C'].map(r=>[r,bs(b.close,legs[r].k,dte(b.day,legs[r].exp),vol,rate,r)[1]]));
    const ap=Math.abs(vals.P),ac=Math.abs(vals.C),d=Math.min(...['P','C'].map(r=>dte(b.day,legs[r].exp)));
    const maxDelta=Math.max(ap,ac),breach=b.close<=legs.P.k||b.close>=legs.C.k;
    let act='',rights=[];
    if(d<=0){act='ROLL';rights=['P','C'];}
    else if(d<=p.roll_dte&&maxDelta>=Math.min(p.alert_delta,p.risk_reposition_delta??Infinity,p.risk_roll_delta??Infinity)){act='ROLL';rights=['P','C'];}
    else if(maxDelta>=p.close_review_delta&&(spike||breach)){act='CLOSE';rights=['P','C'];}
    else if(maxDelta>=(p.risk_roll_delta??Infinity)){act='ROLL';rights=['P','C'];}
    else if(d>p.roll_dte&&maxDelta>=(p.risk_reposition_delta??Infinity)){
      act='REPOSITION';
      rights=['P','C'].filter(right=>Math.abs(vals[right])>=p.risk_reposition_delta);
    }
    else if(ap<p.alert_delta&&ac<p.alert_delta&&Math.min(ap,ac)<p.low_delta_trigger){act='REPOSITION';rights=['P','C'].filter(r=>Math.abs(vals[r])<p.low_delta_replace_below);}
    else if(d>=p.early_reposition_min_dte&&d<=p.early_reposition_max_dte&&maxDelta>=p.alert_delta){act='REPOSITION';rights=['P','C'].filter(r=>Math.abs(vals[r])>=p.alert_delta);}
    else if(d>p.long_reposition_min_dte&&maxDelta>=p.threat_delta){act='REPOSITION';rights=['P','C'].filter(r=>Math.abs(vals[r])>=p.threat_delta);}
    if(act==='REPOSITION'&&rights.length===1){const other=rights[0]==='P'?'C':'P';if(Math.abs(vals[other])<p.single_leg_keep_delta_min)rights=['P','C'];}
    if(act==='CLOSE'){
      const trigger=[breach?'short strike breached':'',spike?'volatility spike':''].filter(Boolean).join(' and ');
      for(const r of ['P','C']){const old=legs[r];add('CLOSE',r,old,false,'temporary close after '+trigger+'; short-leg delta >= '+p.close_review_delta.toFixed(2));delete legs[r];}
      expiry='';continue;
    }
    if(!act)continue;
    if(act==='ROLL'){
      const targetDay = dayAdd(b.day, p.entry_dte);
      const latestExpiry = legs.P.exp > legs.C.exp ? legs.P.exp : legs.C.exp;
      const newExpiry = monthlyExpiryOnOrAfter(targetDay > latestExpiry ? targetDay : dayAdd(latestExpiry, 1));
      for(const r of rights){const old=legs[r];add(act,r,old,false,'close old leg; roll');delete legs[r];}
      for(const r of rights){const target=Math.abs(vals[r])<p.single_leg_keep_delta_min?p.low_delta_replacement_target:p.replacement_delta;legs[r]={k:strike(b.close,newExpiry,b.day,vol,target,r,step,rate)[0],exp:newExpiry};add(act,r,legs[r],true,'open replacement expiry');}
      expiry=Object.values(legs).map(leg=>leg.exp).sort()[0];
    }else{
      for(const r of rights){const old=legs[r],legExpiry=old.exp,target=Math.abs(vals[r])<p.single_leg_keep_delta_min?p.low_delta_replacement_target:p.replacement_delta;add(act,r,old,false,'close old leg; reposition');delete legs[r];legs[r]={k:strike(b.close,legExpiry,b.day,vol,target,r,step,rate)[0],exp:legExpiry};add(act,r,legs[r],true,'open replacement');}
    }
  }
  const b=bars.at(-1),vol=rv(bars,p.vol_window)||.3;
  for(const r of ['P','C'])if(legs[r]){const leg=legs[r],remainingDte=dte(b.day,leg.exp),price=bs(b.close,leg.k,remainingDte,vol,rate,r)[0];cash-=price*p.contract_multiplier;const tDelta=Object.entries(legs).filter(([right])=>right!==r).reduce((sum,[right,openLeg])=>sum-bs(b.close,openLeg.k,dte(b.day,openLeg.exp),vol,rate,right)[1],0);trades.push({day:b.day,action:'EXIT',leg:r,expiry:leg.exp,strike:leg.k,delta:null,tDelta,price,spot:b.close,cashFlow:-price*p.contract_multiplier,note:'end of backtest'});}
  return {trades,pnl:cash,bars};
}function render(result){let cum=0,points=[],rows=[];for(let t of result.trades){cum+=t.cashFlow;t.comboPnl=cum;t.positionPnl=t.cashFlow;let delta=t.delta==null?'—':t.delta.toFixed(3);rows.push(`<tr><td>${t.day}</td><td>${t.action}</td><td>${t.leg}</td><td>${t.expiry}</td><td>${t.strike?.toFixed(2)??'—'}</td><td>${delta}</td><td>${cum.toFixed(2)}</td><td>${t.price.toFixed(3)}</td><td>${t.spot.toFixed(2)}</td><td>${t.cashFlow.toFixed(2)}</td><td>${t.positionPnl.toFixed(2)}</td><td>${cum.toFixed(2)}</td><td>${t.note}</td></tr>`);points.push(t)}$('rows').innerHTML=rows.join('');$('summary').hidden=false;$('summary').innerHTML=`<div class="stat"><span>Estimated P&amp;L</span><strong>${result.pnl.toFixed(2)}</strong></div><div class="stat"><span>Trade rows</span><strong>${points.length}</strong></div><div class="stat"><span>Daily bars</span><strong>${result.bars.length}</strong></div><div class="stat"><span>Period</span><strong>${result.bars[0].day} – ${result.bars.at(-1).day}</strong></div>`;Plotly.newPlot('chart',[{x:points.map(t=>t.day),y:points.map(t=>t.comboPnl),customdata:points.map(t=>[t.action,t.leg,t.expiry,t.strike?.toFixed(2),t.delta?.toFixed(3)??'—',t.price.toFixed(3),t.spot.toFixed(2),t.cashFlow.toFixed(2),t.positionPnl.toFixed(2),t.comboPnl.toFixed(2),t.note]),mode:'lines+markers',type:'scatter',line:{color:'#175cd3'},marker:{size:8},hovertemplate:'<b>%{x} | %{customdata[0]} %{customdata[1]}</b><br>Expiry: %{customdata[2]}<br>Strike: %{customdata[3]}<br>Short-position delta: %{customdata[4]}<br>Price: %{customdata[5]}<br>Spot: %{customdata[6]}<br>Trade cash flow: %{customdata[7]}<br>Position PnL: %{customdata[8]}<br>Combo PnL: %{customdata[9]}<br>%{customdata[10]}<extra></extra>'}],{title:'Estimated cumulative PnL by trade',xaxis:{title:'Trade date',type:'date',rangeslider:{visible:true}},yaxis:{title:'Cumulative PnL',zeroline:true},hovermode:'closest',margin:{l:70,r:20,t:50,b:70}},{responsive:true,scrollZoom:true,displaylogo:false});}
document.querySelectorAll('.tab').forEach(b=>b.onclick=()=>{document.querySelectorAll('.tab,.view').forEach(x=>x.classList.remove('active'));b.classList.add('active');$(b.dataset.view).classList.add('active');if(b.dataset.view==='chart-view'){Plotly.Plots.resize($('trades-chart'));Plotly.Plots.resize($('price-chart'))}});
