(function () {
    'use strict';

    function formatAge(ageMs) {
        if (!isFinite(ageMs) || ageMs < 0) return 'возраст: —';
        var minutes = Math.floor(ageMs / 60000);
        if (minutes < 1) return 'возраст: менее минуты';
        if (minutes < 60) return 'возраст: ' + minutes + ' мин';
        var hours = Math.floor(minutes / 60);
        var restMinutes = minutes % 60;
        if (hours < 24) {
            return 'возраст: ' + hours + ' ч' + (restMinutes ? ' ' + restMinutes + ' мин' : '');
        }
        var days = Math.floor(hours / 24);
        var restHours = hours % 24;
        return 'возраст: ' + days + ' дн' + (restHours ? ' ' + restHours + ' ч' : '');
    }

    function updateFreshnessBanner(banner) {
        var iso = String(banner.getAttribute('data-as-of') || '').trim();
        var display = banner.querySelector('[data-as-of-display]');
        var ageEl = banner.querySelector('[data-as-of-age]');
        var badge = banner.querySelector('[data-freshness-badge]');
        var state = banner.getAttribute('data-freshness-state') || 'unknown';
        if (!iso) {
            if (display) display.textContent = 'дата среза недоступна';
            if (ageEl) ageEl.textContent = 'возраст: недоступен';
            return;
        }
        var date = new Date(iso);
        if (isNaN(date.getTime())) {
            if (display) display.textContent = 'дата среза недоступна';
            if (ageEl) ageEl.textContent = 'возраст: недоступен';
            // Server-side FRESH cannot be confirmed with an unparseable date.
            if (state === 'fresh') {
                banner.setAttribute('data-freshness-state', 'unknown');
                banner.setAttribute('data-freshness-js-corrected', '1');
                if (badge) {
                    badge.textContent = 'UNKNOWN';
                    badge.className = 'ds-badge ds-badge-muted';
                }
            }
            return;
        }
        if (display) {
            display.textContent = date.toLocaleString('ru-RU', {
                timeZone: 'Europe/Moscow',
                day: '2-digit', month: '2-digit', year: 'numeric',
                hour: '2-digit', minute: '2-digit'
            });
        }
        var tz = banner.querySelector('.js-as-of-tz');
        if (tz) tz.style.display = '';
        if (ageEl) ageEl.textContent = formatAge(Date.now() - date.getTime());
    }

    function initFreshness() {
        document.querySelectorAll('.js-freshness-banner').forEach(updateFreshnessBanner);
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initFreshness);
    } else {
        initFreshness();
    }
})();
