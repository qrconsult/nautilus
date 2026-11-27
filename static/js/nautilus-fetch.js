/* Shared CSRF-safe JSON fetch + account-link synchronization helper for Nautilus UI. */
(function () {
    'use strict';

    function getCookie(name) {
        var m = document.cookie.match(new RegExp('(?:^|; )' + name + '=([^;]+)'));
        return m ? decodeURIComponent(m[1]) : '';
    }

    function getCsrfToken() {
        var meta = document.querySelector('meta[name="csrf-token"]');
        if (meta && meta.content) return meta.content;
        return getCookie('csrftoken');
    }

    function fetchJson(url, opts) {
        opts = opts || {};
        var method = (opts.method || 'GET').toUpperCase();
        var headers = Object.assign({ 'Accept': 'application/json' }, opts.headers || {});
        var body = opts.body;
        if (body && !(body instanceof FormData) && typeof body === 'object') {
            headers['Content-Type'] = headers['Content-Type'] || 'application/json';
            body = JSON.stringify(body);
        }
        if (method !== 'GET' && method !== 'HEAD') {
            headers['X-CSRFToken'] = headers['X-CSRFToken'] || getCsrfToken();
        }
        return fetch(url, {
            method: method,
            credentials: 'same-origin',
            headers: headers,
            body: body
        }).then(function (resp) {
            var ct = (resp.headers.get('content-type') || '').toLowerCase();
            if (resp.redirected && resp.url && resp.url.indexOf('/login') !== -1) {
                throw new Error('Сессия истекла — обновите страницу и войдите заново.');
            }
            if (ct.indexOf('application/json') === -1) {
                if (ct.indexOf('text/html') !== -1) {
                    throw new Error('Сервер вернул HTML вместо JSON (HTTP ' + resp.status + ') — проверьте авторизацию.');
                }
                return resp.text().then(function (txt) {
                    throw new Error('Некорректный ответ сервера (HTTP ' + resp.status + '): ' + String(txt || '').slice(0, 120));
                });
            }
            return resp.json().then(function (data) {
                if (!resp.ok || (data && data.ok === false)) {
                    var msg = (data && (data.error || data.detail)) || ('Ошибка запроса (HTTP ' + resp.status + ')');
                    throw new Error(msg);
                }
                return data || {};
            });
        });
    }

    function syncAccountLinks(accountId) {
        if (!accountId) return;
        document.querySelectorAll('a[data-account-link]').forEach(function (a) {
            try {
                var rawHref = a.getAttribute('href') || '';
                if (!rawHref || rawHref.charAt(0) === '#') return;
                var u = new URL(rawHref, window.location.origin);
                u.searchParams.set('account_id', String(accountId));
                a.setAttribute('href', u.pathname + u.search + u.hash);
            } catch (e) {}
        });
    }

    window.NautilusHTTP = {
        getCsrfToken: getCsrfToken,
        fetchJson: fetchJson
    };
    window.NautilusNav = {
        syncAccountLinks: syncAccountLinks
    };
})();
