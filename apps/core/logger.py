import logging
import collections
from datetime import datetime

# Кольцевой буфер в оперативной памяти на 200 последних логов
MAX_LOG_ENTRIES = 200
SYSTEM_LOG_BUFFER = collections.deque(maxlen=MAX_LOG_ENTRIES)


class LiveMemoryLogHandler(logging.Handler):
    """
    Кастомный logging handler, перехватывающий системные события и запросы
    для отображения в плавающей консоли дашборда.
    """
    def emit(self, record):
        try:
            msg = self.format(record)
            entry = {
                'timestamp': datetime.fromtimestamp(record.created).strftime('%H:%M:%S'),
                'level': record.levelname,
                'logger': record.name.replace('apps.', ''),
                'message': msg
            }
            SYSTEM_LOG_BUFFER.append(entry)
        except Exception:
            self.handleError(record)


def get_system_logs(limit=100):
    """Возвращает последние логи системы"""
    return list(SYSTEM_LOG_BUFFER)[-limit:]


def add_system_log(level: str, logger_name: str, message: str):
    """Прямое добавление лога в буфер"""
    SYSTEM_LOG_BUFFER.append({
        'timestamp': datetime.now().strftime('%H:%M:%S'),
        'level': level.upper(),
        'logger': logger_name,
        'message': message
    })
