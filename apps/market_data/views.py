from django.http import JsonResponse
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_GET
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import Candle


@login_required
@require_GET
def api_candles_view(request):
    """
    API эндпоинт для графического движка (read-only):
    Отдает свечи OHLCV в формате TradingView Lightweight Charts / KLineChart:
    [{'time': 1670000000, 'open': 100, 'high': 105, 'low': 98, 'close': 102, 'volume': 1500}, ...]

    Логика предохранителя от "каши бирж": если передан account_id,
    свечи отдаются только для пары, привязанной к этой бирже.
    GET is strictly read-only: only queries existing Candle rows, never fetches from exchange.
    """
    symbol = request.GET.get('symbol')
    timeframe = request.GET.get('timeframe', '1h')
    account_id = request.GET.get('account_id')

    pair_qs = TradingPair.objects.filter(symbol=symbol)
    if account_id:
        account = ExchangeAccount.objects.filter(id=account_id, user=request.user).first()
        pair = pair_qs.filter(exchange=account).first() if account else None
    else:
        pair = pair_qs.filter(exchange__user=request.user).order_by('id').first()

    if not pair:
        return JsonResponse({'ok': False, 'error': f'Пара {symbol} не найдена'}, status=404)

    # Read-only: only query existing Candle rows. Never fetch from exchange on GET.
    candles_qs = Candle.objects.filter(pair=pair, timeframe=timeframe).order_by('timestamp')

    data = []
    for c in candles_qs:
        data.append({
            'time': int(c.timestamp.timestamp()),  # Unix timestamp в секундах
            'open': float(c.open),
            'high': float(c.high),
            'low': float(c.low),
            'close': float(c.close),
            'volume': float(c.volume),
        })

    exchange_id = pair.exchange.exchange_id if pair.exchange else None
    return JsonResponse({'ok': True, 'symbol': symbol, 'timeframe': timeframe, 'exchange': exchange_id, 'candles': data})
