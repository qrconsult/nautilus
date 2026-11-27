from django.http import JsonResponse
from django.contrib.auth.decorators import login_required
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import Candle
from apps.market_data.services import CryptoCollector


@login_required
def api_candles_view(request):
    """
    API эндпоинт для графического движка:
    Отдает свечи OHLCV в формате TradingView Lightweight Charts / KLineChart:
    [{'time': 1670000000, 'open': 100, 'high': 105, 'low': 98, 'close': 102, 'volume': 1500}, ...]

    Логика предохранителя от "каши бирж": если передан account_id,
    свечи отдаются только для пары, привязанной к этой бирже.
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

    # Если свечей в базе мало, подтягиваем с биржи через CCXT
    candles_qs = Candle.objects.filter(pair=pair, timeframe=timeframe).order_by('timestamp')
    if candles_qs.count() < 30 and pair.exchange:
        try:
            collector = CryptoCollector(pair.exchange.exchange_id, pair.exchange)
            collector.fetch_and_save_candles(pair.symbol, timeframe=timeframe, limit=100, account=pair.exchange)
            candles_qs = Candle.objects.filter(pair=pair, timeframe=timeframe).order_by('timestamp')
        except Exception:
            pass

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
