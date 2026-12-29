from django.http import JsonResponse
from django.contrib.auth.decorators import login_required
from apps.core.logger import get_system_logs, add_system_log


def health_check_view(request):
    """
    Эндпоинт проверки работоспособности системы (Health Check)
    """
    return JsonResponse({
        'status': 'healthy',
        'app': 'Crypto Combine',
        'version': '1.0'
    })


@login_required
def api_system_logs_view(request):
    """
    Эндпоинт для опроса живых системных логов плавающей консолью
    """
    if not request.user.is_staff:
        return JsonResponse({'ok': False, 'error': 'Forbidden'}, status=403)
    logs = get_system_logs(limit=100)
    return JsonResponse({'ok': True, 'status': 'ok', 'logs': logs})
