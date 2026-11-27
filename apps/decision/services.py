import json
import logging
import os
from pydantic import BaseModel, Field
from apps.accounts.models import UserTradingProfile, SystemGlobalSettings

logger = logging.getLogger(__name__)


class LLMVerdict(BaseModel):
    is_approved: bool = Field(description="Одобрен ли вход в сделку")
    confidence: float = Field(description="Оценка уверенности от 0.0 до 1.0")
    risk_level: str = Field(description="Уровень риска: LOW, MEDIUM, HIGH")
    reasoning: str = Field(description="Краткое объяснение решения на русском языке")
    available: bool = Field(
        default=True,
        description="Доступен ли LLM-фильтр. False — сработал fail-closed fallback.",
    )


class LLMSanityChecker:
    """
    Реальный вызов нейросетевых API (Google Gemini, OpenAI GPT, Anthropic Claude)
    с Pydantic валидацией структурированного JSON.
    """

    @classmethod
    def evaluate_signal(cls, signal: dict, user_profile: UserTradingProfile = None) -> LLMVerdict:
        action = signal.get('action')
        if action == 'HOLD':
            return LLMVerdict(
                is_approved=False,
                confidence=0.0,
                risk_level="LOW",
                reasoning="Сигнал нейтральный (HOLD). Вход не требуется."
            )

        # 1. Определение настроек ИИ (индивидуальные профиля или глобальные)
        global_settings = SystemGlobalSettings.get_settings()
        if user_profile and user_profile.override_global_ai:
            provider = user_profile.custom_llm_provider or global_settings.default_llm_provider
            model_name = user_profile.custom_model_name or global_settings.default_model_name
            api_key = user_profile.custom_api_key or os.getenv("GEMINI_API_KEY") or os.getenv("OPENAI_API_KEY")
            system_prompt = user_profile.custom_prompt or global_settings.global_system_prompt
        else:
            provider = global_settings.default_llm_provider
            model_name = global_settings.default_model_name
            api_key = os.getenv("GEMINI_API_KEY") or os.getenv("OPENAI_API_KEY") or os.getenv("ANTHROPIC_API_KEY")
            system_prompt = global_settings.global_system_prompt

        pair = signal.get('pair')
        reason = signal.get('reason')
        metrics = signal.get('metrics', {})

        oi_delta = metrics.get('oi_change_24h_pct')
        oi_delta_str = f", OI 24ч = {oi_delta:+.2f}%" if oi_delta is not None else ""

        hist_block = ""
        try:
            from apps.decision.historical_stats import HistoricalStatsService

            hist = HistoricalStatsService.compute_setup_base_rates(
                pair,
                action=action,
                funding_rate_pct=metrics.get('funding_rate_pct'),
                oi_change_24h_pct=oi_delta,
            )
            if hist.get('available') and hist.get('summary_line'):
                hist_block = f"\n- {hist['summary_line']}"
        except Exception as exc:
            logger.debug("Historical base rates unavailable for %s: %s", pair, exc)

        user_content = f"""
Проанализируйте торговый сетап квантовой системы:
- Инструмент: {pair}
- Предлагаемое действие: {action}
- Обоснование Rules Engine: {reason}
- Метрики деривативов: Funding Rate = {metrics.get('funding_rate_pct')}%, OI = ${metrics.get('oi_usd', 0):,.0f}{oi_delta_str}{hist_block}

Верните строго валидный JSON следующей структуры:
{{
  "is_approved": true,
  "confidence": 0.85,
  "risk_level": "LOW" | "MEDIUM" | "HIGH",
  "reasoning": "Краткое обоснование на русском языке"
}}
"""

        # 2. Реальный вызов провайдера
        try:
            # 2.1 Google Gemini
            if provider == 'google' and api_key:
                from google import genai
                client = genai.Client(api_key=api_key)
                response = client.models.generate_content(
                    model=model_name or 'gemini-2.5-flash',
                    contents=user_content,
                    config={
                        'system_instruction': system_prompt,
                        'response_mime_type': 'application/json',
                    }
                )
                data = json.loads(response.text)
                return LLMVerdict(**data)

            # 2.2 OpenAI (GPT-4o, GPT-4o-mini)
            elif provider == 'openai' and api_key:
                from openai import OpenAI
                client = OpenAI(api_key=api_key)
                completion = client.chat.completions.create(
                    model=model_name or 'gpt-4o-mini',
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_content}
                    ],
                    response_format={"type": "json_object"}
                )
                data = json.loads(completion.choices[0].message.content)
                return LLMVerdict(**data)

            # 2.3 Anthropic Claude
            elif provider == 'anthropic' and api_key:
                from anthropic import Anthropic
                client = Anthropic(api_key=api_key)
                msg = client.messages.create(
                    model=model_name or 'claude-3-5-haiku-20241022',
                    max_tokens=500,
                    system=system_prompt,
                    messages=[{"role": "user", "content": user_content}]
                )
                text = msg.content[0].text
                # Извлекаем JSON если модель добавила обертку
                clean_json = text[text.find('{'):text.rfind('}')+1]
                return LLMVerdict(**json.loads(clean_json))

        except Exception as e:
            logger.error(f"LLM-проверка недоступна ({provider}/{model_name}): {e}. FAIL-CLOSED: сделка заблокирована.")

        # Fallback при отсутствии ключа, неверном провайдере или сетевом сбое.
        # Принцип FAIL-CLOSED: если риск-фильтр не работает, вход запрещен.
        return LLMVerdict(
            is_approved=False,
            confidence=0.0,
            risk_level="HIGH",
            available=False,
            reasoning=(
                f"[Режим отказа]: LLM-проверка недоступна (провайдер: {provider}, модель: {model_name}). "
                f"LIVE-вход заблокирован по принципу fail-closed; PAPER-режим может продолжить исследование. "
                f"Сетап: {action} {pair} — {reason}"
            )
        )
