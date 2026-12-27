/*
 * Nautilus Terminal — chart layer.
 *
 * IMPORTANT: this file targets TradingView Lightweight Charts **v4.2.1**
 * (static/js/lightweight-charts.js). It deliberately uses ONLY the v4 API:
 *   createChart, addCandlestickSeries, addLineSeries, addHistogramSeries,
 *   createPriceLine / removePriceLine, setMarkers, timeScale subscriptions.
 * Never use the v5 generic series factory — it does not exist here and throws.
 */
(function () {
    'use strict';

    var LC = window.LightweightCharts || null;

    var C = {
        long: '#26a69a',
        short: '#ef5350',
        focus: '#3b82f6',
        warn: '#f59e0b',
        text: '#e6edf3',
        muted: '#8b95a7',
        grid: '#1e2433',
        canvas: '#0b0e14',
        border: '#262c3a',
        ema20: '#60a5fa',
        ema50: '#f59e0b',
        ema200: '#e2e8f0',
        bb: '#64748b',
        dc: '#818cf8',
        rsi: '#a78bfa',
        wt1: '#22d3ee',
        wt2: '#f472b6',
        alts: '#38bdf8',
        safety: '#fbbf24',
        t01: '#c084fc'
    };

    // Timeframe -> TradingView Embed interval.
    var TF_TV = { '15m': '15', '1h': '60', '4h': '240', '12h': '720', '1d': 'D' };

    var EXCHANGE_TV = {
        bybit: 'BYBIT', binance: 'BINANCE', okx: 'OKX', bitget: 'BITGET',
        gate: 'GATEIO', gateio: 'GATEIO', kucoin: 'KUCOIN', kraken: 'KRAKEN',
        mexc: 'MEXC', huobi: 'HUOBI', bitfinex: 'BITFINEX', coinbase: 'COINBASE'
    };

    var OVERLAY_STYLE = {
        ema20:   { label: 'EMA20',   color: C.ema20,  width: 1,   dashed: false },
        ema50:   { label: 'EMA50',   color: C.ema50,  width: 1.5, dashed: false },
        ema200:  { label: 'EMA200',  color: C.ema200, width: 2,   dashed: false },
        st_1:    { label: 'ST1',     color: C.long,   width: 1,   dashed: false },
        st_2:    { label: 'ST2',     color: C.long,   width: 1.5, dashed: false },
        st_3:    { label: 'ST3',     color: C.long,   width: 2,   dashed: false },
        bb_upper:{ label: 'BB↑',     color: C.bb,     width: 1,   dashed: true },
        bb_mid:  { label: 'BB',      color: C.bb,     width: 1,   dashed: false },
        bb_lower:{ label: 'BB↓',     color: C.bb,     width: 1,   dashed: true },
        dc_upper:{ label: 'DC↑',     color: C.dc,     width: 1,   dashed: true },
        dc_lower:{ label: 'DC↓',     color: C.dc,     width: 1,   dashed: true },
        alts_vwma:  { label: 'ALTS89',  color: C.alts,   width: 1.5, dashed: false },
        alts_upper: { label: 'ALTS-50%',color: C.long,   width: 1.5, dashed: true },
        alts_lower: { label: 'ALTS Fib',color: C.short,  width: 1,   dashed: true },
        st_sma12:   { label: 'SMA12',   color: C.safety, width: 1.5, dashed: false },
        st_short1:  { label: 'ST+13%',  color: C.warn,   width: 1,   dashed: true },
        st_short2:  { label: 'ST+27%',  color: C.short,  width: 1.5, dashed: true },
        st_long1:   { label: 'ST-9%',   color: C.long,   width: 1,   dashed: true },
        st_long2:   { label: 'ST-19%',  color: C.long,   width: 1.5, dashed: true },
        t01_vwma:   { label: 'T01 40',  color: C.t01,    width: 1.5, dashed: false },
        t01_u1:     { label: 'T01×1.41',color: C.warn,   width: 1,   dashed: true },
        t01_u2:     { label: 'T01×1.89',color: C.short,  width: 1.5, dashed: true },
        t01_l1:     { label: 'T01÷1.41',color: C.long,   width: 1,   dashed: true },
        t01_l2:     { label: 'T01÷1.89',color: C.long,   width: 1.5, dashed: true }
    };

    var SUB_STYLE = {
        rsi14: { label: 'RSI14', color: C.rsi, width: 1.5 },
        wt1:   { label: 'WT1',   color: C.wt1, width: 1.5 },
        wt2:   { label: 'WT2',   color: C.wt2, width: 1.5 }
    };

    function lineStyle(name) {
        if (LC && LC.LineStyle && LC.LineStyle[name] !== undefined) {
            return LC.LineStyle[name];
        }
        return name === 'Dashed' ? 2 : 0;
    }

    function toLineStyle(value, fallbackName) {
        if (value === 0 || value === 1 || value === 2 || value === 3) return value;
        if (typeof value === 'string') {
            var upper = value.toUpperCase();
            if (upper === 'DASHED' || upper === 'DOTTED') return lineStyle('Dashed');
            if (upper === 'SOLID') return lineStyle('Solid');
            if (upper === 'SPARSE_DOTTED') return lineStyle('SparseDotted');
        }
        return lineStyle(fallbackName || 'Solid');
    }

    function fmt(n) {
        var v = Number(n);
        if (!isFinite(v)) return '—';
        var av = Math.abs(v);
        if (av >= 100) return v.toFixed(2);
        if (av >= 1) return v.toFixed(4);
        if (av >= 0.01) return v.toFixed(5);
        return v.toFixed(6);
    }

    function priceFormatFor(candles) {
        var last = Array.isArray(candles) && candles.length ? candles[candles.length - 1] : null;
        var v = last ? Math.abs(Number(last.close)) : 0;
        if (isFinite(v) && v >= 100) return { type: 'price', precision: 2, minMove: 0.01 };
        if (isFinite(v) && v >= 1) return { type: 'price', precision: 4, minMove: 0.0001 };
        if (isFinite(v) && v >= 0.01) return { type: 'price', precision: 5, minMove: 0.00001 };
        return { type: 'price', precision: 6, minMove: 0.000001 };
    }

    function fmtVol(n) {
        var v = Number(n);
        if (!isFinite(v)) return '—';
        if (Math.abs(v) >= 1000000) return (v / 1000000).toFixed(2) + 'M';
        if (Math.abs(v) >= 1000) return (v / 1000).toFixed(2) + 'K';
        return v.toFixed(2);
    }

    function asNum(value) {
        var n = Number(value);
        return isFinite(n) ? n : null;
    }

    function normalizePoints(data, style) {
        if (!Array.isArray(data)) return [];
        var out = [];
        for (var i = 0; i < data.length; i++) {
            var p = data[i];
            if (!p) continue;
            var t = asNum(p.time);
            var v = asNum(p.value !== undefined ? p.value : p.close);
            if (t === null || v === null) continue;
            var point = { time: t, value: v };
            if (p.color) point.color = String(p.color);
            else if (style && style.color) point.color = style.color;
            out.push(point);
        }
        return out;
    }

    function normalizeCandles(data) {
        if (!Array.isArray(data)) return [];
        var out = [];
        for (var i = 0; i < data.length; i++) {
            var c = data[i];
            if (!c) continue;
            var t = asNum(c.time);
            var o = asNum(c.open), h = asNum(c.high), l = asNum(c.low), cl = asNum(c.close);
            if (t === null || o === null || h === null || l === null || cl === null) continue;
            out.push({ time: t, open: o, high: h, low: l, close: cl });
        }
        return out;
    }

    function NautilusChart(options) {
        options = options || {};
        this.el = {
            stage: document.getElementById(options.stageId || 'chartStage'),
            main: document.getElementById(options.mainId || 'lwChartContainer'),
            sub: document.getElementById(options.subId || 'subpaneContainer'),
            tv: document.getElementById(options.tvId || 'tvEmbedContainer'),
            legend: document.getElementById(options.legendId || 'chartLegend'),
            notice: document.getElementById(options.noticeId || 'chartNotice')
        };

        this.engine = 'lightweight';
        this.chart = null;
        this.subChart = null;
        this.candleSeries = null;
        this.volumeSeries = null;
        this.overlaySeries = {};
        this.subSeries = {};
        this.priceLines = [];
        this.markers = [];
        this.payload = null;
        this.symbol = '';
        this.exchange = '';
        this.timeframe = '4h';
        this.enabledIndicators = [];
        this.overlayLast = {};
        this.legendNodes = {};
        this.tvWidget = null;
        this._syncGuard = false;
        this._tvRetry = 0;
        this._resizeObserver = null;

        this._buildLegend();
        this._observeResize();
    }

    /* -------------------------------------------------------------- legend */

    NautilusChart.prototype._buildLegend = function () {
        var legend = this.el.legend;
        if (!legend) return;
        // Static structure only — no dynamic data in innerHTML.
        legend.innerHTML = '';
        this.legendNodes = {};
        var self = this;
        function add(key, cls) {
            var span = document.createElement('span');
            span.className = 'lg-item' + (cls ? ' ' + cls : '');
            legend.appendChild(span);
            self.legendNodes[key] = span;
        }
        add('sym', 'lg-sym');
        add('ohlc');
        add('vol');
        Object.keys(OVERLAY_STYLE).forEach(function (k) { add(k); });
    };

    NautilusChart.prototype._setLegendText = function (key, text) {
        var node = this.legendNodes[key];
        if (node) node.textContent = text || '';
    };

    NautilusChart.prototype._renderLegendStatic = function () {
        this._setLegendText('sym', this.symbol || '—');
        var candles = (this.payload && this.payload.candles) || [];
        if (candles.length) {
            var last = candles[candles.length - 1];
            this._setLegendText('ohlc', 'C ' + fmt(last.close));
        } else {
            this._setLegendText('ohlc', 'Нет данных');
        }
        this._setLegendText('vol', '');
        var self = this;
        Object.keys(OVERLAY_STYLE).forEach(function (k) {
            var last = self.overlayLast[k];
            self._setLegendText(k, last !== undefined ? OVERLAY_STYLE[k].label + ' ' + fmt(last) : '');
        });
    };

    NautilusChart.prototype._subscribeCrosshair = function () {
        if (!this.chart || !this.chart.subscribeCrosshairMove) return;
        var self = this;
        this.chart.subscribeCrosshairMove(function (param) {
            var d = null;
            if (param && param.seriesData && typeof param.seriesData.get === 'function') {
                d = param.seriesData.get(self.candleSeries);
            }
            if (!d || typeof d.open !== 'number') {
                self._renderLegendStatic();
                return;
            }
            self._setLegendText('sym', self.symbol || '—');
            self._setLegendText('ohlc', 'O ' + fmt(d.open) + '  H ' + fmt(d.high) + '  L ' + fmt(d.low) + '  C ' + fmt(d.close));
            var vol = param.seriesData.get(self.volumeSeries);
            self._setLegendText('vol', vol && typeof vol.value === 'number' ? 'Vol ' + fmtVol(vol.value) : '');
            Object.keys(OVERLAY_STYLE).forEach(function (k) {
                var s = self.overlaySeries[k];
                var sd = s ? param.seriesData.get(s) : null;
                self._setLegendText(k, sd && typeof sd.value === 'number'
                    ? OVERLAY_STYLE[k].label + ' ' + fmt(sd.value)
                    : '');
            });
        });
    };

    /* ---------------------------------------------------------- base setup */

    NautilusChart.prototype._baseOptions = function (width, height) {
        return {
            width: width || 600,
            height: height || 320,
            layout: {
                background: C.canvas,
                textColor: C.muted,
                fontSize: 11,
                fontFamily: '-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif'
            },
            grid: {
                vertLines: { color: C.grid },
                horzLines: { color: C.grid }
            },
            crosshair: {
                mode: LC && LC.CrosshairMode ? LC.CrosshairMode.Normal : 0,
                vertLine: { color: '#394152', width: 1, style: lineStyle('Dashed'), labelBackgroundColor: '#1b202d' },
                horzLine: { color: '#394152', width: 1, style: lineStyle('Dashed'), labelBackgroundColor: '#1b202d' }
            },
            rightPriceScale: {
                borderColor: C.border,
                scaleMargins: { top: 0.10, bottom: 0.24 }
            },
            timeScale: {
                borderColor: C.border,
                timeVisible: true,
                secondsVisible: false,
                rightOffset: 3
            },
            handleScroll: true,
            handleScale: true
        };
    };

    NautilusChart.prototype._destroyChart = function () {
        if (this.chart) {
            try { this.chart.remove(); } catch (e) { /* noop */ }
            this.chart = null;
        }
        if (this.subChart) {
            try { this.subChart.remove(); } catch (e) { /* noop */ }
            this.subChart = null;
        }
        this.candleSeries = null;
        this.volumeSeries = null;
        this.overlaySeries = {};
        this.subSeries = {};
        this.priceLines = [];
        this.markers = [];
        this.overlayLast = {};
    };

    NautilusChart.prototype._fallback = function (message) {
        var el = this.el.main;
        if (!el) return;
        var box = el.querySelector('.chart-fallback');
        if (!box) {
            box = document.createElement('div');
            box.className = 'chart-fallback';
            el.appendChild(box);
        }
        box.textContent = message || 'График недоступен';
    };

    NautilusChart.prototype._clearFallback = function () {
        var el = this.el.main;
        if (!el) return;
        var box = el.querySelector('.chart-fallback');
        if (box && box.parentNode) box.parentNode.removeChild(box);
    };

    /* -------------------------------------------------------------- render */

    NautilusChart.prototype.render = function (payload) {
        this.payload = payload || {};
        this.symbol = this.payload.symbol || this.symbol;
        this.exchange = this.payload.exchange || this.exchange;
        this.timeframe = this.payload.timeframe || this.timeframe;

        if (this.engine === 'tradingview') {
            this._showTv({
                symbol: this.symbol,
                exchange: this.exchange,
                timeframe: this.timeframe,
                tv_symbol: this.payload.tv_symbol || null
            });
            this._updateNotice();
            return;
        }
        this._clearFallback();
        this._renderLightweight();
    };

    NautilusChart.prototype._renderLightweight = function () {
        if (!LC) {
            this._fallback('Не удалось загрузить библиотеку графиков (lightweight-charts.js)');
            return;
        }
        var el = this.el.main;
        if (!el) return;

        this._destroyChart();
        this.chart = LC.createChart(el, this._baseOptions(el.clientWidth, el.clientHeight));

        var normCandles = normalizeCandles(this.payload.candles);
        var pf = priceFormatFor(normCandles);

        // --- main candlestick series ---------------------------------------
        this.candleSeries = this.chart.addCandlestickSeries({
            upColor: C.long,
            downColor: C.short,
            borderVisible: false,
            wickUpColor: C.long,
            wickDownColor: C.short,
            priceLineVisible: true,
            lastValueVisible: true,
            priceFormat: pf
        });
        this.candleSeries.setData(normCandles);

        // --- volume histogram on bottom 18% of the main pane ---------------
        this.volumeSeries = this.chart.addHistogramSeries({
            priceFormat: { type: 'volume' },
            priceScaleId: 'vol',
            lastValueVisible: false,
            priceLineVisible: false
        });
        this.chart.priceScale('vol').applyOptions({
            scaleMargins: { top: 0.82, bottom: 0 }
        });
        var sub = this.payload.subpanes || {};
        this.volumeSeries.setData(normalizePoints(sub.volume, { color: C.long }));

        // --- overlay line series -------------------------------------------
        var overlays = this.payload.overlays || {};
        var self = this;
        Object.keys(OVERLAY_STYLE).forEach(function (key) {
            var data = overlays[key];
            if (!Array.isArray(data) || !data.length) return;
            var style = OVERLAY_STYLE[key];
            var series = self.chart.addLineSeries({
                color: style.color,
                lineWidth: style.width,
                lineStyle: lineStyle(style.dashed ? 'Dashed' : 'Solid'),
                priceLineVisible: false,
                lastValueVisible: false,
                crosshairMarkerVisible: true,
                priceFormat: pf
            });
            var points = normalizePoints(data, style);
            series.setData(points);
            self.overlaySeries[key] = series;
            if (points.length) self.overlayLast[key] = points[points.length - 1].value;
        });

        // --- on-chart price lines & markers --------------------------------
        this._applyPriceLines(this.payload.price_lines || []);
        var mergedMarkers = (this.payload.markers || []).concat(this.payload.pattern_markers || []);
        this._applyMarkers(mergedMarkers);

        // --- chart figures (triangles, flags, H&S, double, diamond) --------
        this._renderChartPatterns(this.payload.chart_patterns || []);

        // --- 5Y empirical forecast cone (P10 / P25 / P50 / P75 / P90) ------
        this._renderForecastCone(this.payload.forecast_cone || null);

        // --- Multi-factor Macro+Narrative scenario cone --------------------
        this._renderMacroForecastCone(this.payload.macro_forecast_cone || null);

        // --- lower oscillator sub-pane -------------------------------------
        this._renderSubpane(sub);

        this._subscribeCrosshair();
        this._renderLegendStatic();
        this._updateNotice();
        this.resize();

        try {
            if (normCandles.length > 180) {
                this.chart.timeScale().setVisibleLogicalRange({
                    from: normCandles.length - 160,
                    to: normCandles.length + 6
                });
            } else {
                this.chart.timeScale().fitContent();
            }
        } catch (e) { /* noop */ }
        this._syncRangeMainToSub();
    };

    NautilusChart.prototype._applyPriceLines = function (lines) {
        if (!this.candleSeries) return;
        var self = this;
        this.priceLines.forEach(function (line) {
            try { self.candleSeries.removePriceLine(line); } catch (e) { /* noop */ }
        });
        this.priceLines = [];
        if (!Array.isArray(lines)) return;
        lines.forEach(function (p) {
            if (!p) return;
            var price = asNum(p.price !== undefined ? p.price : p.value);
            if (price === null) return;
            var line = self.candleSeries.createPriceLine({
                price: price,
                color: p.color || C.warn,
                lineWidth: asNum(p.lineWidth) !== null ? Number(p.lineWidth) : 1,
                lineStyle: toLineStyle(p.lineStyle, p.dashed ? 'Dashed' : 'Solid'),
                axisLabelVisible: p.axisLabelVisible !== false,
                title: p.title !== undefined && p.title !== null ? String(p.title) : (p.label !== undefined && p.label !== null ? String(p.label) : '')
            });
            self.priceLines.push(line);
        });
    };

    NautilusChart.prototype._applyMarkers = function (markers) {
        if (!this.candleSeries || !this.candleSeries.setMarkers) return;
        if (!Array.isArray(markers) || !markers.length) {
            this.candleSeries.setMarkers([]);
            return;
        }
        var out = [];
        markers.forEach(function (m) {
            if (!m) return;
            var t = asNum(m.time);
            if (t === null) return;
            out.push({
                time: t,
                position: m.position || 'belowBar',
                color: m.color || C.focus,
                shape: m.shape || 'arrowUp',
                text: m.text !== undefined && m.text !== null ? String(m.text) : ''
            });
        });
        out.sort(function (a, b) { return a.time - b.time; });
        this.candleSeries.setMarkers(out);
    };

    NautilusChart.prototype._renderChartPatterns = function (patterns) {
        if (!this.chart || !Array.isArray(patterns) || !patterns.length) return;
        var self = this;
        patterns.forEach(function (fig, fIdx) {
            if (!fig) return;
            var color = fig.side === 'LONG' ? C.long : (fig.side === 'SHORT' ? C.short : C.warn);
            (fig.lines || []).forEach(function (seg, sIdx) {
                if (!Array.isArray(seg) || seg.length < 2) return;
                var pts = [];
                seg.forEach(function (pt) {
                    var t = asNum(pt && pt.time);
                    var v = asNum(pt && pt.value);
                    if (t !== null && v !== null) pts.push({ time: t, value: v });
                });
                pts.sort(function (a, b) { return a.time - b.time; });
                // Deduplicate identical timestamps required by Lightweight Charts v4
                var clean = [];
                pts.forEach(function (p) {
                    if (!clean.length || clean[clean.length - 1].time < p.time) clean.push(p);
                });
                if (clean.length < 2) return;
                var s = self.chart.addLineSeries({
                    color: color,
                    lineWidth: 2,
                    lineStyle: lineStyle('Solid'),
                    priceLineVisible: false,
                    lastValueVisible: false,
                    crosshairMarkerVisible: false
                });
                s.setData(clean);
                self.overlaySeries['fig_' + fIdx + '_' + sIdx] = s;
            });
            if (self.candleSeries && asNum(fig.target_price) !== null) {
                self.priceLines.push(self.candleSeries.createPriceLine({
                    price: Number(fig.target_price),
                    color: color,
                    lineWidth: 1,
                    lineStyle: lineStyle('Dashed'),
                    axisLabelVisible: true,
                    title: 'Цель · ' + String(fig.label || fig.name || '')
                }));
            }
            if (self.candleSeries && asNum(fig.invalidation_price) !== null) {
                self.priceLines.push(self.candleSeries.createPriceLine({
                    price: Number(fig.invalidation_price),
                    color: C.muted,
                    lineWidth: 1,
                    lineStyle: lineStyle('Dotted'),
                    axisLabelVisible: false,
                    title: 'Отмена'
                }));
            }
        });
    };

    NautilusChart.prototype._renderForecastCone = function (cone) {
        if (!this.chart || !cone || !cone.available || !Array.isArray(cone.points) || cone.points.length < 2) return;
        var self = this;
        var specs = [
            { key: 'p50', color: '#3b82f6', width: 2, style: 'Solid', lastVal: true },
            { key: 'p75', color: 'rgba(14,203,129,0.75)', width: 1, style: 'Dashed', lastVal: false },
            { key: 'p25', color: 'rgba(246,70,93,0.75)', width: 1, style: 'Dashed', lastVal: false },
            { key: 'p90', color: 'rgba(14,203,129,0.38)', width: 1, style: 'Dotted', lastVal: false },
            { key: 'p10', color: 'rgba(246,70,93,0.38)', width: 1, style: 'Dotted', lastVal: false }
        ];
        specs.forEach(function (sp) {
            var pts = [];
            cone.points.forEach(function (pt) {
                var t = asNum(pt && pt.time);
                var v = asNum(pt && pt[sp.key]);
                if (t !== null && v !== null) pts.push({ time: t, value: v });
            });
            if (pts.length < 2) return;
            var series = self.chart.addLineSeries({
                color: sp.color,
                lineWidth: sp.width,
                lineStyle: lineStyle(sp.style),
                priceLineVisible: false,
                lastValueVisible: sp.lastVal,
                crosshairMarkerVisible: sp.key === 'p50',
                title: sp.key === 'p50' ? '5Y P50' : ''
            });
            series.setData(pts);
            self.overlaySeries['cone_' + sp.key] = series;
        });
    };

    NautilusChart.prototype._renderMacroForecastCone = function (cone) {
        if (!this.chart || !cone || !cone.available || !Array.isArray(cone.points) || cone.points.length < 2) return;
        var self = this;
        var specs = [
            { key: 'p50', color: '#f59e0b', width: 2, style: 'Dashed', lastVal: true },
            { key: 'p75', color: 'rgba(6,182,212,0.75)', width: 1, style: 'Dashed', lastVal: false },
            { key: 'p25', color: 'rgba(249,115,22,0.75)', width: 1, style: 'Dashed', lastVal: false },
            { key: 'p90', color: 'rgba(6,182,212,0.35)', width: 1, style: 'Dotted', lastVal: false },
            { key: 'p10', color: 'rgba(249,115,22,0.35)', width: 1, style: 'Dotted', lastVal: false }
        ];
        specs.forEach(function (sp) {
            var pts = [];
            cone.points.forEach(function (pt) {
                var t = asNum(pt && pt.time);
                var v = asNum(pt && pt[sp.key]);
                if (t !== null && v !== null) pts.push({ time: t, value: v });
            });
            if (pts.length < 2) return;
            var series = self.chart.addLineSeries({
                color: sp.color,
                lineWidth: sp.width,
                lineStyle: lineStyle(sp.style),
                priceLineVisible: false,
                lastValueVisible: sp.lastVal,
                crosshairMarkerVisible: sp.key === 'p50',
                title: sp.key === 'p50' ? 'Макро P50' : ''
            });
            series.setData(pts);
            self.overlaySeries['macro_cone_' + sp.key] = series;
        });
    };

    /* ------------------------------------------------------------- subpane */

    NautilusChart.prototype._renderSubpane = function (sub) {
        sub = sub || {};
        var hasRsi = Array.isArray(sub.rsi14) && sub.rsi14.length > 0;
        var hasWt = (Array.isArray(sub.wt1) && sub.wt1.length > 0) ||
                    (Array.isArray(sub.wt2) && sub.wt2.length > 0);

        var el = this.el.sub;
        if (!el) return;

        if (!hasRsi && !hasWt) {
            el.classList.add('hidden');
            if (this.subChart) {
                try { this.subChart.remove(); } catch (e) { /* noop */ }
                this.subChart = null;
                this.subSeries = {};
            }
            return;
        }
        el.classList.remove('hidden');

        if (this.subChart) {
            try { this.subChart.remove(); } catch (e) { /* noop */ }
            this.subChart = null;
            this.subSeries = {};
        }

        this.subChart = LC.createChart(el, this._baseOptions(el.clientWidth, el.clientHeight));
        this.subChart.applyOptions({
            rightPriceScale: { borderColor: C.border, scaleMargins: { top: 0.10, bottom: 0.10 } },
            timeScale: { borderColor: C.border, timeVisible: true, secondsVisible: false, rightOffset: 3 }
        });
        var self = this;

        if (hasRsi) {
            var rsi = this.subChart.addLineSeries({
                color: SUB_STYLE.rsi14.color,
                lineWidth: SUB_STYLE.rsi14.width,
                priceLineVisible: false,
                lastValueVisible: true,
                crosshairMarkerVisible: true
            });
            rsi.setData(normalizePoints(sub.rsi14, SUB_STYLE.rsi14));
            [70, 30].forEach(function (price) {
                rsi.createPriceLine({
                    price: price,
                    color: 'rgba(245,158,11,0.55)',
                    lineWidth: 1,
                    lineStyle: lineStyle('Dashed'),
                    axisLabelVisible: true,
                    title: String(price)
                });
            });
            this.subSeries.rsi14 = rsi;
        }

        if (hasWt) {
            if (Array.isArray(sub.wt1) && sub.wt1.length) {
                var wt1 = this.subChart.addLineSeries({
                    color: SUB_STYLE.wt1.color,
                    lineWidth: SUB_STYLE.wt1.width,
                    priceLineVisible: false,
                    lastValueVisible: true
                });
                wt1.setData(normalizePoints(sub.wt1, SUB_STYLE.wt1));
                [60, 0, -60].forEach(function (price) {
                    wt1.createPriceLine({
                        price: price,
                        color: 'rgba(139,149,167,0.4)',
                        lineWidth: 1,
                        lineStyle: lineStyle('Dashed'),
                        axisLabelVisible: true,
                        title: String(price)
                    });
                });
                this.subSeries.wt1 = wt1;
            }
            if (Array.isArray(sub.wt2) && sub.wt2.length) {
                var wt2 = this.subChart.addLineSeries({
                    color: SUB_STYLE.wt2.color,
                    lineWidth: SUB_STYLE.wt2.width,
                    priceLineVisible: false,
                    lastValueVisible: false
                });
                wt2.setData(normalizePoints(sub.wt2, SUB_STYLE.wt2));
                this.subSeries.wt2 = wt2;
            }
        }

        this._bindRangeSync();
        this.resize();
    };

    NautilusChart.prototype._bindRangeSync = function () {
        if (!this.chart || !this.subChart) return;
        this.chart.timeScale().subscribeVisibleLogicalRangeChange(this._onMainRangeChanged.bind(this));
        this.subChart.timeScale().subscribeVisibleLogicalRangeChange(this._onSubRangeChanged.bind(this));
    };

    NautilusChart.prototype._onMainRangeChanged = function (range) {
        if (!range || this._syncGuard || !this.subChart) return;
        this._syncGuard = true;
        try { this.subChart.timeScale().setVisibleLogicalRange(range); } catch (e) { /* noop */ }
        finally { this._syncGuard = false; }
    };

    NautilusChart.prototype._onSubRangeChanged = function (range) {
        if (!range || this._syncGuard || !this.chart) return;
        this._syncGuard = true;
        try { this.chart.timeScale().setVisibleLogicalRange(range); } catch (e) { /* noop */ }
        finally { this._syncGuard = false; }
    };

    NautilusChart.prototype._syncRangeMainToSub = function () {
        if (!this.chart || !this.subChart) return;
        try {
            var range = this.chart.timeScale().getVisibleLogicalRange();
            if (range) this.subChart.timeScale().setVisibleLogicalRange(range);
        } catch (e) { /* noop */ }
    };

    /* ------------------------------------------------------------ notice   */

    NautilusChart.prototype.setIndicators = function (list) {
        this.enabledIndicators = Array.isArray(list) ? list.slice() : [];
        this._updateNotice();
    };

    NautilusChart.prototype._updateNotice = function () {
        var el = this.el.notice;
        if (!el) return;
        var candles = (this.payload && this.payload.candles) || [];
        var hasEma200 = this.enabledIndicators.indexOf('ema200') !== -1;
        var dca = this.payload && this.payload.dca_pifagor ? this.payload.dca_pifagor : null;
        var parts = [];
        var tooltip = '';
        if (this.engine === 'tradingview' && this.enabledIndicators.length) {
            parts.push('Индикаторы Nautilus (вкл. Пифагор) отображаются только на локальном графике — выключите кнопку TV');
        } else {
            if (candles.length < 220 && hasEma200) {
                parts.push('Загружено ' + candles.length + ' свечей (для EMA200 нужно 220) — нажмите «Сканировать пару»');
            }
            if (dca && this.enabledIndicators.indexOf('dca_pifagor') !== -1) {
                var avail = Number(dca.available_metrics || 0);
                var total = Number(dca.total || 15);
                var score = Number(dca.score || 0);
                if (avail > 0) {
                    var trig = Array.isArray(dca.triggered_metrics) ? dca.triggered_metrics : [];
                    var statusText = dca.triggered ? ' · СИГНАЛ ДНА' : '';
                    var trigText = trig.length ? ' · сработали: ' + trig.join(', ') : '';
                    parts.push('DCA Pifagor: ' + score + '/' + total + ' (метрик: ' + avail + '/' + total + statusText + trigText + ')');
                } else {
                    parts.push('DCA Pifagor: 0/' + total + ' (обновление on-chain метрик…)');
                }
                if (Array.isArray(dca.metrics) && dca.metrics.length) {
                    tooltip = dca.metrics.map(function (m) {
                        var mark = m.triggered ? '[✓]' : (m.available ? '[·]' : '[—]');
                        var valStr = m.available && m.value !== null && m.value !== undefined ? String(m.value) : 'н/д';
                        var thr = m.threshold_label ? ' (' + m.threshold_label + ')' : '';
                        var prov = m.provider ? ' · ' + m.provider : '';
                        var lag = m.delayed ? ' [7д лаг]' : '';
                        return mark + ' ' + m.label + ': ' + valStr + thr + prov + lag;
                    }).join('\n');
                }
            }
        }
        el.title = tooltip;
        if (parts.length) {
            el.textContent = parts.join(' · ');
            el.classList.remove('hidden');
        } else {
            el.textContent = '';
            el.classList.add('hidden');
        }
    };

    /* ---------------------------------------------------------- TV embed   */

    NautilusChart.prototype.toTvSymbol = function (symbol, exchange) {
        var raw = String(symbol || '').trim().toUpperCase();
        var parts = raw.split('/');
        var base = (parts[0] || '').replace(/[^A-Z0-9]/g, '');
        var rest = parts.slice(1).join('/');
        var quoteParts = rest.split(':');
        var quote = ((quoteParts[0] || 'USDT').split('-')[0]).replace(/[^A-Z0-9]/g, '') || 'USDT';
        var ex = String(exchange || '').toLowerCase();
        var prefix = EXCHANGE_TV[ex];
        if (!prefix) {
            prefix = ex ? ex.toUpperCase().replace(/[^A-Z0-9]/g, '').slice(0, 12) : 'BINANCE';
        }
        return prefix + ':' + base + quote;
    };

    NautilusChart.prototype.setEngine = function (engine, context) {
        this.engine = engine === 'tradingview' ? 'tradingview' : 'lightweight';
        if (this.engine === 'tradingview') {
            this._showTv(context || {});
        } else {
            this._hideTv();
            if (this.payload) this._renderLightweight();
        }
        this._updateNotice();
    };

    NautilusChart.prototype._hideTv = function () {
        if (this.el.stage) this.el.stage.classList.remove('embed-mode');
        if (this.el.tv) this.el.tv.innerHTML = '';
        var tvBtn = document.getElementById('tvToggle');
        if (tvBtn) tvBtn.textContent = 'TV';
        this.tvWidget = null;
        this._lastTvKey = null;
        this._tvRetry = 0;
    };

    NautilusChart.prototype._showTv = function (context) {
        var symbol = context.symbol || this.symbol;
        var exchange = context.exchange || this.exchange;
        var timeframe = context.timeframe || this.timeframe;
        if (this.el.stage) this.el.stage.classList.add('embed-mode');
        var container = this.el.tv;
        if (!container) return;
        var tvSymbol = context.tv_symbol || this.toTvSymbol(symbol, exchange);
        var interval = TF_TV[timeframe] || '240';
        var tvKey = tvSymbol + '|' + interval;
        var tvBtn = document.getElementById('tvToggle');
        if (tvBtn) {
            tvBtn.title = 'TradingView: ' + tvSymbol;
            tvBtn.textContent = 'TV';
        }
        if (this._lastTvKey === tvKey && container.childElementCount > 0) {
            return;
        }
        this._lastTvKey = tvKey;
        container.innerHTML = '';

        var params = new URLSearchParams({
            symbol: tvSymbol,
            interval: interval,
            hidesidetoolbar: '0',
            symboledit: '1',
            saveimage: '1',
            toolbarbg: '131722',
            theme: 'dark',
            style: '1',
            timezone: 'Etc/UTC',
            locale: 'ru',
            utm_source: window.location.hostname || 'localhost',
            utm_medium: 'widget',
            utm_campaign: 'chart',
            utm_term: tvSymbol
        });
        var iframe = document.createElement('iframe');
        iframe.src = 'https://s.tradingview.com/widgetembed/?' + params.toString();
        iframe.title = 'TradingView ' + tvSymbol;
        iframe.style.width = '100%';
        iframe.style.height = '100%';
        iframe.style.border = '0';
        iframe.setAttribute('allowtransparency', 'true');
        iframe.setAttribute('allowfullscreen', 'true');
        container.appendChild(iframe);
        this.tvWidget = iframe;
    };

    /* ------------------------------------------------------------ resize   */

    NautilusChart.prototype._observeResize = function () {
        var self = this;
        if (typeof ResizeObserver === 'undefined') {
            window.addEventListener('resize', function () { self.resize(); });
            return;
        }
        this._resizeObserver = new ResizeObserver(function () { self.resize(); });
        if (this.el.main && this.el.main.parentElement) {
            this._resizeObserver.observe(this.el.main.parentElement);
        }
        if (this.el.sub) this._resizeObserver.observe(this.el.sub);
    };

    NautilusChart.prototype.resize = function () {
        var m = this.el.main;
        if (this.chart && m && m.clientWidth > 0 && m.clientHeight > 0) {
            try { this.chart.applyOptions({ width: m.clientWidth, height: m.clientHeight }); } catch (e) { /* noop */ }
        }
        var s = this.el.sub;
        if (this.subChart && s && s.clientWidth > 0 && s.clientHeight > 0) {
            try { this.subChart.applyOptions({ width: s.clientWidth, height: s.clientHeight }); } catch (e) { /* noop */ }
        }
    };

    NautilusChart.prototype.destroy = function () {
        this._destroyChart();
        if (this._resizeObserver) {
            try { this._resizeObserver.disconnect(); } catch (e) { /* noop */ }
            this._resizeObserver = null;
        }
        this._hideTv();
    };

    window.NautilusChart = NautilusChart;
})();
