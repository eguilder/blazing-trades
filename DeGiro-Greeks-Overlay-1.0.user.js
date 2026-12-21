// ==UserScript==
// @name         DeGiro Greeks Overlay
// @namespace    https://github.com/eguilder/blazing-trades
// @version      1.5.13
// @description  Show option Greeks from local IBKR service
// @match        https://trader.degiro.nl/trader/*
// @grant        GM_xmlhttpRequest
// @connect      127.0.0.1
// @updateURL    https://raw.githubusercontent.com/eguilder/blazing-trades/main/DeGiro-Greeks-Overlay-1.0.user.js
// @downloadURL  https://raw.githubusercontent.com/eguilder/blazing-trades/main/DeGiro-Greeks-Overlay-1.0.user.js
// @homepageURL  https://github.com/eguilder/blazing-trades
// @supportURL   https://github.com/eguilder/blazing-trades/issues

// ==/UserScript==

(function () {

    'use strict';

    if (
        location.pathname !== '/trader/' ||
        location.hash !== '#/portfolio/assets'
    ) {
        return;
    }

    // The DeGiro SPA can cause a userscript to be evaluated more than once.
    // Keep one observer/request loop per page.
    const INSTANCE_KEY = '__tmDeGiroGreeksOverlay';

    if (window[INSTANCE_KEY]) {
        return;
    }

    window[INSTANCE_KEY] = true;

    const API_URL = 'http://127.0.0.1:5000/greeks';
    const CACHE_TTL_MS = 5 * 60 * 1000;
    const collapsedSections = new Set();
    const euroFormat = new Intl.NumberFormat('nl-NL', { style: 'currency', currency: 'EUR' });
    const euroChangeFormat = new Intl.NumberFormat('nl-NL', {
        style: 'currency', currency: 'EUR', signDisplay: 'exceptZero'
    });
    const percentChangeFormat = new Intl.NumberFormat('nl-NL', {
        style: 'percent', minimumFractionDigits: 2, maximumFractionDigits: 2, signDisplay: 'exceptZero'
    });

    const itmStyle = document.createElement('style');
    itmStyle.textContent = `
        tr.tm-itm-option > td {
            border-top: 2px solid #dc2626 !important;
            border-bottom: 2px solid #dc2626 !important;
        }
        tr.tm-itm-option > td:first-child {
            border-left: 2px solid #dc2626 !important;
        }
        tr.tm-itm-option > td:last-child {
            border-right: 2px solid #dc2626 !important;
        }
    `;
    document.head.appendChild(itmStyle);

    const MONTHS = {
        JAN:'01',
        FEB:'02',
        MRT:'03',
        APR:'04',
        MEI:'05',
        JUN:'06',
        JUL:'07',
        AUG:'08',
        SEP:'09',
        OKT:'10',
        NOV:'11',
        DEC:'12'
    };

    function parseOption(text) {

        const m = text.trim().match(
            /^([A-Z]+)\s+([CP])(\d+(?:\.\d+)?)\s+(\d{2})([A-Z]{3})(\d{2})$/
        );

        if (!m) {
            return null;
        }

        return {
            underlying: m[1],
            right: m[2],
            strike: parseFloat(m[3]),
            expiry: `20${m[6]}${MONTHS[m[5]]}${m[4]}`
        };
    }

    function requestGreeks(payload) {

        return new Promise((resolve, reject) => {

            GM_xmlhttpRequest({

                method: 'POST',

                url: API_URL,

                headers: {
                    'Content-Type': 'application/json'
                },

                data: JSON.stringify(payload),

                onload: response => {

                    try {

                        resolve(
                            JSON.parse(
                                response.responseText
                            )
                        );

                    } catch (e) {

                        reject(e);
                    }
                },

                onerror: reject
            });
        });
    }

    function getRows() {

        return [...document.querySelectorAll('tbody tr')]
            .filter(row =>
                row.querySelector(
                    '[data-name="productName"]'
                )
            );
    }

    function getPositions() {

        const positions = [];

        getRows().forEach((row, idx) => {

            const product =
                row.querySelector(
                    '[data-name="productName"]'
                );

            const qty =
                row.querySelector(
                    '[data-field="size"]'
                );

            if (!product || !qty) {
                return;
            }

            const option =
                parseOption(
                    product.textContent
                );

            if (!option) {
                return;
            }

            positions.push({

                rowId:
                    String(idx),

                qty:
                    parseInt(
                        qty.textContent
                            .replace(
                                /[^\d-]/g,
                                ''
                            ),
                        10
                    ),

                row,

                ...option
            });
        });

        return positions;
    }

    function getPositionsSignature(positions) {

        return JSON.stringify(
            positions.map(position => ({
                rowId: position.rowId,
                underlying: position.underlying,
                expiry: position.expiry,
                strike: position.strike,
                right: position.right,
                qty: position.qty
            }))
        );
    }

    function scheduleCacheExpiry() {

        clearTimeout(cacheExpiryTimer);

        const age = fetchedAt
            ? Date.now() - fetchedAt.getTime()
            : CACHE_TTL_MS;

        cacheExpiryTimer = setTimeout(
            refresh,
            Math.max(0, CACHE_TTL_MS - age)
        );
    }

    function getOptionsTable() {

        const optionRow =
            getPositions()
                .find(position =>
                    position.row.isConnected
                );

        return optionRow
            ? optionRow.row.closest('table')
            : null;
    }

    function isOverlayElement(node) {

        if (node.nodeType !== Node.ELEMENT_NODE) {
            return false;
        }

        return node.id === 'tm-greeks-summary' ||
            node.classList.contains('tm-delta-header') ||
            node.classList.contains('tm-theta-header') ||
            node.classList.contains('tm-delta') ||
            node.classList.contains('tm-theta');
    }

    function isOverlayMutation(mutation) {

        if (
            mutation.target.nodeType === Node.ELEMENT_NODE &&
            isOverlayElement(mutation.target)
        ) {
            return true;
        }

        const changedNodes = [
            ...mutation.addedNodes,
            ...mutation.removedNodes
        ];

        return changedNodes.length > 0 &&
            changedNodes.every(isOverlayElement);
    }

    function getTotalPlColumnIndex(table) {

        const headerRow =
            table
                ? table.querySelector('thead tr')
                : null;

        if (!headerRow) {
            return -1;
        }

        return [...headerRow.children]
            .findIndex(cell =>
                cell.textContent
                    .replace(/\s+/g, ' ')
                    .trim()
                    .toLowerCase()
                    .includes('total p/l')
            );
    }

    function insertAfter(anchor, node) {

        if (!anchor || !anchor.parentNode) {
            return;
        }

        anchor.parentNode.insertBefore(
            node,
            anchor.nextSibling
        );
    }

    function formatGreek(value) {

        return Number.isFinite(value)
            ? value.toFixed(3)
            : '-';
    }

    function getSpotChange(ticker) {
        const row = [...document.querySelectorAll('tbody tr')].find(candidate => {
            const product = candidate.querySelector('[data-name="productName"]');
            return product && product.textContent.trim().toUpperCase() === ticker;
        });
        if (!row) return null;
        for (const field of ['change', 'priceChange', 'dailyChange', 'changeValue']) {
            const cell = row.querySelector(`[data-field="${field}"]`);
            if (!cell) continue;
            const text = cell.textContent;
            const numeric = text.replace(/\u2212/g, '-').replace(/[^\d,.-]/g, '');
            if (!/\d/.test(numeric)) continue;
            const value = Number(numeric.includes(',') ? numeric.replace(/\./g, '').replace(',', '.') : numeric);
            if (Number.isFinite(value)) {
                return text.includes('%') ? { percent: value / 100 } : { amount: value };
            }
        }
        return null;
    }

    function completeSpotChange(ticker, market) {
        const fallback = market.change == null ? getSpotChange(ticker) : null;
        if (fallback?.percent != null && fallback.percent > -1) {
            market.changePercent = fallback.percent;
            if (market.spot != null) {
                market.change = market.spot * fallback.percent / (1 + fallback.percent);
            }
            return;
        }

        market.change ??= fallback?.amount ?? null;
        const previousClose = market.spot != null && market.change != null ? market.spot - market.change : null;
        market.changePercent = previousClose > 0 ? market.change / previousClose : null;
    }

    function updateItmHighlight(row, inTheMoney) {

        row.classList.toggle(
            'tm-itm-option',
            inTheMoney === true
        );

        if (inTheMoney === true) {
            row.title = 'In the money';
        } else if (row.title === 'In the money') {
            row.removeAttribute('title');
        }
    }

    function removeOverlayColumnsOutside(table) {

        document
            .querySelectorAll(
                '.tm-delta-header, .tm-theta-header, .tm-delta, .tm-theta'
            )
            .forEach(cell => {

                if (cell.closest('table') !== table) {
                    cell.remove();
                }
            });
    }

    function ensureHeader() {

        const table =
            getOptionsTable();

        const headerRow =
            table
                ? table.querySelector('thead tr')
                : null;

        if (!headerRow) {
            return;
        }

        removeOverlayColumnsOutside(
            table
        );

        const totalPlColumnIndex =
            getTotalPlColumnIndex(
                table
            );

        const anchor =
            totalPlColumnIndex >= 0
                ? headerRow.children[totalPlColumnIndex] ||
                    headerRow.lastElementChild
                : headerRow.lastElementChild;

        let delta =
            headerRow.querySelector(
                '.tm-delta-header'
            );

        let theta =
            headerRow.querySelector(
                '.tm-theta-header'
            );

        if (!delta) {

            delta =
                document.createElement('th');

            delta.className =
                'tm-delta-header';

            delta.textContent = 'Δ';
        }

        if (!theta) {

            theta =
                document.createElement('th');

            theta.className =
                'tm-theta-header';

            theta.textContent = 'Θ';
        }

        delta.style.textAlign =
            'right';

        theta.style.textAlign =
            'right';

        insertAfter(anchor, theta);
        insertAfter(anchor, delta);
    }

    function ensureCells(row) {

        console.log("Creating cells");

        let delta =
            row.querySelector('.tm-delta');

        let theta =
            row.querySelector('.tm-theta');

        const totalPlColumnIndex =
            getTotalPlColumnIndex(
                row.closest('table')
            );

        const anchor =
            totalPlColumnIndex >= 0
                ? row.children[totalPlColumnIndex] ||
                    row.lastElementChild
                : row.lastElementChild;

        if (!delta) {

            delta =
                document.createElement('td');

            delta.className =
                'tm-delta';

            delta.style.textAlign =
                'right';

        }

        if (!theta) {

            theta =
                document.createElement('td');

            theta.className =
                'tm-theta';

            theta.style.textAlign =
                'right';

        }

        insertAfter(anchor, theta);
        insertAfter(anchor, delta);

        return {
            delta,
            theta
        };
    }

    function ensurePanel() {

        let bar =
            document.getElementById(
                'tm-greeks-summary'
            );

        if (!bar) {

            bar =
                document.createElement('div');

            bar.id =
                'tm-greeks-summary';

            bar.style.position =
                'fixed';

            bar.style.top =
                'calc(10px + 3cm)';

            bar.style.right =
                '10px';

            bar.style.zIndex =
                '999999';

            bar.style.background =
                '#1e293b';

            bar.style.color =
                '#e2e8f0';

            bar.style.padding =
                '12px 16px';

            bar.style.borderRadius =
                '8px';

            bar.style.fontFamily =
                'Arial, sans-serif';

            bar.style.fontSize =
                '13px';

            bar.style.lineHeight =
                '1.6';

            bar.style.boxShadow =
                '0 4px 12px rgba(0,0,0,0.4)';

            bar.style.minWidth =
                '220px';

            bar.style.maxHeight = 'calc(100vh - 20px - 3cm)';
            bar.style.boxSizing = 'border-box';
            bar.style.display = 'flex';
            bar.style.flexDirection = 'column';

            document.body.appendChild(
                bar
            );
        }

        return bar;
    }

    function rememberSummarySections(bar) {
        for (const section of bar.querySelectorAll('details[data-section]')) {
            if (section.hasAttribute('open')) {
                collapsedSections.delete(section.dataset.section);
            } else {
                collapsedSections.add(section.dataset.section);
            }
        }
    }

    function summarySection(id, title, content) {
        const open = collapsedSections.has(id) ? '' : ' open';
        return `<details data-section="${id}"${open} style="border-top:1px solid #334155; padding:6px 0;">`
            + `<summary style="cursor:pointer; color:#94a3b8; font-size:11px; text-transform:uppercase; letter-spacing:0.05em;">${title}</summary>`
            + `<div style="padding-top:4px;">${content}</div></details>`;
    }

    function getComboDeltas(positions, greeksByRowId) {
        const combos = new Map();
        for (const { rowId, underlying, right, strike, expiry, qty } of positions) {
            const date = `${expiry.slice(0, 4)}-${expiry.slice(4, 6)}-${expiry.slice(6)}`;
            const combo = `${underlying} ${date}`;
            const legs = combos.get(combo) || new Map();
            const contract = `${right}${strike}`;
            const leg = legs.get(contract) || { qty: 0, delta: null };
            leg.qty += qty;
            const delta = greeksByRowId.get(rowId)?.delta;
            if (Number.isFinite(delta)) leg.delta = delta;
            legs.set(contract, leg);
            combos.set(combo, legs);
        }

        const deltas = new Map();
        for (const [combo, legs] of combos) {
            const openLegs = [...legs.values()].filter(leg => leg.qty !== 0);
            if (!openLegs.length) continue;
            const complete = openLegs.every(leg => Number.isFinite(leg.qty) && Number.isFinite(leg.delta));
            const delta = complete
                ? openLegs.reduce((sum, leg) => sum + Math.sign(leg.qty) * leg.delta, 0)
                : null;
            deltas.set(combo, delta);
        }
        return deltas;
    }

    function comboDeltaColor(delta) {
        if (delta == null) return '#94a3b8';
        // Remove floating-point noise at the color thresholds.
        const magnitude = Number(Math.abs(delta).toFixed(12));
        if (magnitude > 0.35) return '#f87171';
        if (magnitude > 0.25) return '#fb923c';
        if (magnitude >= 0.16) return '#4ade80';
        return '#60a5fa';
    }

    function netSyntheticValueColor(value) {
        if (value == null) return '#94a3b8';
        const magnitude = Math.abs(value);
        if (magnitude >= 35000) return '#f87171';
        if (magnitude >= 25000) return '#fb923c';
        if (magnitude >= 15000) return '#4ade80';
        if (magnitude > 5000) return '#facc15';
        return '#ffffff';
    }

    function changeColor(change) {
        if (change == null || change === 0) return '#94a3b8';
        return change > 0 ? '#4ade80' : '#f87171';
    }

    function sumCompleteAmounts(amounts) {
        return amounts.length && amounts.every(Number.isFinite)
            ? amounts.reduce((sum, amount) => sum + amount, 0)
            : null;
    }

    function addPositionValue(totals, ticker, value) {
        const total = Object.hasOwn(totals, ticker) ? totals[ticker] : 0;
        totals[ticker] = total != null && Number.isFinite(value) ? total + value : null;
    }

    function showLoading() {

        const bar = ensurePanel();
        rememberSummarySections(bar);

        bar.innerHTML =
            `<div style="margin-bottom:8px; font-weight:bold; color:#94a3b8;`
            + ` text-transform:uppercase; font-size:11px; letter-spacing:0.05em;">`
            + `Greeks Summary`
            + `</div>`
            + `<div style="color:#94a3b8; font-size:12px;">`
            + `&#9696; Loading&hellip;`
            + `</div>`;
    }

    function showSummary(
        totalTheta,
        deltaByTicker,
        thetaByTicker,
        comboDeltas,
        premiumByTicker,
        marketByTicker,
        positionVolByTicker
    ) {

        const bar = ensurePanel();
        rememberSummarySections(bar);

        const thetaColor = changeColor(totalTheta);

        const thetaLines =
            Object.entries(thetaByTicker)
                .sort(([left], [right]) =>
                    left.localeCompare(right)
                )
                .map(([ticker, theta]) => {

                    return `<div style="display:flex; justify-content:space-between; gap:16px;">`
                        + `<span style="color:#94a3b8;">${ticker}</span>`
                        + `<span style="color:${changeColor(theta)}; font-weight:bold;">`
                        + `${theta == null ? '&mdash;' : theta.toFixed(2)}`
                        + `</span>`
                        + `</div>`;
                })
                .join('');

        const comboDeltaLines = [...comboDeltas]
            .sort(([left], [right]) => left.localeCompare(right))
            .map(([combo, delta]) => `<div style="display:flex; justify-content:space-between; gap:16px;">`
                + `<span style="color:#94a3b8;">${combo}</span>`
                + `<span style="color:${comboDeltaColor(delta)}; font-weight:bold;">${formatGreek(delta)}</span></div>`)
            .join('');

        const deltaLines =
            Object.entries(deltaByTicker)
                .sort(([left], [right]) =>
                    left.localeCompare(right)
                )
                .map(([ticker, syntheticShares]) => {

                    return `<div style="display:flex; justify-content:space-between; gap:16px;">`
                        + `<span style="color:#94a3b8;">${ticker}</span>`
                        + `<span style="color:${changeColor(syntheticShares)}; font-weight:bold;">`
                        + `${syntheticShares == null ? '&mdash;' : `${syntheticShares.toFixed(1)} shares`}`
                        + `</span>`
                        + `</div>`;
                })
                .join('');

        const premiumLines =
            Object.entries(premiumByTicker)
                .sort(([left], [right]) =>
                    left.localeCompare(right)
                )
                .map(([ticker, premium]) => {

                    return `<div style="display:flex; justify-content:space-between; gap:16px;">`
                        + `<span style="color:#94a3b8;">${ticker}</span>`
                        + `<span style="color:${changeColor(premium)}; font-weight:bold;">`
                        + `${premium == null ? '&mdash;' : `€${premium.toFixed(2)}`}`
                        + `</span>`
                        + `</div>`;
                })
                .join('');

        const marketLines = Object.entries(marketByTicker)
            .sort(([left], [right]) => left.localeCompare(right))
            .map(([ticker, market]) => {
                const spot = market.spot == null ? '-' : market.spot.toFixed(2);
                const change = market.changePercent;
                return `<div style="display:flex; justify-content:space-between; gap:16px;">`
                    + `<span style="color:#94a3b8;">${ticker}</span>`
                    + `<span style="font-weight:bold;"><span>${spot}</span> `
                    + `<span style="color:${changeColor(change)};">${change == null ? '&mdash;' : percentChangeFormat.format(change)}</span></span></div>`;
            }).join('');

        const ivLines = Object.entries(marketByTicker)
            .sort(([left], [right]) => left.localeCompare(right))
            .map(([ticker, market]) => {
                const ratio = market.iv != null && market.hv > 0
                    ? market.iv / market.hv
                    : null;
                const ivColor = ratio == null
                    ? '#e2e8f0'
                    : ratio >= 0.9
                        ? '#f87171'
                        : ratio < 0.7
                            ? '#4ade80'
                            : '#fbbf24';
                const ratioText = ratio == null ? '' : ` <span style="color:#94a3b8; font-size:11px;">(${(ratio * 100).toFixed(0)}% of HV)</span>`;
                return `<div style="display:flex; justify-content:space-between; gap:16px;">`
                    + `<span style="color:#94a3b8;">${ticker}</span>`
                    + `<span style="font-weight:bold; color:${ivColor};">${market.iv == null ? '-' : `${(market.iv * 100).toFixed(1)}%`}${ratioText}</span></div>`;
            })
            .join('');

        const positionVolLines = Object.entries(positionVolByTicker)
            .sort(([left], [right]) => left.localeCompare(right))
            .map(([ticker, volatility]) => `<div style="display:flex; justify-content:space-between; gap:16px;">`
                + `<span style="color:#94a3b8;">${ticker}</span>`
                + `<span style="font-weight:bold; color:#e2e8f0;">${volatility == null ? '&mdash;' : `${(volatility * 100).toFixed(1)}%`}</span></div>`)
            .join('');

        const syntheticValues = Object.entries(deltaByTicker)
            .sort(([left], [right]) => left.localeCompare(right))
            .map(([ticker, syntheticShares]) => {
                const market = marketByTicker[ticker];
                return {
                    ticker,
                    value: syntheticShares == null || market?.spot == null ? null : syntheticShares * market.spot,
                    change: syntheticShares == null || market?.change == null ? null : syntheticShares * market.change
                };
            });

        const syntheticValueLines = `<div style="display:grid; grid-template-columns:1fr auto auto; column-gap:12px; white-space:nowrap;">`
            + `<span></span><span style="color:#94a3b8; font-size:11px; text-align:right;">Value</span>`
            + `<span style="color:#94a3b8; font-size:11px; text-align:right;">Day Change</span>`
            + syntheticValues.map(({ ticker, value, change }) => {
                const valueColor = value == null ? '#94a3b8' : value >= 0 ? '#4ade80' : '#f87171';
                return `<span style="color:#94a3b8;">${ticker}</span>`
                    + `<span style="color:${valueColor}; font-weight:bold; text-align:right;">${value == null ? '&mdash;' : euroFormat.format(value)}</span>`
                    + `<span style="color:${changeColor(change)}; font-weight:bold; text-align:right;">${change == null ? '&mdash;' : euroChangeFormat.format(change)}</span>`;
            }).join('')
            + `</div>`;

        const totalValue = sumCompleteAmounts(syntheticValues.map(row => row.value));
        const totalChange = sumCompleteAmounts(syntheticValues.map(row => row.change));
        const totalColor = netSyntheticValueColor(totalValue);

        const timestamp =
            fetchedAt
                ? fetchedAt.toLocaleTimeString(
                    [],
                    {
                        hour: '2-digit',
                        minute: '2-digit',
                        second: '2-digit'
                    }
                )
                : '-';

        const portfolioTheta =
            `<div style="display:flex; justify-content:space-between; gap:16px; margin-bottom:8px;">`
            + `<span style="color:#94a3b8;">Portfolio &Theta;</span>`
            + `<span style="color:${thetaColor}; font-weight:bold;">${totalTheta == null ? '&mdash;' : totalTheta.toFixed(2)}</span></div>`;

        bar.innerHTML =
            `<div style="min-height:0; overflow-y:auto;">`
            + `<div style="margin-bottom:8px; font-weight:bold; color:#94a3b8;`
            + ` text-transform:uppercase; font-size:11px; letter-spacing:0.05em;">`
            + `Greeks Summary`
            + `</div>`
            + portfolioTheta
            + summarySection('theta', 'Theta by Ticker', thetaLines)
            + summarySection('delta', 'Delta by Combo', comboDeltaLines)
            + summarySection('premium', 'Premium by Ticker', premiumLines)
            + summarySection('iv', 'Implied Volatility', ivLines)
            + summarySection('position-volatility', 'Positions Volatility', positionVolLines)
            + summarySection('spot', 'Spot Price / Change', marketLines)
            + summarySection('synthetic-shares', 'Synthetic Shares', deltaLines)
            + summarySection('synthetic-value', 'Synthetic Share Value', syntheticValueLines)
            + `</div>`
            + `<div style="flex-shrink:0; border-top:1px solid #334155; margin-top:8px; padding-top:6px;">`
            + `<div style="display:flex; justify-content:space-between; gap:16px;">`
            + `<span style="color:#94a3b8;">Net Synthetic Value</span>`
            + `<span style="color:${totalColor}; font-weight:bold; white-space:nowrap;">${totalValue == null ? '&mdash;' : euroFormat.format(totalValue)}</span></div>`
            + `<div style="display:flex; justify-content:space-between; gap:16px;">`
            + `<span style="color:#94a3b8;">Total Day Change</span>`
            + `<span style="color:${changeColor(totalChange)}; font-weight:bold; white-space:nowrap;">${totalChange == null ? '&mdash;' : euroChangeFormat.format(totalChange)}</span></div>`
            + `<div style="color:#475569; font-size:11px; text-align:right;">Updated ${timestamp}</div></div>`;
    }

    let refreshTimer;
    let cacheExpiryTimer;
    let renderFrame;
    let isLoading = false;
    let isRendering = false;
    let cachedGreeks = null;
    let cachedSignature = null;
    let fetchedAt = null;

    function renderGreeks(greeks) {

        isRendering = true;

        ensureHeader();

        const currentPositions =
            getPositions();

        const greeksByRowId = new Map(greeks.map(row => [String(row.rowId), row]));

        const thetaByTicker = {};
        const deltaByTicker = {};
        const premiumByTicker = {};
        const marketByTicker = {};
        const positionVolByTicker = {};
        const shortLegCount = {};

        for (const position of currentPositions) {
            const g = greeksByRowId.get(position.rowId) || {};

            const cells =
                ensureCells(
                    position.row
                );

            updateItmHighlight(
                position.row,
                g.inTheMoney
            );

            cells.delta.textContent =
                formatGreek(
                    g.delta
                );

            cells.theta.textContent =
                formatGreek(
                    g.theta
                );

            const ticker = position.underlying;
            addPositionValue(thetaByTicker, ticker, g.positionTheta);
            addPositionValue(deltaByTicker, ticker, g.positionDelta);
            addPositionValue(premiumByTicker, ticker, g.positionPremium);
            if (position.qty < 0) {
                addPositionValue(positionVolByTicker, ticker, g.impliedVolatility);
                shortLegCount[ticker] = (shortLegCount[ticker] || 0) + 1;
            }

            const market = marketByTicker[ticker] || { spot: null, change: null, iv: null };
            // Prefer the explicit stock quote.  The option model's undPrice
            // follows the option subscription's market-data mode and may be
            // delayed even when the underlying stock quote is live.
            const explicitSpot = Number.isFinite(g.underlyingSpotPrice) && g.underlyingSpotPrice > 0;
            const spot = explicitSpot ? g.underlyingSpotPrice : g.underlyingPrice;
            if (Number.isFinite(spot) && spot > 0 && (explicitSpot || market.spot == null)) {
                if (spot !== market.spot || Number.isFinite(g.underlyingChange)) {
                    market.change = Number.isFinite(g.underlyingChange) ? g.underlyingChange : null;
                }
                market.spot = spot;
                market.spotIsLive = explicitSpot && g.underlyingSpotIsLive === true;
            }
            if (Number.isFinite(g.historicalVolatility)) market.hv = g.historicalVolatility;
            if (Number.isFinite(g.underlyingImpliedVolatility)) market.iv = g.underlyingImpliedVolatility;
            marketByTicker[ticker] = market;
        }

        if (currentPositions.length) {

            for (const [ticker, market] of Object.entries(marketByTicker)) {
                completeSpotChange(ticker, market);
            }

            const averagePositionVolByTicker = Object.fromEntries(
                Object.entries(positionVolByTicker)
                    .map(([ticker, value]) => [ticker, value == null ? null : value / shortLegCount[ticker]])
            );

            showSummary(
                sumCompleteAmounts(Object.values(thetaByTicker)),
                deltaByTicker,
                thetaByTicker,
                getComboDeltas(currentPositions, greeksByRowId),
                premiumByTicker,
                marketByTicker,
                averagePositionVolByTicker
            );

            window.__tmOptionMarketData = marketByTicker;
            window.dispatchEvent(new CustomEvent('tm-option-market-data', { detail: marketByTicker }));
        }

        isRendering = false;

        return currentPositions.length > 0;
    }

    function scheduleRenderGreeks(greeks, signature) {

        if (renderFrame) {
            return;
        }

        renderFrame =
            requestAnimationFrame(
                () => {

                    renderFrame = null;

                    if (getPositionsSignature(getPositions()) !== signature) {
                        refresh();
                        return;
                    }

                    try {

                        renderGreeks(
                            greeks
                        );

                    } finally {

                        isRendering = false;
                    }
                }
            );
    }

    async function loadGreeks() {

        const positions = getPositions();

        if (!positions.length) {

            console.log(
                'No option positions found'
            );

            return false;
        }

        const signature = getPositionsSignature(positions);

        console.log(
            'Sending positions:',
            positions
        );

        const payload =
            positions.map(p => ({

                rowId:
                    p.rowId,

                underlying:
                    p.underlying,

                expiry:
                    p.expiry,

                strike:
                    p.strike,

                right:
                    p.right,

                qty:
                    p.qty
            }));

        const greeks =
            await requestGreeks(
                payload
            );

        console.log(
            'Greeks received:',
            greeks
        );

        const returnedRows = new Set(greeks.map(row => String(row.rowId)));
        const completeGreeks =
            greeks.length === positions.length &&
            positions.every(position => returnedRows.has(position.rowId)) &&
            greeks.every(g =>
                Number.isFinite(g.delta) &&
                Number.isFinite(g.theta)
            );

        cachedGreeks = completeGreeks
            ? greeks
            : null;
        cachedSignature = completeGreeks
            ? signature
            : null;
        fetchedAt = new Date();

        if (completeGreeks) {
            scheduleCacheExpiry();
        }

        scheduleRenderGreeks(
            greeks, signature
        );

        if (!completeGreeks) {
            console.warn(
                'Incomplete Greeks received; retrying shortly'
            );

            refreshTimer = setTimeout(
                refresh,
                5000
            );
        }

        return completeGreeks;
    }

    function refresh() {

        if (isLoading) {
            return;
        }

        const positions = getPositions();

        if (!positions.length) {
            document.getElementById('tm-greeks-summary')?.remove();
            return;
        }

        const signature = getPositionsSignature(positions);

        if (
            cachedGreeks &&
            cachedSignature === signature &&
            fetchedAt &&
            Date.now() - fetchedAt.getTime() < CACHE_TTL_MS
        ) {
            scheduleRenderGreeks(
                cachedGreeks, signature
            );

            return;
        }

        // The portfolio changed. The old result must not prevent the new
        // signature from being fetched in the delayed part below.
        if (cachedSignature && cachedSignature !== signature) showLoading();
        cachedGreeks = null;
        cachedSignature = null;

        clearTimeout(
            refreshTimer
        );

        refreshTimer =
            setTimeout(
                async () => {

                    if (isLoading) {
                        return;
                    }

                    if (cachedGreeks) {
                        scheduleRenderGreeks(
                            cachedGreeks, cachedSignature
                        );

                        return;
                    }

                    isLoading = true;

                    try {

                        ensureHeader();

                        showLoading();

                        await loadGreeks();

                    } catch (e) {

                        console.error(
                            'Greeks error:',
                            e
                        );
                    } finally {

                        isLoading = false;
                    }

                },
                1500
            );
    }

    const observer =
        new MutationObserver(
            mutations => {

                if (isRendering) {
                    return;
                }

                if (
                    mutations.every(
                        isOverlayMutation
                    )
                ) {
                    return;
                }

                refresh();
            }
        );

    observer.observe(
        document.body,
        {
            childList: true,
            subtree: true
        }
    );

    console.log(
        'DeGiro Greeks script loaded'
    );

    refresh();

})();
