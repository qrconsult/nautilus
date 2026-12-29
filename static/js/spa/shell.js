(function () {
    "use strict";

    var SPA_MODES = ["market", "desk", "research", "portfolio", "system"];
    var SPA_TIMEFRAMES = ["5m", "15m", "1h", "4h", "1d"];
    var TF_STEP_SECONDS = {
        "1m": 60,
        "5m": 300,
        "15m": 900,
        "1h": 3600,
        "4h": 14400,
        "1d": 86400
    };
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
        terminalChartUrl: "/api/terminal/chart/",
        deskAgentContextUrl: "/api/spa/desk/agent-context/",
        deskEventsUrl: "/api/spa/desk/events/",
        deskRiskCalcUrl: "/api/spa/desk/risk-calc/",
        miMorningBriefUrl: "/api/spa/mi/morning-brief/",
        researchRecipePreviewUrl: "/api/spa/research/recipe-preview/",
        researchLabInspectorUrl: "/api/spa/research/lab-inspector/",
        portfolioMonteCarloUrl: "/api/spa/portfolio/monte-carlo/",
        portfolioAnalyticsUrl: "/api/spa/portfolio/analytics/",
        researchLearningUrl: "/api/spa/research/learning/",
        deskMicrostructureUrl: "/api/spa/desk/microstructure/"
    };
    var elements = {};
    var replayActive = false;
    var replayIndex = 0;
    var loadedBars = [];
    var loadedBarsSymbol = null;
    var loadedBarsTimeframe = null;
    var agentController = null;
    var currentAgentToken = 0;
    var proposalLevels = [];
    var keptLevels = {};
    var levelLines = {};
    var rangePickActive = false;
    var rangePickTimes = [];
    var eventsController = null;
    var currentEventsToken = 0;
    var riskController = null;
    var currentRiskToken = 0;
    var recipeController = null;
    var currentRecipeToken = 0;
    var labInspectorController = null;
    var currentLabToken = 0;
    var mcController = null;
    var currentMcToken = 0;
    var analyticsController = null;
    var currentAnalyticsToken = 0;
    var learningController = null;
    var currentLearningToken = 0;
    var microController = null;
    var currentMicroToken = 0;
    var pollTimer = null;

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
                if (typeof parsed.deskAgentContextUrl === "string") config.deskAgentContextUrl = parsed.deskAgentContextUrl;
                if (typeof parsed.deskEventsUrl === "string") config.deskEventsUrl = parsed.deskEventsUrl;
                if (typeof parsed.deskRiskCalcUrl === "string") config.deskRiskCalcUrl = parsed.deskRiskCalcUrl;
                if (typeof parsed.miMorningBriefUrl === "string") config.miMorningBriefUrl = parsed.miMorningBriefUrl;
                if (typeof parsed.researchRecipePreviewUrl === "string") config.researchRecipePreviewUrl = parsed.researchRecipePreviewUrl;
                if (typeof parsed.researchLabInspectorUrl === "string") config.researchLabInspectorUrl = parsed.researchLabInspectorUrl;
                if (typeof parsed.portfolioMonteCarloUrl === "string") config.portfolioMonteCarloUrl = parsed.portfolioMonteCarloUrl;
                if (typeof parsed.portfolioAnalyticsUrl === "string") config.portfolioAnalyticsUrl = parsed.portfolioAnalyticsUrl;
                if (typeof parsed.researchLearningUrl === "string") config.researchLearningUrl = parsed.researchLearningUrl;
                if (typeof parsed.deskMicrostructureUrl === "string") config.deskMicrostructureUrl = parsed.deskMicrostructureUrl;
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

    function normalizeChartBar(bar, stepSeconds) {
        if (!bar || typeof bar !== "object") return null;
        var time = Number(bar.time);
        var open = Number(bar.open);
        var high = Number(bar.high);
        var low = Number(bar.low);
        var close = Number(bar.close);
        if (!isFinite(time) || !isFinite(open) || !isFinite(high) || !isFinite(low) || !isFinite(close)) return null;
        if (stepSeconds && time % stepSeconds !== 0) return null;
        return { time: time, open: open, high: high, low: low, close: close };
    }

    function mergeChartBars(existingBars, incomingBars, timeframe) {
        var step = TF_STEP_SECONDS[String(timeframe || "").toLowerCase()] || null;
        var result = [];
        var source = Array.isArray(existingBars) ? existingBars : [];
        for (var i = 0; i < source.length; i += 1) {
            var existing = normalizeChartBar(source[i], step);
            if (!existing) continue;
            var last = result.length ? result[result.length - 1] : null;
            if (!last) {
                result.push(existing);
            } else if (existing.time === last.time) {
                result[result.length - 1] = existing;
            } else if (existing.time > last.time) {
                result.push(existing);
            }
        }
        var incoming = Array.isArray(incomingBars) ? incomingBars : [];
        for (var j = 0; j < incoming.length; j += 1) {
            var bar = normalizeChartBar(incoming[j], step);
            if (!bar) continue;
            var tail = result.length ? result[result.length - 1] : null;
            if (!tail) {
                result.push(bar);
            } else if (bar.time === tail.time) {
                result[result.length - 1] = bar;
            } else if (bar.time > tail.time) {
                result.push(bar);
            }
        }
        return result;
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

    function renderResearchExtras(data) {
        var counts = data.strategy_counts || {};
        var section = addSection("Strategy Studio / Research");
        var grid = createEl("div", "spa-grid");
        addCell(grid, "Strategies", counts.strategies_total);
        addCell(grid, "Versions", counts.versions_total);
        addCell(grid, "Versions active", counts.versions_active);
        addCell(grid, "Versions passed", counts.versions_passed);
        addCell(grid, "Versions draft", counts.versions_draft);
        addCell(grid, "ResearchGate engine", data.research_gate && data.research_gate.engine_version);
        section.appendChild(grid);
        var studios = data.studio_strategies || [];
        if (studios.length) {
            var studioRows = [];
            for (var i = 0; i < studios.length; i += 1) {
                var studio = studios[i] || {};
                studioRows.push((studio.id || "UNAVAILABLE") + " · v" + (studio.version === undefined || studio.version === null ? "UNAVAILABLE" : studio.version) + " · " + (studio.is_active ? "ACTIVE" : "INACTIVE") + " · " + (studio.config_hash ? String(studio.config_hash).slice(0, 12) : "UNAVAILABLE"));
            }
            addList(section, studioRows);
        } else {
            section.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
        }
        var gate = data.research_gate || {};
        var gateSection = addSection("ResearchGate");
        var gateGrid = createEl("div", "spa-grid");
        addCell(gateGrid, "Engine", gate.engine_version);
        addCell(gateGrid, "OOS engine", gate.oos_engine_version);
        addCell(gateGrid, "Protocol", gate.oos_p2_protocol);
        addCell(gateGrid, "Evidence schema", gate.evidence_schema_version);
        addCell(gateGrid, "Available", gate.available ? "YES" : "UNAVAILABLE");
        gateSection.appendChild(gateGrid);
        if (gate.strategies && gate.strategies.length) {
            addList(gateSection, ["Strategies: " + gate.strategies.join(", ")]);
        }
        var carry = data.carry_snapshots || [];
        var carrySection = addSection("Carry Snapshots (recent)");
        if (carry.length) {
            var carryRows = [];
            for (var c = 0; c < carry.length; c += 1) {
                var snap = carry[c] || {};
                carryRows.push((snap.pair || "UNAVAILABLE") + " · net APR " + (snap.net_apr_pct === undefined || snap.net_apr_pct === null ? "UNAVAILABLE" : snap.net_apr_pct) + "% · " + (snap.is_actionable ? "ACTIONABLE" : "RESEARCH") + " · " + (snap.timestamp || "UNAVAILABLE"));
            }
            addList(carrySection, carryRows);
        } else {
            carrySection.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
        }
        var arb = data.arb_scans || {};
        var arbSection = addSection("Arbitrage scans");
        var arbGrid = createEl("div", "spa-grid");
        addCell(arbGrid, "Total scans", arb.total);
        addCell(arbGrid, "Latest", arb.latest_created_at || "UNAVAILABLE");
        addCell(arbGrid, "Latest quotes", arb.latest_quotes_count);
        arbSection.appendChild(arbGrid);
    }

    function renderPositionSummary(title, summary) {
        var section = addSection(title);
        var payload = summary || {};
        var grid = createEl("div", "spa-grid");
        addCell(grid, "Count", payload.count);
        section.appendChild(grid);
        var rows = payload.rows || [];
        if (!rows.length) {
            section.appendChild(badge("NOT_APPLICABLE", "ds-badge-muted"));
            return;
        }
        for (var i = 0; i < rows.length; i += 1) {
            var row = rows[i] || {};
            var item = createEl("div", "spa-item");
            item.appendChild(createEl("div", "", (row.symbol || "UNAVAILABLE") + " · " + (row.side || "UNAVAILABLE") + " · " + (row.mode || "UNAVAILABLE") + " · " + (row.status || "UNAVAILABLE")));
            item.appendChild(createEl("div", "", "entry=" + (row.entry_price === undefined || row.entry_price === null ? "UNAVAILABLE" : row.entry_price) + " · stop=" + (row.stop_loss === undefined || row.stop_loss === null ? "UNAVAILABLE" : row.stop_loss) + " · size=" + (row.size === undefined || row.size === null ? "UNAVAILABLE" : row.size)));
            item.appendChild(createEl("div", "", "fees=$" + (row.fees_usd === undefined || row.fees_usd === null ? "UNAVAILABLE" : row.fees_usd) + " · fees=" + (row.fees_pct === undefined || row.fees_pct === null ? "UNAVAILABLE" : row.fees_pct + "%")));
            section.appendChild(item);
        }
    }

    function renderPortfolioExtras(data) {
        var portfolios = data.portfolios || [];
        var section = addSection("Портфели");
        if (portfolios.length) {
            for (var i = 0; i < portfolios.length; i += 1) {
                var item = portfolios[i] || {};
                var row = createEl("div", "spa-item");
                row.appendChild(createEl("div", "", (item.name || "UNAVAILABLE") + " · " + (item.status || "UNAVAILABLE")));
                row.appendChild(createEl("div", "", "members=" + (item.membership_count === undefined || item.membership_count === null ? "UNAVAILABLE" : item.membership_count) + " · min=" + (item.min_strategies === undefined || item.min_strategies === null ? "UNAVAILABLE" : item.min_strategies) + " · allocated=" + (item.total_allocated_pct === undefined || item.total_allocated_pct === null ? "UNAVAILABLE" : item.total_allocated_pct + "%")));
                section.appendChild(row);
            }
        } else {
            section.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
        }
        renderPositionSummary("Открытые позиции", data.open_positions_summary);
        renderPositionSummary("Закрытые позиции", data.closed_positions_summary);
        var policy = data.risk_policy || {};
        var policySection = addSection("Risk Policy (read-only)");
        var grid = createEl("div", "spa-grid");
        addCell(grid, "Available", policy.available ? "YES" : "UNAVAILABLE");
        addCell(grid, "Max risk/trade", policy.max_risk_per_trade_pct);
        addCell(grid, "Max position", policy.max_position_pct);
        addCell(grid, "Max leverage", policy.max_leverage);
        addCell(grid, "Max open positions", policy.max_open_positions);
        policySection.appendChild(grid);
    }

    function renderSystemExtras(data) {
        var knowledge = data.knowledge_summary || {};
        var knowledgeSection = addSection("Knowledge");
        var knowledgeGrid = createEl("div", "spa-grid");
        addCell(knowledgeGrid, "Chunks", knowledge.chunks_total);
        addCell(knowledgeGrid, "Sync jobs", knowledge.jobs_total);
        addCell(knowledgeGrid, "Running jobs", knowledge.jobs_running);
        addCell(knowledgeGrid, "Latest job", knowledge.latest_job ? (knowledge.latest_job.kind || "UNAVAILABLE") : "UNAVAILABLE");
        addCell(knowledgeGrid, "Latest status", knowledge.latest_job ? (knowledge.latest_job.status || "UNAVAILABLE") : "UNAVAILABLE");
        knowledgeSection.appendChild(knowledgeGrid);
        var profiles = data.profiles_summary || {};
        var profilesSection = addSection("Research Profiles");
        var profilesGrid = createEl("div", "spa-grid");
        addCell(profilesGrid, "Total", profiles.total);
        addCell(profilesGrid, "Active", profiles.active);
        profilesSection.appendChild(profilesGrid);
        var settings = data.settings_summary || data.settings || {};
        var settingsSection = addSection("Settings (non-secret)");
        var settingsGrid = createEl("div", "spa-grid");
        addCell(settingsGrid, "Strategy mode", settings.strategy_mode);
        addCell(settingsGrid, "Execution mode", settings.execution_mode);
        addCell(settingsGrid, "Allow live trading", settings.allow_live_trading ? "YES" : "NO");
        addCell(settingsGrid, "Require research approval", settings.require_research_approval ? "YES" : "NO");
        settingsSection.appendChild(settingsGrid);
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

        var activeMode = data.mode || currentMode;
        if (activeMode === "research") renderResearchExtras(data);
        else if (activeMode === "portfolio") renderPortfolioExtras(data);
        else if (activeMode === "system") renderSystemExtras(data);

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
        if (elements.deskTools) elements.deskTools.hidden = !isDesk;
        if (elements.agentPanel) elements.agentPanel.hidden = !isDesk;
        if (elements.eventsPanel) elements.eventsPanel.hidden = !isDesk;
        if (elements.riskCalcPanel) elements.riskCalcPanel.hidden = !isDesk;
        if (elements.morningBriefBox) elements.morningBriefBox.hidden = currentMode !== "market";
        if (elements.recipePanel) elements.recipePanel.hidden = currentMode !== "research";
        if (elements.chartContainer) {
            if (isDesk) elements.chartContainer.hidden = false;
            else elements.chartContainer.hidden = true;
        }
        updateReplayStatus();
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
        levelLines = {};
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
            loadedBars = [];
            updateReplayStatus();
            showChartPlaceholder("График: UNAVAILABLE (библиотека графиков не загружена)");
            return;
        }
        if (!candles.length) {
            loadedBars = [];
            updateReplayStatus();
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
            loadedBars = [];
            updateReplayStatus();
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
            var changed = loadedBarsSymbol !== currentSymbol || loadedBarsTimeframe !== currentTimeframe;
            var mergedBars = mergeChartBars(changed ? [] : loadedBars, rows, currentTimeframe);
            loadedBars = mergedBars.length ? mergedBars : rows;
            loadedBarsSymbol = currentSymbol;
            loadedBarsTimeframe = currentTimeframe;
            if (changed) {
                replayActive = false;
                replayIndex = 0;
            }
            if (replayIndex > loadedBars.length) replayIndex = loadedBars.length;
            applyReplayData();
            drawKeptLevels();
            subscribeRangePick();
            if (chartHandle.timeScale && typeof chartHandle.timeScale === "function") {
                chartHandle.timeScale().fitContent();
            }
        } catch (exc) {
            disposeChart();
            showChartPlaceholder("График: UNAVAILABLE (не удалось отрисовать бары)");
        }
    }

    function updateReplayStatus() {
        if (!elements.replayStatus) return;
        if (!replayActive) {
            elements.replayStatus.textContent = "REPLAY OFF (NO LOOK-AHEAD)";
            elements.replayStatus.className = "ds-badge ds-badge-muted";
        } else {
            elements.replayStatus.textContent = "REPLAY MODE (NO LOOK-AHEAD) " + replayIndex + "/" + loadedBars.length;
            elements.replayStatus.className = "ds-badge ds-badge-warn";
        }
    }

    function replaySlice() {
        if (!replayActive) return loadedBars.slice();
        var end = Math.max(0, Math.min(replayIndex, loadedBars.length));
        return loadedBars.slice(0, end);
    }

    function applyReplayData() {
        if (!chartSeries) return;
        try {
            chartSeries.setData(replaySlice());
        } catch (exc) {
            return;
        }
        updateReplayStatus();
    }

    function toggleReplay() {
        if (!loadedBars.length) {
            showStale("Replay недоступен: нет загруженных закрытых баров.");
            updateReplayStatus();
            return;
        }
        replayActive = !replayActive;
        if (replayActive) {
            replayIndex = Math.max(1, loadedBars.length - 1);
        } else {
            replayIndex = loadedBars.length;
        }
        applyReplayData();
    }

    function replayStep(delta) {
        if (!replayActive || !loadedBars.length) return;
        replayIndex = Math.max(0, Math.min(loadedBars.length, replayIndex + delta));
        applyReplayData();
    }

    function resetReplay() {
        replayActive = false;
        replayIndex = 0;
        applyReplayData();
    }

    function levelKey(symbol, timeframe) {
        return String(symbol || "none") + "|" + String(timeframe || "none");
    }

    function keptForCurrent() {
        var key = levelKey(currentSymbol, currentTimeframe);
        if (!keptLevels[key]) keptLevels[key] = [];
        return keptLevels[key];
    }

    function removeLevelLine(level) {
        var lineKey = levelKey(level.symbol, level.timeframe) + "|" + level.id;
        var line = levelLines[lineKey];
        if (line && chartSeries && typeof chartSeries.removePriceLine === "function") {
            try {
                chartSeries.removePriceLine(line);
            } catch (exc) {
                line = null;
            }
        }
        delete levelLines[lineKey];
    }

    function drawLevelLine(level) {
        if (!chartSeries || typeof chartSeries.createPriceLine !== "function") return;
        if (level.price === undefined || level.price === null || !isFinite(level.price)) return;
        var lineKey = levelKey(level.symbol, level.timeframe) + "|" + level.id;
        if (levelLines[lineKey]) return;
        try {
            levelLines[lineKey] = chartSeries.createPriceLine({
                price: Number(level.price),
                color: level.kind === "support" ? "#16a34a" : (level.kind === "resistance" ? "#dc2626" : "#2563eb"),
                lineWidth: 1,
                lineStyle: 2,
                axisLabelVisible: true,
                title: level.label || level.kind
            });
        } catch (exc) {
            levelLines[lineKey] = null;
        }
    }

    function drawKeptLevels() {
        var kept = keptForCurrent();
        for (var i = 0; i < kept.length; i += 1) drawLevelLine(kept[i]);
    }

    function renderKeptLevels() {
        var box = elements.savedLevelsList;
        if (!box) return;
        clearNode(box);
        var kept = keptForCurrent();
        if (!kept.length) {
            box.appendChild(badge("NOT_APPLICABLE", "ds-badge-muted"));
            return;
        }
        for (var i = 0; i < kept.length; i += 1) {
            (function (level) {
                var item = createEl("div", "spa-item");
                item.appendChild(createEl("div", "", (level.label || level.kind) + " · " + level.price));
                item.appendChild(createEl("div", "", (level.symbol || "") + " · " + (level.timeframe || "")));
                var actions = createEl("div", "spa-item-actions");
                var removeBtn = createEl("button", "spa-mini-btn", "Убрать");
                removeBtn.type = "button";
                removeBtn.addEventListener("click", function () {
                    var list = keptForCurrent();
                    var index = list.indexOf(level);
                    if (index !== -1) list.splice(index, 1);
                    removeLevelLine(level);
                    renderKeptLevels();
                });
                actions.appendChild(removeBtn);
                item.appendChild(actions);
                box.appendChild(item);
            })(kept[i]);
        }
    }

    function keepLevel(level) {
        var list = keptForCurrent();
        var exists = false;
        for (var i = 0; i < list.length; i += 1) {
            if (list[i].id === level.id) exists = true;
        }
        if (!exists) list.push(level);
        drawLevelLine(level);
        renderKeptLevels();
    }

    function renderAgentProposals(data) {
        var box = elements.proposalsList;
        if (!box) return;
        clearNode(box);
        proposalLevels = data && data.proposed_levels ? data.proposed_levels.slice() : [];
        if (!proposalLevels.length) {
            box.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
            return;
        }
        for (var i = 0; i < proposalLevels.length; i += 1) {
            (function (level) {
                var item = createEl("div", "spa-item");
                item.appendChild(createEl("div", "", (level.label || level.kind) + " · " + level.price));
                item.appendChild(createEl("div", "", (level.kind || "") + " · " + (level.symbol || "") + " · " + (level.timeframe || "")));
                var actions = createEl("div", "spa-item-actions");
                var keepBtn = createEl("button", "spa-mini-btn", "Оставить");
                keepBtn.type = "button";
                keepBtn.addEventListener("click", function () {
                    keepLevel(level);
                    item.parentNode && item.parentNode.removeChild(item);
                });
                var dismissBtn = createEl("button", "spa-mini-btn", "Убрать");
                dismissBtn.type = "button";
                dismissBtn.addEventListener("click", function () {
                    removeLevelLine(level);
                    item.parentNode && item.parentNode.removeChild(item);
                });
                actions.appendChild(keepBtn);
                actions.appendChild(dismissBtn);
                item.appendChild(actions);
                box.appendChild(item);
            })(proposalLevels[i]);
        }
    }

    function renderAgentResult(data) {
        var box = elements.agentResultBox;
        if (!box) return;
        clearNode(box);
        if (!data) {
            box.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
            return;
        }
        var grid = createEl("div", "spa-grid");
        addCell(grid, "Bars", data.bars_count);
        addCell(grid, "Range high", data.range_high);
        addCell(grid, "Range low", data.range_low);
        addCell(grid, "Return %", data.range_return_pct);
        addCell(grid, "Regime", data.regime_state || "UNKNOWN");
        addCell(grid, "Risk", data.risk_level || "UNKNOWN");
        addCell(grid, "UNKNOWN != SAFE", data.unknown_is_not_safe === false ? "NO" : "YES");
        box.appendChild(grid);
        box.appendChild(createEl("div", "", data.summary_text || "UNAVAILABLE"));
    }

    function askAgent() {
        if (!config.deskAgentContextUrl) {
            renderAgentResult(null);
            return;
        }
        if (!currentSymbol) {
            renderAgentResult({ bars_count: 0, summary_text: "UNAVAILABLE: выберите инструмент." });
            renderAgentProposals(null);
            return;
        }
        var reqSymbol = currentSymbol;
        var reqTimeframe = currentTimeframe;
        var reqToken = ++currentAgentToken;
        if (agentController) {
            try { agentController.abort(); } catch (exc) { agentController = null; }
        }
        agentController = new AbortController();
        var url = withQuery(config.deskAgentContextUrl, {
            symbol: reqSymbol,
            timeframe: reqTimeframe,
            from_ts: elements.agentFrom ? elements.agentFrom.value : "",
            to_ts: elements.agentTo ? elements.agentTo.value : "",
            account_id: currentAccountId
        });
        requestJson(url, agentController.signal).then(function (result) {
            // Mandatory stale-drop: token, symbol and timeframe must all match.
            if (reqToken !== currentAgentToken || reqSymbol !== currentSymbol || reqTimeframe !== currentTimeframe) return;
            if (!result || !result.ok || !result.payload || result.payload.ok === false) {
                var message = result && result.payload && result.payload.data && result.payload.data.error ? result.payload.data.error : "UNAVAILABLE: агент недоступен.";
                renderAgentResult({ bars_count: 0, summary_text: message });
                renderAgentProposals(null);
                return;
            }
            var data = result.payload.data || {};
            renderAgentResult(data);
            renderAgentProposals(data);
        }).catch(function (err) {
            if (reqToken !== currentAgentToken || reqSymbol !== currentSymbol || reqTimeframe !== currentTimeframe) return;
            if (err && err.name === "AbortError") return;
            renderAgentResult({ bars_count: 0, summary_text: "UNAVAILABLE: " + (err && err.message ? err.message : "ошибка агента") });
            renderAgentProposals(null);
        });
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

    function setRangeBadge(from, to) {
        if (!elements.chartRangeBadge) return;
        if (from === undefined || from === null || to === undefined || to === null) {
            elements.chartRangeBadge.hidden = true;
            elements.chartRangeBadge.textContent = "RANGE: UNAVAILABLE";
            elements.chartRangeBadge.className = "ds-badge ds-badge-muted";
            return;
        }
        elements.chartRangeBadge.hidden = false;
        elements.chartRangeBadge.textContent = "RANGE: " + from + " — " + to;
        elements.chartRangeBadge.className = "ds-badge ds-badge-long";
    }

    function toggleRangePick() {
        if (!chartHandle || typeof chartHandle.subscribeClick !== "function") {
            showStale("Выделение диапазона недоступно: график не поддерживает клики.");
            return;
        }
        rangePickActive = !rangePickActive;
        rangePickTimes = [];
        if (elements.chartRangePickBtn) {
            elements.chartRangePickBtn.className = "spa-mini-btn" + (rangePickActive ? " active" : "");
        }
        if (rangePickActive) {
            showStale("Режим выделения: кликните 2 бара на графике.");
        } else {
            showStale(null);
        }
    }

    function subscribeRangePick() {
        if (!chartHandle || typeof chartHandle.subscribeClick !== "function") return;
        chartHandle.subscribeClick(function (param) {
            if (!rangePickActive) return;
            var time = param && param.time !== undefined && param.time !== null ? Number(param.time) : null;
            if (time === null) return;
            rangePickTimes.push(time);
            if (rangePickTimes.length < 2) return;
            var sorted = rangePickTimes.slice().sort(function (a, b) { return a - b; });
            var fromTs = sorted[0];
            var toTs = sorted[sorted.length - 1];
            if (elements.agentFrom) elements.agentFrom.value = String(fromTs);
            if (elements.agentTo) elements.agentTo.value = String(toTs);
            setRangeBadge(fromTs, toTs);
            rangePickActive = false;
            rangePickTimes = [];
            if (elements.chartRangePickBtn) elements.chartRangePickBtn.className = "spa-mini-btn";
            showStale(null);
            loadDeskEvents(fromTs, toTs);
        });
    }

    function eventEpoch(event) {
        if (!event || !event.timestamp) return null;
        var parsed = Date.parse(event.timestamp);
        if (!isFinite(parsed)) return null;
        return Math.floor(parsed / 1000);
    }

    function nearestBarTime(epoch) {
        if (!loadedBars.length || epoch === null) return null;
        for (var i = 0; i < loadedBars.length; i += 1) {
            if (Number(loadedBars[i].time) >= epoch) return Number(loadedBars[i].time);
        }
        return null;
    }

    function renderDeskEvents(payload, token) {
        var box = elements.eventsList;
        if (!box) return;
        clearNode(box);
        var data = payload && payload.data ? payload.data : null;
        var events = data && data.events ? data.events : [];
        if (!data || data.events_available === false) {
            box.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
            return;
        }
        if (!events.length) {
            box.appendChild(badge("NO_SIGNAL", "ds-badge-muted"));
            return;
        }
        for (var i = 0; i < events.length; i += 1) {
            var event = events[i] || {};
            var item = createEl("div", "spa-item");
            item.appendChild(createEl("div", "", (event.timestamp || "UNAVAILABLE") + " · " + (event.source_type || "UNAVAILABLE")));
            item.appendChild(createEl("div", "", event.title || "UNAVAILABLE"));
            box.appendChild(item);
        }
        if (token !== requestToken) return;
        if (chartSeries && typeof chartSeries.setMarkers === "function") {
            var markers = [];
            for (var m = 0; m < events.length; m += 1) {
                var epoch = eventEpoch(events[m]);
                var time = nearestBarTime(epoch);
                if (time === null) continue;
                markers.push({
                    time: time,
                    position: "aboveBar",
                    color: "#2563eb",
                    shape: "circle",
                    text: String(events[m].title || "").slice(0, 40)
                });
            }
            try {
                chartSeries.setMarkers(markers);
            } catch (exc) {
                markers = [];
            }
        }
    }

    function loadDeskEvents(fromTs, toTs) {
        if (!config.deskEventsUrl || !currentSymbol) {
            renderDeskEvents(null, requestToken);
            return Promise.resolve();
        }
        var reqSymbol = currentSymbol;
        var reqToken = ++currentEventsToken;
        var token = requestToken;
        if (eventsController) {
            try { eventsController.abort(); } catch (exc) { eventsController = null; }
        }
        eventsController = new AbortController();
        var url = withQuery(config.deskEventsUrl, {
            symbol: reqSymbol,
            from_ts: fromTs,
            to_ts: toTs,
            limit: 20,
            account_id: currentAccountId
        });
        return requestJson(url, eventsController.signal).then(function (result) {
            if (reqToken !== currentEventsToken || reqSymbol !== currentSymbol || token !== requestToken) return;
            if (!result || !result.ok || !result.payload || result.payload.ok === false) {
                renderDeskEvents(null, token);
                return;
            }
            renderDeskEvents(result.payload, token);
        }).catch(function (err) {
            if (reqToken !== currentEventsToken || reqSymbol !== currentSymbol) return;
            if (err && err.name === "AbortError") return;
            renderDeskEvents(null, token);
        });
    }

    function renderRiskCalc(data) {
        var box = elements.riskCalcResult;
        if (!box) return;
        clearNode(box);
        if (!data) {
            box.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
            return;
        }
        if (data.valid === false) {
            box.appendChild(badge(String(data.reason || "INVALID"), "ds-badge-warn"));
            box.appendChild(createEl("div", "", "Расчёт недоступен. Позиция не рассчитана."));
            return;
        }
        var grid = createEl("div", "spa-grid");
        addCell(grid, "Notional USD", data.position_notional_usd);
        addCell(grid, "Quantity", data.position_qty);
        addCell(grid, "Risk USD", data.risk_usd);
        addCell(grid, "Stop distance %", data.stop_distance_pct);
        addCell(grid, "R:R", data.rr_ratio === undefined || data.rr_ratio === null ? "NOT_APPLICABLE" : data.rr_ratio);
        addCell(grid, "Fees $", data.fees_usd === undefined || data.fees_usd === null ? "UNAVAILABLE" : "$" + data.fees_usd);
        addCell(grid, "Fees %", data.fees_pct === undefined || data.fees_pct === null ? "UNAVAILABLE" : data.fees_pct + "%");
        addCell(grid, "Entry locked", data.entry_locked_for_open_positions ? "YES" : "NO");
        box.appendChild(grid);
    }

    function runRiskCalc() {
        if (!config.deskRiskCalcUrl) {
            renderRiskCalc(null);
            return;
        }
        if (!currentSymbol) {
            renderRiskCalc({ valid: false, reason: "UNAVAILABLE_SYMBOL" });
            return;
        }
        var reqSymbol = currentSymbol;
        var reqToken = ++currentRiskToken;
        if (riskController) {
            try { riskController.abort(); } catch (exc) { riskController = null; }
        }
        riskController = new AbortController();
        var url = withQuery(config.deskRiskCalcUrl, {
            symbol: reqSymbol,
            side: elements.riskSide ? elements.riskSide.value : "LONG",
            entry_price: elements.riskEntry ? elements.riskEntry.value : "",
            stop_loss: elements.riskStop ? elements.riskStop.value : "",
            take_profit: elements.riskTp ? elements.riskTp.value : "",
            risk_pct: elements.riskPct ? elements.riskPct.value : "",
            account_id: currentAccountId
        });
        requestJson(url, riskController.signal).then(function (result) {
            if (reqToken !== currentRiskToken || reqSymbol !== currentSymbol) return;
            if (!result || !result.ok || !result.payload || result.payload.ok === false) {
                renderRiskCalc(null);
                return;
            }
            renderRiskCalc(result.payload.data || null);
        }).catch(function (err) {
            if (reqToken !== currentRiskToken || reqSymbol !== currentSymbol) return;
            if (err && err.name === "AbortError") return;
            renderRiskCalc(null);
        });
    }

    function renderMorningBrief(payload, token) {
        var box = elements.morningBriefContent;
        if (!box) return;
        if (token !== requestToken) return;
        clearNode(box);
        if (!payload || payload.ok === false || !payload.data) {
            box.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
            return;
        }
        var data = payload.data;
        var meta = payload.meta || {};
        var age = meta.age_seconds !== undefined && meta.age_seconds !== null ? meta.age_seconds : data.age_seconds;
        var grid = createEl("div", "spa-grid");
        addCell(grid, "System", meta.system_state || "UNAVAILABLE");
        addCell(grid, "Data state", meta.data_state || "UNAVAILABLE");
        addCell(grid, "Age seconds", age === undefined || age === null ? "UNAVAILABLE" : age);
        addCell(grid, "Age status", age !== undefined && age !== null && Number(age) > 60 ? "STALE" : "CURRENT");
        addCell(grid, "Symbol", data.symbol || "NOT_APPLICABLE");
        addCell(grid, "Regime", data.regime && data.regime.state ? data.regime.state : "UNAVAILABLE");
        addCell(grid, "Risk", data.asset_risk && data.asset_risk.risk_level ? data.asset_risk.risk_level : "UNAVAILABLE");
        addCell(grid, "UNKNOWN != SAFE", data.unknown_is_not_safe === false ? "NO" : "YES");
        box.appendChild(grid);
        var opportunities = data.top_opportunities || [];
        if (opportunities.length) {
            var rows = [];
            for (var i = 0; i < opportunities.length; i += 1) {
                var row = opportunities[i] || {};
                rows.push((row.symbol || "UNAVAILABLE") + " · score=" + (row.opportunity_score === undefined || row.opportunity_score === null ? "UNAVAILABLE" : row.opportunity_score) + " · " + (row.signal_data_state || "UNAVAILABLE"));
            }
            addList(box, rows);
        } else {
            box.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
        }
    }

    function loadMorningBrief(token, controller) {
        if (!config.miMorningBriefUrl) {
            renderMorningBrief(null, token);
            return Promise.resolve();
        }
        var url = withQuery(config.miMorningBriefUrl, {
            symbol: currentSymbol || "",
            timeframe: currentTimeframe
        });
        return requestJson(url, controller.signal).then(function (result) {
            if (token !== requestToken) return;
            if (!result || !result.ok || !result.payload || result.payload.ok === false) {
                renderMorningBrief(null, token);
                return;
            }
            renderMorningBrief(result.payload, token);
        }).catch(function (err) {
            if (token !== requestToken) return;
            if (err && err.name === "AbortError") return;
            renderMorningBrief(null, token);
        });
    }

    function setPollingStatus(active) {
        if (!elements.pollingStatus) return;
        elements.pollingStatus.textContent = active ? "POLLING ACTIVE" : "PAUSED (HIDDEN)";
        elements.pollingStatus.className = "ds-badge " + (active ? "ds-badge-long" : "ds-badge-muted");
    }

    function handleVisibilityChange() {
        if (document.hidden) {
            setPollingStatus(false);
            return;
        }
        setPollingStatus(true);
        loadMode(currentMode);
    }

    function startPolling() {
        if (pollTimer !== null) return;
        setPollingStatus(!document.hidden);
        pollTimer = window.setInterval(function () {
            if (document.hidden) {
                setPollingStatus(false);
                return;
            }
            setPollingStatus(true);
            loadMode(currentMode);
        }, 30000);
    }

    function renderRecipePreview(payload, token) {
        if (token !== currentRecipeToken) return;
        var box = elements.recipeResultBox;
        var pre = elements.recipeJsonPreview;
        if (box) clearNode(box);
        if (pre) pre.textContent = "UNAVAILABLE";
        if (!payload || payload.ok === false || !payload.data) {
            if (box) box.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
            return;
        }
        var data = payload.data;
        if (box) {
            box.appendChild(badge(data.valid === true ? "TRUSTED" : "UNAVAILABLE", data.valid === true ? "ds-badge-long" : "ds-badge-warn"));
            box.appendChild(badge("research_gate_passed: false", "ds-badge-muted"));
            box.appendChild(badge("code_self_modification_allowed: false", "ds-badge-muted"));
            if (data.valid === false) {
                box.appendChild(createEl("div", "", String(data.reason || "UNSUPPORTED_OR_AMBIGUOUS_RECIPE")));
            } else {
                var grid = createEl("div", "spa-grid");
                addCell(grid, "Side", data.side || "UNAVAILABLE");
                addCell(grid, "Timeframe", data.timeframe || "UNAVAILABLE");
                addCell(grid, "Entry rules", (data.entry_rules || []).length);
                addCell(grid, "Indicators", (data.indicators || []).length);
                addCell(grid, "Stop loss %", data.risk_params && data.risk_params.stop_loss_pct !== null && data.risk_params.stop_loss_pct !== undefined ? data.risk_params.stop_loss_pct : "NOT_APPLICABLE");
                addCell(grid, "Take profit %", data.risk_params && data.risk_params.take_profit_pct !== null && data.risk_params.take_profit_pct !== undefined ? data.risk_params.take_profit_pct : "NOT_APPLICABLE");
                box.appendChild(grid);
            }
        }
        if (pre) {
            pre.textContent = data.valid === true && data.recipe
                ? JSON.stringify(data.recipe, null, 2)
                : "UNAVAILABLE";
        }
    }

    function requestRecipePreview() {
        if (!config.researchRecipePreviewUrl) {
            renderRecipePreview(null, currentRecipeToken);
            return;
        }
        var text = elements.recipeText ? elements.recipeText.value : "";
        var timeframe = elements.recipeTimeframe ? elements.recipeTimeframe.value : "1h";
        var reqToken = ++currentRecipeToken;
        if (recipeController) {
            try { recipeController.abort(); } catch (exc) { recipeController = null; }
        }
        recipeController = new AbortController();
        var url = withQuery(config.researchRecipePreviewUrl, {
            text: text,
            timeframe: timeframe
        });
        requestJson(url, recipeController.signal).then(function (result) {
            if (reqToken !== currentRecipeToken) return;
            if (!result || !result.ok || !result.payload || result.payload.ok === false) {
                renderRecipePreview(null, reqToken);
                return;
            }
            renderRecipePreview(result.payload, reqToken);
        }).catch(function (err) {
            if (reqToken !== currentRecipeToken) return;
            if (err && err.name === "AbortError") return;
            renderRecipePreview(null, reqToken);
        });
    }

    function renderLearningResult(data, token) {
        if (token !== currentLearningToken || currentMode !== "research") return;
        var box = document.getElementById("spaLearningResult");
        if (!box) return;
        clearNode(box);
        if (!data) {
            box.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
            return;
        }
        var decay = data.decay_killer || {};
        var decaySection = createEl("div", "spa-item");
        decaySection.appendChild(createEl("div", "", "Decay Killer"));
        var decayGrid = createEl("div", "spa-grid");
        addCell(decayGrid, "Status", decay.status || "UNAVAILABLE");
        addCell(decayGrid, "Reaction", decay.reaction_level || "UNAVAILABLE");
        addCell(decayGrid, "Sample", decay.sample_size);
        addCell(decayGrid, "T-stat", decay.t_stat);
        addCell(decayGrid, "Mean PnL $", decay.mean_pnl);
        addCell(decayGrid, "Std PnL $", decay.std_pnl);
        addCell(decayGrid, "Winrate %", decay.winrate_pct);
        addCell(decayGrid, "Profit factor", decay.profit_factor);
        addCell(decayGrid, "Auto disabled", decay.auto_disabled ? "YES" : "false");
        addCell(decayGrid, "Code self-mod", decay.code_self_modification_allowed ? "YES" : "false");
        decaySection.appendChild(decayGrid);
        box.appendChild(decaySection);

        var ledger = data.hypothesis_ledger || {};
        var ledgerSection = createEl("div", "spa-item");
        ledgerSection.appendChild(createEl("div", "", "Hypothesis Ledger"));
        var ledgerGrid = createEl("div", "spa-grid");
        addCell(ledgerGrid, "Versions total", ledger.versions && ledger.versions.total);
        addCell(ledgerGrid, "Active", ledger.versions && ledger.versions.active);
        addCell(ledgerGrid, "Passed", ledger.versions && ledger.versions.passed);
        addCell(ledgerGrid, "Draft", ledger.versions && ledger.versions.draft);
        addCell(ledgerGrid, "Rejected/archived", ledger.versions && ledger.versions.rejected_or_archived);
        addCell(ledgerGrid, "WF jobs", ledger.lab_jobs && ledger.lab_jobs.total);
        addCell(ledgerGrid, "WF failed", ledger.lab_jobs && ledger.lab_jobs.failed);
        ledgerSection.appendChild(ledgerGrid);
        var recent = ledger.recent_hypotheses || [];
        if (recent.length) {
            var recentRows = [];
            for (var i = 0; i < recent.length; i += 1) {
                var row = recent[i] || {};
                recentRows.push((row.id || "UNAVAILABLE") + " · " + (row.status || "UNAVAILABLE") + " · gate=" + (row.research_gate_passed === true ? "PASSED" : "FAILED") + " · " + (row.error_text ? String(row.error_text).slice(0, 80) : "NO_ERROR"));
            }
            addList(ledgerSection, recentRows);
        } else {
            ledgerSection.appendChild(badge("NO_SIGNAL", "ds-badge-muted"));
        }
        box.appendChild(ledgerSection);

        var errorMemory = data.error_memory || {};
        var errorSection = createEl("div", "spa-item");
        errorSection.appendChild(createEl("div", "", "Error Memory"));
        var topReasons = errorMemory.top_reasons || [];
        if (topReasons.length) {
            addList(errorSection, topReasons.map(function (item) {
                return (item.count || 0) + "x " + (item.reason || "UNAVAILABLE") + " [" + ((item.sources || []).join(",") || "UNAVAILABLE") + "]";
            }));
        } else {
            errorSection.appendChild(badge("NO_SIGNAL", "ds-badge-muted"));
        }
        box.appendChild(errorSection);

        var comparison = data.version_comparison || {};
        var comparisonSection = createEl("div", "spa-item");
        comparisonSection.appendChild(createEl("div", "", "Version Comparison"));
        var compRows = comparison.rows || [];
        if (compRows.length) {
            addList(comparisonSection, compRows.map(function (item) {
                var active = item.active ? ("v" + item.active.version_number + " " + item.active.status) : "UNAVAILABLE";
                var candidate = item.candidate ? ("v" + item.candidate.version_number + " " + item.candidate.status) : "UNAVAILABLE";
                return (item.strategy_key || "UNAVAILABLE") + ": active " + active + " vs candidate " + candidate + " · delta_dsr=" + (item.delta_dsr === undefined || item.delta_dsr === null ? "UNAVAILABLE" : item.delta_dsr);
            }));
        } else {
            comparisonSection.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
        }
        box.appendChild(comparisonSection);
    }

    function loadLearningData() {
        var url = config.researchLearningUrl || "/api/spa/research/learning/";
        var reqToken = ++currentLearningToken;
        var reqMode = currentMode;
        var modeToken = requestToken;
        if (learningController) {
            try { learningController.abort(); } catch (exc) { learningController = null; }
        }
        learningController = new AbortController();
        return requestJson(url, learningController.signal).then(function (result) {
            if (reqToken !== currentLearningToken || reqMode !== currentMode || modeToken !== requestToken) return;
            if (!result || !result.ok || !result.payload || result.payload.ok === false) {
                renderLearningResult(null, reqToken);
                return;
            }
            renderLearningResult(result.payload.data || null, reqToken);
        }).catch(function (err) {
            if (reqToken !== currentLearningToken || reqMode !== currentMode || modeToken !== requestToken) return;
            if (err && err.name === "AbortError") return;
            renderLearningResult(null, reqToken);
        });
    }

    function renderLearningPanel() {
        if (!elements.content || currentMode !== "research") return;
        var existing = document.getElementById("spaLearningPanel");
        if (existing && existing.parentNode === elements.content) clearNode(existing);
        var panel = existing || createEl("section", "spa-section");
        panel.id = "spaLearningPanel";
        panel.appendChild(createEl("h2", "", "Recursive Learning Ledger (config evolution only)"));
        var output = createEl("div", "spa-item");
        output.id = "spaLearningResult";
        output.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
        panel.appendChild(output);
        if (!existing) elements.content.appendChild(panel);
        loadLearningData();
    }

    function labMetricBadge(label, value) {
        if (value === undefined || value === null) {
            return badge(label + ": UNAVAILABLE", "ds-badge-warn");
        }
        return badge(label + ": " + value, "ds-badge-muted");
    }

    function renderLabInspectorPanel(payload, token) {
        if (token !== currentLabToken || currentMode !== "research") return;
        if (!elements.content) return;
        var panel = document.getElementById("spaLabInspectorPanel");
        if (!panel || panel.parentNode !== elements.content) {
            panel = createEl("section", "spa-section");
            panel.id = "spaLabInspectorPanel";
            elements.content.appendChild(panel);
        }
        clearNode(panel);
        panel.appendChild(createEl("h2", "", "LabJob / OOS / DSR / ResearchGate Inspector"));
        var data = payload && payload.data ? payload.data : {};
        var selected = data.selected_job;
        var summary = selected && selected.oos_dsr_summary ? selected.oos_dsr_summary : null;
        if (selected) {
            var detail = createEl("div", "spa-panel");
            detail.appendChild(createEl("h3", "", "LabJob " + (selected.id || "UNAVAILABLE")));
            var detailGrid = createEl("div", "spa-grid");
            addCell(detailGrid, "Kind", selected.kind);
            addCell(detailGrid, "Status", selected.status);
            addCell(detailGrid, "Stage", selected.stage);
            addCell(detailGrid, "Progress %", selected.progress_pct);
            addCell(detailGrid, "OOS Sharpe", summary ? summary.oos_sharpe : null);
            addCell(detailGrid, "OOS Return %", summary ? summary.oos_return_pct : null);
            addCell(detailGrid, "DSR", summary ? summary.dsr : null);
            addCell(detailGrid, "PBO", summary ? summary.pbo : null);
            addCell(detailGrid, "Folds", summary ? summary.folds_count : null);
            addCell(detailGrid, "ResearchGate", summary && summary.research_gate_passed === true ? "PASSED" : "NOT_PASSED");
            addCell(detailGrid, "Evidence schema", summary ? summary.evidence_schema_version : null);
            detail.appendChild(detailGrid);
            var badges = createEl("div", "spa-desk-tools");
            badges.appendChild(labMetricBadge("OOS", summary ? summary.oos_sharpe : null));
            badges.appendChild(labMetricBadge("DSR", summary ? summary.dsr : null));
            badges.appendChild(badge("ResearchGate: " + (summary && summary.research_gate_passed === true ? "PASSED" : "FAILED"), "ds-badge-warn"));
            detail.appendChild(badges);
            if (summary && Array.isArray(summary.gate_reasons) && summary.gate_reasons.length) {
                addList(detail, ["Gate reasons: " + summary.gate_reasons.join(", ")]);
            }
            if (selected.error_text) {
                addList(detail, ["Error: " + selected.error_text]);
            }
            panel.appendChild(detail);
        }
        var jobsSection = createEl("div", "spa-panel");
        jobsSection.appendChild(createEl("h3", "", "LabJob (нажмите для деталей)"));
        var jobs = data.jobs || [];
        if (!jobs.length) {
            jobsSection.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
        } else {
            for (var j = 0; j < jobs.length; j += 1) {
                (function (job) {
                    var item = createEl("div", "spa-item");
                    var jobSummary = job.oos_dsr_summary || {};
                    item.appendChild(createEl("div", "", (job.id || "UNAVAILABLE") + " · " + (job.kind || "UNAVAILABLE") + " · " + (job.status || "UNAVAILABLE") + " · " + (job.progress_pct === undefined || job.progress_pct === null ? "UNAVAILABLE" : job.progress_pct + "%")));
                    var statusRow = createEl("div", "spa-desk-tools");
                    statusRow.appendChild(labMetricBadge("OOS", jobSummary.oos_sharpe));
                    statusRow.appendChild(labMetricBadge("DSR", jobSummary.dsr));
                    statusRow.appendChild(badge("ResearchGate: " + (jobSummary.research_gate_passed === true ? "PASSED" : "FAILED"), "ds-badge-warn"));
                    item.appendChild(statusRow);
                    var btn = createEl("button", "spa-mini-btn", "Детали");
                    btn.type = "button";
                    btn.addEventListener("click", function () {
                        loadLabInspector(job.id);
                    });
                    item.appendChild(btn);
                    jobsSection.appendChild(item);
                })(jobs[j]);
            }
        }
        panel.appendChild(jobsSection);
        var versionsSection = createEl("div", "spa-panel");
        versionsSection.appendChild(createEl("h3", "", "StrategyVersion lifecycle"));
        var versions = data.strategy_versions || [];
        if (!versions.length) {
            versionsSection.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
        } else {
            var rows = [];
            for (var v = 0; v < versions.length; v += 1) {
                var ver = versions[v] || {};
                rows.push((ver.strategy_key || "UNAVAILABLE") + " v" + (ver.version_number === undefined || ver.version_number === null ? "UNAVAILABLE" : ver.version_number) + " · " + (ver.status || "UNAVAILABLE") + " · DSR " + (ver.dsr === undefined || ver.dsr === null ? "UNAVAILABLE" : ver.dsr));
            }
            addList(versionsSection, rows);
        }
        panel.appendChild(versionsSection);
    }

    function loadLabInspector(jobId) {
        var url = (config.researchLabInspectorUrl || "/api/spa/research/lab-inspector/");
        var reqToken = ++currentLabToken;
        var reqMode = currentMode;
        var modeToken = requestToken;
        if (labInspectorController) {
            try { labInspectorController.abort(); } catch (exc) { labInspectorController = null; }
        }
        labInspectorController = new AbortController();
        var fullUrl = jobId ? withQuery(url, { job_id: jobId }) : url;
        return requestJson(fullUrl, labInspectorController.signal).then(function (result) {
            if (reqToken !== currentLabToken || reqMode !== currentMode || modeToken !== requestToken) return;
            if (!result || !result.ok || !result.payload || result.payload.ok === false) {
                renderLabInspectorPanel(null, reqToken);
                return;
            }
            renderLabInspectorPanel(result.payload, reqToken);
        }).catch(function (err) {
            if (reqToken !== currentLabToken || reqMode !== currentMode || modeToken !== requestToken) return;
            if (err && err.name === "AbortError") return;
            renderLabInspectorPanel(null, reqToken);
        });
    }

    function renderMonteCarloResult(data, token) {
        if (token !== currentMcToken || currentMode !== "portfolio") return;
        var box = document.getElementById("spaMcResultBox");
        if (!box) return;
        clearNode(box);
        if (!data) {
            box.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
            return;
        }
        if (data.available === false) {
            box.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
            box.appendChild(badge(String(data.reason || "INSUFFICIENT_OBSERVATIONS"), "ds-badge-warn"));
            var sampleGrid = createEl("div", "spa-grid");
            addCell(sampleGrid, "Sample size", data.sample_size);
            addCell(sampleGrid, "Min samples", data.min_samples);
            box.appendChild(sampleGrid);
            return;
        }
        var grid = createEl("div", "spa-grid");
        addCell(grid, "Simulations", data.simulations);
        addCell(grid, "Horizon", data.horizon);
        addCell(grid, "Sample size", data.sample_size);
        addCell(grid, "Return p5 %", data.final_return_p5_pct);
        addCell(grid, "Return p50 %", data.final_return_p50_pct);
        addCell(grid, "Return p95 %", data.final_return_p95_pct);
        addCell(grid, "Max DD p5 %", data.max_drawdown_p5_pct);
        addCell(grid, "Max DD p50 %", data.max_drawdown_p50_pct);
        addCell(grid, "Max DD p95 %", data.max_drawdown_p95_pct);
        addCell(grid, "VaR 95 %", data.var_95_pct);
        addCell(grid, "CVaR 95 %", data.cvar_95_pct);
        addCell(grid, "Ruin probability %", data.ruin_probability_pct);
        addCell(grid, "Source", data.source_kind || "UNAVAILABLE");
        box.appendChild(grid);
    }

    function runMonteCarlo() {
        var url = config.portfolioMonteCarloUrl || "/api/spa/portfolio/monte-carlo/";
        var reqToken = ++currentMcToken;
        var reqMode = currentMode;
        var modeToken = requestToken;
        if (mcController) {
            try { mcController.abort(); } catch (exc) { mcController = null; }
        }
        mcController = new AbortController();
        var simsInput = document.getElementById("spaMcSimsInput");
        var horizonInput = document.getElementById("spaMcHorizonInput");
        var fullUrl = withQuery(url, {
            simulations: simsInput ? simsInput.value : "1000",
            horizon: horizonInput ? horizonInput.value : "100"
        });
        requestJson(fullUrl, mcController.signal).then(function (result) {
            if (reqToken !== currentMcToken || reqMode !== currentMode || modeToken !== requestToken) return;
            if (!result || !result.ok || !result.payload || result.payload.ok === false) {
                renderMonteCarloResult(null, reqToken);
                return;
            }
            renderMonteCarloResult(result.payload.data || null, reqToken);
        }).catch(function (err) {
            if (reqToken !== currentMcToken || reqMode !== currentMode || modeToken !== requestToken) return;
            if (err && err.name === "AbortError") return;
            renderMonteCarloResult(null, reqToken);
        });
    }

    function renderAnalyticsResult(data, token) {
        if (token !== currentAnalyticsToken || currentMode !== "portfolio") return;
        var box = document.getElementById("spaPortfolioAnalyticsResult");
        if (!box) return;
        clearNode(box);
        if (!data) {
            box.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
            return;
        }
        var exposure = data.exposure || {};
        var correlation = data.correlation_matrix || {};
        var postmortem = data.postmortem || {};
        var expSection = createEl("div", "spa-item");
        expSection.appendChild(createEl("div", "", "Exposure"));
        var expGrid = createEl("div", "spa-grid");
        addCell(expGrid, "Open count", exposure.open_count);
        addCell(expGrid, "Gross exposure %", exposure.gross_exposure_pct);
        addCell(expGrid, "Net exposure %", exposure.net_exposure_pct);
        addCell(expGrid, "Unrealized PnL $", exposure.total_unrealized_pnl_usd);
        expSection.appendChild(expGrid);
        box.appendChild(expSection);

        var corrSection = createEl("div", "spa-item");
        corrSection.appendChild(createEl("div", "", "Correlation matrix (admitted 1h)"));
        var symbols = correlation.symbols || [];
        if (!symbols.length) {
            corrSection.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
        } else {
            var matrix = correlation.matrix || {};
            var corrRows = [];
            for (var a = 0; a < symbols.length; a += 1) {
                for (var b = a + 1; b < symbols.length; b += 1) {
                    var symA = symbols[a];
                    var symB = symbols[b];
                    var cell = (matrix[symA] && matrix[symA][symB]) || {};
                    corrRows.push(symA + " / " + symB + ": " + (cell.correlation === undefined || cell.correlation === null ? "UNAVAILABLE" : cell.correlation) + " (" + (cell.status || "UNAVAILABLE") + ", " + (cell.overlap_bars === undefined || cell.overlap_bars === null ? "UNAVAILABLE" : cell.overlap_bars) + " bars)");
                }
            }
            addList(corrSection, corrRows);
        }
        box.appendChild(corrSection);

        var pmSection = createEl("div", "spa-item");
        pmSection.appendChild(createEl("div", "", "PAPER / Closed Trades Postmortem"));
        var pmGrid = createEl("div", "spa-grid");
        addCell(pmGrid, "Closed count", postmortem.closed_count);
        addCell(pmGrid, "Winrate %", postmortem.winrate_pct);
        addCell(pmGrid, "Profit factor", postmortem.profit_factor);
        addCell(pmGrid, "Expectancy $", postmortem.expectancy_usd);
        addCell(pmGrid, "Fees $", postmortem.total_fees_usd);
        addCell(pmGrid, "Avg fees %", postmortem.avg_fees_pct);
        addCell(pmGrid, "Max consec. losses", postmortem.max_consecutive_losses);
        pmSection.appendChild(pmGrid);
        var recent = postmortem.recent_postmortems || [];
        if (recent.length) {
            var pmRows = [];
            for (var i = 0; i < recent.length; i += 1) {
                var row = recent[i] || {};
                pmRows.push((row.symbol || "UNAVAILABLE") + " · " + (row.mode || "UNAVAILABLE") + " · " + (row.outcome || "UNAVAILABLE") + " · pnl=$" + (row.realized_pnl_usd === undefined || row.realized_pnl_usd === null ? "UNAVAILABLE" : row.realized_pnl_usd) + " · fees=$" + (row.fees_usd === undefined || row.fees_usd === null ? "UNAVAILABLE" : row.fees_usd) + " · fees=" + (row.fees_pct === undefined || row.fees_pct === null ? "UNAVAILABLE" : row.fees_pct + "%") + " · hold=" + (row.hold_minutes === undefined || row.hold_minutes === null ? "UNAVAILABLE" : row.hold_minutes + "m"));
            }
            addList(pmSection, pmRows);
        } else {
            pmSection.appendChild(badge("NO_SIGNAL", "ds-badge-muted"));
        }
        box.appendChild(pmSection);
    }

    function loadPortfolioAnalytics() {
        var url = config.portfolioAnalyticsUrl || "/api/spa/portfolio/analytics/";
        var reqToken = ++currentAnalyticsToken;
        var reqMode = currentMode;
        var modeToken = requestToken;
        if (analyticsController) {
            try { analyticsController.abort(); } catch (exc) { analyticsController = null; }
        }
        analyticsController = new AbortController();
        var fullUrl = withQuery(url, { account_id: currentAccountId });
        requestJson(fullUrl, analyticsController.signal).then(function (result) {
            if (reqToken !== currentAnalyticsToken || reqMode !== currentMode || modeToken !== requestToken) return;
            if (!result || !result.ok || !result.payload || result.payload.ok === false) {
                renderAnalyticsResult(null, reqToken);
                return;
            }
            renderAnalyticsResult(result.payload.data || null, reqToken);
        }).catch(function (err) {
            if (reqToken !== currentAnalyticsToken || reqMode !== currentMode || modeToken !== requestToken) return;
            if (err && err.name === "AbortError") return;
            renderAnalyticsResult(null, reqToken);
        });
    }

    function renderPortfolioAnalyticsPanel() {
        if (!elements.content || currentMode !== "portfolio") return;
        var existing = document.getElementById("spaPortfolioAnalyticsPanel");
        if (existing && existing.parentNode === elements.content) clearNode(existing);
        var panel = existing || createEl("section", "spa-section");
        panel.id = "spaPortfolioAnalyticsPanel";
        panel.appendChild(createEl("h2", "", "Exposure / Корреляции / PAPER Postmortem"));
        var output = createEl("div", "spa-item");
        output.id = "spaPortfolioAnalyticsResult";
        output.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
        panel.appendChild(output);
        if (!existing) elements.content.appendChild(panel);
        loadPortfolioAnalytics();
    }

    function renderMonteCarloPanel() {
        if (!elements.content || currentMode !== "portfolio") return;
        var existing = document.getElementById("spaMonteCarloPanel");
        if (existing && existing.parentNode === elements.content) clearNode(existing);
        var panel = existing || createEl("section", "spa-section");
        panel.id = "spaMonteCarloPanel";
        panel.appendChild(createEl("h2", "", "Монте-Карло портфеля (read-only)"));
        var controls = createEl("div", "spa-desk-tools");
        var simsLabel = createEl("label", "", "Симуляции");
        var simsInput = document.createElement("input");
        simsInput.id = "spaMcSimsInput";
        simsInput.type = "text";
        simsInput.className = "ds-input";
        simsInput.value = "1000";
        var horizonLabel = createEl("label", "", "Горизонт");
        var horizonInput = document.createElement("input");
        horizonInput.id = "spaMcHorizonInput";
        horizonInput.type = "text";
        horizonInput.className = "ds-input";
        horizonInput.value = "100";
        var runBtn = createEl("button", "spa-mini-btn", "Запустить Монте-Карло (1000+)");
        runBtn.id = "spaMcRunBtn";
        runBtn.type = "button";
        runBtn.addEventListener("click", runMonteCarlo);
        controls.appendChild(simsLabel);
        controls.appendChild(simsInput);
        controls.appendChild(horizonLabel);
        controls.appendChild(horizonInput);
        controls.appendChild(runBtn);
        panel.appendChild(controls);
        var result = createEl("div", "spa-item");
        result.id = "spaMcResultBox";
        result.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
        panel.appendChild(result);
        if (!existing) elements.content.appendChild(panel);
    }

    function renderMicrostructurePanel(data, token, reqSymbol, reqTimeframe) {
        if (token !== currentMicroToken || reqSymbol !== currentSymbol || reqTimeframe !== currentTimeframe) return;
        if (!elements.content) return;
        var existing = document.getElementById("spaMicrostructurePanel");
        if (existing && existing.parentNode === elements.content) clearNode(existing);
        var panel = existing || createEl("section", "spa-section");
        panel.id = "spaMicrostructurePanel";
        panel.appendChild(createEl("h2", "", "Microstructure / Orderflow (read-only)"));
        if (!data) {
            panel.appendChild(badge("UNAVAILABLE", "ds-badge-warn"));
            return;
        }
        var l2 = data.orderbook_l2 || {};
        var cvd = data.cvd_proxy || {};
        var pump = data.pump_anomaly || {};
        var grid = createEl("div", "spa-grid");
        addCell(grid, "Orderbook L2", "UNAVAILABLE (" + (l2.reason || "WS_STREAM_NOT_CONNECTED") + ")");
        addCell(grid, "CVD Proxy", cvd.available ? (cvd.source || "ADMITTED_CANDLE_PROXY") : "UNAVAILABLE");
        addCell(grid, "Latest CVD delta", cvd.latest_delta === undefined || cvd.latest_delta === null ? "UNAVAILABLE" : cvd.latest_delta);
        addCell(grid, "Cumulative CVD", cvd.cumulative_cvd === undefined || cvd.cumulative_cvd === null ? "UNAVAILABLE" : cvd.cumulative_cvd);
        addCell(grid, "Volume Z-Score", pump.volume_zscore === undefined || pump.volume_zscore === null ? "UNAVAILABLE" : pump.volume_zscore);
        addCell(grid, "Range Expansion", pump.range_expansion_ratio === undefined || pump.range_expansion_ratio === null ? "UNAVAILABLE" : pump.range_expansion_ratio);
        addCell(grid, "Funding rate", pump.funding_rate === undefined || pump.funding_rate === null ? "UNAVAILABLE" : pump.funding_rate);
        addCell(grid, "OI USD", pump.open_interest_usd === undefined || pump.open_interest_usd === null ? "UNAVAILABLE" : pump.open_interest_usd);
        addCell(grid, "Pump Anomaly Level", pump.level || "UNAVAILABLE");
        panel.appendChild(grid);
        if (!existing) elements.content.appendChild(panel);
    }

    function loadMicrostructure() {
        if (!config.deskMicrostructureUrl || !currentSymbol) return Promise.resolve();
        var url = config.deskMicrostructureUrl || "/api/spa/desk/microstructure/";
        var reqToken = ++currentMicroToken;
        var reqSymbol = currentSymbol;
        var reqTimeframe = currentTimeframe;
        var modeToken = requestToken;
        if (microController) {
            try { microController.abort(); } catch (exc) { microController = null; }
        }
        microController = new AbortController();
        var fullUrl = withQuery(url, {
            symbol: reqSymbol,
            timeframe: reqTimeframe,
            lookback: 60,
            account_id: currentAccountId
        });
        return requestJson(fullUrl, microController.signal).then(function (result) {
            if (reqToken !== currentMicroToken || reqSymbol !== currentSymbol || reqTimeframe !== currentTimeframe || modeToken !== requestToken) return;
            if (!result || !result.ok || !result.payload || result.payload.ok === false) {
                renderMicrostructurePanel(null, reqToken, reqSymbol, reqTimeframe);
                return;
            }
            renderMicrostructurePanel(result.payload.data || null, reqToken, reqSymbol, reqTimeframe);
        }).catch(function (err) {
            if (reqToken !== currentMicroToken || reqSymbol !== currentSymbol || reqTimeframe !== currentTimeframe) return;
            if (err && err.name === "AbortError") return;
            renderMicrostructurePanel(null, reqToken, reqSymbol, reqTimeframe);
        });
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
        var briefPromise = loadMorningBrief(token, controller);
        return Promise.all([overviewPromise, opportunitiesPromise, briefPromise]).then(function (results) {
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
            loadedBars = [];
            loadedBarsSymbol = null;
            loadedBarsTimeframe = null;
            replayActive = false;
            replayIndex = 0;
            updateReplayStatus();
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
            var eventsFrom = elements.agentFrom && elements.agentFrom.value ? elements.agentFrom.value : null;
            var eventsTo = elements.agentTo && elements.agentTo.value ? elements.agentTo.value : null;
            if (!eventsFrom && loadedBars.length) eventsFrom = loadedBars[0].time;
            if (!eventsTo && loadedBars.length) eventsTo = loadedBars[loadedBars.length - 1].time;
            loadDeskEvents(eventsFrom, eventsTo);
            loadMicrostructure();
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
        if (mode === "research") {
            renderLearningPanel();
            return loadLabInspector();
        }
        if (mode === "portfolio") {
            renderMonteCarloPanel();
            renderPortfolioAnalyticsPanel();
            return Promise.resolve();
        }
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
        if (elements.replayToggleBtn) {
            elements.replayToggleBtn.addEventListener("click", toggleReplay);
        }
        if (elements.replayBackBtn) {
            elements.replayBackBtn.addEventListener("click", function () { replayStep(-1); });
        }
        if (elements.replayForwardBtn) {
            elements.replayForwardBtn.addEventListener("click", function () { replayStep(1); });
        }
        if (elements.replayResetBtn) {
            elements.replayResetBtn.addEventListener("click", resetReplay);
        }
        if (elements.agentAskBtn) {
            elements.agentAskBtn.addEventListener("click", askAgent);
        }
        if (elements.chartRangePickBtn) {
            elements.chartRangePickBtn.addEventListener("click", toggleRangePick);
        }
        if (elements.riskCalcBtn) {
            elements.riskCalcBtn.addEventListener("click", runRiskCalc);
        }
        if (elements.recipePreviewBtn) {
            elements.recipePreviewBtn.addEventListener("click", requestRecipePreview);
        }
        document.addEventListener("visibilitychange", handleVisibilityChange);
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
            deskTools: document.getElementById("spaDeskTools"),
            chartContainer: document.getElementById("spaChartContainer"),
            replayToggleBtn: document.getElementById("spaReplayToggleBtn"),
            replayBackBtn: document.getElementById("spaReplayBackBtn"),
            replayForwardBtn: document.getElementById("spaReplayForwardBtn"),
            replayResetBtn: document.getElementById("spaReplayResetBtn"),
            replayStatus: document.getElementById("spaReplayStatus"),
            agentPanel: document.getElementById("spaAgentPanel"),
            agentFrom: document.getElementById("spaAgentFromInput"),
            agentTo: document.getElementById("spaAgentToInput"),
            agentAskBtn: document.getElementById("spaAgentAskBtn"),
            agentResultBox: document.getElementById("spaAgentResultBox"),
            proposalsList: document.getElementById("spaAgentProposalsList"),
            savedLevelsList: document.getElementById("spaSavedLevelsList"),
            chartRangePickBtn: document.getElementById("spaChartRangePickBtn"),
            chartRangeBadge: document.getElementById("spaChartRangeBadge"),
            eventsPanel: document.getElementById("spaDeskEventsPanel"),
            eventsList: document.getElementById("spaDeskEventsList"),
            riskCalcPanel: document.getElementById("spaRiskCalcPanel"),
            riskSide: document.getElementById("spaRiskSideSelect"),
            riskEntry: document.getElementById("spaRiskEntryInput"),
            riskStop: document.getElementById("spaRiskStopInput"),
            riskTp: document.getElementById("spaRiskTpInput"),
            riskPct: document.getElementById("spaRiskPctInput"),
            riskCalcBtn: document.getElementById("spaRiskCalcBtn"),
            riskCalcResult: document.getElementById("spaRiskCalcResult"),
            pollingStatus: document.getElementById("spaPollingStatus"),
            morningBriefBox: document.getElementById("spaMorningBriefBox"),
            morningBriefContent: document.getElementById("spaMorningBriefContent"),
            recipePanel: document.getElementById("spaRecipePanel"),
            recipeText: document.getElementById("spaRecipeTextInput"),
            recipeTimeframe: document.getElementById("spaRecipeTimeframeSelect"),
            recipePreviewBtn: document.getElementById("spaRecipePreviewBtn"),
            recipeResultBox: document.getElementById("spaRecipeResultBox"),
            recipeJsonPreview: document.getElementById("spaRecipeJsonPreview"),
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
        renderKeptLevels();
        bindEvents();
        startPolling();
        loadBootstrap(currentMode).then(function (ok) {
            if (ok) loadMode(currentMode);
        });
    }

    if (typeof window !== "undefined") {
        window.__SPA_HELPERS__ = window.__SPA_HELPERS__ || {};
        window.__SPA_HELPERS__.mergeChartBars = mergeChartBars;
    }

    if (typeof document === "undefined") {
        if (typeof module !== "undefined" && module.exports) {
            module.exports = { mergeChartBars: mergeChartBars };
        }
        return;
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
