import logging
import asyncio
import requests
from apps.accounts.models import SystemGlobalSettings

logger = logging.getLogger(__name__)


class TelegramNotifier:
    """
    Модуль отправки алертов и карточек сигналов в Telegram.
    Поддерживает режим ручной торговли по сигналам (без API-ключей):
    - карточка входа с размером позиции, стопом, лесенкой трейлинга и контекстом видео;
    - алерты по открытой ручной позиции («передвинь стоп в БУ / +1R», срабатывание стопа).
    """

    @classmethod
    def _send_html(cls, text: str) -> bool:
        settings = SystemGlobalSettings.get_settings()
        if not settings.telegram_alerts_enabled or not settings.telegram_bot_token or not settings.telegram_chat_id:
            logger.debug("Telegram уведомления отключены или не настроены.")
            return False

        url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
        payload = {
            "chat_id": settings.telegram_chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            resp = requests.post(url, json=payload, timeout=5)
            if resp.status_code == 200:
                return True
            logger.warning("Ошибка отправки Telegram алерта: %s", resp.text)
            return False
        except Exception as e:
            logger.error("Сетевой сбой отправки Telegram: %s", e)
            return False

    @classmethod
    def send_signal_alert(
        cls,
        signal: dict,
        verdict=None,
        size_usd=None,
        qty=None,
        influencer_ctx: dict | None = None,
    ) -> bool:
        pair = signal.get('pair')
        action = signal.get('action')
        entry = float(signal.get('entry_price') or 0)
        stop = float(signal.get('stop_loss') or 0)
        tp = float(signal.get('take_profit') or 0)
        reason = signal.get('reason') or ''
        strategy = signal.get('strategy_label') or signal.get('strategy') or ''
        tf = signal.get('timeframe') or ''

        def _fmt_px(v: float) -> str:
            if v >= 1000:
                return f"${v:,.2f}"
            if v >= 1:
                return f"${v:.4f}".rstrip('0').rstrip('.')
            return f"${v:.6f}".rstrip('0').rstrip('.')

        base_coin = str(pair or '').split('/')[0] or 'монет'
        stop_pct = abs(entry - stop) / entry * 100.0 if entry > 0 and stop > 0 else 0.0
        emoji = "🚀" if action == "LONG" else "🔻"
        header_meta = f" [{strategy} {tf}]".strip() if strategy else ""
        text = f"{emoji} <b>СИГНАЛ: {action} {pair}</b>{header_meta}\n\n"
        text += f"💵 <b>Вход (ориентир):</b> {_fmt_px(entry)}\n"
        text += f"🛑 <b>Stop-Loss:</b> {_fmt_px(stop)} ({stop_pct:.2f}%)\n"
        if tp > 0 and entry > 0:
            tp_pct = abs(tp - entry) / entry * 100.0
            text += f"🎯 <b>Take-Profit (цель):</b> {_fmt_px(tp)} ({tp_pct:.2f}%)\n"

        if size_usd is not None:
            size_f = float(size_usd)
            qty_f = float(qty) if qty else 0.0
            qty_str = f"{qty_f:.2f}" if qty_f >= 10 else (f"{qty_f:.4f}".rstrip('0').rstrip('.') if qty_f > 0 else "")
            qty_part = f" (ордер на бирже: <b>{qty_str} {base_coin}</b>)" if qty_str else ""
            text += f"📦 <b>Объём позиции:</b> ${size_f:,.2f}{qty_part}\n"

        ladder = signal.get('trailing_ladder') or []
        if ladder:
            text += "\n🪜 <b>Лесенка переноса стопа:</b>\n"
            for row in ladder[:3]:
                text += (
                    f"  • Цена ${row['trigger_price']:,.2f} (+{row['trigger_r']:g}R) "
                    f"→ стоп на <b>${row['new_stop']:,.2f}</b> ({row['label']})\n"
                )

        text += f"\n📊 <b>Обоснование:</b> {reason}\n"

        if influencer_ctx and influencer_ctx.get('available'):
            text += f"\n🎥 <b>Контекст свежих видео:</b> {influencer_ctx.get('summary_line')}\n"

        if verdict and getattr(verdict, 'reasoning', None):
            text += f"\n🧠 <b>ИИ Sanity Check:</b> {verdict.reasoning}\n"
            text += f"🎯 <b>Уверенность:</b> {verdict.confidence:.2f} | <b>Риск:</b> {verdict.risk_level}\n"

        text += "\n<i>Откройте Пульт Сигналов, чтобы отметить вход: http://127.0.0.1:8000/signals/</i>"

        sent = cls._send_html(text)
        if sent:
            logger.info("Алерт в Telegram успешно отправлен для %s", pair)
        return sent

    @classmethod
    def send_position_alert(
        cls,
        position,
        event_type: str,
        message: str,
        cur_price=None,
        new_stop=None,
    ) -> bool:
        pair_symbol = position.pair.symbol
        icons = {
            'TRAILING_STEP': '🔔 ПЕРЕДВИНЬ СТОП',
            'STOP_HIT': '🛑 СТОП-ЛОСС ДОСТИГНУТ',
            'TP_HIT': '🎯 ТЕЙК-ПРОФИТ ДОСТИГНУТ',
        }
        title = icons.get(event_type, '📌 ОБНОВЛЕНИЕ ПОЗИЦИИ')
        text = f"<b>{title}: {position.side} {pair_symbol}</b> [{position.mode}]\n\n"
        text += f"{message}\n"
        if cur_price is not None:
            text += f"📈 <b>Текущая цена:</b> ${float(cur_price):,.4f}\n"
        if new_stop is not None:
            text += f"🛡 <b>Новый стоп-лосс:</b> <b>${float(new_stop):,.4f}</b>\n"
        text += f"💵 <b>Цена входа:</b> ${float(position.entry_price):,.4f}\n"
        text += "\n<i>Пульт Сигналов: http://127.0.0.1:8000/signals/</i>"
        return cls._send_html(text)

