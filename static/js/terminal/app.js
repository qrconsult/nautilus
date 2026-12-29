/*
 * Nautilus Terminal — UI controller.
 *
 * SECURITY RULE: every dynamic string that reaches innerHTML goes through
 * escapeHtml() first; everywhere else textContent is used. Never interpolate
 * raw API data into markup.
 */
(function () {
    'use strict';

    var API = {
        bootstrap: '/api/terminal/bootstrap/',
        chart: '/api/terminal/chart/',
        preferences: '/api/terminal/preferences/',
        watchlist: '/api/terminal/watchlist/',
        action: '/api/terminal/action/',
        markets: '/api/markets/'
    };

    var INDICATORS = [
        { key: 'ema20', label: 'EMA 20' },
        { key: 'ema50', label: 'EMA 50' },
        { key: 'ema200', label: 'EMA 200' },
        { key: 'triple_supertrend', label: 'Triple SuperTrend' },
        { key: 'bollinger', label: 'Bollinger Bands' },
        { key: 'donchian', label: 'Donchian' },
        { key: 'volume', label: 'Volume' },
        { key: 'rsi14', label: 'RSI 14' },
        { key: 'wavetrend', label: 'WaveTrend' },
        { key: 'patterns', label: 'Свечные паттерны' },
        { key: 'figures', label: 'Графические фигуры' },
        { key: 'forecast_cone', label: 'Конус 5Y' },
        { key: 'macro_forecast_cone', label: 'Макро+Нарратив конус' },
        { key: 'alts_strategy', label: 'ALTS Strategy (89 VWMA)' },
        { key: 'safety_trade', label: 'Safety Trade (12 SMA)' },
        { key: 'trader_01', label: 'Trader 01 (40 VWMA)' },
        { key: 'dca_pifagor', label: 'DCA Pifagor (дно · 15 метрик)' }
    ];

    var cfg = {};
    try {
        var cfgEl = document.getElementById('terminal-config');
        cfg = JSON.parse(cfgEl && cfgEl.textContent ? cfgEl.textContent : '{}');
    } catch (e) { cfg = {}; }

    var params = new URLSearchParams(window.location.search);
    var state = {
        accountId: params.get('account_id') || cfg.account_id || null,
        symbol: params.get('symbol') || cfg.symbol || 'BTC/USDT:USDT',
        timeframe: '4h',
        chartEngine: 'lightweight',
        tradeMode: 'MANUAL',
        indicators: ['ema200', 'triple_supertrend', 'volume'],
        bottomTab: 'positions',
        rightTab: 'trade',
        ticketSide: 'LONG',
        watchFilter: 'favorites',
        isStaff: !!cfg.is_staff,
        username: cfg.username || '',
        bootstrap: null,
        chartPayload: null
    };

    var chart = null;
    var searchTimer = null;
    var indSaveTimer = null;
    var chartLoadSeq = 0;
    var prefsSeq = 0;
    var favoriteSaveQueue = Promise.resolve();

    /* ------------------------------------------------------------- helpers */

    function $(selector, root) {
        return (root || document).querySelector(selector);
    }
    function $$(selector, root) {
        return Array.prototype.slice.call((root || document).querySelectorAll(selector));
    }

    /**
     * Escape a dynamic value before it is placed into innerHTML.
     * Handles null/undefined, objects and all five HTML-sensitive characters.
     */
    function escapeHtml(value) {
        if (value === null || value === undefined) return '';
        if (typeof value === 'object') {
            try { value = JSON.stringify(value); } catch (e) { value = String(value); }
        }
        return String(value)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function n2(value) {
        var v = Number(value);
        return escapeHtml(isFinite(v) ? v.toFixed(2) : '—');
    }
    function n4(value) {
        var v = Number(value);
        return escapeHtml(isFinite(v) ? v.toFixed(4) : '—');
    }
    function money(value) {
        var v = Number(value);
        return escapeHtml((isFinite(v) ? v.toFixed(2) : '—') + ' $');
    }
    function signed(value, digits) {
        var v = Number(value);
        if (!isFinite(v)) return '—';
        var d = digits === undefined ? 2 : digits;
        return (v > 0 ? '+' : '') + v.toFixed(d);
    }
    function fmtTime(value) {
        if (!value) return '—';
        var d = new Date(value);
        if (isNaN(d.getTime())) return String(value);
        try { return d.toLocaleString('ru-RU', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' }); }
        catch (e) { return String(value); }
    }
    function safeHref(url) {
        var s = String(url || '').trim();
        return /^https?:\/\//i.test(s) ? escapeHtml(s) : '#';
    }
    function toArray(value) {
        return Array.isArray(value) ? value : [];
    }

    function getCookie(name) {
        var parts = document.cookie ? document.cookie.split(';') : [];
        for (var i = 0; i < parts.length; i++) {
            var p = parts[i].trim();
            if (p.indexOf(name + '=') === 0) return decodeURIComponent(p.slice(name.length + 1));
        }
        return '';
    }
    function csrfToken() {
        var meta = document.querySelector('meta[name="csrf-token"]');
        if (meta && meta.content) return meta.content;
        return getCookie('csrftoken');
    }

    function apiGet(url) {
        if (window.NautilusHTTP && window.NautilusHTTP.fetchJson) {
            return window.NautilusHTTP.fetchJson(url);
        }
        return fetch(url, {
            credentials: 'same-origin',
            headers: { 'Accept': 'application/json' }
        }).then(function (response) {
            if (!response.ok) throw new Error('Ошибка запроса (HTTP ' + response.status + ')');
            return response.json();
        });
    }

    function apiPost(url, body) {
        if (window.NautilusHTTP && window.NautilusHTTP.fetchJson) {
            return window.NautilusHTTP.fetchJson(url, { method: 'POST', body: body || {} });
        }
        return fetch(url, {
            method: 'POST',
            credentials: 'same-origin',
            headers: {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'X-CSRFToken': csrfToken()
            },
            body: JSON.stringify(body || {})
        }).then(function (response) {
            return response.json().catch(function () { return {}; }).then(function (data) {
                if (!response.ok) throw new Error(data.error || data.detail || ('Ошибка запроса (HTTP ' + response.status + ')'));
                if (data && data.ok === false) {
                    throw new Error(data.error || 'Операция не выполнена.');
                }
                return data;
            });
        });
    }

    function toast(message, kind) {
        var host = $('#toastContainer');
        if (!host) return;
        var el = document.createElement('div');
        el.className = 'term-toast' + (kind ? ' ' + kind : '');
        el.textContent = String(message || '');
        host.appendChild(el);
        window.setTimeout(function () {
            if (el.parentNode) el.parentNode.removeChild(el);
        }, 4200);
    }

    /** Re-render helper that keeps the focused input's caret/value intact. */
    function preserveFocus(fn) {
        var active = document.activeElement;
        var info = null;
        if (active && active.id && active !== document.body) {
            info = {
                id: active.id,
                value: active.value,
                start: active.selectionStart,
                end: active.selectionEnd
            };
        }
        fn();
        if (info) {
            var el = document.getElementById(info.id);
            if (el) {
                try {
                    if (info.value !== undefined && el.value !== info.value) el.value = info.value;
                    el.focus();
                    if (info.start !== null && info.start !== undefined && typeof el.setSelectionRange === 'function') {
                        el.setSelectionRange(info.start, info.end === null || info.end === undefined ? info.start : info.end);
                    }
                } catch (e) { /* noop */ }
            }
        }
    }

    /* ------------------------------------------------------------- badges  */

    function sideBadge(side) {
        var s = String(side || 'HOLD').toUpperCase();
        var cls = s === 'LONG' ? 'side-long' : (s === 'SHORT' ? 'side-short' : 'badge-hold');
        return '<span class="side-badge ' + cls + '">' + escapeHtml(s) + '</span>';
    }

    function modeBadge(mode) {
        var m = String(mode || 'MANUAL').toUpperCase();
        var cls = m === 'LIVE' ? 'mode-live' : (m === 'PAPER' ? 'mode-paper' : 'mode-manual');
        return '<span class="mode-badge ' + cls + '">' + escapeHtml(m) + '</span>';
    }

    function statusBadge(status) {
        var s = String(status || '').toUpperCase();
        var cls = 'badge-hold';
        if (/BE|БУ|BREAK/.test(s)) cls = 'status-be';
        else if (/\+R|PROFIT|TRAIL/.test(s)) cls = 'status-profit';
        return '<span class="status-badge ' + cls + '">' + escapeHtml(s || '—') + '</span>';
    }

    function researchBadge(gate) {
        if (!gate) return '<span class="research-badge research-ok">Проверка не требуется</span>';
        var status = gate.status || gate.decision || gate.verdict || '';
        var allowed = gate.allowed === true || /allow|ok|pass|approv|ready/i.test(String(status));
        var reason = gate.reason || gate.message || gate.comment || '';
        var cls = allowed ? 'research-ok' : 'research-blocked';
        var label = status || (allowed ? 'Разрешено' : 'Заблокировано');
        return '<span class="research-badge ' + cls + '" title="' + escapeHtml(reason) + '">' + escapeHtml(label) + '</span>';
    }

    function ladderHtml(ladder) {
        if (!Array.isArray(ladder) || !ladder.length) return '';
        var chips = ladder.map(function (x) {
            if (x && typeof x === 'object') {
                var label = x.label || x.title || x.name || '';
                var rawPrice = x.price !== undefined ? x.price
                    : (x.new_stop !== undefined ? x.new_stop : x.trigger_price);
                var price = rawPrice !== undefined && rawPrice !== null ? n2(rawPrice) : '';
                return '<span class="chip">' + escapeHtml(label) + (price ? ' · ' + price : '') + '</span>';
            }
            return '<span class="chip">' + escapeHtml(x) + '</span>';
        }).join('');
        return '<div class="ladder-row">' + chips + '</div>';
    }

    /* ----------------------------------------------------------- URLs      */

    function bootstrapUrl() {
        return API.bootstrap + '?account_id=' + encodeURIComponent(state.accountId || '') +
            '&symbol=' + encodeURIComponent(state.symbol);
    }
    function chartUrl() {
        return API.chart + '?account_id=' + encodeURIComponent(state.accountId || '') +
            '&symbol=' + encodeURIComponent(state.symbol) +
            '&timeframe=' + encodeURIComponent(state.timeframe) +
            '&indicators=' + encodeURIComponent(state.indicators.join(','));
    }
    function updateUrl() {
        var url = new URL(window.location.href);
        if (state.accountId) url.searchParams.set('account_id', state.accountId);
        url.searchParams.set('symbol', state.symbol);
        window.history.replaceState(null, '', url.pathname + url.search);
    }

    /* --------------------------------------------------------- top bar     */

    function renderTopbar() {
        var b = state.bootstrap || {};

        var select = $('#accountSelect');
        if (select) {
            var accounts = toArray(b.accounts);
            if (!accounts.length && b.account) accounts = [b.account];
            var html = '';
            accounts.forEach(function (a) {
                var id = escapeHtml(a.id);
                var name = escapeHtml(a.name || ('Счёт ' + a.id));
                var ex = escapeHtml(String(a.exchange_id || '').toUpperCase());
                html += '<option value="' + id + '"' + (String(a.id) === String(state.accountId) ? ' selected' : '') + '>' +
                    name + (ex ? ' · ' + ex : '') + '</option>';
            });
            select.innerHTML = html || '<option value="">—</option>';
        }

        var sym = $('#activeSymbol');
        if (sym) sym.textContent = state.symbol;

        var mark = $('#liveMarkBadge');
        if (mark) {
            var price = (state.chartPayload && state.chartPayload.mark_price);
            var funding = null;
            var chg24 = null;
            toArray(b.watchlist).forEach(function (p) {
                if (p.symbol === state.symbol) {
                    funding = p.funding_pct;
                    chg24 = p.change_24h_pct;
                    if (price === undefined || price === null) price = p.mark_price;
                }
            });
            var fundNum = Number(funding);
            var fundHtml = isFinite(fundNum) && funding !== null && funding !== undefined
                ? '<span class="' + (fundNum >= 0 ? 'funding-up' : 'funding-down') + '">F ' + escapeHtml(signed(fundNum, 4)) + '%</span>'
                : '<span class="muted">F —</span>';
            var chgNum = Number(chg24);
            var chgHtml = (chg24 !== null && chg24 !== undefined && isFinite(chgNum))
                ? '<span class="watch-chg ' + (chgNum >= 0 ? 'up' : 'dn') + '">' + escapeHtml(signed(chgNum, 2)) + '%</span>'
                : '';
            mark.innerHTML = '<span class="tb-price">' + n4(price) + ' $</span>' + chgHtml + fundHtml;
        }

        $$('#timeframeSeg [data-tf]').forEach(function (btn) {
            btn.classList.toggle('active', btn.getAttribute('data-tf') === state.timeframe);
        });
        $$('#modePill [data-mode]').forEach(function (btn) {
            btn.classList.toggle('active', btn.getAttribute('data-mode') === state.tradeMode);
        });
        $$('#indicatorPopover input[data-ind]').forEach(function (box) {
            box.checked = state.indicators.indexOf(box.getAttribute('data-ind')) !== -1;
        });
        var tvBtn = $('#tvToggle');
        if (tvBtn) tvBtn.classList.toggle('active', state.chartEngine === 'tradingview');

        var dr = $('#depositRisk');
        if (dr) {
            var account = b.account || {};
            var policy = b.risk_policy || {};
            dr.innerHTML = '<div class="tb-meta-item"><span class="tb-meta-label">Депозит</span>' +
                '<span class="tb-meta-value">' + money(account.balance_usdt) + '</span></div>' +
                '<div class="tb-meta-item"><span class="tb-meta-label">Риск</span>' +
                '<span class="tb-meta-value">' + n2(policy.max_risk_per_trade_pct) + '%</span></div>';
        }
    }

    /* --------------------------------------------------------- watchlist   */

    function renderSnapshotStaleBadge() {
        var el = $('#radarStaleBadge');
        if (!el) return;
        var b = state.bootstrap || {};
        if (b.snapshots_stale === true) {
            var rawAge = Number(b.snapshots_age_minutes);
            var ageStr = isFinite(rawAge) ? String(Math.round(rawAge)) : '?';
            el.textContent = 'Снимки радара от ' + ageStr + ' мин назад — обновите или запустите start_dev.ps1';
            el.classList.remove('hidden');
        } else {
            el.textContent = '';
            el.classList.add('hidden');
        }
    }

    /**
     * Заполняет список «Мои тикеры» активными парами счёта.
     * Контрол скрыт, если пар нет: пустой селект только мешает.
     */
    function renderMyTickers() {
        var wrap = $('#myTickersWrap');
        var sel = $('#myTickersSelect');
        if (!wrap || !sel) return;
        var items = toArray((state.bootstrap || {}).watchlist)
            .slice()
            .sort(function (a, b) {
                return String(a.symbol || '').localeCompare(String(b.symbol || ''));
            });
        if (!items.length) {
            sel.innerHTML = '';
            wrap.classList.add('hidden');
            return;
        }
        var html = '';
        items.forEach(function (p) {
            var sym = String(p.symbol || '');
            var selected = sym === state.symbol ? ' selected' : '';
            html += '<option value="' + escapeHtml(sym) + '"' + selected + '>' + escapeHtml(sym) + '</option>';
        });
        sel.innerHTML = html;
        if (!sel.value && items.length) sel.value = String(items[0].symbol || '');
        wrap.classList.remove('hidden');
    }

    function renderWatchlist() {
        renderSnapshotStaleBadge();
        renderMyTickers();
        var host = $('#watchList');
        if (!host) return;
        var allItems = toArray((state.bootstrap || {}).watchlist);
        var items = allItems.filter(function (p) {
            if (state.watchFilter === 'signals') return p.action === 'LONG' || p.action === 'SHORT';
            if (state.watchFilter === 'positions') return !!p.has_open_position;
            if (state.watchFilter === 'favorites') return !!p.is_favorite;
            return true;
        });
        $$('#railFilters [data-filter]').forEach(function (btn) {
            btn.classList.toggle('active', btn.getAttribute('data-filter') === state.watchFilter);
        });
        var html = '';
        items.forEach(function (p) {
            var symbol = escapeHtml(p.symbol || p.pair || '');
            var action = String(p.action || '').toUpperCase();
            var dotCls = action === 'LONG' ? 'long' : (action === 'SHORT' ? 'short' : '');
            var fund = Number(p.funding_pct);
            var fundText = isFinite(fund) ? escapeHtml(signed(fund, 4) + '%') : '—';
            var chg = Number(p.change_24h_pct);
            var chgHtml = (p.change_24h_pct !== null && p.change_24h_pct !== undefined && isFinite(chg))
                ? '<span class="watch-chg ' + (chg >= 0 ? 'up' : 'dn') + '">' + escapeHtml(signed(chg, 2)) + '%</span>'
                : '';
            var activeCls = p.symbol === state.symbol ? ' active' : '';
            var posDot = p.has_open_position ? '<span class="watch-posdot" title="Открытая позиция"></span>' : '';
            var favorite = !!p.is_favorite;
            var favoriteLabel = favorite ? 'Убрать из избранного' : 'Добавить в избранное';
            html += '<div class="watch-row' + activeCls + '" data-action="focus-symbol" data-symbol="' + symbol + '">' +
                '<span class="watch-dot ' + dotCls + '" title="' + escapeHtml(action || 'HOLD') + '"></span>' +
                '<button type="button" class="watch-favorite' + (favorite ? ' active' : '') + '" data-action="toggle-favorite" data-symbol="' + symbol + '" aria-pressed="' + (favorite ? 'true' : 'false') + '" aria-label="' + favoriteLabel + ' ' + symbol + '" title="' + favoriteLabel + '">' + (favorite ? '★' : '☆') + '</button>' +
                '<div class="watch-main"><div class="watch-sym">' + symbol + '</div>' +
                '<div class="watch-fund">F ' + fundText + (chgHtml ? ' · ' + chgHtml : '') + '</div></div>' +
                '<div class="watch-right"><span class="watch-price">' + n4(p.mark_price) + '</span>' + posDot + '</div>' +
                '<button type="button" class="watch-remove" data-action="remove-watch" data-symbol="' + symbol + '" title="Убрать из списка">×</button>' +
                '</div>';
        });
        var bootstrap = state.bootstrap || {};
        var emptyText = state.watchFilter === 'favorites'
            ? 'Пока нет избранных тикеров. Нажмите ☆ рядом с нужной парой.'
            : (allItems.length
                ? 'Нет пар под выбранный фильтр.'
                : (bootstrap.empty_reason || 'Нет активных пар. Добавьте тикер через поиск выше.'));
        var emptyBlock = '<div class="rail-empty">' +
            '<div style="margin-bottom:10px;">' + escapeHtml(emptyText) + '</div>' +
            (!allItems.length && state.watchFilter === 'all'
                ? '<button type="button" class="btn-term btn-term-primary btn-term-sm" data-action="seed-pool" style="width:100%;">Загрузить топ-пары (BTC/ETH/SOL…)</button>'
                : '') +
            '</div>';
        host.innerHTML = html || emptyBlock;
        var count = $('#railCount');
        if (count) count.textContent = String(items.length);
        var activeRow = host.querySelector('.watch-row.active');
        if (activeRow && typeof activeRow.scrollIntoView === 'function') {
            activeRow.scrollIntoView({ block: 'nearest' });
        }
    }

    function hideMarketResults() {
        var box = $('#marketResults');
        if (box) { box.classList.remove('open'); box.innerHTML = ''; }
    }

    function searchMarkets(query) {
        var url = API.markets + '?account_id=' + encodeURIComponent(state.accountId || '') + '&q=' + encodeURIComponent(query);
        apiGet(url).then(function (data) {
            var list = toArray(data);
            if (!list.length && data) list = toArray(data.markets);
            if (!list.length && data) list = toArray(data.results);
            var box = $('#marketResults');
            if (!box) return;
            if (!list.length) {
                box.innerHTML = '<div class="market-empty">Ничего не найдено</div>';
                box.classList.add('open');
                return;
            }
            var exLabel = ((data && data.exchange) || activeExchangeId() || '').toUpperCase();
            var html = '';
            list.slice(0, 15).forEach(function (m) {
                var rawSym = m.symbol || ((m.base || '') + '/' + (m.quote || ''));
                var symbol = escapeHtml(rawSym);
                var ex = escapeHtml((m.exchange || exLabel || '').toUpperCase());
                var kind = m.swap ? 'Фьючерс' : (m.spot ? 'Спот' : (m.type || '').toUpperCase());
                var meta = [ex, kind].filter(Boolean).join(' · ');
                html += '<div class="market-opt clickable" data-action="add-market" data-symbol="' + symbol + '">' +
                    '<div style="display:flex;flex-direction:column;gap:1px;">' +
                    '<span style="font-weight:600;">' + symbol + '</span>' +
                    '<span class="muted" style="font-size:10px;">' + escapeHtml(meta) + '</span>' +
                    '</div>' +
                    '<button type="button" class="add-btn" data-action="add-market" data-symbol="' + symbol + '">+ Добавить</button></div>';
            });
            box.innerHTML = html;
            box.classList.add('open');
        }).catch(function (err) {
            var box = $('#marketResults');
            if (box) {
                box.innerHTML = '<div class="market-empty">' + escapeHtml(err.message || 'Ошибка поиска') + '</div>';
                box.classList.add('open');
            }
        });
    }

    /* --------------------------------------------------------- trade tab   */

    function currentProposal() {
        var proposals = toArray((state.bootstrap || {}).pending_proposals);
        for (var i = 0; i < proposals.length; i++) {
            if (proposals[i].symbol === state.symbol) return proposals[i];
        }
        return null;
    }

    function ticketLabel() {
        if (state.tradeMode === 'MANUAL') return 'Я вошёл (MANUAL)';
        return 'Исполнить · ' + state.tradeMode;
    }

    function renderSignalCard() {
        var host = $('#signalCard');
        if (!host) return;
        var p = currentProposal();
        if (!p) {
            var card = (state.chartPayload || {}).trade_card;
            if (!card) {
                host.innerHTML = '<div class="panel-empty">Активного сигнала по этой паре нет. Нажмите «Сканировать пару» во вкладке «Стратегия».</div>';
                return;
            }
            var v = String(card.verdict || 'WAIT').toUpperCase();
            var vCls = v === 'LONG' ? 'v-long' : (v === 'SHORT' ? 'v-short' : 'v-wait');
            var plan = card.plan || {};
            var checksHtml = toArray(card.checks).map(function (c) {
                return '<div class="tdc-check">' +
                    '<span style="display:inline-flex;align-items:center;gap:6px;"><span class="tdc-dot ' + escapeHtml(c.status || 'warn') + '"></span>' + escapeHtml(c.label) + '</span>' +
                    '<span class="muted" style="font-size:10.5px;">' + escapeHtml(c.detail) + '</span></div>';
            }).join('');
            var planGrid = plan.entry
                ? '<div class="kv-grid">' +
                    '<div class="kv"><span class="kv-label">' + (plan.preview ? 'Ориентир входа' : 'Вход') + '</span><span class="kv-value">' + n4(plan.entry) + '</span></div>' +
                    '<div class="kv"><span class="kv-label">Стоп (' + n2(plan.stop_pct) + '%)</span><span class="kv-value text-short">' + n4(plan.stop_loss) + '</span></div>' +
                    '<div class="kv"><span class="kv-label">TP1 / TP2</span><span class="kv-value text-long">' + n2(plan.tp1) + ' / ' + n2(plan.tp2) + '</span></div>' +
                    '<div class="kv"><span class="kv-label">Лот (риск ' + money(plan.risk_usd) + ')</span><span class="kv-value">' + money(plan.size_usd) + '</span></div>' +
                  '</div>' +
                  '<button type="button" class="btn-term btn-term-sm" data-action="apply-card-to-ticket" style="width:100%;margin-top:8px;">Подставить в тикет</button>'
                : '';
            host.innerHTML = '<div class="card tdc-card ' + vCls + '">' +
                '<div class="card-head"><span class="card-title">' + escapeHtml(card.verdict_label || 'Карточка решения') + '</span>' +
                sideBadge(v === 'WAIT' ? 'HOLD' : v) + '</div>' +
                '<div class="tdc-summary">' + escapeHtml(card.summary || '') + '</div>' +
                planGrid +
                '<div class="tdc-checks">' + checksHtml + '</div>' +
                '</div>';
            return;
        }
        var takeLabel = state.tradeMode === 'MANUAL' ? 'Я вошёл (MANUAL)' : 'Исполнить (' + state.tradeMode + ')';
        var reason = p.reason || p.strategy_title || p.strategy || '';
        var baseCoin = String(p.symbol || '').split('/')[0] || 'монет';
        var qtyNum = p.qty !== undefined && p.qty !== null ? Number(p.qty) : 0;
        var qtyDisplay = qtyNum > 0 ? ((qtyNum >= 100 ? qtyNum.toFixed(2) : qtyNum.toFixed(4)).replace(/\.?0+$/, '') + ' ' + baseCoin) : '—';
        var html = '<div class="card ' + (String(p.side).toUpperCase() === 'SHORT' ? 'tinted-short' : 'tinted-long') + '">' +
            '<div class="card-head"><span class="card-title">Активный сигнал · ' + escapeHtml(String(p.symbol || '').replace(':USDT', '')) + '</span>' +
            sideBadge(p.side) + '</div>' +
            '<div class="kv-grid">' +
            '<div class="kv"><span class="kv-label">Цена входа</span><span class="kv-value">' + n4(p.entry_price) + '</span></div>' +
            '<div class="kv"><span class="kv-label">Stop-Loss</span><span class="kv-value text-short">' + n4(p.stop_loss_price) + '</span></div>' +
            (p.take_profit_price ? '<div class="kv"><span class="kv-label">Take-Profit</span><span class="kv-value text-long">' + n4(p.take_profit_price) + '</span></div>' : '') +
            '<div class="kv"><span class="kv-label">Сумма сделки</span><span class="kv-value">' + money(p.size_usd) + '</span></div>' +
            '<div class="kv"><span class="kv-label">Ордер на бирже</span><span class="kv-value">' + escapeHtml(qtyDisplay) + '</span></div>' +
            (p.step_r ? '<div class="kv"><span class="kv-label">Шаг лесенки</span><span class="kv-value">' + n2(p.step_r) + 'R</span></div>' : '') +
            '<div class="kv"><span class="kv-label">Режим</span><span class="kv-value">' + modeBadge(p.mode) + '</span></div>' +
            '</div>' +
            ladderHtml(p.ladder) +
            (reason ? '<div class="reason-box">' + escapeHtml(reason) + '</div>' : '') +
            '<div class="divider"></div>' +
            '<div class="section-label">Корректировка перед входом (необязательно)</div>' +
            '<div class="ticket-grid">' +
            '<div class="field"><label>Факт. вход</label><input id="overrideEntry" type="number" step="any" placeholder="' + n4(p.entry_price) + '"></div>' +
            '<div class="field"><label>Факт. стоп</label><input id="overrideStop" type="number" step="any" placeholder="' + n4(p.stop_loss_price) + '"></div>' +
            '<div class="field full"><label>Факт. размер $</label><input id="overrideSize" type="number" step="any" placeholder="' + money(p.size_usd) + '"></div>' +
            '</div>' +
            '<div class="btn-row" style="margin-top:10px">' +
            '<button type="button" class="btn-term btn-term-primary" data-action="take-signal" data-id="' + escapeHtml(p.id) + '">' + escapeHtml(takeLabel) + '</button>' +
            '<button type="button" class="btn-term btn-term-ghost" data-action="skip-signal" data-id="' + escapeHtml(p.id) + '">Пропустить</button>' +
            '</div>' +
            '</div>';
        host.innerHTML = html;
    }

    function renderTicket() {
        var badge = $('#ticketModeBadge');
        if (badge) badge.innerHTML = modeBadge(state.tradeMode);
        var safety = $('#ticketSafety');
        if (safety) {
            if (state.tradeMode === 'LIVE') {
                var gate = (state.chartPayload && state.chartPayload.research_gate) ||
                    (state.bootstrap && state.bootstrap.research_gate);
                safety.innerHTML = '<span class="safety-badge safety-live">LIVE · реальные средства</span>' +
                    researchBadge(gate);
                safety.classList.remove('hidden');
            } else if (state.tradeMode === 'PAPER') {
                safety.innerHTML = '<span class="safety-badge safety-warn">PAPER · учебный режим</span>';
                safety.classList.remove('hidden');
            } else {
                safety.innerHTML = '<span class="safety-badge">Сигналы без ключей · MANUAL</span>';
                safety.classList.remove('hidden');
            }
        }
        var submit = $('#ticketSubmit');
        if (submit) submit.textContent = ticketLabel();
        $$('#ticketSideGroup [data-side]').forEach(function (btn) {
            btn.classList.toggle('active', btn.getAttribute('data-side') === state.ticketSide);
        });
    }

    /* ----------------------------------------------------- strategy tab    */

    function syncStrategyModeOptions(selectEl, modes) {
        if (!selectEl || !Array.isArray(modes) || !modes.length) return;
        var current = selectEl.value;
        var sig = modes.map(function (m) { return m.value; }).join('|');
        if (selectEl.dataset.modesSig === sig) return;
        selectEl.dataset.modesSig = sig;
        selectEl.innerHTML = modes.map(function (m) {
            return '<option value="' + escapeHtml(m.value) + '">' + escapeHtml(m.label || m.value) + '</option>';
        }).join('');
        if (current) selectEl.value = current;
    }

    function renderStrategy() {
        var b = state.bootstrap || {};
        var gs = b.global_settings || {};
        var name = $('#strategyName');
        if (name) name.textContent = String(gs.strategy_mode || '—');
        var quickSel = $('#quickStrategyMode');
        if (quickSel) {
            syncStrategyModeOptions(quickSel, gs.strategy_modes);
            if (gs.strategy_mode) quickSel.value = String(gs.strategy_mode);
            quickSel.disabled = !state.isStaff;
            if (!quickSel._boundQuickChange) {
                quickSel._boundQuickChange = true;
                quickSel.addEventListener('change', function () {
                    var mode = quickSel.value;
                    apiPost(API.action, {
                        action: 'update_settings',
                        account_id: state.accountId,
                        strategy_mode: mode,
                    }).then(function () {
                        if ($('#setStrategyMode')) $('#setStrategyMode').value = mode;
                        if (name) name.textContent = mode;
                        toast('Режим стратегии изменён: ' + mode, 'success');
                        return loadBootstrap();
                    }).catch(function (err) {
                        toast(err && err.message ? err.message : 'Не удалось изменить режим стратегии', 'error');
                    });
                });
            }
        }
        var exec = $('#strategyExecBadge');
        if (exec) exec.innerHTML = '<span class="mode-badge ' + (String(gs.execution_mode || '').toUpperCase() === 'YOLO' ? 'mode-live' : 'mode-paper') + '">' +
            escapeHtml(gs.execution_mode || '—') + '</span>';

        var sig = (state.chartPayload && state.chartPayload.signal) || {};
        // Strategy telemetry is nested under signal.metrics by the backend.
        var metrics = sig.metrics || {};
        var bull = metrics.bull_supertrends !== undefined ? metrics.bull_supertrends
            : (sig.bull_supertrends !== undefined ? sig.bull_supertrends : sig.bull_supertrend);
        var bear = metrics.bear_supertrends !== undefined ? metrics.bear_supertrends
            : (sig.bear_supertrends !== undefined ? sig.bear_supertrends : sig.bear_supertrend);
        var funding = metrics.funding_rate_pct !== undefined ? metrics.funding_rate_pct : sig.funding_pct;
        if (funding === undefined) {
            toArray(b.watchlist).forEach(function (p) {
                if (p.symbol === state.symbol) funding = p.funding_pct;
            });
        }
        var ema200 = metrics.ema200 !== undefined ? metrics.ema200
            : (sig.ema200 !== undefined ? sig.ema200 : (sig.ema200_above !== undefined ? sig.ema200_above : null));
        var reason = sig.reason || sig.action || '';
        var telemetry = $('#strategyTelemetry');
        if (telemetry) {
            telemetry.innerHTML = '<div class="telemetry-grid">' +
                '<div class="telemetry-item"><div class="t-label">SuperTrend ↑</div><div class="t-value text-long">' + escapeHtml(bull === undefined || bull === null ? '—' : bull) + '</div></div>' +
                '<div class="telemetry-item"><div class="t-label">SuperTrend ↓</div><div class="t-value text-short">' + escapeHtml(bear === undefined || bear === null ? '—' : bear) + '</div></div>' +
                '<div class="telemetry-item"><div class="t-label">EMA200</div><div class="t-value">' + escapeHtml(ema200 === undefined || ema200 === null ? '—' : ema200) + '</div></div>' +
                '<div class="telemetry-item"><div class="t-label">Funding</div><div class="t-value">' +
                escapeHtml(funding === undefined || funding === null ? '—' : signed(funding, 4) + '%') + '</div></div>' +
                '</div>' +
                (reason ? '<div class="reason-box">' + escapeHtml(reason) + '</div>' : '');
        }
        var rg = $('#strategyResearch');
        if (rg) {
            var arb = (state.chartPayload || {}).arbiter;
            var arbHtml = '';
            if (arb && arb.verdict) {
                var v = String(arb.verdict).toUpperCase();
                var vCls = v === 'APPROVE' ? 'research-ok' : (v === 'VETO' ? 'research-blocked' : 'mode-live');
                var rText = toArray(arb.reasons).slice(0, 2).map(escapeHtml).join(' · ');
                arbHtml = '<div class="reason-box" style="margin-top:8px;">' +
                    '<div style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:4px;">' +
                    '<strong>ИИ-Арбитр (RAG)</strong>' +
                    '<span class="research-badge ' + vCls + '">' + escapeHtml(arb.label || v) + '</span>' +
                    '</div>' +
                    (rText ? '<div class="muted" style="font-size:11px;">' + rText + '</div>' : '') +
                    '</div>';
            }
            rg.innerHTML = researchBadge((state.chartPayload || {}).research_gate || b.research_gate) + arbHtml;
        }
    }

    /* ------------------------------------------------------ context tab    */

    function normalizeContext(ctx) {
        var out = { bias: 'NEUTRAL', summary: '', btc: [], eth: [], macro: [], videos: [] };
        if (!ctx) return out;
        if (Array.isArray(ctx)) {
            out.videos = ctx;
            return out;
        }
        out.bias = ctx.bias || ctx.sentiment || ctx.sentiment_bias || ctx.bias_label || 'NEUTRAL';
        out.summary = ctx.summary || ctx.summary_line || ctx.text || ctx.content || ctx.description || '';
        var levels = ctx.key_levels || ctx.levels || {};
        out.btc = toArray(levels.BTC || levels.btc || ctx.btc_levels || ctx.btc);
        out.eth = toArray(levels.ETH || levels.eth || ctx.eth_levels || ctx.eth);
        out.macro = toArray(ctx.macro_flags || ctx.risk_flags || ctx.macro);
        out.videos = toArray(ctx.videos || ctx.recent_videos || ctx.items);
        return out;
    }

    function levelsHtml(items) {
        if (!items.length) return '<div class="muted" style="font-size:11px">Нет данных</div>';
        return '<ul class="level-list">' + items.map(function (item) {
            if (item && typeof item === 'object' && item.price !== undefined) {
                var role = String(item.role || 'mention');
                var roleLabel = item.role_label || 'Уровень';
                var src = [item.source, item.date].filter(Boolean).join(' · ');
                return '<li>' +
                    '<div class="lvl-head"><span class="lvl-price">$' + escapeHtml(Number(item.price).toLocaleString('en-US')) + '</span>' +
                    '<span class="lvl-role ' + escapeHtml(role) + '">' + escapeHtml(roleLabel) + '</span></div>' +
                    (src ? '<div class="muted" style="font-size:10px;">' + escapeHtml(src) + '</div>' : '') +
                    (item.quote ? '<div class="lvl-quote">' + escapeHtml(item.quote) + '</div>' : '') +
                    '</li>';
            }
            if (item && typeof item === 'object') {
                var label = item.label || item.name || item.level || '';
                var value = item.value !== undefined ? item.value : '';
                return '<li><div class="lvl-head"><span>' + escapeHtml(label) + '</span><span class="num">' + escapeHtml(value) + '</span></div></li>';
            }
            return '<li><div class="lvl-head"><span class="lvl-price">$' + escapeHtml(item) + '</span></div></li>';
        }).join('') + '</ul>';
    }

    function renderContext() {
        var host = $('#contextBody');
        if (!host) return;
        var ctx = normalizeContext((state.bootstrap || {}).influencer_ctx);
        var bias = String(ctx.bias).toUpperCase();
        var biasCls = /BULL/.test(bias) ? 'bias-bull' : (/BEAR/.test(bias) ? 'bias-bear' : 'bias-neutral');

        var videosHtml = '';
        if (ctx.videos.length) {
            videosHtml = '<ul class="video-list">' + ctx.videos.map(function (v) {
                if (!v || typeof v !== 'object') return '<li class="video-item">' + escapeHtml(v) + '</li>';
                var title = v.title || v.text || v.name || 'Видео';
                var url = v.url || v.link || v.href || '';
                var date = v.published_at || v.date || v.created_at || '';
                return '<li class="video-item"><a class="video-title" href="' + safeHref(url) + '" target="_blank" rel="noopener noreferrer">' +
                    escapeHtml(title) + '</a>' + (date ? '<span class="video-date">' + escapeHtml(fmtTime(date)) + '</span>' : '') + '</li>';
            }).join('') + '</ul>';
        } else {
            videosHtml = '<div class="muted" style="font-size:11px">Свежих видео нет</div>';
        }

        var macroHtml = ctx.macro.length
            ? '<ul class="macro-list">' + ctx.macro.map(function (m) {
                if (m && typeof m === 'object') return '<li><span>' + escapeHtml(m.label || m.name || '') + '</span><span>' + escapeHtml(m.value || m.status || '') + '</span></li>';
                return '<li>' + escapeHtml(m) + '</li>';
            }).join('') + '</ul>'
            : '<div class="muted" style="font-size:11px">Флагов нет</div>';

        var rawCtx = (state.bootstrap || {}).influencer_ctx || {};
        var ctxLevels = rawCtx.contextual_levels || {};
        var btcLevels = toArray(ctxLevels.BTC).length ? toArray(ctxLevels.BTC) : ctx.btc;
        var ethLevels = toArray(ctxLevels.ETH).length ? toArray(ctxLevels.ETH) : ctx.eth;
        var channelTitle = rawCtx.channel || 'Все источники';
        var breakdown = toArray(rawCtx.sources_breakdown);
        var breakdownHtml = breakdown.length
            ? '<div style="display:flex;flex-wrap:wrap;gap:4px;margin-top:8px;">' + breakdown.map(function (s) {
                var sb = String(s.bias || '').toUpperCase();
                var sCls = /BULL/.test(sb) ? 'bias-bull' : (/BEAR/.test(sb) ? 'bias-bear' : 'bias-neutral');
                return '<span class="context-badge ' + sCls + '">' + escapeHtml(s.name) + ' (' + escapeHtml(s.doc_count) + ')</span>';
            }).join('') + '</div>'
            : '';

        var mentions = toArray(rawCtx.ticker_mentions);
        var mentionsHtml = mentions.length
            ? '<div class="section-label" style="margin-top:8px">Упоминания монет</div><div style="display:flex;flex-wrap:wrap;gap:4px;">' + mentions.map(function (m) {
                return '<span class="chip">' + escapeHtml(m.symbol) + ' · ' + escapeHtml(m.mentions) + '</span>';
            }).join('') + '</div>'
            : '';

        host.innerHTML = '<div class="card">' +
            '<div class="card-head"><span class="card-title">' + escapeHtml(channelTitle) + '</span>' +
            '<span class="context-badge ' + biasCls + '">' + escapeHtml(bias) + '</span></div>' +
            '<div class="context-summary">' + (ctx.summary ? escapeHtml(ctx.summary) : 'Контекст пока не загружен.') + '</div>' +
            breakdownHtml +
            '</div>' +
            '<div class="card"><div class="card-title">Ключевые уровни и упоминания</div>' +
            '<div class="section-label" style="margin-top:8px">BTC</div>' + levelsHtml(btcLevels) +
            '<div class="section-label" style="margin-top:8px">ETH</div>' + levelsHtml(ethLevels) +
            mentionsHtml +
            '<div class="section-label" style="margin-top:8px">Макро</div>' + macroHtml +
            '</div>' +
            '<div class="card"><div class="card-title">Свежие материалы</div>' + videosHtml + '</div>' +
            '<div class="roadmap-card"><a href="/knowledge/' + (state.accountId ? ('?account_id=' + encodeURIComponent(state.accountId)) : '') + '" data-account-link style="color:#93c5fd;text-decoration:none;"><strong>База знаний (RAG) →</strong></a><br>Фильтры, YouTube, RSS и загрузка файлов.</div>' +
            '<div class="roadmap-card"><a href="/agents/' + (state.accountId ? ('?account_id=' + encodeURIComponent(state.accountId)) : '') + '" data-account-link style="color:#93c5fd;text-decoration:none;"><strong>MCP Агенты (OpenCode / Hermes) →</strong></a><br>Подключение ИИ-агентов к терминалу.</div>';
    }

    function renderRightPanel() {
        $$('.panel-tab').forEach(function (tab) {
            tab.classList.toggle('active', tab.getAttribute('data-tab') === state.rightTab);
        });
        ['trade', 'strategy', 'context'].forEach(function (name) {
            var panel = $('#' + name + 'Panel');
            if (panel) panel.classList.toggle('hidden', name !== state.rightTab);
        });
        renderSignalCard();
        renderTicket();
        renderStrategy();
        renderContext();
    }

    /* ----------------------------------------------------------- dock      */

    function renderDock() {
        var b = state.bootstrap || {};
        var positions = toArray(b.open_positions);
        var signals = toArray(b.pending_proposals);
        var journal = toArray(b.closed_positions);

        var cp = $('#countPositions'); if (cp) cp.textContent = '(' + positions.length + ')';
        var cs = $('#countSignals'); if (cs) cs.textContent = '(' + signals.length + ')';
        var cj = $('#countJournal'); if (cj) cj.textContent = '(' + journal.length + ')';
        $$('#dockTabs [data-tab]').forEach(function (btn) {
            btn.classList.toggle('active', btn.getAttribute('data-tab') === state.bottomTab);
        });

        var host = $('#dockBody');
        if (!host) return;
        if (state.bottomTab === 'positions') host.innerHTML = positionsTable(positions);
        else if (state.bottomTab === 'signals') host.innerHTML = signalsTable(signals);
        else host.innerHTML = journalTable(journal);
    }

    function positionsTable(rows) {
        if (!rows.length) return '<div class="dock-empty">Открытых позиций нет</div>';
        var body = rows.map(function (p) {
            var id = escapeHtml(p.id);
            var pnl = Number(p.unrealized_pnl);
            var pnlCls = pnl >= 0 ? 'pnl-pos' : 'pnl-neg';
            var r = Number(p.r_multiple);
            var rText = isFinite(r) ? (r > 0 ? '+' : '') + r.toFixed(2) + 'R' : '—';
            var stop = p.stop_loss_price !== undefined && p.stop_loss_price !== null ? n4(p.stop_loss_price) : '—';
            return '<tr>' +
                '<td><span class="sym-link" data-action="focus-symbol" data-symbol="' + escapeHtml(p.symbol) + '">' + escapeHtml(p.symbol) + '</span></td>' +
                '<td>' + modeBadge(p.mode) + '</td>' +
                '<td>' + sideBadge(p.side) + '</td>' +
                '<td class="num">' + n4(p.entry_price) + '</td>' +
                '<td class="num">' + n4(p.current_price) + '</td>' +
                '<td class="num">' + stop + ' ' + statusBadge(p.stop_status) + '</td>' +
                '<td class="num">' + escapeHtml(rText) + '</td>' +
                '<td class="num ' + pnlCls + '">' + money(p.unrealized_pnl) + '</td>' +
                '<td><div class="cell-actions"><input id="exit-' + id + '" class="exit-input" type="number" step="any" placeholder="Цена выхода">' +
                '<button type="button" class="btn-term btn-term-danger btn-term-sm" data-action="close-position" data-id="' + id + '">Закрыть</button></div></td>' +
                '</tr>';
        }).join('');
        return '<table class="dock-table"><thead><tr>' +
            '<th>Пара</th><th>Режим</th><th>Сторона</th><th class="num">Вход</th><th class="num">Сейчас</th>' +
            '<th class="num">Стоп / статус</th><th class="num">R</th><th class="num">PnL $</th><th>Действие</th>' +
            '</tr></thead><tbody>' + body + '</tbody></table>';
    }

    function signalsTable(rows) {
        if (!rows.length) return '<div class="dock-empty">Активных сигналов нет</div>';
        var body = rows.map(function (p) {
            var reason = p.reason || p.strategy || '';
            var id = escapeHtml(p.id);
            return '<tr>' +
                '<td><span class="sym-link" data-action="focus-symbol" data-symbol="' + escapeHtml(p.symbol) + '">' + escapeHtml(p.symbol) + '</span></td>' +
                '<td>' + sideBadge(p.side) + '</td>' +
                '<td class="num">' + n4(p.entry_price) + '</td>' +
                '<td class="num">' + n4(p.stop_loss_price) + '</td>' +
                '<td class="num">' + money(p.size_usd) + '</td>' +
                '<td style="white-space:normal;max-width:320px">' + escapeHtml(reason) + '</td>' +
                '<td><div class="cell-actions">' +
                '<button type="button" class="btn-term btn-term-primary btn-term-sm" data-action="take-signal" data-id="' + id + '">Взять</button>' +
                '<button type="button" class="btn-term btn-term-ghost btn-term-sm" data-action="skip-signal" data-id="' + id + '">Пропустить</button>' +
                '</div></td>' +
                '</tr>';
        }).join('');
        return '<table class="dock-table"><thead><tr>' +
            '<th>Пара</th><th>Сторона</th><th class="num">Вход</th><th class="num">Стоп</th>' +
            '<th class="num">Размер $</th><th>Причина</th><th>Действие</th>' +
            '</tr></thead><tbody>' + body + '</tbody></table>';
    }

    function journalTable(rows) {
        if (!rows.length) return '<div class="dock-empty">Журнал сделок пуст</div>';
        var body = rows.map(function (p) {
            var pnl = Number(p.realized_pnl);
            var pnlCls = pnl >= 0 ? 'pnl-pos' : 'pnl-neg';
            var exit = p.exit_price !== undefined ? p.exit_price : p.current_price;
            return '<tr>' +
                '<td>' + escapeHtml(p.symbol) + '</td>' +
                '<td>' + modeBadge(p.mode) + '</td>' +
                '<td>' + sideBadge(p.side) + '</td>' +
                '<td class="num">' + n4(p.entry_price) + '</td>' +
                '<td class="num">' + n4(exit) + '</td>' +
                '<td class="num ' + pnlCls + '">' + money(p.realized_pnl) + '</td>' +
                '<td>' + escapeHtml(fmtTime(p.closed_at)) + '</td>' +
                '</tr>';
        }).join('');
        return '<table class="dock-table"><thead><tr>' +
            '<th>Пара</th><th>Режим</th><th>Сторона</th><th class="num">Вход</th>' +
            '<th class="num">Выход</th><th class="num">PnL $</th><th>Закрыта</th>' +
            '</tr></thead><tbody>' + body + '</tbody></table>';
    }

    /* -------------------------------------------------------- settings     */

    function renderSettings() {
        var b = state.bootstrap || {};
        var account = b.account || {};
        var policy = b.risk_policy || {};
        var gs = b.global_settings || {};

        var user = $('#drawerUser');
        if (user) user.textContent = state.username || 'Пользователь';

        var balance = $('#setBalance');
        if (balance && document.activeElement !== balance) balance.value = account.balance_usdt !== undefined ? String(account.balance_usdt) : '';
        var risk = $('#setRisk');
        if (risk && document.activeElement !== risk) risk.value = policy.max_risk_per_trade_pct !== undefined ? String(policy.max_risk_per_trade_pct) : '';
        if ($('#setExecutionMode')) $('#setExecutionMode').value = String(gs.execution_mode || 'SIGNALS');
        syncStrategyModeOptions($('#setStrategyMode'), gs.strategy_modes);
        if ($('#setStrategyMode')) $('#setStrategyMode').value = String(gs.strategy_mode || 'TRIPLE_SUPERTREND');
        if ($('#setChatId') && document.activeElement !== $('#setChatId')) $('#setChatId').value = String(gs.telegram_chat_id || '');
        if ($('#setAlerts')) $('#setAlerts').checked = !!gs.telegram_alerts_enabled;

        var token = $('#setBotToken');
        if (token) {
            token.value = '';
            token.placeholder = gs.telegram_configured ? '• • • • • • • • (сохранён)' : 'Введите токен бота';
        }

        $$('.staff-only-field').forEach(function (el) { el.disabled = !state.isStaff; });
        var hint = $('#staffHint');
        if (hint) {
            hint.textContent = state.isStaff
                ? 'Доступны глобальные режимы и настройки Telegram.'
                : 'Глобальные режимы и Telegram доступны только администратору (staff).';
        }
        var testBtn = $('#testTelegram');
        if (testBtn) testBtn.disabled = !state.isStaff;
    }

    /* --------------------------------------------------------- lifecycle   */

    function applyPrefsToControls() {
        $$('#timeframeSeg [data-tf]').forEach(function (btn) {
            btn.classList.toggle('active', btn.getAttribute('data-tf') === state.timeframe);
        });
        $$('#modePill [data-mode]').forEach(function (btn) {
            btn.classList.toggle('active', btn.getAttribute('data-mode') === state.tradeMode);
        });
        $$('#indicatorPopover input[data-ind]').forEach(function (box) {
            box.checked = state.indicators.indexOf(box.getAttribute('data-ind')) !== -1;
        });
        $$('.panel-tab').forEach(function (tab) {
            tab.classList.toggle('active', tab.getAttribute('data-tab') === state.rightTab);
        });
        $$('#dockTabs [data-tab]').forEach(function (btn) {
            btn.classList.toggle('active', btn.getAttribute('data-tab') === state.bottomTab);
        });
    }

    function renderAll() {
        preserveFocus(function () {
            renderTopbar();
            renderWatchlist();
            renderRightPanel();
            renderDock();
            renderSettings();
        });
    }

    function fillTicketFromMark() {
        var entry = $('#ticketEntry');
        if (!entry || (entry.value && entry.value !== '0')) return;
        var mark = (state.chartPayload && state.chartPayload.mark_price);
        if (mark === undefined || mark === null) {
            toArray((state.bootstrap || {}).watchlist).forEach(function (p) {
                if (p.symbol === state.symbol) mark = p.mark_price;
            });
        }
        var v = Number(mark);
        if (isFinite(v) && v > 0) entry.value = String(Number(v.toFixed(6)));
    }

    function loadChart() {
        var watchlist = toArray((state.bootstrap || {}).watchlist);
        var notice = $('#chartNotice');
        if (!watchlist.length) {
            state.chartPayload = {};
            if (chart && state.chartEngine === 'tradingview' && (state.bootstrap || {}).tv_symbol) {
                if (notice) notice.classList.add('hidden');
                chart.setEngine('tradingview', {
                    symbol: state.symbol,
                    exchange: activeExchangeId(),
                    timeframe: state.timeframe,
                    tv_symbol: state.bootstrap.tv_symbol
                });
            } else if (notice) {
                notice.textContent = 'Нет активных пар. Нажмите «Загрузить топ-пары (BTC/ETH/SOL…)» слева или выберите тикер через поиск.';
                notice.classList.remove('hidden');
            }
            renderRightPanel();
            return Promise.resolve();
        }
        var seq = ++chartLoadSeq;
        return apiGet(chartUrl()).then(function (payload) {
            if (seq !== chartLoadSeq) return;
            state.chartPayload = payload || {};
            if (chart) {
                if (state.chartEngine === 'tradingview' && !(state.bootstrap || {}).tv_symbol) {
                    state.chartEngine = 'lightweight';
                }
                chart.engine = state.chartEngine === 'tradingview' ? 'tradingview' : 'lightweight';
                chart.setIndicators(state.indicators);
                if (!payload.tv_symbol && (state.bootstrap || {}).tv_symbol) {
                    payload.tv_symbol = state.bootstrap.tv_symbol;
                }
                chart.render(payload || {});
            }
            fillTicketFromMark();
            renderRightPanel();
        }).catch(function (err) {
            if (seq !== chartLoadSeq) return;
            toast('Не удалось загрузить график: ' + err.message, 'error');
        });
    }

    function loadBootstrap() {
        var wl = $('#watchList');
        if (wl && !state.bootstrap) {
            wl.innerHTML = '<div class="rail-empty"><div class="muted">Загрузка тикеров…</div></div>';
        }
        return apiGet(bootstrapUrl()).then(function (b) {
            state.bootstrap = b || {};
            if (b && b.selected_symbol) state.symbol = b.selected_symbol;
            if (b && b.account && b.account.id) {
                state.accountId = b.account.id;
                if (window.NautilusNav) window.NautilusNav.syncAccountLinks(state.accountId);
            }
            var prefs = (b && b.preferences) || {};
            state.timeframe = prefs.timeframe || state.timeframe;
            state.chartEngine = prefs.chart_engine || state.chartEngine;
            state.tradeMode = prefs.trade_mode || state.tradeMode;
            state.bottomTab = prefs.bottom_tab || state.bottomTab;
            state.rightTab = prefs.right_tab || state.rightTab;
            if (Array.isArray(prefs.indicators)) state.indicators = prefs.indicators.slice();
            state.isStaff = !!(b && b.is_staff !== undefined ? b.is_staff : cfg.is_staff);
            applyPrefsToControls();
            renderAll();
            updateUrl();
            return loadChart();
        }).catch(function (err) {
            if (wl && !state.bootstrap) {
                wl.innerHTML = '<div class="rail-empty">' +
                    '<div style="margin-bottom:8px;">Не удалось загрузить тикеры: ' + escapeHtml(err.message || 'ошибка') + '</div>' +
                    '<button type="button" class="btn-term btn-term-primary btn-term-sm" id="retryBootstrapBtn" style="width:100%;">Повторить</button>' +
                    '</div>';
                var retryBtn = $('#retryBootstrapBtn');
                if (retryBtn) retryBtn.addEventListener('click', function () { loadBootstrap(); });
            }
            toast('Не удалось загрузить терминал: ' + err.message, 'error');
        });
    }

    var pollTimer = null;

    function poll() {
        if (!document.querySelector('.term-shell')) {
            // PJAX: терминал покинут — останавливаем polling сами.
            if (pollTimer) { window.clearInterval(pollTimer); pollTimer = null; }
            return;
        }
        if (document.hidden) return;
        apiGet(bootstrapUrl()).then(function (b) {
            if (!b) return;
            state.bootstrap = b;
            preserveFocus(function () {
                renderTopbar();
                renderWatchlist();
                renderRightPanel();
                renderDock();
            });
        }).catch(function () { /* silent background refresh */ });
    }

    function persistPrefs(patch) {
        var mySeq = ++prefsSeq;
        return apiPost(API.preferences, patch).then(function (r) {
            if (mySeq === prefsSeq && r && r.preferences) {
                var p = r.preferences;
                if (p.timeframe) state.timeframe = p.timeframe;
                if (p.chart_engine) state.chartEngine = p.chart_engine;
                if (p.trade_mode) state.tradeMode = p.trade_mode;
                if (p.bottom_tab) state.bottomTab = p.bottom_tab;
                if (p.right_tab) state.rightTab = p.right_tab;
                if (Array.isArray(p.indicators)) state.indicators = p.indicators.slice();
            }
            return r;
        }).catch(function (err) { toast(err.message, 'error'); });
    }

    /* -------------------------------------------------------- actions      */

    function activeExchangeId() {
        return ((state.bootstrap || {}).account || {}).exchange_id
            || (state.chartPayload || {}).exchange
            || 'bybit';
    }

    function focusSymbol(symbol) {
        if (!symbol) return;
        state.symbol = String(symbol);
        state.ticketSide = 'LONG';
        var entry = $('#ticketEntry');
        if (entry) entry.value = '';
        updateUrl();
        preserveFocus(function () {
            renderTopbar();
            renderWatchlist();
            renderRightPanel();
        });
        if (chart && state.chartEngine === 'tradingview') {
            chart.setEngine('tradingview', {
                symbol: state.symbol,
                exchange: activeExchangeId(),
                timeframe: state.timeframe
            });
        }
        loadChart().then(fillTicketFromMark);
    }

    function addMarket(symbol) {
        apiPost(API.watchlist, { action: 'add', account_id: state.accountId, symbol: symbol })
            .then(function (res) {
                hideMarketResults();
                var search = $('#railSearch');
                if (search) search.value = '';
                var addedSym = (res && res.pair && res.pair.symbol) ? res.pair.symbol : symbol;
                state.symbol = addedSym;
                if (chart && state.chartEngine === 'tradingview') {
                    chart.setEngine('tradingview', {
                        symbol: state.symbol,
                        exchange: activeExchangeId(),
                        timeframe: state.timeframe
                    });
                }
                toast('Тикер добавлен: ' + addedSym, 'success');
                return loadBootstrap();
            })
            .catch(function (err) { toast(err.message, 'error'); });
    }

    function removeWatch(symbol) {
        apiPost(API.watchlist, { action: 'remove', account_id: state.accountId, symbol: symbol })
            .then(function () { toast('Тикер убран из списка: ' + symbol, 'info'); return loadBootstrap(); })
            .catch(function (err) { toast(err.message, 'error'); });
    }

    function toggleFavorite(symbol) {
        var items = toArray((state.bootstrap || {}).watchlist);
        var item = items.find(function (p) { return p.symbol === symbol; });
        if (!item) return;
        var previous = !!item.is_favorite;
        item.is_favorite = !previous;
        renderWatchlist();

        favoriteSaveQueue = favoriteSaveQueue.catch(function () {}).then(function () {
            var favorites = items.filter(function (p) { return !!p.is_favorite; })
                .map(function (p) { return p.symbol; });
            return apiPost(API.preferences, {
                account_id: state.accountId,
                favorite_symbols: favorites
            });
        }).then(function (response) {
            var saved = response && response.preferences && response.preferences.favorite_symbols;
            if (!Array.isArray(saved)) return;
            var savedSet = new Set(saved);
            items.forEach(function (p) { p.is_favorite = savedSet.has(p.symbol); });
            renderWatchlist();
        }).catch(function (err) {
            item.is_favorite = previous;
            renderWatchlist();
            toast(err.message, 'error');
        });
        return favoriteSaveQueue;
    }

    function setTimeframe(tf) {
        if (!tf || tf === state.timeframe) return;
        state.timeframe = tf;
        $$('#timeframeSeg [data-tf]').forEach(function (btn) {
            btn.classList.toggle('active', btn.getAttribute('data-tf') === tf);
        });
        persistPrefs({ timeframe: tf }).then(loadChart);
    }

    function setMode(mode) {
        if (!mode || mode === state.tradeMode) return;
        state.tradeMode = mode;
        $$('#modePill [data-mode]').forEach(function (btn) {
            btn.classList.toggle('active', btn.getAttribute('data-mode') === mode);
        });
        renderTicket();
        renderSignalCard();
        persistPrefs({ trade_mode: mode });
    }

    function toggleTv() {
        var tvSymbol = (state.bootstrap || {}).tv_symbol;
        if (state.chartEngine !== 'tradingview' && !tvSymbol) {
            var tBtn = $('#tvToggle');
            if (tBtn) tBtn.title = 'TradingView недоступен для этой биржи';
            return;
        }
        state.chartEngine = state.chartEngine === 'tradingview' ? 'lightweight' : 'tradingview';
        var btn = $('#tvToggle');
        if (btn) btn.classList.toggle('active', state.chartEngine === 'tradingview');
        if (chart) {
            chart.setEngine(state.chartEngine, {
                symbol: state.symbol,
                exchange: activeExchangeId(),
                timeframe: state.timeframe,
                tv_symbol: tvSymbol
            });
        }
        persistPrefs({ chart_engine: state.chartEngine });
    }

    function takeSignal(id) {
        var body = { action: 'take_signal', proposal_id: id, mode: state.tradeMode };
        var entry = $('#overrideEntry'), stop = $('#overrideStop'), size = $('#overrideSize');
        if (entry && entry.value) body.actual_entry_price = Number(entry.value);
        if (stop && stop.value) body.actual_stop_loss = Number(stop.value);
        if (size && size.value) body.actual_size_usd = Number(size.value);
        apiPost(API.action, body)
            .then(function () { toast('Сигнал принят', 'success'); return loadBootstrap(); })
            .catch(function (err) { toast(err.message, 'error'); });
    }

    function skipSignal(id) {
        apiPost(API.action, { action: 'skip_signal', proposal_id: id })
            .then(function () { toast('Сигнал пропущен', 'info'); return loadBootstrap(); })
            .catch(function (err) { toast(err.message, 'error'); });
    }

    function submitTicket() {
        var entryEl = $('#ticketEntry'), stopEl = $('#ticketStop'), sizeEl = $('#ticketSize'), stepEl = $('#ticketStep');
        var entry = Number(entryEl && entryEl.value);
        var stop = Number(stopEl && stopEl.value);
        if (!(entry > 0)) { toast('Укажите цену входа', 'error'); return; }
        if (!(stop > 0)) { toast('Укажите стоп-лосс', 'error'); return; }
        if (state.ticketSide === 'LONG' && stop >= entry) { toast('Для LONG стоп должен быть ниже входа', 'error'); return; }
        if (state.ticketSide === 'SHORT' && stop <= entry) { toast('Для SHORT стоп должен быть выше входа', 'error'); return; }
        var body = {
            action: 'open_trade',
            account_id: state.accountId,
            symbol: state.symbol,
            side: state.ticketSide,
            mode: state.tradeMode,
            entry_price: entry,
            stop_loss: stop,
            trailing_step_r: Number(stepEl && stepEl.value) || 1.0
        };
        if (sizeEl && sizeEl.value) body.size_usd = Number(sizeEl.value);
        apiPost(API.action, body)
            .then(function () { toast('Сделка открыта', 'success'); return loadBootstrap(); })
            .catch(function (err) { toast(err.message, 'error'); });
    }

    function closePosition(id) {
        var body = { action: 'close_position', position_id: id };
        var input = document.getElementById('exit-' + id);
        if (input && input.value && Number(input.value) > 0) body.actual_exit_price = Number(input.value);
        apiPost(API.action, body)
            .then(function () { toast('Позиция закрыта', 'success'); return loadBootstrap(); })
            .catch(function (err) { toast(err.message, 'error'); });
    }

    function scan(kind) {
        var body = { action: kind === 'all' ? 'scan_all' : 'scan_pair', account_id: state.accountId };
        if (kind !== 'all') body.symbol = state.symbol;
        toast('Сканирование запущено…', 'info');
        apiPost(API.action, body)
            .then(function (r) {
                toast((r && (r.summary || r.message)) || 'Сканирование завершено', 'success');
                return loadBootstrap().then(loadChart);
            })
            .catch(function (err) { toast(err.message, 'error'); });
    }

    function saveSettings() {
        var body = { action: 'update_settings', account_id: state.accountId };
        var bal = $('#setBalance'), risk = $('#setRisk');
        if (bal && bal.value) body.balance_usdt = Number(bal.value);
        if (risk && risk.value) body.max_risk_per_trade_pct = Number(risk.value);
        if (state.isStaff) {
            var exec = $('#setExecutionMode'), strat = $('#setStrategyMode');
            var chat = $('#setChatId'), alerts = $('#setAlerts'), token = $('#setBotToken');
            if (exec) body.execution_mode = exec.value;
            if (strat) body.strategy_mode = strat.value;
            if (chat) body.telegram_chat_id = chat.value;
            if (alerts) body.telegram_alerts_enabled = !!alerts.checked;
            if (token && token.value) body.telegram_bot_token = token.value;
        }
        apiPost(API.action, body)
            .then(function () { toast('Настройки сохранены', 'success'); return loadBootstrap(); })
            .catch(function (err) { toast(err.message, 'error'); });
    }

    function testTelegram() {
        apiPost(API.action, { action: 'test_telegram' })
            .then(function (r) { toast((r && (r.message || (r.sent ? 'Тестовое сообщение отправлено' : 'Сообщение не отправлено'))) || 'Тестовое сообщение отправлено', 'success'); })
            .catch(function (err) { toast(err.message, 'error'); });
    }

    function toggleDock() {
        var dock = $('.term-dock');
        if (dock) dock.classList.toggle('collapsed');
    }

    function toggleRail() {
        var rail = $('.term-rail');
        if (rail) rail.classList.toggle('rail-open');
    }

    /* ------------------------------------------------------------ events   */

    function bindEvents() {
        var docClickHandler = function (ev) {
            var target = ev.target.closest('[data-action]');
            if (!target) {
                if ($('#indicatorPopover') && !ev.target.closest('#indicatorPopover') && !ev.target.closest('#indicatorBtn')) {
                    $('#indicatorPopover').classList.add('hidden');
                }
                if ($('#exchangePopover') && !ev.target.closest('#exchangePopover') && !ev.target.closest('#exchangeBtn')) {
                    $('#exchangePopover').classList.add('hidden');
                }
                if ($('#marketResults') && !ev.target.closest('#marketResults') && !ev.target.closest('#railSearch')) {
                    hideMarketResults();
                }
                return;
            }
            var action = target.getAttribute('data-action');
            var symbol = target.getAttribute('data-symbol');
            var id = target.getAttribute('data-id');

            switch (action) {
                case 'focus-symbol': focusSymbol(symbol); break;
                case 'remove-watch': ev.stopPropagation(); removeWatch(symbol); break;
                case 'toggle-favorite': ev.stopPropagation(); toggleFavorite(symbol); break;
                case 'add-market': addMarket(symbol); break;
                case 'seed-pool':
                    apiPost(API.watchlist, { action: 'seed_liquid_pool', account_id: state.accountId, limit: 8 })
                        .then(function (res) {
                            toast('Загружены топ-пары (' + toArray(res.activated).length + ')', 'success');
                            return loadBootstrap();
                        })
                        .catch(function (err) { toast(err.message, 'error'); });
                    break;
                case 'set-watch-filter':
                    state.watchFilter = target.getAttribute('data-filter') || 'all';
                    renderWatchlist();
                    break;
                case 'apply-card-to-ticket': {
                    var tc = (state.chartPayload || {}).trade_card;
                    var pl = tc && tc.plan;
                    if (pl && pl.entry) {
                        if (tc.verdict === 'SHORT' || tc.verdict === 'LONG') state.ticketSide = tc.verdict;
                        if ($('#ticketEntry')) $('#ticketEntry').value = String(pl.entry);
                        if ($('#ticketStop') && pl.stop_loss) $('#ticketStop').value = String(pl.stop_loss);
                        if ($('#ticketSize') && pl.size_usd) $('#ticketSize').value = String(pl.size_usd);
                        renderTicket();
                        toast('План подставлен в тикет', 'info');
                    }
                    break;
                }
                case 'set-tf': setTimeframe(target.getAttribute('data-tf')); break;
                case 'set-mode': setMode(target.getAttribute('data-mode')); break;
                case 'toggle-tv': toggleTv(); break;
                case 'set-panel-tab':
                    state.rightTab = target.getAttribute('data-tab');
                    renderRightPanel();
                    persistPrefs({ right_tab: state.rightTab });
                    break;
                case 'set-dock-tab':
                    state.bottomTab = target.getAttribute('data-tab');
                    renderDock();
                    persistPrefs({ bottom_tab: state.bottomTab });
                    break;
                case 'ticket-side':
                    state.ticketSide = target.getAttribute('data-side') === 'SHORT' ? 'SHORT' : 'LONG';
                    renderTicket();
                    break;
                case 'fill-market': fillTicketFromMark(); break;
                case 'submit-ticket': submitTicket(); break;
                case 'take-signal': takeSignal(id); break;
                case 'skip-signal': skipSignal(id); break;
                case 'scan-pair': scan('pair'); break;
                case 'scan-all': scan('all'); break;
                case 'close-position': closePosition(id); break;
                case 'toggle-dock': toggleDock(); break;
                case 'toggle-rail': toggleRail(); break;
                case 'save-settings': saveSettings(); break;
                case 'test-telegram': testTelegram(); break;
                default: break;
            }
        };
        // PJAX: при повторном заходе на терминал снимаем старый обработчик
        // (с closure на detached-DOM) и вешаем новый.
        if (window.__nautilusTermDocClick) {
            document.removeEventListener('click', window.__nautilusTermDocClick);
        }
        window.__nautilusTermDocClick = docClickHandler;
        document.addEventListener('click', docClickHandler);

        var search = $('#railSearch');
        if (search) {
            search.addEventListener('input', function () {
                var q = this.value.trim();
                window.clearTimeout(searchTimer);
                if (q.length < 2) { hideMarketResults(); return; }
                searchTimer = window.setTimeout(function () { searchMarkets(q); }, 300);
            });
        }

        var accountSelect = $('#accountSelect');
        if (accountSelect) {
            accountSelect.addEventListener('change', function () {
                state.accountId = this.value;
                if (window.NautilusNav) window.NautilusNav.syncAccountLinks(state.accountId);
                updateUrl();
                loadBootstrap();
            });
        }

        var myTickers = $('#myTickersSelect');
        if (myTickers) {
            myTickers.addEventListener('change', function () {
                focusSymbol(this.value);
            });
        }

        var indicatorBtn = $('#indicatorBtn');
        var popover = $('#indicatorPopover');
        if (indicatorBtn && popover) {
            indicatorBtn.addEventListener('click', function (ev) {
                ev.stopPropagation();
                popover.classList.toggle('hidden');
                if (!popover.classList.contains('hidden')) {
                    var rect = indicatorBtn.getBoundingClientRect();
                    popover.style.left = Math.max(8, rect.left) + 'px';
                    popover.style.right = 'auto';
                }
            });
            $$('input[data-ind]', popover).forEach(function (box) {
                box.addEventListener('change', function () {
                    state.indicators = $$('input[data-ind]:checked', popover).map(function (b) {
                        return b.getAttribute('data-ind');
                    });
                    var prefsPatch = { indicators: state.indicators };
                    if (box.checked && state.chartEngine === 'tradingview') {
                        state.chartEngine = 'lightweight';
                        prefsPatch.chart_engine = 'lightweight';
                        var tvBtn = $('#tvToggle');
                        if (tvBtn) tvBtn.classList.remove('active');
                        if (chart) chart.setEngine('lightweight', {});
                        toast('Переключено на локальный график для отображения индикаторов Nautilus', 'info');
                    }
                    if (chart) chart.setIndicators(state.indicators);
                    window.clearTimeout(indSaveTimer);
                    indSaveTimer = window.setTimeout(function () {
                        persistPrefs(prefsPatch).then(loadChart);
                    }, 180);
                });
            });
        }

        var settingsBtn = $('#settingsBtn');
        if (settingsBtn) {
            settingsBtn.addEventListener('click', function () {
                renderSettings();
                if (window.bootstrap && bootstrap.Offcanvas) {
                    bootstrap.Offcanvas.getOrCreateInstance(document.getElementById('settingsDrawer')).show();
                }
            });
        }

        // Multi-exchange CCXT switcher (zero API keys)
        var exBtn = $('#exchangeBtn');
        var exPop = $('#exchangePopover');
        var exSearch = $('#exchangeSearch');
        var exList = $('#exchangeList');
        function loadExchanges(q) {
            if (!exList) return;
            apiGet('/api/terminal/exchanges/?q=' + encodeURIComponent(q || ''))
                .then(function (d) {
                    var list = toArray(d.exchanges);
                    exList.innerHTML = list.map(function (ex) {
                        return '<button type="button" class="market-item" data-switch-ex="' + escapeHtml(ex) + '">' +
                            '<span class="sym">' + escapeHtml(ex.toUpperCase()) + '</span>' +
                            '<span class="add">Открыть</span></button>';
                    }).join('') || '<div class="muted" style="font-size:11px;padding:6px;">Не найдено</div>';
                }).catch(function () {});
        }
        if (exBtn && exPop) {
            exBtn.addEventListener('click', function (ev) {
                ev.stopPropagation();
                exPop.classList.toggle('hidden');
                if (!exPop.classList.contains('hidden')) {
                    var rect = exBtn.getBoundingClientRect();
                    exPop.style.left = Math.max(8, rect.left) + 'px';
                    exPop.style.top = (rect.bottom + 6) + 'px';
                    loadExchanges(exSearch ? exSearch.value : '');
                    if (exSearch) exSearch.focus();
                }
            });
        }
        if (exSearch) {
            exSearch.addEventListener('input', function () { loadExchanges(this.value.trim()); });
        }
        if (exList) {
            exList.addEventListener('click', function (ev) {
                var btn = ev.target.closest('[data-switch-ex]');
                if (!btn) return;
                var exId = btn.getAttribute('data-switch-ex');
                if (exPop) exPop.classList.add('hidden');
                apiPost('/api/terminal/exchange-switch/', { exchange_id: exId })
                    .then(function (res) {
                        if (res && res.account && res.account.id) {
                            state.accountId = res.account.id;
                            if (window.NautilusNav) window.NautilusNav.syncAccountLinks(state.accountId);
                            updateUrl();
                            toast('Биржа переключена: ' + exId.toUpperCase(), 'success');
                            return loadBootstrap();
                        }
                    })
                    .catch(function (err) { toast(err.message, 'error'); });
            });
        }

        // Live RAG search in Context tab
        var ragForm = $('#termRagForm');
        if (ragForm) {
            ragForm.addEventListener('submit', function (ev) {
                ev.preventDefault();
                var inp = $('#termRagInput');
                var box = $('#termRagResults');
                if (!box) return;
                var q = inp ? inp.value.trim() : '';
                apiGet('/api/knowledge/search/?q=' + encodeURIComponent(q) + '&limit=5')
                    .then(function (d) {
                        var rows = toArray(d.results);
                        box.innerHTML = rows.length ? rows.map(function (r) {
                            return '<div style="padding:7px 9px;background:var(--bg-canvas);border:1px solid var(--border);border-radius:6px;font-size:11.5px;">' +
                                '<div style="font-weight:600;margin-bottom:2px;">' + escapeHtml(r.title) + ' <span class="muted">(' + escapeHtml(r.source) + ')</span></div>' +
                                '<div class="muted">' + escapeHtml(r.snippet) + '</div>' +
                                '</div>';
                        }).join('') : '<div class="muted" style="font-size:11.5px;">Ничего не найдено</div>';
                    })
                    .catch(function (err) { toast(err.message, 'error'); });
            });
        }
    }

    /* --------------------------------------------------------------- init   */

    function init() {
        if (!window.NautilusChart) {
            toast('Не загружен модуль графика terminal/chart.js', 'error');
        } else {
            chart = new window.NautilusChart({});
        }
        bindEvents();
        loadBootstrap().then(function () {
            if (!document.querySelector('.term-shell')) return;
            pollTimer = window.setInterval(poll, 60000);
        });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
