"""Isolated UI contract tests for S4.6 scheduler effective-state remediation.

These tests never start/stop scheduler, never touch production DB/files.
They execute the pure ``resolveSchedulerUi`` helper extracted verbatim from
the two templates with Node and check fail-closed template wiring.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = {
    'dashboard': REPO_ROOT / 'templates' / 'dashboard.html',
    'signals_desk': REPO_ROOT / 'templates' / 'signals_desk.html',
}
HELPER_RE = re.compile(
    r"function resolveSchedulerUi\(sched, apiError\) \{.*?\n    \}",
    re.S,
)


def _template_text(name: str) -> str:
    return TEMPLATES[name].read_text(encoding='utf-8')


def _extract_helper(name: str) -> str:
    match = HELPER_RE.search(_template_text(name))
    assert match, f'resolveSchedulerUi helper not found in {name}'
    return match.group(0)


def _run_helper(source: str, cases: list[dict]) -> list[dict]:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is not available for isolated UI helper tests')
    script = (
        source
        + '\nconst cases = '
        + json.dumps(cases, ensure_ascii=False)
        + ';\nconsole.log(JSON.stringify(cases.map(function (c) {'
        + ' return resolveSchedulerUi(c.sched, c.apiError === true); })));\n'
    )
    return _run_js(script)


def _run_js(script: str) -> list[dict]:
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is not available for isolated UI tests')
    proc = subprocess.run(
        [node, '-e', script],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _extract_function(name: str, template_name: str) -> str:
    text = _template_text(template_name)
    marker = f'function {name}('
    start = text.index(marker)
    brace = text.index('{', start)
    depth = 0
    for idx in range(brace, len(text)):
        char = text[idx]
        if char == '{':
            depth += 1
        elif char == '}':
            depth -= 1
            if depth == 0:
                return text[start:idx + 1]
    raise AssertionError(f'function {name} not closed in {template_name}')


CASES = [
    {
        'name': 'unknown_deployment_mismatch',
        'sched': {
            'state': 'UNKNOWN',
            'state_label': 'Состояние неизвестно',
            'reason_code': 'deployment_mismatch',
            'can_start': False,
            'running': False,
            'active': False,
        },
        'expect': {
            'state': 'UNKNOWN',
            'running': False,
            'active': False,
            'canStart': False,
            'isWarning': True,
        },
    },
    {
        'name': 'stopped_can_start_false',
        'sched': {
            'state': 'STOPPED',
            'state_label': 'Остановлен',
            'can_start': False,
            'running': False,
            'active': False,
        },
        'expect': {
            'state': 'STOPPED',
            'running': False,
            'active': False,
            'canStart': False,
        },
    },
    {
        'name': 'stopped_can_start_true',
        'sched': {
            'state': 'STOPPED',
            'state_label': 'Остановлен',
            'can_start': True,
            'running': False,
            'active': False,
        },
        'expect': {
            'state': 'STOPPED',
            'running': False,
            'active': False,
            'canStart': True,
        },
    },
    {
        'name': 'running',
        'sched': {
            'state': 'RUNNING',
            'state_label': 'Работает (подтверждено lease)',
            'can_start': False,
            'running': True,
            'active': True,
        },
        'expect': {
            'state': 'RUNNING',
            'running': True,
            'active': True,
            'canStart': False,
            'isWarning': False,
        },
    },
    {
        'name': 'stale',
        'sched': {
            'state': 'STALE',
            'state_label': 'Heartbeat устарел; состояние не подтверждено',
            'can_start': False,
            'running': False,
            'active': False,
        },
        'expect': {
            'state': 'STALE',
            'running': False,
            'active': False,
            'canStart': False,
            'isWarning': True,
        },
    },
    {
        'name': 'api_error_overrides_running_payload',
        'sched': {
            'state': 'RUNNING',
            'state_label': 'Работает (подтверждено lease)',
            'can_start': True,
            'running': True,
            'active': True,
        },
        'apiError': True,
        'expect': {
            'state': 'UNKNOWN',
            'running': False,
            'active': False,
            'canStart': False,
            'isWarning': True,
        },
    },
    {
        'name': 'missing_scheduler_payload',
        'sched': None,
        'expect': {
            'state': 'UNKNOWN',
            'running': False,
            'active': False,
            'canStart': False,
            'isWarning': True,
        },
    },
    {
        'name': 'legacy_active_flag_does_not_promote_unknown',
        'sched': {
            'state': 'UNKNOWN',
            'can_start': False,
            'running': False,
            'active': True,
        },
        'expect': {
            'state': 'UNKNOWN',
            'running': False,
            'active': False,
            'canStart': False,
        },
    },
    {
        'name': 'legacy_active_flag_does_not_promote_stale',
        'sched': {
            'state': 'STALE',
            'can_start': False,
            'running': False,
            'active': True,
        },
        'expect': {
            'state': 'STALE',
            'running': False,
            'active': False,
            'canStart': False,
        },
    },
    {
        'name': 'unknown_state_with_can_start_true_fails_closed',
        'sched': {
            'state': 'BOGUS',
            'can_start': True,
            'running': False,
            'active': False,
        },
        'expect': {
            'state': 'UNKNOWN',
            'running': False,
            'active': False,
            'canStart': False,
            'isWarning': True,
        },
    },
]


def test_both_templates_share_identical_scheduler_ui_semantics():
    funcs = {name: _extract_helper(name) for name in TEMPLATES}
    normalized = {
        name: func.replace('\r\n', '\n').strip()
        for name, func in funcs.items()
    }
    hashes = {
        name: hashlib.sha256(text.encode('utf-8')).hexdigest()
        for name, text in normalized.items()
    }
    assert len(set(hashes.values())) == 1, hashes


@pytest.mark.parametrize('template_name', list(TEMPLATES))
def test_required_scheduler_ui_states_are_fail_closed(template_name):
    helper = _extract_helper(template_name)
    results = _run_helper(helper, CASES)
    for case, result in zip(CASES, results):
        for key, expected in case['expect'].items():
            assert result[key] == expected, (
                template_name,
                case['name'],
                key,
                result,
            )


def test_running_state_is_active_and_never_start_allowed():
    helper = _extract_helper('dashboard')
    result = _run_helper(helper, [{
        'sched': {
            'state': 'RUNNING',
            'state_label': 'Работает (подтверждено lease)',
            'can_start': False,
            'running': True,
            'active': True,
        },
    }])[0]
    assert result['state'] == 'RUNNING'
    assert result['running'] is True
    assert result['active'] is True
    assert result['canStart'] is False
    assert result['stateLabel'] == 'Работает (подтверждено lease)'


def test_stale_state_carries_warning_label_from_api():
    helper = _extract_helper('signals_desk')
    result = _run_helper(helper, [{
        'sched': {
            'state': 'STALE',
            'state_label': 'Heartbeat устарел; состояние не подтверждено',
            'can_start': False,
            'running': False,
            'active': False,
        },
    }])[0]
    assert result['state'] == 'STALE'
    assert result['isWarning'] is True
    assert result['canStart'] is False
    assert 'устарел' in result['stateLabel']


def test_initial_markup_is_fail_closed_and_has_no_legacy_active_drivers():
    dashboard = _template_text('dashboard')
    signals = _template_text('signals_desk')

    # Initial server-rendered controls must be disabled before API response.
    assert re.search(
        r'id="btnSvcScheduler"[^>]*\bdisabled\b',
        dashboard,
    )
    assert re.search(
        r'id="btnWorkerToggle"[^>]*\bdisabled\b',
        signals,
    )
    assert 'Проверка состояния планировщика' in dashboard
    assert 'Проверка состояния планировщика' in signals

    # Scheduler active/start must not be derived from legacy heartbeat fields.
    for forbidden in (
        'scheduler_external',
        'scheduler_heartbeat_age',
        'hb.authoritative',
        'hb.fresh',
        'schedExternal',
        'isExt',
    ):
        assert forbidden not in dashboard, forbidden
    for forbidden in (
        'worker_active',
        'worker_managed',
        'worker_pid',
        'scheduler_status.active',
        'workerActive',
        'applyWorkerUi',
        'hb.authoritative',
        'hb.fresh',
    ):
        assert forbidden not in signals, forbidden

    # API error path exists and explicitly uses fail-closed UNKNOWN state.
    for text in (dashboard, signals):
        assert 'resolveSchedulerUi(null, true)' in text
        assert '.catch(function' in text
        assert 'data-scheduler-action' in text or 'data-worker-action' in text


def test_dashboard_paint_disables_start_for_required_states():
    helper = _extract_helper('dashboard')
    paint_src = _extract_function('paint', 'dashboard')
    error_src = _extract_function('paintSchedulerError', 'dashboard')
    cases = [
        {
            'name': 'unknown_deployment_mismatch',
            'services': {'scheduler': {
                'state': 'UNKNOWN', 'state_label': 'Состояние неизвестно',
                'can_start': False, 'running': False, 'active': False,
            }},
            'expect': {
                'disabled': True, 'action': 'none', 'text': 'Запуск недоступен',
                'status': 'Состояние неизвестно', 'warning': True, 'hint': 'none',
            },
        },
        {
            'name': 'stopped_can_start_false',
            'services': {'scheduler': {
                'state': 'STOPPED', 'state_label': 'Остановлен',
                'can_start': False, 'running': False, 'active': False,
            }},
            'expect': {
                'disabled': True, 'action': 'none', 'text': 'Запуск недоступен',
                'status': 'Остановлен', 'warning': False, 'hint': '',
            },
        },
        {
            'name': 'stopped_can_start_true',
            'services': {'scheduler': {
                'state': 'STOPPED', 'state_label': 'Остановлен',
                'can_start': True, 'running': False, 'active': False,
            }},
            'expect': {
                'disabled': False, 'action': 'start', 'text': 'Включить',
                'status': 'Остановлен', 'warning': False, 'hint': '',
            },
        },
        {
            'name': 'running',
            'services': {'scheduler': {
                'state': 'RUNNING', 'state_label': 'Работает (подтверждено lease)',
                'can_start': False, 'running': True, 'active': True,
            }},
            'expect': {
                'disabled': True, 'action': 'none', 'text': 'Активен',
                'status': 'Работает (подтверждено lease)', 'warning': False,
                'hint': 'none',
            },
        },
        {
            'name': 'running_local_stop_only',
            'services': {'scheduler': {
                'state': 'RUNNING', 'state_label': 'Работает (подтверждено lease)',
                'can_start': False, 'running': True, 'active': True,
                'can_stop_local': True,
            }},
            'expect': {
                'disabled': False, 'action': 'stop', 'text': 'Остановить',
                'status': 'Работает (подтверждено lease)', 'warning': False,
                'hint': 'none',
            },
        },
        {
            'name': 'stale',
            'services': {'scheduler': {
                'state': 'STALE', 'state_label': 'Heartbeat устарел; состояние не подтверждено',
                'can_start': False, 'running': False, 'active': False,
            }},
            'expect': {
                'disabled': True, 'action': 'none', 'text': 'Запуск недоступен',
                'status': 'Heartbeat устарел; состояние не подтверждено',
                'warning': True, 'hint': 'none',
            },
        },
        {
            'name': 'api_error',
            'apiError': True,
            'expect': {
                'disabled': True, 'action': 'none', 'text': 'Запуск недоступен',
                'status': 'API error', 'warning': True, 'hint': 'none',
            },
        },
    ]
    script = f"""
const resolve = new Function({json.dumps(helper)} + '\\nreturn resolveSchedulerUi;')();
const paint = new Function('resolveSchedulerUi', {json.dumps(paint_src)} + '\\nreturn paint;')(resolve);
const paintError = new Function('resolveSchedulerUi', {json.dumps(error_src)} + '\\nreturn paintSchedulerError;')(resolve);
var state = {{}};
function el(id) {{
    return {{
        id: id, disabled: false, textContent: '', className: '', style: {{}},
        title: '', attrs: {{}},
        setAttribute: function (k, v) {{ this.attrs[k] = v; }},
        addEventListener: function () {{}}, appendChild: function () {{}}, remove: function () {{}}
    }};
}}
const els = {{}};
const document = {{
    getElementById: function (id) {{
        if (!els[id]) els[id] = el(id);
        return els[id];
    }},
    createElement: function () {{ return el('created'); }}
}};
const cases = {json.dumps(cases, ensure_ascii=False)};
const out = cases.map(function (c) {{
    if (c.apiError) paintError('API error'); else paint(c.services);
    const btn = document.getElementById('btnSvcScheduler');
    const st = document.getElementById('stSvcScheduler');
    const hint = document.getElementById('stSvcWorkerHint');
    return {{
        disabled: btn.disabled, action: btn.attrs['data-scheduler-action'],
        text: btn.textContent, status: st.textContent,
        warning: st.className.indexOf('text-warning') !== -1,
        hint: hint.style.display || ''
    }};
}});
console.log(JSON.stringify(out));
"""
    results = _run_js(script)
    for case, result in zip(cases, results):
        for key, expected in case['expect'].items():
            assert result[key] == expected, (case['name'], key, result)


def test_signals_desk_apply_disables_start_for_required_states():
    helper = _extract_helper('signals_desk')
    apply_src = _extract_function('applySchedulerUi', 'signals_desk')
    fail_src = _extract_function('applySchedulerFailure', 'signals_desk')
    cases = [
        {
            'name': 'unknown_deployment_mismatch',
            'sched': {
                'state': 'UNKNOWN', 'state_label': 'Состояние неизвестно',
                'can_start': False, 'running': False, 'active': False,
            },
            'expect': {
                'disabled': True, 'action': 'none', 'text': 'Запуск недоступен',
                'badgeContains': 'неизвестно', 'badgeWarn': True,
                'refreshDisabled': True,
            },
        },
        {
            'name': 'stopped_can_start_false',
            'sched': {
                'state': 'STOPPED', 'state_label': 'Остановлен',
                'can_start': False, 'running': False, 'active': False,
            },
            'expect': {
                'disabled': True, 'action': 'none', 'text': 'Запуск недоступен',
                'badgeContains': 'на паузе', 'badgeWarn': True,
                'refreshDisabled': True,
            },
        },
        {
            'name': 'stopped_can_start_true',
            'sched': {
                'state': 'STOPPED', 'state_label': 'Остановлен',
                'can_start': True, 'running': False, 'active': False,
            },
            'expect': {
                'disabled': False, 'action': 'start_worker', 'text': 'Включить авто-сканер',
                'badgeContains': 'на паузе', 'badgeWarn': True,
                'refreshDisabled': False,
            },
        },
        {
            'name': 'running',
            'sched': {
                'state': 'RUNNING', 'state_label': 'Работает (подтверждено lease)',
                'can_start': False, 'running': True, 'active': True,
            },
            'expect': {
                'disabled': True, 'action': 'none', 'text': 'Активен (остановка недоступна)',
                'badgeContains': 'активен', 'badgeWarn': False,
                'refreshDisabled': True,
            },
        },
        {
            'name': 'running_managed_stop_only',
            'sched': {
                'state': 'RUNNING', 'state_label': 'Работает (подтверждено lease)',
                'can_start': False, 'running': True, 'active': True,
                'can_stop_managed': True,
            },
            'expect': {
                'disabled': False, 'action': 'stop_worker', 'text': 'Выключить авто-сканер',
                'badgeContains': 'активен', 'badgeWarn': False,
                'refreshDisabled': True,
            },
        },
        {
            'name': 'stale',
            'sched': {
                'state': 'STALE', 'state_label': 'Heartbeat устарел; состояние не подтверждено',
                'can_start': False, 'running': False, 'active': False,
            },
            'expect': {
                'disabled': True, 'action': 'none', 'text': 'Запуск недоступен',
                'badgeContains': 'устарел', 'badgeWarn': True,
                'refreshDisabled': True,
            },
        },
        {
            'name': 'api_error',
            'apiError': True,
            'expect': {
                'disabled': True, 'action': 'none', 'text': 'Запуск недоступен',
                'badgeContains': 'неизвестно', 'badgeWarn': True,
                'refreshDisabled': True,
            },
        },
    ]
    script = f"""
const resolve = new Function({json.dumps(helper)} + '\\nreturn resolveSchedulerUi;')();
const apply = new Function('resolveSchedulerUi', {json.dumps(apply_src)} + '\\nreturn applySchedulerUi;')(resolve);
const fail = new Function('resolveSchedulerUi', {json.dumps(fail_src)} + '\\nreturn applySchedulerFailure;')(resolve);
var schedulerUi = null;
function el(id) {{
    return {{
        id: id, disabled: false, textContent: '', className: '', style: {{}},
        title: '', attrs: {{}},
        setAttribute: function (k, v) {{ this.attrs[k] = v; }},
        addEventListener: function () {{}}
    }};
}}
var workerBadge = el('workerBadge');
var workerHint = el('workerHint');
var refreshNowBtn = el('btnRefreshNow');
var workerBtn = el('btnWorkerToggle');
var workerStatus = el('workerStatus');
function setWorkerStatus(text, isError) {{
    workerStatus.textContent = text || '';
    workerStatus.className = 'status ' + (isError ? 'error' : 'muted');
}}
const cases = {json.dumps(cases, ensure_ascii=False)};
const out = cases.map(function (c) {{
    if (c.apiError) fail('API error'); else apply(c.sched);
    return {{
        disabled: workerBtn.disabled, action: workerBtn.attrs['data-worker-action'],
        text: workerBtn.textContent, badge: workerBadge.textContent,
        badgeWarn: workerBadge.className.indexOf('ds-badge-warn') !== -1,
        refreshDisabled: refreshNowBtn.disabled
    }};
}});
console.log(JSON.stringify(out));
"""
    results = _run_js(script)
    for case, result in zip(cases, results):
        for key, expected in case['expect'].items():
            if key == 'badgeContains':
                assert expected in result['badge'], (case['name'], result)
            else:
                assert result[key] == expected, (case['name'], key, result)


def test_templates_compile_in_django_template_engine():
    from django.template.loader import get_template

    assert get_template('dashboard.html') is not None
    assert get_template('signals_desk.html') is not None
