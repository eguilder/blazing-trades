const renderBacktestWithComboDelta = render;

function renderActiveDays(trades) {
  const byDay = new Map();
  for (const {day, action} of trades) {
    if (action === 'EXIT' || action === 'HEDGE_EXIT') continue;
    if (!byDay.has(day)) byDay.set(day, {day, total: 0, counts: new Map()});
    const activity = byDay.get(day);
    activity.total++;
    activity.counts.set(action, (activity.counts.get(action) ?? 0) + 1);
  }
  const busiest = [...byDay.values()]
    .sort((a, b) => b.total - a.total || a.day.localeCompare(b.day))
    .slice(0, 10);
  const items = busiest.map(({day, total, counts}) => {
    const breakdown = [...counts.keys()].sort()
      .map(action => `${action}=${counts.get(action)}`).join(', ');
    return `${day}: ${total} action ${total === 1 ? 'row' : 'rows'} (${breakdown})`;
  });
  $('active-days-list').replaceChildren(...(items.length ? items : ['None']).map(text => {
    const item = document.createElement('li');
    item.textContent = text;
    return item;
  }));
  $('active-days').hidden = false;
}

render = function(result) {
  const nativeNewPlot = Plotly.newPlot;
  try {
    Plotly.newPlot = () => Promise.resolve();
    renderBacktestWithComboDelta(result);
  } finally {
    Plotly.newPlot = nativeNewPlot;
  }
  const openCredits = {};
  let comboRealizedPnl = 0;
  let hedgeOpenCashFlow = 0;
  document.querySelectorAll('#rows tr').forEach((row, index) => {
    const trade = result.trades[index];
    row.cells[6].textContent = Number.isFinite(trade.tDelta) ? trade.tDelta.toFixed(3) : '—';
    const isOption = trade.leg === 'P' || trade.leg === 'C';
    const isOpening = trade.action === 'ENTRY' || trade.note.toLowerCase().startsWith('open ');
    trade.positionPnl = null;
    if (isOption && isOpening) {
      openCredits[trade.leg] = trade.cashFlow;
    } else if (isOption) {
      trade.positionPnl = (openCredits[trade.leg] || 0) + trade.cashFlow;
      comboRealizedPnl += trade.positionPnl;
      delete openCredits[trade.leg];
    } else if (trade.action === 'HEDGE') {
      hedgeOpenCashFlow += trade.cashFlow;
    } else if (trade.action === 'HEDGE_EXIT') {
      trade.positionPnl = hedgeOpenCashFlow + trade.cashFlow;
      comboRealizedPnl += trade.positionPnl;
      hedgeOpenCashFlow = 0;
    }
    trade.comboPnl = comboRealizedPnl;
    row.cells[10].textContent = trade.positionPnl == null ? '' : trade.positionPnl.toFixed(2);
    row.cells[11].textContent = comboRealizedPnl.toFixed(2);
  });
  const trades = result.trades;
  renderActiveDays(trades);
  const isOpeningTrade = t => t.action === 'ENTRY' || t.action === 'HEDGE' || t.note.toLowerCase().startsWith('open ');
  const countsByDay = {};
  const seenByDay = {};
  trades.forEach(t => countsByDay[t.day] = (countsByDay[t.day] || 0) + 1);
  const markerPixelOffset = trades.map(t => {
    const index = seenByDay[t.day] || 0;
    seenByDay[t.day] = index + 1;
    const count = countsByDay[t.day];
    return (index - (count - 1) / 2) * 10;
  });
  const hoverData = trades.map(t => [
    t.day, t.action, t.leg, t.expiry, t.strike?.toFixed(2) ?? '—', t.delta?.toFixed(3) ?? '—',
    t.tDelta?.toFixed(3) ?? '—', t.price.toFixed(3), t.spot.toFixed(2), t.cashFlow.toFixed(2),
    t.positionPnl == null ? '—' : t.positionPnl.toFixed(2), t.comboPnl.toFixed(2), t.note,
  ]);
  const hoverTemplate = '<b>%{customdata[0]} | %{customdata[1]} %{customdata[2]}</b><br>Expiry: %{customdata[3]}<br>Strike: %{customdata[4]}<br>Short-position delta: %{customdata[5]}<br>Combo delta: %{customdata[6]}<br>Option price: %{customdata[7]}<br>Spot: %{customdata[8]}<br>CashFlow: %{customdata[9]}<br>Realized position PnL: %{customdata[10]}<br>Total PnL (EOD estimate): %{customdata[11]}<br>%{customdata[12]}<extra></extra>';
  const positionMarks = [];
  const eodPortfolioMarks = [];
  const activePositions = {};
  const eventsByDay = {};
  const realizedPnlByDay = new Map();
  trades.forEach(t => realizedPnlByDay.set(t.day, t.comboPnl));
  let runningRealizedPnl = 0, activeHedgeShares = 0, activeHedgeCashFlow = 0;
  trades.forEach(t => (eventsByDay[t.day] ||= []).push(t));
  for (let barIndex = 0; barIndex < result.bars.length; barIndex++) {
    const bar = result.bars[barIndex];
    const vol = rv(result.bars.slice(0, barIndex + 1), VOL_WINDOW) || 0.30;
    const markedContracts = new Set();
    const recordOpenPositions = () => {
      const open = Object.entries(activePositions);
      const modelValues = open.map(([right, position]) => ({right, position, values: bs(bar.close, position.strike, dte(bar.day, position.expiry), vol, +$('rate').value, right)}));
      const comboTDelta = modelValues.reduce((sum, item) => sum - item.values[1], 0);
      for (const item of modelValues) {
        const {right, position, values} = item;
        const key = `${right}|${position.strike}|${position.expiry}`;
        if (markedContracts.has(key)) continue;
        markedContracts.add(key);
        positionMarks.push({day: bar.day, right, strike: position.strike, expiry: position.expiry, spot: bar.close, dte: dte(bar.day, position.expiry), price: values[0], delta: values[1], theta: values[2], volatility: vol, comboTDelta});
      }
    };
    recordOpenPositions();
    for (const trade of eventsByDay[bar.day] || []) {
      if (trade.action === 'HEDGE') { activeHedgeShares = trade.shares || 0; activeHedgeCashFlow = trade.cashFlow; continue; }
      if (trade.action === 'HEDGE_EXIT') { activeHedgeShares = 0; activeHedgeCashFlow = 0; continue; }
      if (trade.leg !== 'P' && trade.leg !== 'C') continue;
      const isOpen = trade.action === 'ENTRY' || trade.note.toLowerCase().startsWith('open ');
      if (isOpen) activePositions[trade.leg] = {strike: trade.strike, expiry: trade.expiry, quantity: 1, openingCashFlow: trade.cashFlow};
      else delete activePositions[trade.leg];
      recordOpenPositions();
    }
    if (realizedPnlByDay.has(bar.day)) runningRealizedPnl = realizedPnlByDay.get(bar.day);
    const eodValues = Object.entries(activePositions).map(([right, position]) => ({
      right,
      position,
      values: bs(bar.close, position.strike, dte(bar.day, position.expiry), vol, +$('rate').value, right),
    }));
    const optionValue = eodValues.reduce((sum, item) => sum + item.values[0] * RULESET.parameters.contract_multiplier * item.position.quantity, 0);
    const unrealizedOptionPnl = eodValues.reduce((sum, item) => sum + item.position.openingCashFlow - item.values[0] * RULESET.parameters.contract_multiplier * item.position.quantity, 0);
    const optionDelta = eodValues.reduce((sum, item) => sum - item.values[1] * item.position.quantity, 0);
    const totalTheta = eodValues.reduce((sum, item) => sum - item.values[2] * RULESET.parameters.contract_multiplier * item.position.quantity, 0);
    const totalDelta = optionDelta + activeHedgeShares / RULESET.parameters.shares_per_contract;
    const unrealizedPnl = unrealizedOptionPnl + activeHedgeCashFlow + bar.close * activeHedgeShares;
    eodPortfolioMarks.push({day: bar.day, spot: bar.close, optionValue, totalTheta, totalDelta, runningRealizedPnl, unrealizedPnl, totalPnl: runningRealizedPnl + unrealizedPnl});
  }
  const totalPnlByDay = new Map(eodPortfolioMarks.map(mark => [mark.day, mark.totalPnl]));
  trades.forEach((trade, index) => {
    trade.totalPnl = totalPnlByDay.get(trade.day) ?? trade.comboPnl;
    hoverData[index][11] = trade.totalPnl.toFixed(2);
    document.querySelectorAll('#rows tr')[index].cells[11].textContent = trade.totalPnl.toFixed(2);
  });
  const actualPnL = eodPortfolioMarks.map(mark => mark.totalPnl);
  let yMin = Math.min(0, ...actualPnL), yMax = Math.max(0, ...actualPnL);
  if (yMax - yMin < 1) { const middle = (yMax + yMin) / 2; yMin = middle - 0.5; yMax = middle + 0.5; }
  const yPadding = Math.max(1, (yMax - yMin) * 0.04);
  const yRange = [yMin - yPadding, yMax + yPadding];
  const strikeHover = 'Date: %{x|%Y-%m-%d}<br>Short %{customdata[0]} strike: %{y:.2f}<br>Expiry: %{customdata[1]} (%{customdata[2]} DTE)<br>Underlying close: %{customdata[3]:.2f}<br>Short position delta/contract: %{customdata[4]:.3f}<extra></extra>';
  const strikeTrace = right => {
    const marks = positionMarks.filter(mark => mark.right === right);
    return {x: marks.map(mark => mark.day), y: marks.map(mark => mark.strike), type: 'scatter', mode: 'markers', name: right === 'P' ? 'Open short put strikes' : 'Open short call strikes', marker: {color: right === 'P' ? '#2e90fa' : '#7a5af8', symbol: right === 'P' ? 'circle' : 'diamond', size: 7, line: {color: '#ffffff', width: 1}}, customdata: marks.map(mark => [right, mark.expiry, mark.dte, mark.spot, -mark.delta]), hovertemplate: strikeHover};
  };
  const transactionActions = new Set(['ENTRY', 'CLOSE', 'EXIT', 'ROLL', 'REPOSITION']);
  const eventRows = trades.filter(t => transactionActions.has(t.action) && Number.isFinite(t.strike));
  const eventCountsByDay = {};
  const eventSeenByDay = {};
  eventRows.forEach(t => eventCountsByDay[t.day] = (eventCountsByDay[t.day] || 0) + 1);
  const allPriceLevels = result.bars.flatMap(b => [b.low, b.high]).concat(positionMarks.map(mark => mark.strike), eventRows.map(t => t.strike));
  const priceSpan = Math.max(1, Math.max(...allPriceLevels) - Math.min(...allPriceLevels));
  const eventStackStep = priceSpan * 12 / Math.max(220, $('price-chart').clientHeight - 150);
  const eventOffset = new Map(eventRows.map(t => {
    const index = eventSeenByDay[t.day] || 0;
    eventSeenByDay[t.day] = index + 1;
    return [t, (index - (eventCountsByDay[t.day] - 1) / 2) * eventStackStep];
  }));
  const eventHover = 'Date: %{x|%Y-%m-%d}<br>%{customdata[0]} %{customdata[1]}<br>Expiry: %{customdata[2]}<br>Strike: %{customdata[10]}<br>Short-position delta: %{customdata[3]}<br>Spot: %{customdata[4]}<br>Option price/share: %{customdata[5]}<br>CashFlow: %{customdata[6]}<br>Realized position PnL: %{customdata[7]}<br>Realized combo PnL: %{customdata[8]}<br>Total PnL (EOD estimate): %{customdata[11]}<br>%{customdata[9]}<extra></extra>';
  const eventTrace = (actions, name, color, symbol) => {
    const marks = eventRows.filter(t => actions.includes(t.action));
    return {x: marks.map(t => t.day), y: marks.map(t => t.strike + eventOffset.get(t)), type: 'scatter', mode: 'markers', name, marker: {color, symbol, size: 7, line: {color: color === '#fdb022' ? '#533d00' : '#ffffff', width: 1}}, customdata: marks.map(t => [t.action, t.leg, t.expiry, t.delta == null ? '—' : t.delta.toFixed(3), t.spot.toFixed(2), t.price.toFixed(3), t.cashFlow.toFixed(2), t.positionPnl == null ? '—' : t.positionPnl.toFixed(2), t.comboPnl.toFixed(2), t.note, t.strike.toFixed(2), t.totalPnl.toFixed(2)]), hovertemplate: eventHover};
  };
  const priceBarHoverData = result.bars.map((bar, index) => {
    const mark = eodPortfolioMarks[index];
    const previousClose = index > 0 ? result.bars[index - 1].close : null;
    const change = previousClose === null ? null : bar.close - previousClose;
    const changeText = change === null ? 'N/A (first available bar)' : `${change >= 0 ? '+' : ''}${change.toFixed(2)} (${(change / previousClose * 100).toFixed(2)}%)`;
    return [mark.optionValue, mark.totalTheta, mark.totalDelta.toFixed(2), mark.runningRealizedPnl, mark.unrealizedPnl, mark.totalPnl, changeText, mark.totalDelta * RULESET.parameters.contract_multiplier * bar.close];
  });
  const tradeTraces = [
    {x: eodPortfolioMarks.map(mark => mark.day), y: actualPnL, customdata: eodPortfolioMarks.map(mark => [mark.runningRealizedPnl, mark.unrealizedPnl, mark.totalPnl]), mode: 'lines', type: 'scatter', name: 'Estimated total PnL', line: {color: '#175cd3'}, hovertemplate: '<b>%{x|%Y-%m-%d}</b><br>Realized PnL: %{customdata[0]:,.2f}<br>Unrealized PnL: %{customdata[1]:,.2f}<br>Total PnL: %{customdata[2]:,.2f}<extra></extra>'},
    ...[true, false].map(opening => {
      const indices = trades.map((t, i) => isOpeningTrade(t) === opening ? i : -1).filter(i => i >= 0);
      return {x: indices.map(i => trades[i].day), y: indices.map(i => trades[i].totalPnl), customdata: indices.map(i => hoverData[i]), meta: indices, mode: 'markers', type: 'scatter', name: opening ? 'Opening trades' : 'Closing trades', marker: {color: opening ? '#12a150' : '#d92d20', size: 7, line: {color: '#ffffff', width: 1}}, hovertemplate: hoverTemplate};
    }),
  ];
  const priceTraces = [
    {x: result.bars.map(b => b.day), open: result.bars.map(b => b.open), high: result.bars.map(b => b.high), low: result.bars.map(b => b.low), close: result.bars.map(b => b.close), customdata: priceBarHoverData, type: 'ohlc', name: 'Underlying daily OHLC', increasing: {line: {color: '#c5cbd2', width: 5}}, decreasing: {line: {color: '#c5cbd2', width: 5}}, whiskerwidth: 0.7, showlegend: false, hovertemplate: 'Date: %{x|%Y-%m-%d}<br>Open: %{open:.2f}<br>High: %{high:.2f}<br>Low: %{low:.2f}<br>Close / spot: %{close:.2f}<br>Daily change vs previous close: %{customdata[6]}<br>Open short-contract value (EOD mark): %{customdata[0]:,.2f}<br>Total position theta/day: %{customdata[1]:,.2f}<br>Total position delta (including hedge shares): %{customdata[2]}<br>Delta notional (currency units): %{customdata[7]:,.2f}<br>Realized PnL: %{customdata[3]:,.2f}<br>Unrealized PnL: %{customdata[4]:,.2f}<br>Running total PnL: %{customdata[5]:,.2f}<extra></extra>'},
    strikeTrace('P'),
    strikeTrace('C'),
    eventTrace(['ENTRY'], 'New opens', '#12a150', 'circle'),
    eventTrace(['CLOSE', 'EXIT'], 'Close events', '#101828', 'circle'),
    eventTrace(['ROLL'], 'Rolls', '#f79009', 'circle'),
    eventTrace(['REPOSITION'], 'Repositions', '#fdb022', 'circle'),
  ];
  const sharedDateRange = [result.bars[0].day, result.bars.at(-1).day];
  const tradeLayout = {title: {text: 'Estimated total PnL and trades', x: 0.5, xanchor: 'center', y: 1.22, yanchor: 'top'}, hovermode: 'closest', hoverdistance: 25, margin: {l: 70, r: 75, t: 120, b: 55}, legend: {orientation: 'h', x: 0.5, xanchor: 'center', y: 1.05, yanchor: 'top'}, xaxis: {type: 'date', title: 'Trade date', range: [...sharedDateRange]}, yaxis: {title: 'Realized + unrealized PnL', zeroline: true, range: yRange}};
  const priceLayout = {title: {text: 'Underlying OHLC and open short strikes', x: 0.5, xanchor: 'center', y: 1.22, yanchor: 'top'}, hovermode: 'closest', hoverdistance: 4, spikedistance: 45, margin: {l: 70, r: 75, t: 120, b: 50}, legend: {orientation: 'h', x: 0.5, xanchor: 'center', y: 1.05, yanchor: 'top'}, xaxis: {type: 'date', title: 'Date', range: [...sharedDateRange], rangeslider: {visible: true, range: [...sharedDateRange], yaxis: {rangemode: 'auto'}, thickness: 0.16, bgcolor: '#f2f4f7', bordercolor: '#d0d5dd', borderwidth: 1}}, yaxis: {title: 'Underlying price / strike'}};
  Plotly.purge('trades-chart'); Plotly.purge('price-chart');
  Promise.all([
    Plotly.newPlot('trades-chart', tradeTraces, tradeLayout, {responsive: true, scrollZoom: true, displaylogo: false, modeBarButtonsToAdd: ['zoom2d', 'pan2d', 'resetScale2d']}),
    Plotly.newPlot('price-chart', priceTraces, priceLayout, {responsive: true, scrollZoom: true, displaylogo: false, modeBarButtonsToAdd: ['zoom2d', 'pan2d', 'resetScale2d']})
  ]).then(() => {
    const tradesDiv = $('trades-chart'), priceDiv = $('price-chart');
    let markerStackFrame = 0;
    const updateTradeMarkerStacking = () => {
      markerStackFrame = 0;
      const fullLayout = tradesDiv._fullLayout;
      const plotHeight = fullLayout?._size?.h;
      const yRange = fullLayout?.yaxis?.range;
      if (!plotHeight || !yRange || yRange.length !== 2) return;
      const unitsPerPixel = (yRange[1] - yRange[0]) / plotHeight;
      [1, 2].forEach(traceIndex => {
        const trace = tradesDiv.data[traceIndex];
        if (!trace?.meta) return;
        const y = trace.meta.map(i => trades[i].totalPnl + markerPixelOffset[i] * unitsPerPixel);
        Plotly.restyle(tradesDiv, {y: [y]}, [traceIndex]);
      });
    };
    const scheduleTradeMarkerStacking = () => {
      if (markerStackFrame) cancelAnimationFrame(markerStackFrame);
      markerStackFrame = requestAnimationFrame(updateTradeMarkerStacking);
    };
    tradesDiv.on('plotly_relayout', scheduleTradeMarkerStacking);
    const markerResizeObserver = new ResizeObserver(scheduleTradeMarkerStacking);
    markerResizeObserver.observe(tradesDiv);
    scheduleTradeMarkerStacking();
    let syncingDateRange = false;
    const linkDateRanges = (source, target) => source.on('plotly_relayout', event => {
      if (syncingDateRange) return;
      const update = {};
      if (event['xaxis.range']) update['xaxis.range'] = event['xaxis.range'];
      else if (event['xaxis.range[0]'] && event['xaxis.range[1]']) update['xaxis.range'] = [event['xaxis.range[0]'], event['xaxis.range[1]']];
      else if (event['xaxis.autorange']) update['xaxis.autorange'] = true;
      if (!Object.keys(update).length) return;
      syncingDateRange = true;
      Plotly.relayout(target, update).finally(() => syncingDateRange = false);
    });
    linkDateRanges(priceDiv, tradesDiv);
    linkDateRanges(tradesDiv, priceDiv);
    const monthRanges = {'1M': 1, '3M': 3, '6M': 6, '1Y': 12};
    document.querySelectorAll('#price-timeframe-controls button').forEach(button => {
      button.onclick = () => {
        const range = button.dataset.range;
        if (range === 'All') {
          Plotly.relayout(priceDiv, {'xaxis.autorange': true});
          return;
        }
        const endDay = result.bars.at(-1).day;
        const endDate = new Date(`${endDay}T00:00:00Z`);
        const monthsBack = monthRanges[range];
        const startDate = new Date(Date.UTC(endDate.getUTCFullYear(), endDate.getUTCMonth() - monthsBack, 1));
        const maxDay = new Date(Date.UTC(startDate.getUTCFullYear(), startDate.getUTCMonth() + 1, 0)).getUTCDate();
        startDate.setUTCDate(Math.min(endDate.getUTCDate(), maxDay));
        Plotly.relayout(priceDiv, {'xaxis.range': [startDate.toISOString().slice(0, 10), endDay]});
      };
    });
    let cursorX = null, cursorFrame = 0;
    const showCursorLine = x => {
      cursorX = x;
      if (cursorFrame) return;
      cursorFrame = requestAnimationFrame(() => {
        cursorFrame = 0;
        const shape = {type: 'line', xref: 'x', yref: 'paper', x0: cursorX, x1: cursorX, y0: 0, y1: 1, line: {color: '#667085', width: 1}};
        const update = {shapes: [shape]};
        Plotly.relayout(tradesDiv, update);
        Plotly.relayout(priceDiv, update);
      });
    };
    const clearCursorLine = () => {
      if (cursorFrame) cancelAnimationFrame(cursorFrame);
      cursorFrame = 0;
      Plotly.relayout(tradesDiv, {shapes: []});
      Plotly.relayout(priceDiv, {shapes: []});
    };
    for (const chart of [tradesDiv, priceDiv]) {
      chart.addEventListener('pointermove', event => {
        const dragArea = chart.querySelector('.nsewdrag');
        const range = chart._fullLayout?.xaxis?.range;
        if (!dragArea || !range || range.length < 2) return;
        const rect = dragArea.getBoundingClientRect();
        if (!rect.width || event.clientX < rect.left || event.clientX > rect.right) return;
        const toMillis = value => typeof value === 'number' ? value : new Date(value).getTime();
        const start = toMillis(range[0]), end = toMillis(range[1]);
        if (!Number.isFinite(start) || !Number.isFinite(end)) return;
        const ratio = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
        showCursorLine(new Date(start + ratio * (end - start)));
      });
      chart.addEventListener('pointerleave', clearCursorLine);
    }
  });
};
$('load-rules').onclick=()=>$('rules-file').click();
$('rules-editor').addEventListener('change',()=>{try{updateRulesFromEditor();$('status').textContent='Rule values updated. Run the backtest to apply them.'}catch(error){$('rules-status').textContent=error.message;$('status').innerHTML=`<span class="error">${error.message}</span>`}});
$('save-rules').onclick=()=>{try{updateRulesFromEditor();const file=new Blob([JSON.stringify(RULESET,null,2)+'\n'],{type:'application/json'});const url=URL.createObjectURL(file);const link=document.createElement('a');link.href=url;link.download='short_strangle_rules_custom.json';document.body.appendChild(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);$('status').textContent='Customized ruleset downloaded as short_strangle_rules_custom.json.'}catch(error){$('status').innerHTML=`<span class="error">${error.message}</span>`}};
$('rules-file').onchange=async()=>{try{const file=$('rules-file').files[0];if(!file)return;applyRuleset(JSON.parse(await file.text()));$('status').textContent='Ruleset loaded. Edit values if needed, then run the backtest.'}catch(error){RULESET=null;$('rules-editor').replaceChildren();$('rules-status').textContent='Ruleset not loaded';$('rules-summary').hidden=true;$('status').innerHTML=`<span class="error">${error.message}</span>`}};
