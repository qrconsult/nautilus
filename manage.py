#!/usr/bin/env python
"""Django's command-line utility for administrative tasks."""
import os
import sys


def _force_utf8_streams():
    """Пишет вывод в UTF-8 независимо от локали Windows.

    При перенаправлении в файл Python берёт кодировку из локали (cp1251), и
    кириллица в логах планировщика превращается в мусор при чтении как UTF-8.
    Ошибки кодирования не должны ронять процесс: непереводимый символ
    заменяется, а не выбрасывает исключение.
    """
    for stream_name in ('stdout', 'stderr'):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, 'reconfigure', None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding='utf-8', errors='replace')
        except (ValueError, OSError):
            pass


def main():
    """Run administrative tasks."""
    _force_utf8_streams()
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
    try:
        from django.core.management import execute_from_command_line
    except ImportError as exc:
        raise ImportError(
            "Couldn't import Django. Are you sure it's installed and "
            "available on your PYTHONPATH environment variable? Did you "
            "forget to activate a virtual environment?"
        ) from exc
    execute_from_command_line(sys.argv)


if __name__ == '__main__':
    main()
