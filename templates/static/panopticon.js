"use strict";

const $ = id => document.getElementById(id);
const escape = value => String(value ?? "—").replace(/[&<>"']/g, char =>
  ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"})[char]);
const numeric = value => typeof value === "number" && Number.isFinite(value);
const num = (value, digits = 2) => numeric(value) ? value.toLocaleString(undefined,
  {minimumFractionDigits: digits, maximumFractionDigits: digits}) : "—";
const strikePrice = value => numeric(value) ? value.toLocaleString(undefined,
  {minimumFractionDigits: 2, maximumFractionDigits: 6}) : "—";
const signed = (value, digits = 3) => numeric(value) ? (value > 0 ? "+" : "") + num(value, digits) : "—";
const qty = value => numeric(value) ? value.toLocaleString(undefined, {maximumFractionDigits: 4}) : "—";
const percent = value => numeric(value) ? num(value * 100, 1) + "%" : "—";
const rightName = right => right === "P" ? "Put" : "Call";
const rightClass = right => right === "P" ? "put" : "call";
const marketTypes = {1: "Live", 2: "Frozen", 3: "Delayed", 4: "Delayed-frozen"};
const panelResults = new Map();
const comboSelections = new Map();
let excessLiquidity = [];
const collapsedPanels = new Set();
let activeCombo;
let snapshot, renderedAt, rosterResult, revision, pendingCombo, pendingSelection, loadingPortfolio = false;
let initialRefreshPending = true;
let levels = [], charts = [], rulesetCatalog = [], blocks = [];
let premiumWatch;
let maximizedPanel;
const positionOverlay = createPanelOverlay((panel, isOpen) => {
  setPanelCollapsed(panel, !isOpen && collapsedPanels.has(panel.dataset.panel));
  if (!isOpen) maximizedPanel = undefined;
  redraw();
});

function table(headers, rows, label) {
  return '<table aria-label="' + label + '"><thead><tr>' +
    headers.map(header => '<th scope="col">' + header + '</th>').join("") +
    '</tr></thead><tbody>' + rows.map(row => '<tr>' +
      row.map((field, index) => index ? '<td>' + field + '</td>' :
        '<th scope="row">' + field + '</th>').join("") + '</tr>').join("") +
    '</tbody></table>';
}

function showPortfolio({positions, reviews = [], warnings = [], unpaired = 0}, preview = false) {
  const order = new Intl.Collator("en", {numeric: true, sensitivity: "base"});
  const groups = new Map();
  for (const position of positions) {
    const ticker = position.symbol?.trim().toUpperCase() || "Unknown";
    if (!groups.has(ticker)) groups.set(ticker, []);
    groups.get(ticker).push(position);
  }
  $("portfolio-title").textContent = 'IBKR positions · ' + positions.length +
    (unpaired ? ' · ' + unpaired + ' unmatched short option legs' : '');
  $("portfolio-table").innerHTML = positions.length ? [...groups.keys()].sort(order.compare).map(ticker => {
    const rows = groups.get(ticker).sort((a, b) =>
      order.compare(a.description, b.description) || order.compare(a.account, b.account));
    return '<section class="ticker-frame"><h3>' + escape(ticker) + '</h3><div class="details">' + table(
      ["Instrument", "Type", "Strike", "Quantity", "Avg cost", "Currency", "Account"],
      rows.map(position => [escape(position.description), escape(position.type), strikePrice(position.strike),
        qty(position.quantity), num(position.averageCost), escape(position.currency), escape(position.account)]),
      escape(ticker) + " positions"
    ) + '</div></section>';
  }).join("") : '<p class="empty">No open positions matched this view.</p>';
  if (warnings.length) {
    $("portfolio-table").insertAdjacentHTML("afterbegin", '<ul>' +
      warnings.map(warning => '<li>' + escape(warning) + '</li>').join("") + '</ul>');
  }
  if (!preview && !reviews.length && positions.length) {
    $("portfolio-table").insertAdjacentHTML("afterbegin", '<p class="notice">No matched short put and call pairs available for review.</p>');
  }
  renderReview(positions.length, groups.size);
}

function expiries(group) {
  return [...new Set(group.current.legs.map(leg => leg.expiry))].join(" / ");
}

function dialLegs(position) {
  const [put, call] = position.legs;
  return position.callSpread ? [put, {...call, ...position.callSpread}] : position.legs;
}

function holdChecks(group) {
  const [put, call] = dialLegs(group.current);
  const values = Math.min(put.dte, call.dte) + ' DTE · Put |Δ| ' + num(Math.abs(put.delta), 3) +
    (group.current.callSpread ? ' · Net call |Δ| ' : ' · Call |Δ| ') + num(Math.abs(call.delta), 3);
  const rows = group.holdChecks.map(({rule, conditions}) =>
    '<div class="rule-check"><b>' + escape(rule) + '</b><div>' +
    conditions.map(({text, met}) => '<span class="' + (met ? 'met' : 'unmet') + '">' +
      (met ? '✓ Met' : '× Unmet') + ' · ' + escape(text) + '</span>').join('') + '</div></div>');
  return '<div class="hold-checks"><h3>Why HOLD?</h3>' +
    '<p>Each action requires all its conditions to be met.</p><p class="values">' + values + '</p>' +
    rows.join('') + '</div>';
}

function holdHedges({holdHedges, current, symbol, currency}) {
  const {shares, option, optionIssue} = holdHedges || {};
  if (!shares && !option && !optionIssue) return "";
  const after = value => 'Net Δ in shares ' + signed(current.netDelta, 1) + ' → ' +
    signed(Math.abs(value) < 0.05 ? 0 : value, 1);
  const choices = [];
  if (shares) {
    const count = Math.abs(shares.quantity);
    choices.push('<b>HEDGE · Shares</b><p><strong>' + (shares.quantity > 0 ? 'Buy ' : 'Short ') +
      qty(count) + ' ' + escape(symbol) + (count === 1 ? ' share' : ' shares') +
      '</strong></p>' + after(shares.after));
  }
  if (option) {
    const price = value => num(value, 3);
    const limit = option.bid < option.mid ?
      'Below-mid limit at the bid ' + price(option.bid) + ' · Debit ' + num(option.bidDebit) +
        ' ' + escape(currency) + ' if filled. A fill is not guaranteed.' : 'Bid and ask are equal.';
    choices.push('<b>HEDGE · Options</b><p><strong>Buy ' + qty(option.quantity) + ' × ' +
      escape(symbol) + ' ' + escape(option.expiry) + ' ' + strikePrice(option.strike) + ' ' +
      rightName(option.right).toLowerCase() + '</strong> · Δ ' + signed(option.delta) +
      (option.estimated ? ' (estimated)' : '') + '</p>' + after(option.after) +
      '<p>Bid ' + price(option.bid) + ' · Mid ' + price(option.mid) + ' · Ask ' + price(option.ask) +
      (option.wide ? ' · <span class="wide">Wide spread</span>' : '') + '</p><p>' + limit + '</p>');
  } else if (optionIssue) {
    choices.push('<b>HEDGE · Options</b><p>' + escape(optionIssue) + '</p>');
  }
  return '<section class="hold-hedges"><h3>Optional hedges</h3>' +
    (option && shares ? '<p>These are separate alternatives. Each starts from the current position.</p>' : '') +
    choices.map(choice => '<div class="hedge-choice">' + choice + '</div>').join('') + '</section>';
}

function tradeCopy(group) {
  const {account, tradeShares, replacementNeeded, cashFlow, currency, wideSpreads = [], issues, action, reasons,
    initMarginChange, marginPreviewIssue} = group;
  const messages = [];
  const showChecks = action === "HOLD" && group.holdChecks?.length;
  if (tradeShares || replacementNeeded) {
    const baseCurrency = excessLiquidity.find(row => row.account === account)?.currency;
    const margin = numeric(initMarginChange) ? signed(initMarginChange, 2) : "Unavailable";
    messages.push('<span title="IBKR initMarginChange">Initial margin change</span> <strong>' + margin +
      (numeric(initMarginChange) && baseCurrency ? ' ' + escape(baseCurrency) : '') + '</strong>' +
      (marginPreviewIssue ? ' · ' + escape(marginPreviewIssue) : ''));
  }
  if (tradeShares) {
    const side = tradeShares < 0 ? "Sell" : group.current.shares < 0 ? "Buy to cover" : "Buy";
    messages.push(side + ' ' + qty(Math.abs(tradeShares)) + ' ' + escape(group.symbol) + ' shares');
  }
  if (Object.keys(issues).length) {
    for (const [right, issue] of Object.entries(issues)) {
      messages.push(rightName(right) + ' replacement unavailable · ' + escape(issue));
    }
  } else if (replacementNeeded) {
    messages.push(numeric(cashFlow) ? 'Estimated option ' + (cashFlow >= 0 ? "credit" : "debit") +
      ' <strong>' + num(Math.abs(cashFlow)) + ' ' + escape(currency) + '</strong> at bid/ask mids' :
      'Option cash flow unavailable · bid/ask mids required for all changed legs');
    if (wideSpreads.length) {
      const legs = wideSpreads.map(({side, strike, right, spread}) =>
        escape(side) + ' ' + strikePrice(strike) + ' ' + rightName(right).toLowerCase() +
        ' (' + percent(spread) + ' of midpoint)');
      const impact = cashFlow > 0 ? 'The actual credit may be lower.' :
        cashFlow < 0 ? 'The actual debit may be higher.' : 'You may receive less or pay more than the midpoint estimate.';
      messages.push('<span class="spread-warning"><b>Wide bid/ask spread' + (legs.length > 1 ? 's' : '') +
        '</b> · ' + legs.join(' · ') + '. ' + impact + '</span>');
    }
  } else if (!tradeShares && !showChecks) {
    messages.push(action.includes("CLOSE_REVIEW") ? "Review the position before closing." :
      reasons.some(reason => reason.includes("delta unavailable")) ? "Option delta data is unavailable for this review." :
      action === "HOLD" ? "<strong>HOLD · Keep the current position. No trade is recommended.</strong>" :
      "No trade proposed for this snapshot.");
  }
  const holdDetails = action === "HOLD" ? (showChecks ? holdChecks(group) : "") + holdHedges(group) : "";
  return holdDetails + '<div class="action-copy">' + messages.map(message => '<p>' + message + '</p>').join("") +
    (reasons.length ? '<ul>' + reasons.map((reason, index) => {
      const alert = group.reasonAlerts?.[index];
      const style = alert == null ? '' : alert ? ' class="alert"' : ' class="positive"';
      return '<li' + style + '>' + escape(reason) + '</li>';
    }).join("") + '</ul>' : "") + '</div>';
}

function actionBadge(group) {
  const action = group.action === "HOLD" && (group.holdHedges?.shares || group.holdHedges?.option)
    ? "HEDGE" : group.action;
  return '<span class="badge ' + (action === "HOLD" ? "" : "alert") + '">' +
    escape(action.replaceAll("_", " ")) + '</span>';
}

function comboPremium({current, currency}) {
  return numeric(current.comboPremium)
    ? current.comboPremium.toLocaleString(undefined, /^[A-Z]{3}$/.test(currency)
      ? {style: "currency", currency, minimumFractionDigits: 2, maximumFractionDigits: 2}
      : {minimumFractionDigits: 2, maximumFractionDigits: 2})
    : "Unavailable";
}

function renderComboTab({key, group}, index) {
  const selected = key === activeCombo;
  const [put, call] = group.current.legs;
  const detail = escape(expiries(group)) + ' · ' + strikePrice(put.strike) + 'P / ' +
    strikePrice(call.strike) + 'C · ' + escape(group.account);
  const repeated = blocks.some(other => other.key !== key && other.group.symbol === group.symbol);
  return '<button type="button" role="tab" id="combo-tab-' + index + '" aria-controls="combo-' + index +
    '" aria-selected="' + selected + '" tabindex="' + (selected ? 0 : -1) + '" data-combo-tab="' + index +
    '" title="' + detail + '"><span><strong>' + escape(group.symbol) + '</strong>' + actionBadge(group) +
    '</span><small>' + escape(comboPremium(group)) + ' · Δ ' + signed(group.current.comboDelta) + '</small>' +
    (repeated ? '<small>' + detail + '</small>' : '') + '</button>';
}

function selectCombo(index, focus = true) {
  const portfolioSelected = index === blocks.length;
  // The loading preview should not override the first matched position.
  if (snapshot) activeCombo = portfolioSelected ? "portfolio" : blocks[index].key;
  for (const tab of $("review").querySelectorAll("[data-combo-tab]")) {
    const selected = Number(tab.dataset.comboTab) === index;
    tab.setAttribute("aria-selected", String(selected));
    tab.tabIndex = selected ? 0 : -1;
    $(tab.getAttribute("aria-controls")).hidden = !selected;
    if (selected && focus) tab.focus();
  }
  $("dial-note").hidden = portfolioSelected;
  redraw();
}

function renderReview(positionCount, tickerCount) {
  const openPanel = maximizedPanel;
  positionOverlay.restore(false);
  charts = [];
  blocks = (snapshot?.reviews || []).map(group => {
    const key = group.comboKey;
    return panelResults.get(key) || {key, group, ruleset: group.rulesetKey || rosterResult.ruleset, result: rosterResult};
  });
  const selectedIndex = activeCombo === "portfolio" || !blocks.length
    ? blocks.length : Math.max(0, blocks.findIndex(block => block.key === activeCombo));
  $("review").innerHTML = '<div class="combo-tabs" role="tablist" aria-label="Positions">' +
    blocks.map(renderComboTab).join("") +
    '<button type="button" role="tab" id="portfolio-tab" aria-controls="portfolio" data-combo-tab="' + blocks.length +
    '"><span><strong>IBKR positions</strong><span class="badge">' + positionCount + '</span></span>' +
    '<small>' + tickerCount + (tickerCount === 1 ? ' ticker' : ' tickers') + '</small></button></div>' +
    blocks.map(renderBlock).join("") +
    '<p id="dial-note" class="model-note">The white needle shows combo Δ. The longer orange needle shows put Δ and the shorter one shows call Δ. Behind the delta dial, the shaded blue needle points to Spot on the price arc. The teal IV markers show an approximate one-standard-deviation move from spot. The proposed price arc spans two standard deviations when both legs have IV. The lower and upper bounds use the put’s and call’s respective IV and time to expiry. Θ, Γ and Vega are per-share option Greeks. * Locally estimated Greek.</p>';
  for (const block of $("review").querySelectorAll(".strangle-block")) {
    addComboCharts(block, blocks[Number(block.dataset.position)].group);
  }
  selectCombo(selectedIndex, false);
  const selectedTab = $("review").querySelector('.combo-tabs [aria-selected="true"]');
  const strip = selectedTab.parentElement;
  if (strip.scrollWidth > strip.clientWidth) {
    strip.scrollLeft = selectedTab.getBoundingClientRect().left - strip.getBoundingClientRect().left - 5;
  }
  if (openPanel) {
    const panel = [...$("review").querySelectorAll("[data-panel]")]
      .find(element => element.dataset.panel === openPanel);
    if (panel) maximizePosition(panel);
  }
}

function addComboCharts(block, {current, proposed, spot}) {
  const positions = [current, proposed].filter(Boolean);
  const currentRange = dialRange(spot, positions);
  const deltaLimit = Math.max(0.5, ...positions.flatMap(position =>
    [position.comboDelta, ...dialLegs(position).map(leg => leg.delta)]).filter(numeric)
    .map(value => Math.ceil(Math.abs(value) * 2) / 2));
  for (const canvas of block.querySelectorAll("canvas")) {
    const isCurrent = canvas.dataset.dial === "current";
    const position = isCurrent ? current : proposed;
    const range = isCurrent ? currentRange : proposedDialRange(spot, position);
    charts.push({canvas, position, spot, range, deltaLimit});
  }
}

function updateCombo(index, block) {
  const previous = $("review").querySelector('.strangle-block[data-position="' + index + '"]');
  const oldKey = blocks[index].key;
  const suffix = [":current", ":proposed"].find(view => oldKey + view === maximizedPanel);
  const openPanel = suffix && block.key + suffix;
  if (openPanel) positionOverlay.restore(false);
  if (oldKey !== block.key) {
    panelResults.delete(oldKey);
    if (comboSelections.delete(oldKey)) comboSelections.set(block.key, block.ruleset);
    if (activeCombo === oldKey) activeCombo = block.key;
    for (const view of [":current", ":proposed"]) {
      if (collapsedPanels.delete(oldKey + view)) collapsedPanels.add(block.key + view);
    }
  }
  snapshot.reviews[index] = block.group;
  panelResults.set(block.key, block);
  charts = charts.filter(({canvas}) => !previous.contains(canvas));
  previous.insertAdjacentHTML("afterend", renderBlock(block, index));
  const replacement = previous.nextElementSibling;
  previous.remove();
  blocks[index] = block;
  const tab = $("combo-tab-" + index);
  const focused = tab === document.activeElement;
  tab.outerHTML = renderComboTab(block, index);
  if (focused) $("combo-tab-" + index).focus();
  const firstChart = charts.length;
  addComboCharts(replacement, block.group);
  for (const chart of charts.slice(firstChart)) drawDial(chart);
  if (openPanel) {
    const panel = [...replacement.querySelectorAll("[data-panel]")]
      .find(element => element.dataset.panel === openPanel);
    if (panel) maximizePosition(panel);
  }
}

function renderBlock({group, ruleset, result}, index) {
  const {symbol, currency, account, current, proposed, historicalVol} = group;
  const minDte = Math.min(...current.legs.map(leg => leg.dte));
  const options = rulesetCatalog.map(item => '<option value="' + escape(item.key) + '"' +
    (item.key === ruleset ? ' selected' : '') + '>' + escape(item.name === item.file ? item.file :
      item.name + " · " + item.file) + '</option>').join("");
  const wings = (current.premiumWings || []).map(wing =>
    qty(wing.quantity) + ' ' + rightName(wing.right) + ' ' + strikePrice(wing.strike));
  const heading = '<header class="block-heading"><div class="position-heading"><span class="ticker-badge">' +
    escape(symbol) + '</span><div><h2 title="Net extrinsic premium at current quotes">Combo Premium <strong>' +
    escape(comboPremium(group)) + '</strong></h2><div class="combo-metadata"><p>' + escape(expiries(group)) + ' · ' + minDte +
    ' DTE · ' + escape(account) + ' · HV ' + percent(historicalVol) + '</p>' +
    (wings.length ? '<p>' + escape(current.strategy) + ' · Long ' + escape(wings.join(' · ')) + '</p>' : '') +
    (result ? '<p>' + (result.cached ? 'Cached snapshot ' : 'Snapshot ') +
      escape(new Date(result.updatedAt).toLocaleString()) + '</p>' : '') +
    '</div></div></div><div class="combo-header-actions"><div class="ruleset-controls"><label class="picker"><span class="label">Ruleset</span>' +
    '<select data-ruleset>' + options + '</select></label><button type="button" data-reload ' +
    'title="Reload this combo with fresh data">Reload</button></div></div></header>';
  return '<section class="strangle-block" role="tabpanel" id="combo-' + index + '" aria-labelledby="combo-tab-' +
    index + '" data-position="' + index + '"' + (group.comboKey === activeCombo ? '' : ' hidden') +
    '>' + heading + '<div class="notice warning" data-panel-error role="status" hidden></div>' +
    '<div class="panels">' +
    card("Current position", group, current, false, index) + card("Proposed trade", group, proposed, true, index) +
    '</div>' + (current.shares && snapshot.reviews.filter(other => other.account === account &&
      other.symbol === symbol && other.currency === currency).length > 1 ?
      '<p class="model-note">This stock position is shared with other reviews for the same underlying and account. Share-equivalent deltas across these reviews overlap.</p>' : "") +
    '</section>';
}

function card(title, group, position, proposed, index) {
  const {symbol, spot, currency, action} = group;
  const view = proposed ? "proposed" : "current";
  const panelKey = group.comboKey + ":" + view;
  const contentId = "position-" + index + "-" + view;
  const collapsed = collapsedPanels.has(panelKey);
  const collapseLabel = collapsed ? "Expand" : "Minimize";
  const summary = position ? "Put " + strikePrice(position.legs[0].strike) + " / Call " +
    strikePrice(position.legs[1].strike) + " · Combo Δ " + signed(position.comboDelta) + " · Spot " + num(spot) +
    (!proposed && numeric(position.comboPremium) ? " · Premium " + num(position.comboPremium) + " " + currency : "") :
    action.replaceAll("_", " ") + " · " + (group.reasons[0] || "No proposed adjustment.");
  const copy = proposed ? tradeCopy(group) : "";
  const badge = proposed
    ? actionBadge(group)
    : '<span class="badge">AT SNAPSHOT</span>';
  const start = '<section class="card' + (proposed ? ' proposed' : '') + (collapsed ? ' is-collapsed' : '') +
    '" data-panel="' + escape(panelKey) + '" data-panel-title="' + escape(symbol + " · " + title) + '">' +
    '<div class="card-head"><h2>' + title + '</h2><div class="card-tags">' + badge +
    '<div class="panel-actions"><button type="button" data-collapse aria-controls="' + contentId +
    '" aria-expanded="' + !collapsed + '" title="' + collapseLabel + '" aria-label="' + collapseLabel +
    '">' + (collapsed ? '+' : '−') + '</button><button type="button" data-maximize aria-label="Maximize" ' +
    'title="Maximize">⤢</button></div></div></div>' +
    '<p class="card-summary"' + (collapsed ? '' : ' hidden') + '><strong>' + escape(symbol) +
    '</strong> · ' + escape(summary) + '</p>' +
    '<div class="position-panel-content" id="' + contentId + '"' + (collapsed ? ' hidden' : '') + '>';
  if (!position) return start + '<div class="empty">' + copy + '</div></div></section>';
  const [put, call] = dialLegs(position);
  const [ivLow, ivHigh] = position.ivMove || [];
  const thetaTotal = signed(position.thetaSum, 4);
  const dial = '<div class="dial"><canvas data-dial="' + view + '" role="img" aria-label="Combo delta ' +
    signed(position.comboDelta) + ', short put delta ' + signed(put.delta) +
    (position.callSpread ? ', net call delta ' : ', short call delta ') +
    signed(call.delta) + ', spot ' + num(spot) + ', put strike ' + strikePrice(put.strike) +
    ', short call strike ' + strikePrice(call.strike) +
    longCallStrikes(position).map(strike => ', long call strike ' + strikePrice(strike)).join('') +
    ', IV move lower bound ' + num(ivLow) +
    ', upper bound ' + num(ivHigh) + '"></canvas><div class="dial-readout">' +
    '<div><span class="label">Combo Δ</span><strong>' + signed(position.comboDelta) + '</strong></div>' +
    '<div><span class="label">Spot · ' + escape(currency) + '</span><strong>' + num(spot) + '</strong></div>' +
    '<div><span class="label">Combo Θ/day</span><strong>' + thetaTotal + '</strong></div></div></div>';
  const strikes = '<div class="strike-row">' + dialLegs(position).map(leg =>
    '<div class="strike"><span class="' + rightClass(leg.right) + '">' + rightName(leg.right) +
    ' strike</span><b>' + strikePrice(leg.strike) + '</b><small' + (leg.breached ? ' class="negative" title="Short strike breached"' : '') +
    '>' + (leg.right === "C" && position.callSpread ? 'Net Δ ' : 'Δ ') +
    signed(leg.delta) + (leg.deltaEstimated ? '*' : '') + '</small>' +
    '</div>').join("") + '</div>';
  const rows = [...position.legs, ...(position.longLegs || [])].map(leg => [
      '<span class="' + rightClass(leg.right) + '">' + (leg.quantity > 0 ? 'Long ' : '') + rightName(leg.right) + '</span>' +
        (leg.change ? ' · ' + escape(leg.change) : '') + '<small>' + escape(leg.expiry) + '</small>',
      strikePrice(leg.strike), qty(leg.quantity), signed(leg.delta) + (leg.deltaEstimated ? '*' : ''),
      signed(leg.theta, 4) + (leg.thetaEstimated ? '*' : ''),
      num(leg.gamma, 4), num(leg.vega, 4),
      '<span title="' + escape(leg.ivSource || (numeric(leg.iv) ? "Sample IV" : "Contract IV unavailable")) + '">' +
      percent(leg.iv) + '</span>',
      '<span title="' + escape(leg.premiumSource) + '">' + num(leg.premium) + '</span>'
    ]);
  if (position.callSpread) {
    rows.push(['<strong class="call">Net call</strong>', '', '',
      signed(call.delta) + (call.deltaEstimated ? '*' : ''),
      signed(call.theta, 4) + (call.thetaEstimated ? '*' : ''),
      signed(call.gamma, 4), signed(call.vega, 4), '', '']);
  }
  const legs = table(["Leg / expiry", "Strike", "Qty", "Δ", "Θ/day", "Γ", "Vega", "IV", "Premium"],
    rows, "Leg Greeks");
  const landmarks = '<details class="landmarks"><summary>Estimated spot by |Δ|</summary><div class="details">' +
    table(["Short leg", "Strike", ...levels.map(level => level.toFixed(2))], position.legs.map(leg => [
      '<span class="' + rightClass(leg.right) + '">' + rightName(leg.right) + '</span>' +
        (!numeric(leg.iv) && leg.landmarks.length ? '<small>Historical vol</small>' : ''),
      strikePrice(leg.strike),
      ...levels.map(level => num(leg.landmarks.find(item => item.delta === level)?.spot))
    ]), "Estimated spot prices by absolute option delta") + '</div></details>';
  const metrics = '<div class="metrics"><span>Net Δ (shares) <b>' + signed(position.netDelta, 1) +
    '</b></span><span>Combo Δ <b>' + signed(position.comboDelta) +
    '</b></span><span>ΣΘ/day <b>' + thetaTotal +
    '</b></span><span>IV move (1σ) <b>' + num(ivLow) + ' – ' + num(ivHigh) +
    '</b></span><span>Premium move <b>' + (position.move ? position.move.map(value => num(value)).join(' – ') : '—') +
    '</b></span>' + (position.shares || group.current.shares ? '<span>Stock <b>' + qty(position.shares) + ' shares</b></span>' : '') + '</div>';
  return start + dial + strikes + '<div class="card-body"><div class="details">' + legs + '</div>' +
    metrics + landmarks + copy + '</div></div></section>';
}

function setPanelCollapsed(panel, collapsed) {
  const button = panel.querySelector("[data-collapse]");
  const label = collapsed ? "Expand" : "Minimize";
  panel.classList.toggle("is-collapsed", collapsed);
  panel.querySelector(".position-panel-content").hidden = collapsed;
  panel.querySelector(".card-summary").hidden = !collapsed;
  button.textContent = collapsed ? "+" : "−";
  button.title = label;
  button.setAttribute("aria-label", label);
  button.setAttribute("aria-expanded", String(!collapsed));
}

function maximizePosition(panel) {
  positionOverlay.open(panel, panel.querySelector("[data-maximize]"), panel.dataset.panelTitle);
  maximizedPanel = panel.dataset.panel;
}

function longCallStrikes(position) {
  const call = position.legs[1];
  return (position.longLegs || []).filter(leg => leg.right === "C" && leg.quantity > 0 &&
    leg.expiry === call.expiry && leg.strike > call.strike).map(leg => leg.strike);
}

function dialRange(spot, positions) {
  const prices = positions.flatMap(position => [
    ...position.legs.map(leg => leg.strike), ...longCallStrikes(position), ...(position.ivMove || [])
  ]).filter(numeric);
  if (numeric(spot) && spot > 0) prices.push(spot);
  const low = Math.min(...prices), high = Math.max(...prices);
  const pad = Math.max((high - low) * 0.15, high * 0.01);
  return [Math.max(0, low - pad), high + pad];
}

function proposedDialRange(spot, position) {
  const [low, high] = position.ivMoveTwoSigma || [];
  if (!numeric(low) || !numeric(high) || low >= high) return dialRange(spot, [position]);
  const longs = longCallStrikes(position);
  if (!longs.length) return [low, high];
  const pad = (high - low) * .05;
  return [Math.max(0, Math.min(low, position.legs[1].strike - pad)), Math.max(high, Math.max(...longs) + pad)];
}

function redraw() {
  for (const chart of charts) drawDial(chart);
}

function drawDial({canvas, position, spot, range, deltaLimit}) {
  const {width, height} = canvas.getBoundingClientRect();
  if (!width || !height) return;
  const scale = window.devicePixelRatio || 1;
  canvas.width = width * scale;
  canvas.height = height * scale;
  const ctx = canvas.getContext("2d");
  ctx.scale(scale, scale);
  const compact = width < 440;
  const x = width / 2, y = height * 0.72;
  const radius = Math.max(12, Math.min(width * 0.35, y - (compact ? 44 : 48)));
  const [low, high] = range;
  const [put, call] = dialLegs(position);
  const longCalls = longCallStrikes(position);
  const outerCall = Math.max(call.strike, ...longCalls);
  const upperIV = position.ivMove?.[1];
  const yellowUpside = position.strategy === "Jade lizard" && longCalls.length === 1 &&
    numeric(position.comboDelta) && position.comboDelta > 0 && numeric(upperIV) && outerCall < upperIV;
  const angle = price => Math.PI + Math.PI * Math.max(0, Math.min(1, (price - low) / (high - low)));
  const xy = (a, r) => [x + Math.cos(a) * r, y + Math.sin(a) * r];
  const line = (a, inner, outer, color, weight) => {
    ctx.beginPath(); ctx.moveTo(...xy(a, inner)); ctx.lineTo(...xy(a, outer));
    ctx.strokeStyle = color; ctx.lineWidth = weight; ctx.stroke();
  };
  const arc = (start, end, r, color, weight) => {
    ctx.beginPath(); ctx.arc(x, y, r, start, end);
    ctx.strokeStyle = color; ctx.lineWidth = weight; ctx.stroke();
  };
  const green = [38, 202, 145], yellow = [255, 220, 115], amber = [245, 163, 72], red = [232, 90, 110];
  const blend = (from, to, t) => 'rgb(' + from.map((v, i) => Math.round(v + (to[i] - v) * t)).join(",") + ')';
  const colorAt = price => {
    if (price <= put.strike) return "#e85a6e";
    if (price >= outerCall) return yellowUpside ? "#ffdc73" : "#e85a6e";
    if (price >= call.strike) {
      const t = (price - call.strike) / (outerCall - call.strike);
      if (yellowUpside) return blend(green, yellow, t);
      return t < .5 ? blend(green, amber, t * 2) : blend(amber, red, t * 2 - 1);
    }
    const weight = (price - put.strike) * 2 / (call.strike - put.strike) - 1;
    return blend(green, amber, longCalls.length ? Math.max(0, -weight) : Math.abs(weight));
  };
  const arcWidth = compact ? 12 : 17;
  arc(Math.PI, 2 * Math.PI, radius, "#26364b", arcWidth + 8);
  for (let i = 0; i < 180; i++) {
    arc(Math.PI * (1 + i / 180), Math.PI * (1 + Math.min(i + 1.45, 180) / 180), radius,
      colorAt(low + (i + 0.5) / 180 * (high - low)), arcWidth);
  }
  const fontSize = compact ? 8 : 11;
  ctx.font = '600 ' + fontSize + 'px Consolas, monospace';
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  const deltaRadius = radius * 0.68;
  if (numeric(spot) && spot > 0) {
    const a = angle(spot);
    const start = xy(a, deltaRadius + 2);
    const tip = xy(a, radius - arcWidth / 2 + 1);
    const halfWidth = Math.max(3, radius * .035);
    const dx = Math.sin(a) * halfWidth;
    const dy = -Math.cos(a) * halfWidth;
    const shading = ctx.createLinearGradient(...start, ...tip);
    shading.addColorStop(0, "rgba(121, 186, 255, 0.12)");
    shading.addColorStop(1, "rgba(156, 219, 255, 0.9)");
    ctx.beginPath();
    ctx.moveTo(start[0] + dx, start[1] + dy);
    ctx.lineTo(...tip);
    ctx.lineTo(start[0] - dx, start[1] - dy);
    ctx.closePath();
    ctx.fillStyle = shading;
    ctx.fill();
  }
  const deltaAngle = delta => 1.5 * Math.PI + (delta / deltaLimit) * Math.PI / 2;
  arc(Math.PI, 2 * Math.PI, deltaRadius, "#486078", 1);
  const tickLimit = Math.round(deltaLimit * 20);
  const majorSpacing = Math.PI * deltaRadius / tickLimit;
  const labelWidth = ctx.measureText(signed(deltaLimit, 2)).width;
  const labelInterval = 2 * Math.max(1, Math.ceil((labelWidth + 2) / (2 * majorSpacing)));
  const stagger = majorSpacing * (labelInterval / 2) < labelWidth + 2;
  const deltaLabels = [];
  for (let tick = -tickLimit; tick <= tickLimit; tick++) {
    const delta = tick / 20;
    const a = deltaAngle(delta);
    const major = tick % 2 === 0;
    line(a, deltaRadius - (major ? 6 : 3), deltaRadius,
      major ? "#a4bbd1" : "#627a92", major ? 1.25 : 1);
    const endpoint = Math.abs(tick) === tickLimit;
    if (!endpoint && (tick % labelInterval !== 0 || tickLimit - Math.abs(tick) < labelInterval / 2)) continue;
    const innerLabel = stagger && Math.abs(tick / labelInterval) % 2 === 1;
    const [lx, ly] = xy(a, deltaRadius + (endpoint ? 0 : innerLabel ? -14 : 10));
    deltaLabels.push([delta === 0 ? "0.0" : signed(delta, 2), lx, ly + (endpoint ? 8 : 0)]);
  }
  if (numeric(position.comboDelta)) {
    const a = deltaAngle(position.comboDelta);
    ctx.beginPath();
    ctx.moveTo(...xy(a - Math.PI / 2, compact ? 4 : 6));
    ctx.lineTo(...xy(a, deltaRadius - 3));
    ctx.lineTo(...xy(a + Math.PI / 2, compact ? 4 : 6));
    ctx.closePath();
    ctx.fillStyle = "#edf5ff";
    ctx.fill();
  }
  for (const [leg, length, color] of [[put, 0.82, "#ffac55"], [call, 0.65, "#ff853b"]]) {
    if (!numeric(leg.delta)) continue;
    const a = deltaAngle(leg.delta);
    line(a, 4, deltaRadius * length, color, compact ? 1.5 : 2);
    ctx.beginPath();
    ctx.arc(...xy(a, deltaRadius * length), compact ? 2 : 3, 0, 2 * Math.PI);
    ctx.fillStyle = color;
    ctx.fill();
  }
  ctx.beginPath(); ctx.arc(x, y, 5, 0, 2 * Math.PI);
  ctx.fillStyle = "#162437"; ctx.fill(); ctx.strokeStyle = "#d5e6fb"; ctx.lineWidth = 2; ctx.stroke();
  ctx.fillStyle = "#b1c3d8";
  for (const label of deltaLabels) ctx.fillText(...label);
  ctx.font = '700 ' + (compact ? 10 : 12) + 'px Consolas, monospace';
  const outerLabels = [];
  function labelOuterTick(a, tickRadius, text, color, isLong = false) {
    const [tickX, tickY] = xy(a, tickRadius);
    const halfWidth = ctx.measureText(text).width / 2 + 4;
    const offset = isLong ? Math.sign(Math.cos(a)) * (halfWidth - 8) : 0;
    const labelX = Math.max(halfWidth, Math.min(width - halfWidth, tickX + offset));
    let labelY = Math.max(24, tickY - 10);
    while (outerLabels.some(label => Math.abs(label.x - labelX) < label.halfWidth + halfWidth &&
                                     Math.abs(label.y - labelY) < 15)) {
      labelY -= 15;
    }
    if (labelY < 8) labelY = tickY + 13;
    outerLabels.push({x: labelX, y: labelY, halfWidth});
    ctx.fillStyle = "#101823";
    ctx.fillRect(labelX - halfWidth, labelY - 7, halfWidth * 2, 14);
    ctx.fillStyle = color;
    ctx.fillText(text, labelX, labelY);
  }
  for (const leg of [...position.legs, ...longCalls.map(strike => ({strike, right: "C", long: true}))]) {
    const a = angle(leg.strike);
    const color = leg.right === "P" ? "#8cc5ff" : "#cbb1ff";
    const tickRadius = radius + arcWidth / 2 + 5;
    line(a, radius - arcWidth / 2 - 7, tickRadius, color, 2);
    const strike = (leg.long ? "Long " : "") + strikePrice(leg.strike);
    const label = leg.strike < low ? "← " + strike : leg.strike > high ? strike + " →" : strike;
    labelOuterTick(a, tickRadius, label, color, leg.long);
  }
  if (numeric(spot) && spot > 0) {
    const a = angle(spot);
    const tickRadius = radius + arcWidth / 2 + 7;
    const color = "#9cdbff";
    line(a, radius - arcWidth / 2 + 1, tickRadius, "#142033", 6);
    line(a, radius - arcWidth / 2 + 1, tickRadius, color, 2);
    labelOuterTick(a, tickRadius, "Spot", color);
  }
  for (const [index, bound] of (position.ivMove || []).entries()) {
    if (!numeric(bound)) continue;
    const a = angle(bound);
    const tickRadius = radius + arcWidth / 2 + 9;
    const color = "#75ebd5";
    line(a, radius - arcWidth / 2, tickRadius, "#142033", 5);
    line(a, radius - arcWidth / 2, tickRadius, color, 2);
    labelOuterTick(a, tickRadius, "IV " + percent(position.legs[index].iv), color);
  }
  ctx.fillStyle = "#9cacc1"; ctx.textBaseline = "top";
  const priceLabelOffset = radius + 22;
  ctx.fillText(num(low), x - priceLabelOffset, y + 9);
  ctx.fillText(num(high), x + priceLabelOffset, y + 9);
}

function setPortfolioBusy(busy) {
  $("refresh").disabled = busy;
  for (const control of $("review").querySelectorAll("[data-ruleset], [data-reload]")) control.disabled = busy;
  for (const block of $("review").querySelectorAll(".strangle-block")) {
    const isPending = busy && blocks[Number(block.dataset.position)].key === pendingCombo;
    block.querySelector("[data-reload]").textContent = isPending ? "Reloading…" : "Reload";
    if (isPending) block.querySelector("[data-panel-error]").hidden = true;
    for (const card of block.querySelectorAll(".card")) card.setAttribute("aria-busy", String(isPending));
  }
  $("overlay-content").querySelector(".card")?.setAttribute("aria-busy",
    String(Boolean(busy && pendingCombo && maximizedPanel?.startsWith(pendingCombo + ":"))));
}

async function load(action, ruleset, comboKey, waitForUpdate = false) {
  if (loadingPortfolio) return;
  premiumWatch?.abort();
  if (action) {
    pendingCombo = comboKey;
    pendingSelection = action === "select" ? ruleset : undefined;
  }
  loadingPortfolio = true;
  setPortfolioBusy(true);
  let next;
  try {
    const url = waitForUpdate ? "/api/portfolio?after=" + revision : "/api/portfolio";
    const response = await fetch(url, action ?
      {method: "POST", headers: {"X-Dashboard-Refresh": "1", "Content-Type": "application/json"},
       body: JSON.stringify(comboKey ? {ruleset, action, comboKey,
         otherComboKeys: blocks.map(block => block.key).filter(key => key !== comboKey)} :
         {action, comboRulesets: Object.fromEntries(comboSelections)})} : {});
    const state = await response.json();
    if (!response.ok) throw new Error(state.error || "Portfolio request failed.");
    rulesetCatalog = state.rulesets;
    const feed = $("feed");
    feed.textContent = state.demo ? "Demo data" : "IBKR · " + marketTypes[state.marketDataType];
    feed.dataset.status = state.status;
    excessLiquidity = state.excessLiquidity;
    const multiAccount = new Set(excessLiquidity.map(row => row.account)).size > 1;
    $("excess-liquidity").innerHTML = 'Excess liquidity ' + (excessLiquidity.map(row =>
      (multiAccount ? escape(row.account) + ' ' : '') + '<strong>' + num(row.value) + ' ' +
      escape(row.currency) + '</strong>').join(' · ') || '<strong>—</strong>');
    showPortfolioStatus(state);
    if (initialRefreshPending && state.status !== "loading") {
      next = () => {
        initialRefreshPending = false;
        load("reload");
      };
      return;
    }
    if (state.status === "ready" && state.snapshot) {
      levels = state.deltaLevels;
      const result = {ruleset: state.snapshotRulesetKey, updatedAt: state.updatedAt, cached: state.cached};
      const key = state.comboKey;
      if (key === null) {
        snapshot = state.snapshot;
        rosterResult = result;
        panelResults.clear();
        const rosterKeys = new Set(snapshot.reviews.map(group => group.comboKey));
        for (const [id, selected] of comboSelections) {
          if (!rosterKeys.has(id) || !rulesetCatalog.some(item => item.key === selected)) comboSelections.delete(id);
        }
        showPortfolio(snapshot);
      } else {
        const [group] = state.snapshot.reviews;
        // A premium retry can arrive after the panel has already adopted the new contracts.
        const index = blocks.findIndex(block => block.key === key || block.key === group?.comboKey);
        if (index >= 0 && group) {
          const block = {key: group.comboKey, group, ruleset: result.ruleset, result};
          if (key === pendingCombo && result.ruleset === pendingSelection) comboSelections.set(block.key, result.ruleset);
          updateCombo(index, block);
        } else if (index >= 0) {
          showPanelError(key, state.snapshot.warnings.join(" ") || "No current review was returned for this pair.");
        }
      }
      renderedAt = state.updatedAt;
    } else if (!snapshot && state.positionsPreview && revision !== state.revision) {
      showPortfolio({positions: state.positionsPreview}, true);
    }
    revision = state.revision;
    if (state.status === "idle") {
      next = () => load("reload");
    } else if (state.status === "loading") {
      next = () => load(undefined, undefined, undefined, true);
    } else {
      if (state.status === "error") showPanelError(pendingCombo, state.message);
      if (state.retryingPremiums && !$("positions-workspace").hidden) watchPremiums();
    }
  } catch (error) {
    $("notice").hidden = false;
    $("notice").classList.remove("warning");
    $("notice").classList.add("error");
    $("notice").textContent = error.message || "Could not reach the portfolio service. Refresh to retry.";
    showPanelError(pendingCombo, $("notice").textContent);
  } finally {
    if (!next) pendingCombo = pendingSelection = undefined;
    loadingPortfolio = false;
    setPortfolioBusy(Boolean(next));
    if (next && !$("positions-workspace").hidden) next();
  }
}

function showPanelError(key, message) {
  const index = blocks.findIndex(block => block.key === key);
  if (index < 0) return;
  const panel = $("review").querySelector('.strangle-block[data-position="' + index + '"]');
  panel.querySelector("[data-ruleset]").value = blocks[index].ruleset;
  const error = panel.querySelector("[data-panel-error]");
  error.textContent = message + " Showing the previous snapshot.";
  error.hidden = false;
}

function showPortfolioStatus(state) {
  const notice = $("notice");
  const warnings = state.premiumWarnings || [];
  notice.hidden = state.status === "ready" && !warnings.length;
  notice.classList.toggle("error", state.status === "error");
  notice.classList.toggle("warning", warnings.length > 0);
  notice.textContent = [state.message, ...warnings,
    state.retryingPremiums ? "Retrying quotes in the background." :
    state.status === "error" && state.snapshot ? "Showing the last snapshot." : ""
  ].filter(Boolean).join(" ");
}

async function watchPremiums() {
  const watcher = new AbortController();
  premiumWatch = watcher;
  try {
    while (!watcher.signal.aborted && !$("positions-workspace").hidden) {
      const response = await fetch("/api/portfolio?after=" + revision, {signal: watcher.signal});
      if (!response.ok) break;
      const state = await response.json();
      if (watcher.signal.aborted) return;
      if (state.status !== "ready" || state.updatedAt !== renderedAt) {
        await load();
        return;
      }
      revision = state.revision;
      showPortfolioStatus(state);
      if (!state.retryingPremiums) return;
    }
  } catch (error) {
    if (!watcher.signal.aborted) console.warn("Could not check the premium retry", error);
  } finally {
    if (premiumWatch === watcher) premiumWatch = undefined;
  }
}

$("refresh").addEventListener("click", () => load("refresh"));
$("review").addEventListener("change", event => {
  if (!event.target.matches("[data-ruleset]")) return;
  const block = blocks[Number(event.target.closest(".strangle-block").dataset.position)];
  load("select", event.target.value, block.key);
});
$("review").addEventListener("keydown", event => {
  if (!event.target.matches("[data-combo-tab]")) return;
  const index = Number(event.target.dataset.comboTab);
  const count = blocks.length + 1;
  const next = {ArrowLeft: (index + count - 1) % count,
    ArrowRight: (index + 1) % count, Home: 0, End: count - 1}[event.key];
  if (!Number.isInteger(next)) return;
  event.preventDefault();
  selectCombo(next);
});
$("review").addEventListener("click", event => {
  const tab = event.target.closest("[data-combo-tab]");
  if (tab) {
    selectCombo(Number(tab.dataset.comboTab));
    return;
  }
  const panelControl = event.target.closest("[data-collapse], [data-maximize]");
  if (panelControl) {
    const panel = panelControl.closest("[data-panel]");
    if (panelControl.hasAttribute("data-maximize")) {
      maximizePosition(panel);
    } else {
      const key = panel.dataset.panel;
      const collapse = !collapsedPanels.has(key);
      if (collapse) collapsedPanels.add(key);
      else collapsedPanels.delete(key);
      setPanelCollapsed(panel, collapse);
      redraw();
    }
    return;
  }
  if (!event.target.matches("[data-reload]")) return;
  const block = blocks[Number(event.target.closest(".strangle-block").dataset.position)];
  load("reload", block.ruleset, block.key);
});
window.addEventListener("resize", redraw);

const workspaceViews = ["positions", "backtest"];
let portfolioStarted = false;
function setBacktestOverlay(open) {
  $("backtest-workspace").classList.toggle("chart-maximized", open);
  document.documentElement.classList.toggle("backtest-overlay-open", open);
  document.querySelector("body > header").inert = open;
}

function showWorkspace(view) {
  $("position-connection").hidden = view === "backtest";
  for (const candidate of workspaceViews) {
    const active = candidate === view;
    $(candidate + "-tab").setAttribute("aria-selected", String(active));
    $(candidate + "-tab").tabIndex = active ? 0 : -1;
    $(candidate + "-workspace").hidden = !active;
  }
  if (view === "backtest" && !$("backtest-frame").hasAttribute("src")) {
    $("backtest-frame").src = "/backtest";
  }
  if (view === "backtest") premiumWatch?.abort();
  if (view === "positions") {
    if ($("backtest-workspace").classList.contains("chart-maximized")) {
      $("backtest-frame").contentWindow.postMessage({type: "backtest-restore"}, "*");
      setBacktestOverlay(false);
    }
    if (!portfolioStarted || $("refresh").disabled || $("notice").classList.contains("warning")) {
      portfolioStarted = true;
      load();
    } else {
      redraw();
    }
  }
}
for (const view of workspaceViews) {
  const tab = $(view + "-tab");
  tab.addEventListener("click", () => { location.hash = view; });
  tab.addEventListener("keydown", event => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const next = event.key === "Home" ? "positions" : event.key === "End" ? "backtest" :
      workspaceViews.find(candidate => candidate !== view);
    location.hash = next;
    $(next + "-tab").focus();
  });
}
function showHashWorkspace() {
  showWorkspace(location.hash === "#backtest" ? "backtest" : "positions");
}
window.addEventListener("hashchange", showHashWorkspace);
showHashWorkspace();

// Keep the chart iframe isolated from the portfolio API and pass only its data files.
window.addEventListener("message", async event => {
  const frame = $("backtest-frame");
  if (event.source !== frame.contentWindow || event.origin !== "null") return;
  const message = event.data;
  if (message?.type === "backtest-overlay" && typeof message.open === "boolean") {
    setBacktestOverlay(message.open && !$("backtest-workspace").hidden);
    return;
  }
  if (message?.type === "backtest-height" && Number.isFinite(message.height) && message.height > 0) {
    frame.style.height = (Math.ceil(message.height) + 4) + "px";
    return;
  }
  if (message?.type !== "backtest-data" || !["catalog", "rules", "history"].includes(message.kind)
      || !Number.isInteger(message.id) || typeof message.key !== "string") return;
  const reply = {type: "backtest-data-result", id: message.id};
  try {
    const response = await fetch("/api/backtest/" + message.kind + "?" + new URLSearchParams({key: message.key}));
    if (!response.ok) throw new Error((await response.json()).error);
    reply.value = message.kind === "history" ? await response.text() : await response.json();
  } catch (error) {
    reply.error = error.message || "Could not load backtest data.";
  }
  event.source.postMessage(reply, "*");
});
