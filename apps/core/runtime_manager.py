"""In-process background service manager so users control scheduler, arbitrage/RSS, and history sync from the UI."""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from django.core.management import call_command

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _open_runtime_lease_session():
    """Open and acquire the shared lease for the in-app scheduler loop.

    Kept as a module-level seam: unit tests of loop/thread mechanics patch it,
    while integration tests exercise the real SchedulerGuard/lease path.
    """
    from scheduler_safety.integration.channels import SchedulerChannel
    from scheduler_safety.integration.runtime import open_channel_session

    runtime = open_channel_session(SchedulerChannel.RUNTIME_MANAGER)
    runtime.acquire()
    return runtime


class RuntimeServiceManager:
    """Thread-safe manager for in-process daemon workers (no CLI needed)."""

    # Сколько минут heartbeat считается свежим. Совпадает с порогом
    # external_scheduler_active: после этого срока цикл считается замолчавшим.
    HEARTBEAT_FRESH_MINUTES = 15

    _lock = threading.Lock()
    _stop_events: dict[str, threading.Event] = {}
    _threads: dict[str, threading.Thread] = {}
    _lease_sessions: dict[str, object] = {}
    _manually_stopped: set[str] = set()
    _last_fundamentals_daily_sync: datetime | None = None
    _state: dict[str, dict] = {
        'scheduler': {
            'running': False,
            'interval_min': 5,
            'last_run': None,
            'last_status': 'Остановлен',
            'last_error': None,
        },
        'arbitrage_rss': {
            'running': False,
            'interval_min': 15,
            'last_run': None,
            'last_status': 'Остановлен',
            'last_error': None,
        },
        'fundamentals': {
            'running': False,
            'interval_min': 60,
            'last_run': None,
            'last_status': 'Остановлен',
            'last_error': None,
        },
        'sync_history': {
            'running': False,
            'interval_min': None,
            'last_run': None,
            'last_status': 'Не запускалась',
            'last_error': None,
        },
        'telegram_advisor': {
            'running': False,
            'interval_min': 0,
            'last_run': None,
            'last_status': 'Остановлен',
            'last_error': None,
        },
    }

    @classmethod
    def status(cls) -> dict:
        with cls._lock:
            return {k: dict(v) for k, v in cls._state.items()}

    @classmethod
    def _run_scheduler_once(cls) -> str:
        from apps.market_data.tasks import run_market_data_scheduler
        from scheduler_safety.integration.context import require_lease_checkpoint

        run_market_data_scheduler(include_study=False)
        require_lease_checkpoint('runtime_manager_before_verdicts')
        # Тот же защищённый проход, что и во внешнем воркере: иначе в режиме
        # in-app карточки создаются, а вердиктов нет и тень молча не наполняется.
        from apps.market_data.management.commands.run_scheduler import run_verdicts

        run_verdicts()
        return "Цикл сигналов и трейлинга выполнен"

    @classmethod
    def _run_arbitrage_rss_once(cls) -> str:
        from apps.decision.sources import KnowledgeSourcesService
        from apps.decision.telegram import TelegramNotifier
        from apps.strategies.arbitrage import (
            DEFAULT_ARB_EXCHANGES,
            DEFAULT_ARB_SYMBOLS,
            CrossExchangeArbitrageScanner,
        )

        rss = KnowledgeSourcesService.sync_all(kinds=('rss',), limit=15)
        try:
            from apps.decision.pipeline import run_knowledge_post_sync_pipeline
            run_knowledge_post_sync_pipeline(source_kinds=('rss', 'geo', 'macro'))
        except Exception as exc:
            logger.warning("Arbitrage RSS post-sync pipeline failed: %s", exc)
        arb = CrossExchangeArbitrageScanner.scan(
            exchanges=DEFAULT_ARB_EXCHANGES,
            symbols=DEFAULT_ARB_SYMBOLS,
            notional_usd=1000.0,
        )
        alerts = []
        for p in arb['price_opportunities']:
            if p['net_spread_pct'] >= 0.15:
                alerts.append(
                    f"• <b>{p['symbol']}</b>: {p['buy_exchange'].upper()} → {p['sell_exchange'].upper()} "
                    f"(чистый спред <b>{p['net_spread_pct']}%</b>)"
                )
        for f in arb['funding_opportunities']:
            if f['net_apr_pct'] >= 15.0:
                alerts.append(
                    f"• <b>{f['symbol']} (Funding)</b>: LONG {f['long_exchange'].upper()} / "
                    f"SHORT {f['short_exchange'].upper()} (Net APR <b>{f['net_apr_pct']}%</b>)"
                )
        if alerts:
            TelegramNotifier.send_message("⚡ <b>Nautilus Арбитраж</b>\n" + "\n".join(alerts[:6]))
        return f"RSS: {len(rss['synced'])} лент · Котировок: {arb['quotes_count']} · Алертов: {len(alerts)}"

    @classmethod
    def _run_fundamentals_once(cls) -> str:
        from apps.decision.vector_store import index_rag_documents
        from apps.market_data.fundamentals_ingestion import FundamentalIngestionService

        now = datetime.now(timezone.utc)
        with cls._lock:
            last_daily = cls._last_fundamentals_daily_sync
        need_daily = last_daily is None or (now - last_daily) >= timedelta(hours=20)

        sync_res = FundamentalIngestionService.sync_all(
            backfill_days=30,
            include_daily=need_daily,
        )
        sync_results = sync_res.get('results') or {}
        sync_errors = sync_res.get('errors') or {}
        daily_connectors = ('fred', 'gpr', 'defillama', 'fng', 'cmc_fng')
        if need_daily and any(
            k in sync_results and k not in sync_errors
            for k in daily_connectors
        ):
            with cls._lock:
                cls._last_fundamentals_daily_sync = now

        idx_res = index_rag_documents() or {}
        try:
            from apps.decision.pipeline import run_knowledge_post_sync_pipeline
            run_knowledge_post_sync_pipeline(source_kinds=('geo', 'macro'), skip_rag_index=True)
        except Exception as exc:
            logger.warning("Fundamentals post-sync pipeline failed: %s", exc)
        total = sync_res.get('total_count', 0)
        chunks = idx_res.get('chunks_indexed', 0)
        err_count = len(sync_errors) + (1 if idx_res.get('error') else 0)
        msg = f"Фундаментал: {total} записей · RAG чанков: {chunks}"
        if err_count:
            msg += f" · Ошибок: {err_count}"
        return msg

    @classmethod
    def external_scheduler_active(cls) -> bool:
        """Внешний (Docker или локальный worker) планировщик жив по свежей heartbeat-метке."""
        from django.utils import timezone

        from apps.core.models import SystemHeartbeat

        hb = SystemHeartbeat.objects.filter(name='market_data_scheduler').first()
        if not hb:
            return False
        age_minutes = (timezone.now() - hb.last_seen).total_seconds() / 60.0
        return (hb.details or {}).get('source') in ('docker', 'worker') and age_minutes <= cls.HEARTBEAT_FRESH_MINUTES

    @classmethod
    def scheduler_activity(cls) -> dict:
        """Планирует ли система циклы прямо сейчас.

        Главный признак — свежесть heartbeat, а не флаг `running` в памяти
        веб-процесса. Воркер обычно запущен отдельной командой или в
        контейнере: флаг остаётся `false`, хотя циклы идут, и интерфейс
        пишет «Остановлен». Флаг `in_app_running` остаётся вторичным
        признаком: он нужен кнопкам включения и выключения.
        """
        from django.utils import timezone

        from apps.core.models import SystemHeartbeat
        from apps.core.scheduler_worker import pid_alive

        hb = SystemHeartbeat.objects.filter(name='market_data_scheduler').first()
        age_minutes = None
        process_alive = True
        if hb is not None:
            age_minutes = max(0.0, (timezone.now() - hb.last_seen).total_seconds() / 60.0)
            pid = (hb.details or {}).get('pid')
            if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                # Свежая метка не доказывает, что процесс жив: после остановки
                # она остаётся «свежей» ещё четверть часа, и экран показывал
                # работающий планировщик при выключенной системе.
                process_alive = pid_alive(pid)
        fresh = bool(
            age_minutes is not None
            and age_minutes <= cls.HEARTBEAT_FRESH_MINUTES
            and process_alive
        )
        with cls._lock:
            in_app_running = bool(cls._state['scheduler']['running'])
        return {
            'heartbeat_fresh': fresh,
            'heartbeat_age_minutes': age_minutes,
            'process_alive': process_alive,
            'in_app_running': in_app_running,
            'active': bool(fresh or in_app_running),
        }

    @classmethod
    def ensure_scheduler_running(cls, interval_min: int = 5) -> bool:
        """Legacy auto-start is explicitly disabled in the SQLite single-host profile.

        It never starts a loop or thread; new local starts go through the
        guarded ``start_loop`` channel only.
        """
        from scheduler_safety.integration.channels import SchedulerChannel
        from scheduler_safety.observability import (
            LoggingSafetyEventSink,
            SafetyEventType,
            emit_safety_event,
        )
        from scheduler_safety.types import ReasonCode

        emit_safety_event(
            LoggingSafetyEventSink(),
            SafetyEventType.CHANNEL_DISABLED,
            reason_code=ReasonCode.CHANNEL_DISABLED,
            channel=SchedulerChannel.ENSURE_SCHEDULER_RUNNING.value,
            message='legacy auto-start disabled by SQLite single-host safety policy',
        )
        return False

    @classmethod
    def _release_lease_session(cls, service, session, *, stop_event=None) -> None:
        with cls._lock:
            if stop_event is not None and cls._stop_events.get(service) is not stop_event:
                return
            if cls._lease_sessions.get(service) is not session:
                return
            cls._lease_sessions.pop(service, None)
        release = getattr(session, 'release', None)
        if callable(release):
            try:
                release()
            except Exception as exc:  # pragma: no cover - best effort
                logger.warning("Scheduler lease release failed for %s: %s", service, exc)

    @classmethod
    def start_loop(
        cls,
        service: str,
        interval_min: int | None = None,
        initial_delay_sec: int = 0,
    ) -> dict:
        if service not in ('scheduler', 'arbitrage_rss', 'fundamentals'):
            raise ValueError(f"Неизвестная фоновая служба: {service}")
        if service == 'scheduler' and cls.external_scheduler_active():
            with cls._lock:
                cls._state[service]['last_status'] = 'Заблокирован внешним планировщиком'
            return dict(cls._state[service])

        lease_session = None
        if service == 'scheduler':
            with cls._lock:
                if cls._state[service]['running']:
                    return dict(cls._state[service])
            lease_session = _open_runtime_lease_session()

        with cls._lock:
            if service == 'scheduler' and cls._state[service]['running']:
                if lease_session is not None:
                    release = getattr(lease_session, 'release', None)
                    if callable(release):
                        release()
                return dict(cls._state[service])
            cls._manually_stopped.discard(service)
            if interval_min is not None:
                cls._state[service]['interval_min'] = max(1, min(int(interval_min), 120))
            interval_sec = cls._state[service]['interval_min'] * 60
            stop_event = threading.Event()
            cls._stop_events[service] = stop_event
            if lease_session is not None:
                cls._lease_sessions[service] = lease_session
            if service == 'scheduler':
                from apscheduler.schedulers.background import BackgroundScheduler
                from apps.market_data.management.commands.run_scheduler import add_observers
                observers = BackgroundScheduler()
                add_observers(observers, immediate=False)
                observers.start()
                cls._observers = observers
            cls._state[service]['running'] = True
            cls._state[service]['last_status'] = 'Запущена (ожидание первого цикла)'
            cls._state[service]['last_error'] = None

        runners = {
            'scheduler': cls._run_scheduler_once,
            'arbitrage_rss': cls._run_arbitrage_rss_once,
            'fundamentals': cls._run_fundamentals_once,
        }
        runner = runners[service]

        def _loop():
            from scheduler_safety.integration.context import (
                LeaseAbortedError,
                active_lease_scope,
            )
            from scheduler_safety.guard import StartRejected
            from scheduler_safety.lease import FencingMismatch, LeaseProbeFailed
            from scheduler_safety.types import ReasonCode

            def _run_loop():
                def _wait_or_lease_lost(seconds: float) -> bool:
                    """Wait for interval/stop; return False when the lease was lost."""
                    deadline = time.monotonic() + max(0.0, float(seconds))
                    while not stop_event.is_set():
                        handle = getattr(lease_session, 'handle', None)
                        if handle is not None and (
                            handle.lease_lost or handle.lease_suspected or handle.released
                        ):
                            return False
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            return True
                        stop_event.wait(min(1.0, remaining))
                    return True

                lease_lost_reason = None
                try:
                    if initial_delay_sec > 0:
                        if not _wait_or_lease_lost(initial_delay_sec):
                            handle = getattr(lease_session, 'handle', None)
                            reason = getattr(handle, 'lost_reason', None) or ReasonCode.LEASE_LOST
                            lease_lost_reason = reason.value if hasattr(reason, 'value') else str(reason)
                            logger.warning(
                                "Background service %s stopped: lease lost while waiting to start (%s)",
                                service, lease_lost_reason,
                            )
                    while not stop_event.is_set() and not lease_lost_reason:
                        try:
                            if lease_session is not None:
                                if not lease_session.verify_cycle():
                                    handle = getattr(lease_session, 'handle', None)
                                    reason = getattr(handle, 'lost_reason', None) or ReasonCode.LEASE_LOST
                                    raise LeaseAbortedError(reason, 'runtime_manager')
                                msg = runner()
                            else:
                                msg = runner()
                            with cls._lock:
                                if cls._stop_events.get(service) is not stop_event or stop_event.is_set():
                                    return
                                cls._state[service]['last_run'] = _now_iso()
                                cls._state[service]['last_status'] = msg
                                cls._state[service]['last_error'] = None
                        except (LeaseAbortedError, StartRejected, FencingMismatch, LeaseProbeFailed) as exc:
                            reason = getattr(exc, 'reason_code', ReasonCode.LEASE_LOST)
                            lease_lost_reason = reason.value if hasattr(reason, 'value') else str(reason)
                            logger.warning(
                                "Background service %s stopped: lease/guard failure (%s)",
                                service, lease_lost_reason,
                            )
                            break
                        except Exception as exc:
                            from apps.market_data.fundamentals_ingestion import _sanitize_error_message

                            safe_err = _sanitize_error_message(exc)
                            logger.warning("Background service %s error: %s", service, safe_err)
                            with cls._lock:
                                if cls._stop_events.get(service) is not stop_event or stop_event.is_set():
                                    return
                                cls._state[service]['last_run'] = _now_iso()
                                cls._state[service]['last_error'] = safe_err[:220]
                                cls._state[service]['last_status'] = 'Ошибка цикла'
                        if not _wait_or_lease_lost(interval_sec):
                            handle = getattr(lease_session, 'handle', None)
                            reason = getattr(handle, 'lost_reason', None) or ReasonCode.LEASE_LOST
                            lease_lost_reason = reason.value if hasattr(reason, 'value') else str(reason)
                            logger.warning(
                                "Background service %s stopped: lease lost while idle (%s)",
                                service, lease_lost_reason,
                            )
                            break

                    with cls._lock:
                        if cls._stop_events.get(service) is not stop_event:
                            return
                        cls._state[service]['running'] = False
                        if lease_lost_reason:
                            cls._state[service]['last_status'] = f'Остановлен (lease потерян: {lease_lost_reason})'
                            cls._state[service]['last_error'] = lease_lost_reason
                        else:
                            cls._state[service]['last_status'] = 'Остановлена'
                finally:
                    if lease_session is not None:
                        cls._release_lease_session(service, lease_session, stop_event=stop_event)

            # The lease context must cover the whole local loop (including
            # idle intervals) so observer jobs run in other threads always see
            # the active lease and fail closed as soon as it is lost.
            if lease_session is not None:
                with active_lease_scope(
                    lease_session,
                    'runtime_manager',
                    process_global=True,
                    event_sink=getattr(lease_session, 'event_sink', None),
                ):
                    _run_loop()
            else:
                _run_loop()

        t = threading.Thread(target=_loop, name=f"nautilus-{service}", daemon=True)
        with cls._lock:
            cls._threads[service] = t
        t.start()
        return cls.status()[service]

    @classmethod
    def stop_loop(cls, service: str) -> dict:
        if service not in ('scheduler', 'arbitrage_rss', 'fundamentals'):
            raise ValueError(f"Неизвестная фоновая служба: {service}")
        session = None
        with cls._lock:
            cls._manually_stopped.add(service)
            ev = cls._stop_events.get(service)
            if ev is not None:
                ev.set()
            if service == 'scheduler' and getattr(cls, '_observers', None):
                cls._observers.shutdown(wait=False)
                cls._observers = None
            session = cls._lease_sessions.pop(service, None) if service == 'scheduler' else None
            cls._state[service]['running'] = False
            cls._state[service]['last_status'] = 'Остановлена'
        if session is not None:
            release = getattr(session, 'release', None)
            if callable(release):
                try:
                    release()
                except Exception as exc:  # pragma: no cover - best effort
                    logger.warning("Scheduler lease release failed for %s: %s", service, exc)
        return dict(cls._state[service])

    @classmethod
    def start_history_sync(cls, days: int = 365, timeframe: str = '4h',
                           symbols: list[str] | None = None) -> dict:
        if timeframe not in ('5m', '15m', '1h', '4h', '12h', '1d'):
            raise ValueError("Таймфрейм должен быть 5m, 15m, 1h, 4h, 12h или 1d.")
        safe_days = max(7, min(int(days or 365), 730))

        with cls._lock:
            if cls._state['sync_history']['running']:
                return dict(cls._state['sync_history'])
            cls._state['sync_history']['running'] = True
            cls._state['sync_history']['last_status'] = f"Загрузка {safe_days}д ({timeframe})…"
            cls._state['sync_history']['last_error'] = None

        def _worker():
            try:
                kwargs = {'days': safe_days, 'timeframe': timeframe}
                if symbols:
                    kwargs['symbols'] = list(symbols)
                call_command('sync_history', **kwargs)
                if symbols:
                    from django.conf import settings
                    from apps.exchanges.models import TradingPair
                    from apps.market_data.services import CryptoCollector

                    use_funding_contract = bool(
                        getattr(settings, 'MDF_FUNDING_WRITER_INTEGRATION_ENABLED', False)
                    )
                    for symbol in symbols:
                        pair = TradingPair.objects.filter(symbol=symbol).first()
                        if pair and pair.exchange:
                            collector = CryptoCollector(pair.exchange.exchange_id, pair.exchange)
                            if use_funding_contract:
                                now_utc = datetime.now(timezone.utc)
                                collector.backfill_funding_for_pair(
                                    pair, days=safe_days,
                                    evaluation_time=now_utc,
                                    collection_timestamp=now_utc,
                                )
                            else:
                                collector.backfill_funding_for_pair(pair, days=safe_days)
                with cls._lock:
                    cls._state['sync_history']['last_run'] = _now_iso()
                    cls._state['sync_history']['last_status'] = f"Готово: {safe_days}д ({timeframe})"
                    cls._state['sync_history']['last_error'] = None
            except Exception as exc:
                logger.warning("sync_history background error: %s", exc)
                with cls._lock:
                    cls._state['sync_history']['last_run'] = _now_iso()
                    cls._state['sync_history']['last_error'] = str(exc)[:220]
                    cls._state['sync_history']['last_status'] = 'Ошибка загрузки'
            finally:
                with cls._lock:
                    cls._state['sync_history']['running'] = False

        t = threading.Thread(target=_worker, name='nautilus-sync-history', daemon=True)
        with cls._lock:
            cls._threads['sync_history'] = t
        t.start()
        return cls.status()['sync_history']

    @classmethod
    def start_telegram_advisor(cls, username: str | None = None) -> dict:
        import json
        import urllib.request

        from django.contrib.auth.models import User
        from apps.accounts.models import SystemGlobalSettings, UserTradingProfile
        from apps.decision.advisor import NautilusAdvisorService
        from apps.decision.telegram import TelegramNotifier
        from apps.execution.terminal_api import _resolve_user_account

        gs = SystemGlobalSettings.get_settings()
        token = str(gs.telegram_bot_token or '').strip()
        allowed_chat = str(gs.telegram_chat_id or '').strip()
        if not token or not allowed_chat:
            raise ValueError("Укажите Telegram Bot Token и Chat ID в настройках (⚙), чтобы включить Telegram-чат.")

        with cls._lock:
            if cls._state['telegram_advisor']['running']:
                return dict(cls._state['telegram_advisor'])
            stop_event = threading.Event()
            cls._stop_events['telegram_advisor'] = stop_event
            cls._state['telegram_advisor']['running'] = True
            cls._state['telegram_advisor']['last_status'] = 'Слушает сообщения в Telegram…'
            cls._state['telegram_advisor']['last_error'] = None

        def _poll_tg():
            offset = 0
            user = User.objects.filter(username=username).first() if username else User.objects.order_by('id').first()
            while not stop_event.is_set():
                try:
                    url = f"https://api.telegram.org/bot{token}/getUpdates?timeout=15&offset={offset}"
                    with urllib.request.urlopen(url, timeout=22) as resp:
                        data = json.loads(resp.read().decode('utf-8'))
                    for upd in (data.get('result') or []):
                        offset = max(offset, int(upd.get('update_id', 0)) + 1)
                        msg = upd.get('message') or {}
                        chat_id = str((msg.get('chat') or {}).get('id') or '')
                        text = str(msg.get('text') or '').strip()
                        if not text or chat_id != allowed_chat or user is None:
                            continue
                        _, account = _resolve_user_account(user)
                        profile, _ = UserTradingProfile.objects.get_or_create(user=user)
                        entry = NautilusAdvisorService.ask(
                            question=text,
                            account=account,
                            user_profile=profile,
                        )
                        TelegramNotifier.send_message(
                            f"<b>Nautilus Советник ({entry['mode']})</b>\n{entry['answer'][:3800]}"
                        )
                        with cls._lock:
                            cls._state['telegram_advisor']['last_run'] = _now_iso()
                            cls._state['telegram_advisor']['last_status'] = f"Ответил на: {text[:40]}"
                            cls._state['telegram_advisor']['last_error'] = None
                except Exception as exc:
                    from apps.market_data.fundamentals_ingestion import _sanitize_error_message

                    safe_err = _sanitize_error_message(exc, secrets=(token,))
                    with cls._lock:
                        cls._state['telegram_advisor']['last_error'] = safe_err[:180]
                    stop_event.wait(5)

            with cls._lock:
                cls._state['telegram_advisor']['running'] = False
                cls._state['telegram_advisor']['last_status'] = 'Остановлен'

        t = threading.Thread(target=_poll_tg, name='nautilus-tg-advisor', daemon=True)
        with cls._lock:
            cls._threads['telegram_advisor'] = t
        t.start()
        return cls.status()['telegram_advisor']

    @classmethod
    def stop_telegram_advisor(cls) -> dict:
        with cls._lock:
            ev = cls._stop_events.get('telegram_advisor')
            if ev is not None:
                ev.set()
            cls._state['telegram_advisor']['running'] = False
            cls._state['telegram_advisor']['last_status'] = 'Остановлен'
            return dict(cls._state['telegram_advisor'])
