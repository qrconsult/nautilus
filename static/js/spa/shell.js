(function () {
    "use strict";

    var SPA_MODES = ["market", "desk", "research", "portfolio", "system"];
    var SPA_TIMEFRAMES = ["5m", "15m", "1h", "4h", "1d"];
    var MAX_CACHE_ENTRIES = 20;
    var responseCache = new Map();
    var activeController = null;
    var requestToken = 0;
    var currentMode = "market";
    var currentAccountId = null;
    var currentSymbol = null;
    var currentTimeframe = "1h";
    var chartHandle = null;
    var chartSeries = null;
    var config = {
        initialMode: "market",
        bootstrapUrl: "/api/spa/bootstrap/",
        modeUrlTemplate: "/api/spa/mode/__MODE__/",
        miOverviewUrl: "/api/spa/mi/overview/",
        miOpportunitiesUrl: "/api/spa/mi/opportunities/",
        miAssetRiskUrl: "/api/spa/mi/asset-risk/",
        miRegimeUrl: "/api/spa/mi/regime/",
        terminalChartUrl: "/api/terminal/chart/"
    };
    var elements = {};

    function parseConfig() {
        var node = document.getElementById("spaConfig");
        if (!node) return;
        try {
            var parsed = JSON.parse(node.textContent || "{}");
            if (parsed && typeof parsed === "object") {
                if (typeof parsed.initialMode === "string") config.initialMode = parsed.initialMode;
                if (typeof parsed.bootstrapUrl === "string") config.bootstrapUrl = parsed.bootstrapUrl;
                if (typeof parsed.modeUrlTemplate === "string") config.modeUrlTemplate = parsed.modeUrlTemplate;
                if (typeof parsed.miOverviewUrl === "string") config.miOverviewUrl = parsed.miOverviewUrl;
                if (typeof parsed.miOpportunitiesUrl === "string") config.miOpportunitiesUrl = parsed.miOpportunitiesUrl;
                if (typeof parsed.miAssetRiskUrl === "string") config.miAssetRiskUrl = parsed.miAssetRiskUrl;
                if (typeof parsed.miRegimeUrl === "string") config.miRegimeUrl = parsed.miRegimeUrl;
                if (typeof parsed.terminalChartUrl === "string") config.terminalChartUrl = parsed.terminalChartUrl;
            }
        } catch (exc) {
            config = config;
        }
    }

    function createEl(tag, className, text) {
        var node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
    }

    function clearNode(node) {
        if (!node) return;
        while (node.firstChild) node.removeChild(node.firstChild);
    }

    function badge(text, kind) {
        var value = text === undefined || text === null || text === "" ? "UNAVAILABLE" : String(text);
        var cls = "ds-badge " + (kind || "ds-badge-muted");
        return createEl("span", cls, value);
    }

    function statusBadge(value) {
        var text = value === undefined || value === null || value === "" ? "UNAVAILABLE" : String(value);
        if (text === "UNAVAILABLE" || text === "UNKNOWN") return badge(text, "ds-badge-warn");
        if (text === "NOT_APPLICABLE") return badge("NOT_APPLICABLE", "ds-badge-muted");
        if (text === "STALE") return badge("STALE", "ds-badge-warn");
        if (text === "HEALTHY" || text === "TRUSTED" || text === "OK" || text === "FRESH" || text === "CURRENT") {
            return badge(text, "ds-badge-long");
        }
        return badge(text, "ds-badge-warn");
    }

    function valueNode(value) {
        if (value === undefined || value === null || value === "") {
            return badge("UNAVAILABLE", "ds-badge-warn");
        }
        if (typeof value === "string" && (value === "STALE" || value === "NOT_APPLICABLE" || value === "UNAVAILABLE" || value === "UNKNOWN")) {
            return statusBadge(value);
        }
        return createEl("span", "", String(value));
    }

    function cacheKey(accountId, mode) {
        return (accountId || "none") + ":" + mode;
    }

    function cacheGet(accountId, mode) {
        var key = cacheKey(accountId, mode);
        if (!responseCache.has(key)) return null;
        var entry = responseCache.get(key);
        responseCache.delete(key);
        responseCache.set(key, entry);
        return entry;
    }

    function cacheSet(accountId, mode, payload) {
        var key = cacheKey(accountId, mode);
        if (responseCache.has(key)) responseCache.delete(key);
        responseCache.set(key, { payload: payload, fetchedAt: Date.now() });
        while (responseCache.size > MAX_CACHE_ENTRIES) {
            var oldestKey = responseCache.keys().next().value;
            responseCache.delete(oldestKey);
        }
    }

    function setLoading(active) {
        if (!elements.loading) return;
        elements.loading.hidden = !active;
        elements.loading.textContent = active ? "Загрузка данных SPA…" : "";
    }

    function showError(message) {
        if (!elements.error) return;
        if (message) {
            elements.error.hidden = false;
            elements.error.textContent = String(message);
        } else {
            elements.error.hidden = true;
            elements.error.textContent = "";
        }
        if (message && elements.stale) {
            elements.stale.hidden = true;
            elements.stale.textContent = "";
        }
    }

    function showStale(message) {
        if (!elements.stale) return;
        if (message) {
            elements.stale.hidden = false;
            elements.stale.textContent = String(message);
        } else {
            elements.stale.hidden = true;
            elements.stale.textContent = "";
        }
    }

    function resetTransientState() {
        setLoading(true);
        showError(null);
        showStale(null);
        clearNode(elements.content);
        disposeChart();
    }

    function updateTabs() {
        var tabs = document.querySelectorAll("[data-spa-mode]");
        for (var i = 0; i < tabs.length; i += 1) {
            var tab = tabs[i];
            var mode = tab.getAttribute("data-spa-mode");
            if (mode === currentMode) tab.classList.add("active");
            else tab.classList.remove("active");
        }
    }

    function updateTopbar(meta) {
        var state = meta && meta.system_state ? meta.system_state : "UNAVAILABLE";
        if (elements.systemState) {
            elements.systemState.textContent = String(state);
            elements.systemState.className = "ds-badge " + (state === "HEALTHY" ? "ds-badge-long" : "ds-badge-warn");
        }
        var isCurrent = Boolean(meta && meta.ranking_is_current);
        if (elements.rankingFreshness) {
            elements.rankingFreshness.textContent = isCurrent ? "CURRENT" : "STALE";
            elements.rankingFreshness.className = "ds-badge " + (isCurrent ? "ds-badge-long" : "ds-badge-warn");
        }
    }

    function addCell(grid, label, value) {
        var cell = createEl("div", "spa-cell");
        cell.appendChild(createEl("div", "spa-cell-label", label));
        var valueEl = createEl("div", "spa-cell-value");
        valueEl.appendChild(valueNode(value));
        cell.appendChild(valueEl);
        grid.appendChild(cell);
    }

    function addSection(title) {
        var section = createEl("section", "spa-section");
        section.appendChild(createEl("h2", "", title));
        elements.content.appendChild(section);
        return section;
    }

    function addList(section, rows) {
        if (!rows || !rows.length) {
            section.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
            return;
        }
        var list = createEl("ul", "spa-list");
        for (var i = 0; i < rows.length; i += 1) {
            list.appendChild(createEl("li", "", rows[i]));
        }
        section.appendChild(list);
    }

    function formatDiagnostic(diag) {
        if (!diag || typeof diag !== "object") return null;
        var parts = [];
        if (diag.trusted_pairs !== undefined && diag.trusted_pairs !== null) parts.push("trusted=" + diag.trusted_pairs);
        if (diag.applicable_pairs !== undefined && diag.applicable_pairs !== null) parts.push("applicable=" + diag.applicable_pairs);
        if (diag.not_applicable_pairs !== undefined && diag.not_applicable_pairs !== null) parts.push("n/a=" + diag.not_applicable_pairs);
        if (diag.lookback !== undefined && diag.lookback !== null) parts.push("lookback=" + diag.lookback);
        if (diag.evaluation_time) parts.push("as_of=" + diag.evaluation_time);
        var states = diag.states;
        if (states && typeof states === "object") {
            var keys = Object.keys(states);
            var stateParts = [];
            for (var i = 0; i < keys.length; i += 1) {
                stateParts.push(keys[i] + "=" + states[keys[i]]);
            }
            if (stateParts.length) parts.push("states: " + stateParts.join(", "));
        }
        if (!parts.length) return "UNAVAILABLE";
        return parts.join(" · ");
    }

    function renderContours(section, overviewData) {
        var grid = createEl("div", "spa-grid");
        addCell(grid, "Candle (OHLCV)", overviewData.candle_count === undefined || overviewData.candle_count === null ? "UNAVAILABLE" : overviewData.candle_count + " строк");
        addCell(grid, "Candle last", overviewData.candle_last || "UNAVAILABLE");
        section.appendChild(grid);
        var funding = formatDiagnostic(overviewData.funding_diagnostics);
        var oi = formatDiagnostic(overviewData.oi_diagnostics);
        var derivatives = formatDiagnostic(overviewData.derivatives_diagnostics);
        addList(section, [
            "FundingHistory: " + (funding || "UNAVAILABLE"),
            "OpenInterestHistory: " + (oi || "UNAVAILABLE"),
            "DerivativesMetric: " + (derivatives || "UNAVAILABLE")
        ]);
        if (overviewData.exchanges && overviewData.exchanges.length) {
            addList(section, ["Биржи: " + overviewData.exchanges.join(", ")]);
        }
        if (overviewData.timeframes && overviewData.timeframes.length) {
            addList(section, ["Таймфреймы: " + overviewData.timeframes.join(", ")]);
        }
    }

    function renderOpportunities(section, opportunitiesData) {
        var topRows = opportunitiesData.rows || [];
        if (!topRows.length) {
            section.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
            return;
        }
        var table = createEl("table", "ds-table");
        var head = createEl("thead", "");
        var headRow = createEl("tr", "");
        var headers = ["Инструмент", "Opportunity score", "Execution readiness", "Signal data", "Asset risk", "Regime"];
        for (var h = 0; h < headers.length; h += 1) {
            headRow.appendChild(createEl("th", "", headers[h]));
        }
        head.appendChild(headRow);
        table.appendChild(head);
        var body = createEl("tbody", "");
        for (var r = 0; r < topRows.length; r += 1) {
            var row = topRows[r] || {};
            var risk = row.asset_risk_v1 || {};
            var regime = row.regime_assessment || {};
            var tr = createEl("tr", "");
            tr.appendChild(createEl("td", "", row.symbol || "UNAVAILABLE"));
            tr.appendChild(createEl("td", "", row.opportunity_score === undefined || row.opportunity_score === null ? "UNAVAILABLE" : String(row.opportunity_score)));
            tr.appendChild(createEl("td", "", row.execution_readiness || "UNAVAILABLE"));
            tr.appendChild(createEl("td", "", row.signal_data_state || "UNAVAILABLE"));
            tr.appendChild(createEl("td", "", risk.risk_level || "UNAVAILABLE"));
            tr.appendChild(createEl("td", "", regime.state || "UNAVAILABLE"));
            body.appendChild(tr);
        }
        table.appendChild(body);
        section.appendChild(table);
    }

    function renderEnvelope(payload, fromCache, fetchedAt) {
        var meta = payload && payload.meta ? payload.meta : {};
        updateTopbar(meta);
        if (payload && payload.ok === false) {
            var errData = payload.data && payload.data.error ? payload.data.error : "Ошибка API SPA.";
            showError(errData);
        }
        var data = payload && payload.data ? payload.data : {};
        if (meta.data_state === "STALE" || meta.data_state === "UNAVAILABLE" || meta.system_state === "DEGRADED" || meta.system_state === "READ_ONLY" || meta.system_state === "HALTED") {
            showStale("Состояние данных: " + (meta.data_state || "UNAVAILABLE") + " · система: " + (meta.system_state || "UNAVAILABLE"));
        } else if (fromCache) {
            var ageSeconds = fetchedAt ? Math.max(0, Math.round((Date.now() - fetchedAt) / 1000)) : 0;
            showStale("Данные из кэша (" + ageSeconds + " с).");
        }
        clearNode(elements.content);
        var header = addSection("Режим: " + (data.label || data.mode || currentMode));
        var grid = createEl("div", "spa-grid");
        addCell(grid, "System state", meta.system_state || "UNAVAILABLE");
        addCell(grid, "Ranking current", meta.ranking_is_current ? "CURRENT" : "STALE");
        addCell(grid, "Data state", meta.data_state || "UNAVAILABLE");
        addCell(grid, "Signal state", meta.signal_state || "UNAVAILABLE");
        addCell(grid, "Evaluation time", meta.evaluation_time || "UNAVAILABLE");
        addCell(grid, "Read-only", data.read_only === false ? "NO" : "READ-ONLY");
        addCell(grid, "Live trading", data.live_blocked === false ? "CHECK" : "LIVE BLOCKED");
        header.appendChild(grid);

        var summary = addSection("Сводка");
        var summaryGrid = createEl("div", "spa-grid");
        addCell(summaryGrid, "Счёт", data.account && data.account.name ? data.account.name : "UNAVAILABLE");
        addCell(summaryGrid, "Открытые позиции", data.open_positions);
        addCell(summaryGrid, "Закрытые позиции", data.closed_positions);
        addCell(summaryGrid, "Pending proposals", data.pending_proposals);
        addCell(summaryGrid, "Портфели", data.portfolio_count);
        addCell(summaryGrid, "Система", data.system_health && data.system_health.state ? data.system_health.state : "UNAVAILABLE");
        summary.appendChild(summaryGrid);

        if (data.pairs && data.pairs.length) {
            var pairsSection = addSection("Инструменты");
            var pairRows = [];
            for (var p = 0; p < Math.min(data.pairs.length, 40); p += 1) {
                var pair = data.pairs[p] || {};
                pairRows.push((pair.symbol || "UNAVAILABLE") + " · " + (pair.exchange_id || "UNAVAILABLE") + " · " + (pair.is_active ? "ACTIVE" : "INACTIVE"));
            }
            addList(pairsSection, pairRows);
        } else if (data.pairs) {
            var emptyPairs = addSection("Инструменты");
            emptyPairs.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
        }

        if (data.ranking_summary) {
            var rankSection = addSection("Opportunity Ranking (preview)");
            var rankGrid = createEl("div", "spa-grid");
            addCell(rankGrid, "Ranking current", data.ranking_summary.ranking_is_current ? "CURRENT" : "STALE");
            addCell(rankGrid, "Active", data.ranking_summary.active_total);
            addCell(rankGrid, "Candidates", data.ranking_summary.candidates_total);
            addCell(rankGrid, "Classes", data.ranking_summary.classes_total);
            rankSection.appendChild(rankGrid);
            var topRows = data.ranking_summary.top || [];
            if (topRows.length) {
                var rankList = createEl("ul", "spa-list");
                for (var t = 0; t < topRows.length; t += 1) {
                    var rankRow = topRows[t] || {};
                    rankList.appendChild(createEl("li", "", (rankRow.symbol || "UNAVAILABLE") + " · score=" + (rankRow.rank_score === undefined || rankRow.rank_score === null ? "UNAVAILABLE" : rankRow.rank_score) + " · " + (rankRow.gate_reason || "UNAVAILABLE")));
                }
                rankSection.appendChild(rankList);
            }
        }

        if (data.lab_jobs && data.lab_jobs.length) {
            var jobsSection = addSection("Последние LabJob");
            var jobRows = [];
            for (var j = 0; j < data.lab_jobs.length; j += 1) {
                var job = data.lab_jobs[j] || {};
                jobRows.push((job.kind || "UNAVAILABLE") + " · " + (job.status || "UNAVAILABLE") + " · " + (job.progress_pct === undefined || job.progress_pct === null ? "UNAVAILABLE" : job.progress_pct + "%"));
            }
            addList(jobsSection, jobRows);
        }

        if (data.execution || data.research_gate) {
            var safetySection = addSection("Read-only Execution / ResearchGate");
            var safetyGrid = createEl("div", "spa-grid");
            addCell(safetyGrid, "Execution", data.execution && data.execution.available ? "AVAILABLE" : "UNAVAILABLE");
            addCell(safetyGrid, "Live blocked", data.execution && data.execution.live_blocked ? "LIVE BLOCKED" : "UNAVAILABLE");
            addCell(safetyGrid, "ResearchGate", data.research_gate && data.research_gate.available ? (data.research_gate.engine_version || "AVAILABLE") : "UNAVAILABLE");
            safetySection.appendChild(safetyGrid);
        }

        populateSymbols(data.pairs);
        syncDeskControls();
    }

    function populateSymbols(pairs) {
        var select = elements.symbolSelect;
        if (!select) return;
        var rows = pairs || [];
        var wanted = currentSymbol;
        clearNode(select);
        if (!rows.length) {
            var empty = document.createElement("option");
            empty.value = "";
            empty.textContent = "UNAVAILABLE";
            select.appendChild(empty);
            currentSymbol = null;
            return;
        }
        var found = false;
        for (var i = 0; i < rows.length; i += 1) {
            var pair = rows[i] || {};
            if (!pair.symbol) continue;
            var opt = document.createElement("option");
            opt.value = String(pair.symbol);
            opt.textContent = String(pair.symbol);
            if (wanted && String(pair.symbol) === String(wanted)) {
                opt.selected = true;
                found = true;
            }
            select.appendChild(opt);
        }
        if (!found) {
            currentSymbol = select.options.length ? select.options[0].value : null;
        }
    }

    function syncDeskControls() {
        var isDesk = currentMode === "desk";
        if (elements.deskBar) elements.deskBar.hidden = false;
        if (elements.chartContainer) {
            if (isDesk) elements.chartContainer.hidden = false;
            else elements.chartContainer.hidden = true;
        }
    }

    function requestJson(url, signal) {
        return fetch(url, {
            method: "GET",
            credentials: "same-origin",
            headers: { "Accept": "application/json" },
            signal: signal
        }).then(function (response) {
            return response.json().catch(function () {
                return null;
            }).then(function (payload) {
                return { status: response.status, ok: response.ok, payload: payload };
            });
        });
    }

    function withQuery(url, params) {
        var parts = [];
        for (var key in params) {
            if (!Object.prototype.hasOwnProperty.call(params, key)) continue;
            var value = params[key];
            if (value === undefined || value === null || value === "") continue;
            parts.push(encodeURIComponent(key) + "=" + encodeURIComponent(value));
        }
        if (!parts.length) return url;
        return url + (url.indexOf("?") === -1 ? "?" : "&") + parts.join("&");
    }

    function disposeChart() {
        if (chartHandle) {
            try {
                if (typeof chartHandle.remove === "function") chartHandle.remove();
            } catch (exc) {
                chartHandle = null;
            }
        }
        chartHandle = null;
        chartSeries = null;
        if (elements.chartContainer) {
            var container = elements.chartContainer;
            clearNode(container);
        }
    }

    function showChartPlaceholder(message) {
        if (!elements.chartContainer) return;
        clearNode(elements.chartContainer);
        elements.chartContainer.appendChild(createEl("div", "spa-chart-placeholder", message));
    }

    function chartOptions(container) {
        return {
            width: container.clientWidth || 800,
            height: container.clientHeight || 420,
            layout: { background: { color: "#ffffff" }, textColor: "#1e293b" },
            grid: { vertLines: { color: "#f1f5f9" }, horzLines: { color: "#f1f5f9" } },
            rightPriceScale: { borderColor: "#e2e8f0" },
            timeScale: { borderColor: "#e2e8f0", timeVisible: true }
        };
    }

    function createCandleSeries(chart) {
        var LC = window.LightweightCharts;
        var options = {
            upColor: "#16a34a",
            downColor: "#dc2626",
            borderUpColor: "#16a34a",
            borderDownColor: "#dc2626",
            wickUpColor: "#16a34a",
            wickDownColor: "#dc2626"
        };
        if (typeof chart.addCandlestickSeries === "function") {
            return chart.addCandlestickSeries(options);
        }
        if (LC && typeof LC.CandlestickSeries === "function" && typeof chart.addSeries === "function") {
            return chart.addSeries(LC.CandlestickSeries, options);
        }
        return null;
    }

    function renderChart(chartPayload, token) {
        if (!elements.chartContainer) return;
        if (token !== requestToken) return;
        elements.chartContainer.hidden = false;
        var LC = window.LightweightCharts;
        var candles = chartPayload && Array.isArray(chartPayload.candles) ? chartPayload.candles : [];
        disposeChart();
        if (!LC || typeof LC.createChart !== "function") {
            showChartPlaceholder("График: UNAVAILABLE (библиотека графиков не загружена)");
            return;
        }
        if (!candles.length) {
            showChartPlaceholder("График: UNAVAILABLE (нет подтверждённых баров)");
            return;
        }
        var rows = [];
        for (var i = 0; i < candles.length; i += 1) {
            var bar = candles[i] || {};
            if (bar.time === undefined || bar.time === null) continue;
            rows.push({
                time: bar.time,
                open: bar.open,
                high: bar.high,
                low: bar.low,
                close: bar.close
            });
        }
        if (!rows.length) {
            showChartPlaceholder("График: UNAVAILABLE (нет подтверждённых баров)");
            return;
        }
        try {
            chartHandle = LC.createChart(elements.chartContainer, chartOptions(elements.chartContainer));
            chartSeries = createCandleSeries(chartHandle);
            if (!chartSeries) {
                disposeChart();
                showChartPlaceholder("График: UNAVAILABLE (серия свечей не поддерживается)");
                return;
            }
            chartSeries.setData(rows);
            if (chartHandle.timeScale && typeof chartHandle.timeScale === "function") {
                chartHandle.timeScale().fitContent();
            }
        } catch (exc) {
            disposeChart();
            showChartPlaceholder("График: UNAVAILABLE (не удалось отрисовать бары)");
        }
    }

    function renderRegimeSection(regimeData) {
        var section = addSection("Regime Router");
        var assessment = regimeData && regimeData.assessment ? regimeData.assessment : null;
        if (!assessment) {
            section.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
            return;
        }
        var grid = createEl("div", "spa-grid");
        addCell(grid, "Regime state", assessment.state || "UNKNOWN");
        addCell(grid, "Confidence", assessment.confidence === undefined || assessment.confidence === null ? "UNAVAILABLE" : assessment.confidence);
        addCell(grid, "Entropy", assessment.entropy === undefined || assessment.entropy === null ? "UNAVAILABLE" : assessment.entropy);
        addCell(grid, "Drift status", assessment.drift_status || "UNAVAILABLE");
        addCell(grid, "Non single judge", assessment.non_single_judge === false ? "NO" : "YES");
        addCell(grid, "Timeframe", regimeData.timeframe || "UNAVAILABLE");
        section.appendChild(grid);
        var states = assessment.source_states || {};
        var keys = Object.keys(states);
        if (keys.length) {
            var rows = [];
            for (var i = 0; i < keys.length; i += 1) {
                rows.push(keys[i] + ": " + states[keys[i]]);
            }
            addList(section, rows);
        }
        var reasons = assessment.reasons || [];
        if (reasons.length) {
            addList(section, ["Reasons: " + reasons.join(", ")]);
        }
    }

    function renderAssetRiskSection(riskData) {
        var section = addSection("Asset Risk v1");
        var assessment = riskData && riskData.assessment ? riskData.assessment : null;
        if (!assessment) {
            section.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
            return;
        }
        var grid = createEl("div", "spa-grid");
        addCell(grid, "Risk level", assessment.risk_level || "UNKNOWN");
        addCell(grid, "UNKNOWN != SAFE", assessment.unknown_is_not_safe === false ? "NO" : "YES");
        addCell(grid, "Safe claimed", assessment.safe_claimed ? "YES" : "NO");
        addCell(grid, "Trade plan allowed", assessment.trade_plan_allowed ? "YES" : "NO");
        addCell(grid, "Ranking penalty", assessment.ranking_penalty === undefined || assessment.ranking_penalty === null ? "UNAVAILABLE" : assessment.ranking_penalty);
        addCell(grid, "Flags", assessment.flag_count === undefined || assessment.flag_count === null ? "UNAVAILABLE" : assessment.flag_count);
        section.appendChild(grid);
        var states = assessment.source_states || {};
        var keys = Object.keys(states);
        if (keys.length) {
            var rows = [];
            for (var i = 0; i < keys.length; i += 1) {
                rows.push(keys[i] + ": " + states[keys[i]]);
            }
            addList(section, rows);
        }
        var flags = assessment.flags || [];
        if (flags.length) {
            var flagRows = [];
            for (var f = 0; f < flags.length; f += 1) {
                var flag = flags[f] || {};
                flagRows.push((flag.code || "UNAVAILABLE") + " · " + (flag.severity || "UNAVAILABLE") + " · " + (flag.source || "UNAVAILABLE"));
            }
            addList(section, flagRows);
        }
        var reasons = assessment.reasons || [];
        if (reasons.length) {
            addList(section, ["Reasons: " + reasons.join(", ")]);
        }
    }

    function renderForbiddenNotice(title) {
        var section = addSection(title);
        var grid = createEl("div", "spa-grid");
        addCell(grid, "Доступ", "READ-ONLY (staff only)");
        addCell(grid, "Статус", "FORBIDDEN");
        section.appendChild(grid);
        section.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
    }

    function loadMarketExtras(token, controller) {
        var signal = controller.signal;
        var overviewPromise = config.miOverviewUrl ? requestJson(config.miOverviewUrl, signal) : Promise.resolve(null);
        var opportunitiesPromise = config.miOpportunitiesUrl ? requestJson(config.miOpportunitiesUrl, signal) : Promise.resolve(null);
        return Promise.all([overviewPromise, opportunitiesPromise]).then(function (results) {
            if (token !== requestToken) return;
            var overviewResult = results[0];
            var opportunitiesResult = results[1];
            var overviewSection = addSection("Market Intelligence — 4 контура данных");
            if (overviewResult && overviewResult.status === 403) {
                renderForbiddenNotice("Market Intelligence (staff only)");
            } else if (overviewResult && overviewResult.payload && overviewResult.payload.ok !== false && overviewResult.payload.data) {
                renderContours(overviewSection, overviewResult.payload.data);
            } else {
                overviewSection.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
            }
            var opportunitiesSection = addSection("Opportunities (Opportunity Ranking)");
            if (opportunitiesResult && opportunitiesResult.status === 403) {
                opportunitiesSection.appendChild(badge("READ_ONLY", "ds-badge-muted"));
                opportunitiesSection.appendChild(createEl("div", "", "Opportunity Ranking доступен только staff."));
            } else if (opportunitiesResult && opportunitiesResult.payload && opportunitiesResult.payload.ok !== false && opportunitiesResult.payload.data) {
                renderOpportunities(opportunitiesSection, opportunitiesResult.payload.data);
            } else {
                opportunitiesSection.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
            }
        }).catch(function (err) {
            if (token !== requestToken) return;
            if (err && err.name === "AbortError") return;
            setLoading(false);
            showError(err && err.message ? err.message : "Ошибка загрузки Market Intelligence.");
        });
    }

    function loadDeskExtras(token, controller) {
        var signal = controller.signal;
        if (!currentSymbol) {
            if (elements.chartContainer) {
                elements.chartContainer.hidden = false;
                showChartPlaceholder("График: UNAVAILABLE (выберите инструмент)");
            }
            var noSymbolSection = addSection("Desk");
            noSymbolSection.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
            noSymbolSection.appendChild(createEl("div", "", "Нет доступных инструментов для выбранного счёта."));
            return Promise.resolve();
        }
        var symbol = currentSymbol;
        var timeframe = currentTimeframe;
        var chartPromise = config.terminalChartUrl ? requestJson(withQuery(config.terminalChartUrl, { symbol: symbol, timeframe: timeframe, account_id: currentAccountId }), signal) : Promise.resolve(null);
        var regimePromise = config.miRegimeUrl ? requestJson(withQuery(config.miRegimeUrl, { symbol: symbol, timeframe: timeframe, account_id: currentAccountId }), signal) : Promise.resolve(null);
        var riskPromise = config.miAssetRiskUrl ? requestJson(withQuery(config.miAssetRiskUrl, { symbol: symbol, account_id: currentAccountId }), signal) : Promise.resolve(null);
        return Promise.all([chartPromise, regimePromise, riskPromise]).then(function (results) {
            if (token !== requestToken) return;
            var chartResult = results[0];
            var regimeResult = results[1];
            var riskResult = results[2];
            if (chartResult && chartResult.ok && chartResult.payload && chartResult.payload.ok !== false) {
                renderChart(chartResult.payload, token);
            } else if (chartResult && chartResult.payload && chartResult.payload.error) {
                showChartPlaceholder("График: UNAVAILABLE (" + String(chartResult.payload.error) + ")");
            } else {
                showChartPlaceholder("График: UNAVAILABLE");
            }
            if (regimeResult && regimeResult.payload && regimeResult.payload.ok !== false && regimeResult.payload.data) {
                renderRegimeSection(regimeResult.payload.data);
            } else {
                var regimeSection = addSection("Regime Router");
                regimeSection.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
            }
            if (riskResult && riskResult.payload && riskResult.payload.ok !== false && riskResult.payload.data) {
                renderAssetRiskSection(riskResult.payload.data);
            } else {
                var riskSection = addSection("Asset Risk v1");
                riskSection.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
            }
        }).catch(function (err) {
            if (token !== requestToken) return;
            if (err && err.name === "AbortError") return;
            setLoading(false);
            showError(err && err.message ? err.message : "Ошибка загрузки графика Desk.");
        });
    }

    function loadExtras(mode, token, controller) {
        if (mode === "market") return loadMarketExtras(token, controller);
        if (mode === "desk") return loadDeskExtras(token, controller);
        return Promise.resolve();
    }

    function renderBootstrap(payload) {
        var data = payload && payload.data ? payload.data : {};
        currentAccountId = data.account_id || null;
        var select = elements.accountSelect;
        if (select) {
            clearNode(select);
            var accounts = data.accounts || [];
            if (!accounts.length) {
                var emptyOpt = document.createElement("option");
                emptyOpt.value = "";
                emptyOpt.textContent = "Нет активного счёта";
                select.appendChild(emptyOpt);
            } else {
                for (var i = 0; i < accounts.length; i += 1) {
                    var account = accounts[i] || {};
                    var opt = document.createElement("option");
                    opt.value = String(account.id);
                    opt.textContent = (account.name || "Счёт") + " (" + (account.exchange_id || "UNAVAILABLE") + ")";
                    if (data.account_id !== null && data.account_id !== undefined && String(account.id) === String(data.account_id)) {
                        opt.selected = true;
                    }
                    select.appendChild(opt);
                }
            }
        }
        if (payload && payload.meta) updateTopbar(payload.meta);
    }

    function loadBootstrap(mode) {
        var url = withQuery(config.bootstrapUrl, { mode: mode });
        return requestJson(url, null).then(function (result) {
            var payload = result ? result.payload : null;
            if (!payload || payload.ok === false) {
                var message = payload && payload.data && payload.data.error ? payload.data.error : "Bootstrap SPA недоступен.";
                throw new Error(message);
            }
            renderBootstrap(payload);
            return true;
        }).catch(function (err) {
            showError(err && err.message ? err.message : "Bootstrap SPA недоступен.");
            return false;
        });
    }

    function loadMode(mode) {
        if (SPA_MODES.indexOf(mode) === -1) mode = "market";
        currentMode = mode;
        resetTransientState();
        updateTabs();
        syncDeskControls();
        var token = ++requestToken;
        if (activeController) {
            try { activeController.abort(); } catch (exc) { activeController = null; }
        }
        var controller = new AbortController();
        activeController = controller;
        var accountId = currentAccountId;
        var cached = cacheGet(accountId, mode);
        if (cached) {
            if (token !== requestToken) return;
            renderEnvelope(cached.payload, true, cached.fetchedAt);
            loadExtras(mode, token, controller).then(function () {
                if (token !== requestToken) return;
                setLoading(false);
                if (activeController === controller) activeController = null;
            });
            return;
        }
        var url = config.modeUrlTemplate.replace("__MODE__", encodeURIComponent(mode));
        if (accountId) url = withQuery(url, { account_id: accountId });
        requestJson(url, controller.signal).then(function (result) {
            if (token !== requestToken) return null;
            var payload = result ? result.payload : null;
            if (!result.ok) {
                var msg = payload && payload.data && payload.data.error ? payload.data.error : ("HTTP " + result.status);
                throw new Error(msg);
            }
            if (!payload || typeof payload !== "object") throw new Error("Некорректный ответ API SPA.");
            cacheSet(accountId, mode, payload);
            renderEnvelope(payload, false, Date.now());
            return loadExtras(mode, token, controller);
        }).then(function () {
            if (token !== requestToken) return;
            setLoading(false);
            if (activeController === controller) activeController = null;
        }).catch(function (err) {
            if (token !== requestToken) return;
            if (err && err.name === "AbortError") return;
            setLoading(false);
            showError(err && err.message ? err.message : "Ошибка загрузки данных SPA.");
            if (activeController === controller) activeController = null;
        });
    }

    function modeFromLocation() {
        var path = window.location.pathname || "";
        var match = path.match(/^\/app\/([^\/]+)\/?$/);
        if (match && SPA_MODES.indexOf(match[1]) !== -1) return match[1];
        var hash = (window.location.hash || "").replace(/^#\/?/, "").split("?")[0];
        if (SPA_MODES.indexOf(hash) !== -1) return hash;
        if (config.initialMode && SPA_MODES.indexOf(config.initialMode) !== -1) return config.initialMode;
        return "market";
    }

    function navigate(mode, push) {
        if (SPA_MODES.indexOf(mode) === -1) mode = "market";
        currentMode = mode;
        updateTabs();
        syncDeskControls();
        if (push) {
            try {
                window.history.pushState({ mode: mode }, "", "/app/" + mode + "/");
            } catch (exc) {
                window.location.hash = mode;
            }
        }
        loadMode(mode);
    }

    function bindEvents() {
        var tabs = document.querySelectorAll("[data-spa-mode]");
        for (var i = 0; i < tabs.length; i += 1) {
            (function (tab) {
                tab.addEventListener("click", function () {
                    navigate(tab.getAttribute("data-spa-mode"), true);
                });
            })(tabs[i]);
        }
        if (elements.accountSelect) {
            elements.accountSelect.addEventListener("change", function () {
                currentAccountId = this.value || null;
                navigate(currentMode, false);
            });
        }
        if (elements.symbolSelect) {
            elements.symbolSelect.addEventListener("change", function () {
                currentSymbol = this.value || null;
                if (currentMode === "desk") loadMode("desk");
            });
        }
        if (elements.timeframeSelect) {
            elements.timeframeSelect.addEventListener("change", function () {
                var value = this.value || "1h";
                currentTimeframe = SPA_TIMEFRAMES.indexOf(value) === -1 ? "1h" : value;
                if (currentMode === "desk") loadMode("desk");
            });
        }
        window.addEventListener("popstate", function () {
            navigate(modeFromLocation(), false);
        });
        window.addEventListener("hashchange", function () {
            var hash = (window.location.hash || "").replace(/^#\/?/, "").split("?")[0];
            if (SPA_MODES.indexOf(hash) !== -1) navigate(hash, false);
        });
        window.addEventListener("resize", function () {
            if (!chartHandle || !elements.chartContainer) return;
            try {
                chartHandle.applyOptions({ width: elements.chartContainer.clientWidth || 800 });
            } catch (exc) {
                chartHandle = chartHandle;
            }
        });
    }

    function init() {
        parseConfig();
        elements = {
            systemState: document.getElementById("spaSystemState"),
            rankingFreshness: document.getElementById("spaRankingFreshness"),
            accountSelect: document.getElementById("spaAccountSelect"),
            symbolSelect: document.getElementById("spaSymbolSelect"),
            timeframeSelect: document.getElementById("spaTimeframeSelect"),
            deskBar: document.getElementById("spaDeskBar"),
            chartContainer: document.getElementById("spaChartContainer"),
            loading: document.getElementById("spaLoadingBanner"),
            error: document.getElementById("spaErrorBanner"),
            stale: document.getElementById("spaStaleBanner"),
            content: document.getElementById("spaContentRoot")
        };
        if (!elements.content) return;
        if (elements.timeframeSelect) {
            currentTimeframe = elements.timeframeSelect.value || "1h";
            if (SPA_TIMEFRAMES.indexOf(currentTimeframe) === -1) currentTimeframe = "1h";
        }
        currentMode = modeFromLocation();
        updateTabs();
        syncDeskControls();
        bindEvents();
        loadBootstrap(currentMode).then(function (ok) {
            if (ok) loadMode(currentMode);
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
