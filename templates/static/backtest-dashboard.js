(() => {
  const controls = document.querySelector(".controls");
  controls.before($("service-controls").content.cloneNode(true));
  controls.after($("service-ratings").content.cloneNode(true));
  $("file").closest("label").hidden = true;
  $("load-rules").hidden = true;
  const resultViews = [document.querySelector("nav.tabs"), $("chart-view"), $("table-view")];
  for (const view of resultViews) view.hidden = true;
  $("status").setAttribute("role", "status");
  $("status").setAttribute("aria-live", "polite");
  const historySelect = $("service-history"), rulesSelect = $("service-rules"), tickerInput = $("service-ticker");
  let historyKey = "", rulesKey = "";
  const dashboardOrigin = new URL(location.href).origin;
  const chartOverlay = createPanelOverlay((panel, open) => {
    document.documentElement.classList.toggle("chart-dialog-open", open);
    if (window.parent !== window) {
      window.parent.postMessage({type: "backtest-overlay", open}, dashboardOrigin);
    }
    const graph = panel.querySelector(".js-plotly-plot");
    if (graph && typeof Plotly !== "undefined") {
      requestAnimationFrame(() => requestAnimationFrame(() => {
        if (graph.clientWidth && graph.clientHeight) Plotly.Plots.resize(graph);
      }));
    }
  });
  for (const [id, title] of [["trades-chart", "Estimated total P&L and trades"],
                            ["price-chart", "Underlying OHLC and open short strikes"]]) {
    const graph = $(id);
    const panel = document.createElement("section");
    panel.className = "backtest-chart";
    panel.setAttribute("aria-label", title);
    const toolbar = document.createElement("div");
    toolbar.className = "chart-toolbar";
    const maximize = document.createElement("button");
    maximize.type = "button";
    maximize.dataset.maximizeChart = "";
    maximize.textContent = "Maximize";
    maximize.setAttribute("aria-label", "Maximize " + title);
    maximize.addEventListener("click", () => chartOverlay.open(panel, maximize, title));
    graph.before(panel);
    if (id === "price-chart") toolbar.append($("price-timeframe-controls"));
    toolbar.append(maximize);
    panel.append(toolbar, graph);
  }
  let catalog = {histories: [], rulesets: []}, loading = false;
  const requests = new Map();
  let requestID = 0;

  function getData(kind, key = "") {
    const id = ++requestID;
    return new Promise((resolve, reject) => {
      requests.set(id, {resolve, reject});
      window.parent.postMessage({type: "backtest-data", id, kind, key}, dashboardOrigin);
    });
  }
  window.addEventListener("message", event => {
    if (event.source !== window.parent || event.origin !== dashboardOrigin) return;
    if (event.data?.type === "backtest-restore") {
      chartOverlay.restore(false);
      return;
    }
    if (event.data?.type !== "backtest-data-result") return;
    const {id, value, error} = event.data;
    const pending = requests.get(id);
    if (!pending) return;
    requests.delete(id);
    if (error) pending.reject(new Error(error));
    else pending.resolve(value);
  });

  function setBusy(busy) {
    loading = busy;
    for (const id of ["service-rules", "service-history", "service-ticker", "file",
                      "load-rules", "run", "fill-cost", "step", "rate"]) $(id).disabled = busy;
    $("rate-all").disabled = busy || !catalog.rulesets.length;
  }

  function status(message, error = false) {
    $("status").textContent = message;
    $("status").classList.toggle("error", error);
  }

  function renderThemedBacktest(result) {
    const theme = getComputedStyle(document.documentElement);
    const color = name => theme.getPropertyValue("--" + name).trim();
    const chartColors = {
      "#175cd3": color("blue"), "#2e90fa": color("blue"), "#7a5af8": color("purple"),
      "#12a150": color("green"), "#d92d20": color("red"), "#101828": color("red"),
      "#f79009": color("amber"), "#fdb022": "#ffdc73", "#c5cbd2": color("muted"),
    };
    const paintLine = line => ({...line, color: chartColors[line.color] || line.color});
    function styleTrace(trace) {
      const styled = {...trace};
      if (trace.line) styled.line = paintLine(trace.line);
      if (trace.marker) styled.marker = {...trace.marker,
        color: chartColors[trace.marker.color] || trace.marker.color,
        line: {...trace.marker.line, color: color("inset")},
      };
      for (const direction of ["increasing", "decreasing"]) {
        if (trace[direction]?.line) styled[direction] = {...trace[direction], line: paintLine(trace[direction].line)};
      }
      return styled;
    }
    function styleAxis(axis) {
      const styled = {...axis, color: color("muted"), gridcolor: color("line"),
        linecolor: color("line"), zerolinecolor: color("dim")};
      if (axis.rangeslider) styled.rangeslider = {...axis.rangeslider,
        bgcolor: color("inset"), bordercolor: color("line")};
      return styled;
    }
    const newPlot = Plotly.newPlot;
    Plotly.newPlot = (target, traces, layout, config) => newPlot.call(Plotly,
      target, traces.map(styleTrace), {
        ...layout,
        paper_bgcolor: color("panel"), plot_bgcolor: color("inset"),
        font: {family: '"Segoe UI", Arial, sans-serif', color: color("text")},
        xaxis: styleAxis(layout.xaxis), yaxis: styleAxis(layout.yaxis),
        hoverlabel: {bgcolor: color("panel"), bordercolor: color("line"), font: {color: color("text")}},
      }, config);
    try {
      render(result);
    } finally {
      Plotly.newPlot = newPlot;
    }
  }

  function guessTicker(filename) {
    const file = filename.split("/").at(-1).replace(/\.csv$/i, "");
    tickerInput.value = file.replace(/[_-](?:\d+[dmw]|daily)(?:[_-].*)?$/i, "").toUpperCase();
  }

  historySelect.addEventListener("change", () => {
    if (historySelect.value === "@browse") {
      historySelect.value = historyKey;
      $("file").click();
      return;
    }
    historyKey = historySelect.value;
    $("file").value = "";
    historySelect.querySelector('option[value="@local"]').hidden = true;
    if (historyKey) guessTicker(historyKey);
  });

  function showLocalFile(select, file) {
    const option = select.querySelector('option[value="@local"]');
    option.textContent = file.name;
    option.hidden = false;
    select.value = "@local";
  }

  $("file").addEventListener("change", () => {
    const file = $("file").files[0];
    if (!file) return;
    historyKey = "@local";
    showLocalFile(historySelect, file);
    guessTicker(file.name);
  });

  async function loadRules(key) {
    applyRuleset(await getData("rules", key));
    $("rules-summary").open = false;
  }
  rulesSelect.addEventListener("change", async () => {
    if (loading) return;
    if (rulesSelect.value === "@browse") {
      rulesSelect.value = rulesKey;
      $("rules-file").click();
      return;
    }
    if (!rulesSelect.value) {
      rulesSelect.value = rulesKey;
      return;
    }
    rulesKey = rulesSelect.value;
    $("rules-file").value = "";
    rulesSelect.querySelector('option[value="@local"]').hidden = true;
    setBusy(true);
    try {
      await loadRules(rulesKey);
      status("Ruleset loaded. Run the backtest to update the results.");
    } catch (error) {
      RULESET = null;
      $("rules-status").textContent = "Ruleset not loaded";
      $("rules-summary").hidden = true;
      status(error.message, true);
    } finally {
      setBusy(false);
    }
  });
  const loadUploadedRules = $("rules-file").onchange;
  $("rules-file").onchange = async () => {
    const file = $("rules-file").files[0];
    if (!file) return;
    rulesKey = "@local";
    showLocalFile(rulesSelect, file);
    setBusy(true);
    try {
      await loadUploadedRules();
      if (RULESET) status("Ruleset loaded. Run the backtest to update the results.");
    } finally {
      setBusy(false);
    }
  };

  async function selectedHistory() {
    const file = $("file").files[0];
    const filename = historyKey === "@local" ? file?.name : historyKey;
    if (!filename) throw new Error("Select a daily OHLC file under Ticker data CSV.");
    if (!tickerInput.value.trim()) guessTicker(filename);
    const ticker = tickerInput.value.trim().toUpperCase();
    const step = $("step").valueAsNumber, rate = $("rate").valueAsNumber, cost = $("fill-cost").valueAsNumber;
    if (!Number.isFinite(step) || step <= 0) throw new Error("Enter a positive strike increment.");
    if (!Number.isFinite(rate)) throw new Error("Enter a valid risk-free rate.");
    if (!Number.isFinite(cost) || cost < 0) throw new Error("Enter a nonnegative cost per fill.");
    const text = historyKey === "@local" ? await file.text() : await getData("history", historyKey);
    const bars = parseCsv(text.replace(/^\uFEFF/, ""));
    if (bars.length < 2 || bars.some(bar => {
      if (!/^\d{4}-\d{2}-\d{2}$/.test(bar.day)) return true;
      const date = new Date(bar.day + "T00:00:00Z");
      return !Number.isFinite(date.getTime()) || date.toISOString().slice(0, 10) !== bar.day ||
        ![bar.open, bar.high, bar.low, bar.close].every(value => Number.isFinite(value) && value > 0);
    })) throw new Error("The CSV must contain dated daily open, high, low, and close prices.");
    if (bars.some((bar, index) => index > 0 && bar.day === bars[index - 1].day)) {
      throw new Error("This history contains multiple bars per date. Choose a daily CSV.");
    }
    return {bars, ticker, filename, step, rate, cost};
  }

  function runWithRules(input, ruleset) {
    validateRuleset(ruleset);
    const parameters = ruleset.parameters;
    if (input.bars.length < Math.max(parameters.vol_window, parameters.vol_baseline_window) + 2) {
      throw new Error("Not enough daily bars for this ruleset’s volatility windows.");
    }
    const previous = RULESET;
    try {
      RULESET = ruleset;
      return backtest(input.bars, input.step, input.rate);
    } finally {
      RULESET = previous;
    }
  }

  function rateResult(result, parameters, rate, cost) {
    if (!result.trades.length) throw new Error("No simulated trades for this history.");
    const open = new Map();
    let index = 0, cash = 0, shares = 0, peak = 0, drawdown = 0;
    for (const [barIndex, bar] of result.bars.entries()) {
      while (result.trades[index]?.day === bar.day) {
        const trade = result.trades[index++];
        cash += trade.cashFlow;
        if (trade.action === "HEDGE") shares = trade.shares;
        else if (trade.action === "HEDGE_EXIT") shares = 0;
        else if (trade.action === "ENTRY" || trade.note.startsWith("open ")) open.set(trade.leg, trade);
        else open.delete(trade.leg);
      }
      const vol = rv(result.bars.slice(Math.max(0, barIndex - parameters.vol_window), barIndex + 1),
                     parameters.vol_window) || .30;
      let grossMark = cash + shares * bar.close;
      for (const trade of open.values()) {
        const price = bs(bar.close, trade.strike, dte(bar.day, trade.expiry), vol, rate, trade.leg)[0];
        grossMark -= price * parameters.contract_multiplier;
      }
      peak = Math.max(peak, grossMark);
      drawdown = Math.max(drawdown, peak - grossMark);
    }
    const fills = result.trades.length, costs = fills * cost, net = result.pnl - costs;
    const score = net - drawdown;
    if (!Number.isFinite(score)) throw new Error("These inputs produced a non-finite score.");
    return {gross: result.pnl, fills, costs, net, drawdown, score};
  }

  const money = value => value.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});

  function showSelectedRating(input, label, rating) {
    const heading = document.createElement("strong");
    heading.textContent = input.ticker + " · " + label;
    const result = document.createElement("p");
    result.textContent = rating.error || "Score " + money(rating.score) + " · Net P&L " + money(rating.net) +
      " · Max drawdown " + money(rating.drawdown) + " · " + rating.fills + " fills";
    const panel = $("selected-rating");
    panel.replaceChildren(heading, result);
    panel.hidden = false;
  }

  function ratesTable(input, results) {
    const sorted = results.slice().sort((a, b) => {
      if (a.error || b.error) return Number(Boolean(a.error)) - Number(Boolean(b.error));
      return b.score - a.score || a.fills - b.fills || a.label.localeCompare(b.label);
    });
    let rank = 0;
    const rows = sorted.map(result => {
      const row = document.createElement("tr");
      const values = result.error ? ["—", result.label, result.error] :
        [++rank, result.label, ...[result.score, result.gross, result.costs, result.net, result.drawdown].map(money), result.fills];
      values.forEach((value, index) => {
        const cell = row.insertCell();
        cell.textContent = value;
        if (result.error && index === 2) {
          cell.colSpan = 6;
          cell.className = "unrated";
        }
      });
      return row;
    });
    $("comparison-body").replaceChildren(...rows);
    $("ratings-period").textContent = input.ticker + " · " + input.filename + " · " +
      input.bars[0].day + " – " + input.bars.at(-1).day + " · " + input.bars.length + " daily bars" +
      " · Strike increment " + input.step + " · Risk-free rate " + money(input.rate * 100) +
      "% · Cost per fill " + money(input.cost);
    $("ratings").hidden = false;
  }

  $("run").onclick = async () => {
    setBusy(true);
    try {
      if (!RULESET) throw new Error("Choose or upload a ruleset first.");
      updateRulesFromEditor();
      const input = await selectedHistory();
      const result = runWithRules(input, RULESET);
      const label = (rulesKey === "@local" ? $("rules-file").files[0]?.name : rulesKey) ||
        RULESET.name || "Loaded ruleset";
      let rating;
      try {
        rating = rateResult(result, RULESET.parameters, input.rate, input.cost);
      } catch (error) {
        rating = {error: error.message};
      }
      showSelectedRating(input, label + (RULESET_EDITED ? " (edited)" : ""), rating);
      if (typeof Plotly === "undefined") {
        status("Rating complete. The charts and trade table require Plotly, which did not load.", true);
      } else {
        for (const view of resultViews) view.hidden = false;
        renderThemedBacktest(result);
        status("Backtest complete for " + input.ticker + ".");
      }
    } catch (error) {
      status(error.message, true);
    } finally {
      setBusy(false);
    }
  };

  $("rate-all").onclick = async () => {
    setBusy(true);
    try {
      const input = await selectedHistory(), results = [];
      for (const item of catalog.rulesets) {
        status("Rating " + item.key + " for " + input.ticker + "…");
        try {
          const ruleset = await getData("rules", item.key);
          const result = runWithRules(input, ruleset);
          results.push({label: item.key, ...rateResult(result, ruleset.parameters, input.rate, input.cost)});
        } catch (error) {
          results.push({label: item.key, error: error.message});
        }
      }
      ratesTable(input, results);
      status("Rated " + results.filter(item => !item.error).length + " of " + results.length +
        " rulesets for " + input.ticker + ".");
    } catch (error) {
      status(error.message, true);
    } finally {
      setBusy(false);
    }
  };

  if (window.parent === window) return;
  new ResizeObserver(() => {
    window.parent.postMessage({type: "backtest-height", height: document.body.getBoundingClientRect().height}, dashboardOrigin);
  }).observe(document.body);
  setBusy(true);
  getData("catalog").then(async files => {
    catalog = files;
    const browseHistory = historySelect.querySelector('option[value="@browse"]');
    const browseRules = rulesSelect.querySelector('option[value="@browse"]');
    for (const key of catalog.histories) historySelect.add(new Option(key, key), browseHistory);
    for (const item of catalog.rulesets) {
      rulesSelect.add(new Option(item.label === item.key ? item.key : item.label + " · " + item.key, item.key), browseRules);
    }
    const initial = catalog.rulesets.find(item => item.key === "short_strangle_rules.json") || catalog.rulesets[0];
    if (initial) {
      rulesKey = initial.key;
      rulesSelect.value = initial.key;
      await loadRules(initial.key);
      status("Choose a daily CSV to backtest or rate the rulesets.");
    }
  }).catch(error => status(error.message, true)).finally(() => setBusy(false));
})();
