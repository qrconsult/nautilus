/* Nautilus PJAX navigation for the #saasShell sidebar.
 *
 * Intercepts clicks on #saasShell aside a.sb-link and popstate, fetches the
 * target page and swaps only .saas-main (plus page-scoped head assets and
 * body-level scripts). Shared chrome (sidebar, bootstrap, nautilus-fetch.js,
 * saas-pjax.js itself) is never reloaded.
 *
 * Fallback to a full window.location.href load on: fetch error, redirect to
 * /login/, missing .saas-main / #saasShell in the response.
 *
 * /app/ SPA shell is EXCLUDED: it has its own pushState router between modes,
 * so PJAX never intercepts there (clicks and popstate do full loads).
 *
 * Page-scoped setInterval handles are tracked (patch installed in <head>, so
 * it covers inline content scripts and DOMContentLoaded inits) and cleared on
 * every navigation, so timers do not leak when leaving / or /signals/.
 *
 * Inline scripts are executed wrapped in an IIFE: audit of templates/*.html
 * shows all of them are already IIFE-wrapped (or declaration-free), so this
 * is safe today and protects against future top-level const/let redeclaration
 * ("Identifier already declared") on repeat visits.
 *
 * Acceptance hook: window.__pjaxNavCount increments on every successful
 * PJAX commit.
 */
(function () {
    'use strict';

    /* ---------------- page-scoped interval tracking ---------------- */

    var pageIntervals = new Set();
    var origSetInterval = window.setInterval;
    window.setInterval = function () {
        var id = origSetInterval.apply(window, arguments);
        pageIntervals.add(id);
        return id;
    };
    function clearPageIntervals() {
        pageIntervals.forEach(function (id) { window.clearInterval(id); });
        pageIntervals.clear();
    }

    /* ---------------- helpers ---------------- */

    function isSpaPath(pathname) {
        return pathname === '/app' || pathname.indexOf('/app/') === 0;
    }

    function currentAccountId() {
        try {
            return new URL(window.location.href).searchParams.get('account_id') || '';
        } catch (e) { return ''; }
    }

    function fallback(url) {
        window.location.href = url;
    }

    /* ---------------- navigation state ---------------- */

    var navController = null;
    var navSeq = 0;
    window.__pjaxNavCount = 0;

    function navigate(url, push) {
        var target;
        try { target = new URL(url, window.location.origin); } catch (e) { return; }
        if (isSpaPath(target.pathname) || isSpaPath(window.location.pathname)) {
            fallback(url); // /app/ SPA shell: always full load
            return;
        }
        if (navController) navController.abort();
        navController = new AbortController();
        var signal = navController.signal;
        var seq = ++navSeq;

        fetch(target.href, { signal: signal, credentials: 'same-origin' })
            .then(function (resp) {
                if (signal.aborted) throw new DOMException('Aborted', 'AbortError');
                if (!resp.ok) throw new Error('HTTP ' + resp.status);
                if (resp.redirected) {
                    var ru = new URL(resp.url, window.location.origin);
                    if (ru.pathname.indexOf('/login') === 0) throw new Error('redirect to /login/');
                }
                return resp.text();
            })
            .then(function (html) {
                if (signal.aborted || seq !== navSeq) return;
                var doc = new DOMParser().parseFromString(html, 'text/html');
                var newMain = doc.querySelector('.saas-main');
                var newShell = doc.getElementById('saasShell');
                if (!newMain || !newShell) throw new Error('response is not an app page');
                commit(doc, newMain, newShell, target.href, push, seq);
            })
            .catch(function (err) {
                if (signal.aborted || (err && err.name === 'AbortError') || seq !== navSeq) return;
                fallback(url);
            });
    }

    /* ---------------- commit ---------------- */

    function commit(doc, newMain, newShell, url, push, seq) {
        var main = document.querySelector('.saas-main');
        var shell = document.getElementById('saasShell');
        if (!main || !shell) { fallback(url); return; }

        clearPageIntervals();
        if (push) history.pushState({}, '', url);

        // Fade-out, swap, fade-in (scripts load in background, do not block fade).
        main.style.opacity = '0';
        while (main.firstChild) main.removeChild(main.firstChild);
        Array.prototype.forEach.call(newMain.childNodes, function (node) {
            main.appendChild(document.importNode(node, true));
        });

        syncHeadAssets(doc);

        // Drop current body-level page scripts (shared ones carry data-pjax-shared).
        Array.prototype.forEach.call(
            document.body.querySelectorAll(':scope > script:not([data-pjax-shared])'),
            function (s) { s.parentNode.removeChild(s); }
        );

        // Chrome sync.
        document.title = doc.title;
        syncShellClasses(shell, newShell);
        document.body.className = doc.body.className;
        syncActiveLinks();

        // Account-aware hrefs in the fresh content + account switcher rebinding.
        if (window.NautilusNav && window.NautilusNav.syncAccountLinks) {
            window.NautilusNav.syncAccountLinks(currentAccountId());
        }
        if (window.NautilusShellBindAccountSwitcher) {
            window.NautilusShellBindAccountSwitcher();
        }

        window.__pjaxNavCount += 1;
        window.scrollTo(0, 0);
        requestAnimationFrame(function () { main.style.opacity = '1'; });

        // Execute page scripts in background, in document order:
        // content inline scripts first, then body-level page scripts.
        var queue = Array.prototype.slice.call(main.querySelectorAll('script'))
            .concat(Array.prototype.slice.call(
                doc.body.querySelectorAll(':scope > script:not([data-pjax-shared])')
            ));
        executeSequentially(queue, seq);
    }

    function syncHeadAssets(doc) {
        Array.prototype.forEach.call(
            document.head.querySelectorAll('link[rel="stylesheet"]:not([data-pjax-shared]), style:not([data-pjax-shared])'),
            function (el) { el.parentNode.removeChild(el); }
        );
        Array.prototype.forEach.call(
            doc.head.querySelectorAll('link[rel="stylesheet"]:not([data-pjax-shared]), style:not([data-pjax-shared])'),
            function (el) { document.head.appendChild(document.importNode(el, true)); }
        );
    }

    function syncShellClasses(shell, newShell) {
        // Mirror the base_app.html inline bootstrap: localStorage wins when set,
        // otherwise keep the server-rendered state of the target page.
        var saved = null;
        try { saved = localStorage.getItem('nautilus_sidebar_collapsed'); } catch (e) {}
        var collapsed = newShell.classList.contains('sidebar-collapsed');
        if (saved === '1') collapsed = true;
        else if (saved === '0') collapsed = false;

        var cls = 'saas-shell';
        if (newShell.classList.contains('is-terminal')) cls += ' is-terminal';
        if (collapsed) cls += ' sidebar-collapsed';
        shell.className = cls;
    }

    function syncActiveLinks() {
        var aside = document.querySelector('#saasShell aside');
        if (!aside) return;
        Array.prototype.forEach.call(aside.querySelectorAll('a.sb-link'), function (a) {
            try {
                var u = new URL(a.getAttribute('href'), window.location.origin);
                a.classList.toggle('active', u.pathname === window.location.pathname);
            } catch (e) {}
        });
    }

    /* ---------------- script execution ---------------- */

    var inlineSeq = 0;

    function executeSequentially(scripts, seq) {
        var chain = Promise.resolve();
        scripts.forEach(function (oldEl) {
            chain = chain.then(function () {
                if (seq !== navSeq) return; // a newer navigation superseded this commit
                return executeScript(oldEl);
            });
        });
        return chain;
    }

    function executeScript(oldEl) {
        return new Promise(function (resolve) {
            var type = oldEl.getAttribute('type');
            if (!oldEl.src && type &&
                type !== 'text/javascript' && type !== 'application/javascript' &&
                type !== 'module') {
                // Data blocks (e.g. django json_script) stay inert in .saas-main;
                // page scripts read them via getElementById.
                resolve();
                return;
            }
            var s = document.createElement('script');
            Array.prototype.forEach.call(oldEl.attributes, function (attr) {
                if (attr.name === 'data-pjax-shared') return;
                s.setAttribute(attr.name, attr.value);
            });
            if (oldEl.src) {
                s.src = oldEl.src;
                s.onload = resolve;
                s.onerror = resolve; // keep the chain going if a page script 404s
                document.body.appendChild(s);
            } else {
                // IIFE wrap: protects against top-level const/let redeclaration
                // on repeat PJAX visits ("Identifier already declared").
                s.textContent = '(function () {\n' + oldEl.textContent +
                    '\n})();\n//# sourceURL=pjax-inline-' + (++inlineSeq) + '.js';
                document.body.appendChild(s); // classic inline scripts run synchronously
                resolve();
            }
        });
    }

    /* ---------------- events ---------------- */

    function onAsideClick(ev) {
        if (ev.defaultPrevented || ev.button !== 0) return;
        if (ev.ctrlKey || ev.metaKey || ev.shiftKey || ev.altKey) return;
        var a = ev.target && ev.target.closest ? ev.target.closest('a.sb-link') : null;
        if (!a) return;
        if (a.target && a.target.toLowerCase() !== '_self') return;
        if (a.hasAttribute('download')) return;
        var url;
        try { url = new URL(a.getAttribute('href'), window.location.origin); } catch (e) { return; }
        if (url.origin !== window.location.origin) return;
        if (url.pathname.indexOf('/admin') === 0 || url.pathname.indexOf('/logout') === 0) return;
        if (isSpaPath(url.pathname) || isSpaPath(window.location.pathname)) return; // full load for /app/
        ev.preventDefault();
        // Re-click on the current page: refresh without a duplicate history entry.
        navigate(url.href, url.href !== window.location.href);
    }

    function onPopState() {
        if (isSpaPath(window.location.pathname)) return; // SPA shell owns its history
        navigate(window.location.href, false);
    }

    function init() {
        if ('scrollRestoration' in history) history.scrollRestoration = 'manual';
        var aside = document.querySelector('#saasShell aside');
        if (aside) aside.addEventListener('click', onAsideClick);
        window.addEventListener('popstate', onPopState);
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
