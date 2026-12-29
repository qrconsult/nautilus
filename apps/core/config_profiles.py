"""Validated, versioned and audited research configuration profiles (P3).

Only whitelisted research presentation settings are supported: currently
Opportunity Ranking factor weights (RANK_V0_DRAFT). Protected contracts
(ResearchGate, DSR/P13, B1/B2, Scheduler Safety, execution, SystemGlobalSettings)
are not reachable from this module.

Design:
  * every version is content-addressed (SHA-256 of canonical JSON) and immutable;
  * activation deactivates other versions of the same key and writes audit rows;
  * active profile is re-validated on read; invalid/tampered config falls back
    to the spec defaults and is reported (never silently applied);
  * validation is strict: exact factor set, finite numeric values in
    [MIN_WEIGHT, MAX_WEIGHT], sum of weights = 1.0 ± tolerance, unknown keys
    rejected.
"""
import hashlib
import json
import logging
import math

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from apps.core.models import ResearchConfigAudit, ResearchConfigProfile

logger = logging.getLogger(__name__)

KEY_RANKING_WEIGHTS = ResearchConfigProfile.KEY_RANKING_WEIGHTS

DEFAULT_RANKING_WEIGHTS = {
    "edge": 0.25,
    "data_quality": 0.15,
    "freshness": 0.15,
    "liquidity": 0.10,
    "volatility": 0.10,
    "market_regime": 0.05,
    "manipulation_risk": 0.10,
    "confirmation": 0.10,
}
RANKING_FACTOR_CODES = tuple(DEFAULT_RANKING_WEIGHTS.keys())

MIN_WEIGHT = 0.01
MAX_WEIGHT = 0.50
SUM_TOLERANCE = 1e-6


def canonical_json(config):
    return json.dumps(config, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False)


def config_hash(config):
    return hashlib.sha256(canonical_json(config).encode("utf-8")).hexdigest()


def validate_ranking_config(raw):
    """Strict whitelist validation. Returns (clean_config, errors)."""
    errors = []
    if not isinstance(raw, dict):
        return None, ["Конфигурация должна быть JSON-объектом."]
    unknown_top = sorted(set(raw.keys()) - {"weights"})
    if unknown_top:
        errors.append("Недопустимые ключи конфигурации: %s." % ", ".join(unknown_top))
    weights = raw.get("weights")
    if not isinstance(weights, dict):
        errors.append("Поле weights обязательно и должно быть объектом.")
        return None, errors
    missing = [c for c in RANKING_FACTOR_CODES if c not in weights]
    extra = sorted(set(weights.keys()) - set(RANKING_FACTOR_CODES))
    if missing:
        errors.append("Отсутствуют веса факторов: %s." % ", ".join(missing))
    if extra:
        errors.append("Неизвестные факторы: %s." % ", ".join(extra))
    clean_weights = {}
    total = 0.0
    for code in RANKING_FACTOR_CODES:
        if code not in weights:
            continue
        val = weights.get(code)
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            errors.append("Вес %s должен быть числом." % code)
            continue
        try:
            v = float(val)
        except (TypeError, ValueError):
            errors.append("Вес %s должен быть числом." % code)
            continue
        if not math.isfinite(v):
            errors.append("Вес %s должен быть конечным числом." % code)
            continue
        if v < MIN_WEIGHT or v > MAX_WEIGHT:
            errors.append("Вес %s вне диапазона [%.2f, %.2f]." % (
                code, MIN_WEIGHT, MAX_WEIGHT))
            continue
        clean_weights[code] = v
        total += v
    if not errors:
        if abs(total - 1.0) > SUM_TOLERANCE:
            errors.append("Сумма весов должна быть 1.0 (сейчас %.6f)." % total)
    if errors:
        return None, errors
    return {"weights": clean_weights}, []


def _actor_or_none(actor):
    try:
        if actor is not None and getattr(actor, "is_authenticated", False) and actor.pk:
            return actor
    except Exception:  # noqa: BLE001
        pass
    return None


def _audit(key, version, action, actor=None, config_hash_value="", details=None,
           profile=None):
    return ResearchConfigAudit.objects.create(
        profile=profile, key=key, version=version, action=action,
        actor=_actor_or_none(actor), config_hash=config_hash_value or "",
        details=details or {},
    )


def create_profile_version(key, raw_config, actor=None, note=""):
    """Validate and create a new inactive version. Returns (profile, errors)."""
    if key != KEY_RANKING_WEIGHTS:
        return None, ["Неподдерживаемый ключ профиля: %s." % key]
    clean, errors = validate_ranking_config(raw_config)
    if errors:
        return None, errors
    note = (note or "").strip()[:255]
    with transaction.atomic():
        last = (ResearchConfigProfile.objects.filter(key=key)
                .order_by("-version").first())
        version = (last.version + 1) if last is not None else 1
        h = config_hash(clean)
        profile = ResearchConfigProfile.objects.create(
            key=key, version=version, config=clean, config_hash=h,
            is_active=False, note=note, created_by=_actor_or_none(actor),
        )
        _audit(key, version, "CREATE", actor, h, {"note": note},
               profile=profile)
    return profile, []


def activate_profile(profile_id, actor=None):
    """Validate and activate one version; deactivates other versions of key."""
    try:
        profile = ResearchConfigProfile.objects.get(pk=profile_id)
    except ResearchConfigProfile.DoesNotExist:
        return None, ["Профиль не найден."]
    if profile.key != KEY_RANKING_WEIGHTS:
        return None, ["Неподдерживаемый ключ профиля."]
    clean, errors = validate_ranking_config(profile.config)
    if errors:
        return None, ["Активный профиль не прошёл валидацию: " + "; ".join(errors)]
    if config_hash(clean) != profile.config_hash:
        return None, ["Хэш конфигурации не совпадает — профиль повреждён."]
    with transaction.atomic():
        others = list(ResearchConfigProfile.objects.filter(
            key=profile.key, is_active=True).exclude(pk=profile.pk))
        for other in others:
            other.is_active = False
            other.save(update_fields=["is_active"])
            _audit(profile.key, other.version, "DEACTIVATE", actor,
                   other.config_hash, {"reason": "activate v%d" % profile.version},
                   profile=other)
        profile.is_active = True
        profile.save(update_fields=["is_active"])
        _audit(profile.key, profile.version, "ACTIVATE", actor,
               profile.config_hash, {"note": profile.note},
               profile=profile)
    return profile, []


def get_active_ranking_weights():
    """Return (weights, info). Falls back to spec defaults safely."""
    info = {"source": "spec_default", "active": False, "version": None,
            "profile_id": None, "hash": None, "note": "",
            "table_available": True, "errors": []}
    try:
        profile = (ResearchConfigProfile.objects
                   .filter(key=KEY_RANKING_WEIGHTS, is_active=True)
                   .order_by("-version").first())
    except Exception as exc:  # noqa: BLE001 - table may not be migrated yet
        logger.warning("Research config profile unavailable: %s", exc)
        info["table_available"] = False
        info["source"] = "spec_default (profile table unavailable)"
        return dict(DEFAULT_RANKING_WEIGHTS), info
    if profile is None:
        return dict(DEFAULT_RANKING_WEIGHTS), info
    clean, errors = validate_ranking_config(profile.config)
    if errors or config_hash(clean) != profile.config_hash:
        info["errors"] = errors or ["хэш конфигурации не совпадает"]
        info["source"] = "spec_default (invalid active profile rejected)"
        logger.warning("Active research config profile v%s rejected: %s",
                       profile.version, info["errors"])
        return dict(DEFAULT_RANKING_WEIGHTS), info
    info.update({
        "source": "profile", "active": True, "version": profile.version,
        "profile_id": profile.pk, "hash": profile.config_hash,
        "note": profile.note,
    })
    return dict(clean["weights"]), info


# --------------------------------------------------------------------------
# Staff-only UI (GET + validated POST; CSRF protected)
# --------------------------------------------------------------------------

FACTOR_LABELS_UI = {
    "edge": "Edge — источниковая доходность/преимущество",
    "data_quality": "Качество исходных данных",
    "freshness": "Свежесть",
    "liquidity": "Ликвидность (turnover proxy)",
    "volatility": "Волатильность",
    "market_regime": "Рыночный режим (пока UNAVAILABLE в расчёте)",
    "manipulation_risk": "Риск манипуляции (Asset Risk эвристики)",
    "confirmation": "Подтверждение независимыми источниками",
}


def _parse_posted_weights(post):
    out = {}
    for code in RANKING_FACTOR_CODES:
        raw = post.get("w_" + code)
        if raw is None or str(raw).strip() == "":
            out[code] = None
            continue
        try:
            out[code] = float(str(raw).strip().replace(",", "."))
        except (TypeError, ValueError):
            out[code] = str(raw).strip()[:32]
    return out


@login_required
@require_http_methods(["GET", "POST"])
def config_profiles_view(request):
    """Staff-only management of validated research configuration profiles."""
    if not request.user.is_staff:
        raise PermissionDenied("Config Profiles доступен только staff.")

    errors = []
    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        if action == "create":
            weights = _parse_posted_weights(request.POST)
            note = (request.POST.get("note") or "").strip()[:255]
            profile, errs = create_profile_version(
                KEY_RANKING_WEIGHTS, {"weights": weights}, request.user, note)
            if errs:
                errors = errs
            else:
                return redirect("/config-profiles/?ok=created")
        elif action == "activate":
            raw_id = request.POST.get("profile_id")
            try:
                profile_id = int(str(raw_id))
            except (TypeError, ValueError):
                errors = ["Некорректный идентификатор профиля."]
            else:
                profile, errs = activate_profile(profile_id, request.user)
                if errs:
                    errors = errs
                else:
                    return redirect("/config-profiles/?ok=activated")
        else:
            errors = ["Неизвестное действие."]

    try:
        profiles = list(ResearchConfigProfile.objects
                        .select_related("created_by")
                        .order_by("-version", "-id"))
    except Exception as exc:  # noqa: BLE001 - table may not be migrated yet
        logger.warning("Config profiles list unavailable: %s", exc)
        profiles = None
    try:
        audits = list(ResearchConfigAudit.objects
                      .select_related("actor")
                      .order_by("-created_at", "-id")[:100])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Config profiles audit unavailable: %s", exc)
        audits = None

    profile_rows = []
    for p in profiles or []:
        cfg = p.config if isinstance(p.config, dict) else {}
        weights = cfg.get("weights") if isinstance(cfg.get("weights"), dict) else {}
        profile_rows.append({
            "id": p.pk, "version": p.version, "is_active": p.is_active,
            "hash": p.config_hash, "hash_short": p.config_hash[:12],
            "note": p.note,
            "created_by": (p.created_by.username
                           if p.created_by is not None else "—"),
            "created_at": p.created_at,
            "weights": [{"code": c, "value": weights.get(c)}
                        for c in RANKING_FACTOR_CODES],
        })
    audit_rows = [{
        "id": a.pk, "key": a.key, "version": a.version, "action": a.action,
        "action_badge": {"CREATE": "ds-badge-info",
                         "ACTIVATE": "ds-badge-long",
                         "DEACTIVATE": "ds-badge-warn"}.get(
                             a.action, "ds-badge-muted"),
        "actor": a.actor.username if a.actor is not None else "—",
        "hash_short": (a.config_hash or "")[:12],
        "created_at": a.created_at,
        "details": json.dumps(a.details or {}, ensure_ascii=False)[:240],
    } for a in (audits or [])]

    effective_weights, profile_info = get_active_ranking_weights()
    if errors:
        form_source = _parse_posted_weights(request.POST)
    else:
        form_source = dict(effective_weights)
    form_rows = [{
        "code": c, "label": FACTOR_LABELS_UI[c],
        "value": form_source.get(c, ""),
    } for c in RANKING_FACTOR_CODES]
    sum_preview = None
    try:
        vals = [float(form_source.get(c)) for c in RANKING_FACTOR_CODES]
        if all(math.isfinite(v) for v in vals):
            sum_preview = round(sum(vals), 6)
    except (TypeError, ValueError):
        sum_preview = None

    ok = (request.GET.get("ok") or "").strip()
    ok_message = {"created": "Новая версия профиля создана (не активна).",
                  "activated": "Профиль активирован; предыдущая версия деактивирована и занесена в аудит."}.get(ok, "")

    context = {
        "nav_active": "config_profiles",
        "errors": errors,
        "ok_message": ok_message,
        "profiles": profiles,
        "profiles_error": profiles is None,
        "profile_rows": profile_rows,
        "audits_error": audits is None,
        "audit_rows": audit_rows,
        "form_rows": form_rows,
        "sum_preview": sum_preview,
        "effective_weights": effective_weights,
        "profile_info": profile_info,
        "min_weight": MIN_WEIGHT, "max_weight": MAX_WEIGHT,
        "sum_tolerance": SUM_TOLERANCE,
        "factor_codes": RANKING_FACTOR_CODES,
        "now_text": timezone.localtime().strftime("%d.%m.%Y %H:%M"),
    }
    return render(request, "config_profiles.html", context)
