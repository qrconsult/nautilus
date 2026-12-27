# Nautilus — правила работы агентов

## SpannerCG (обязательно)

SpannerCG — основной инструмент понимания кода в проекте Nautilus. Перед любым
`grep`, поиском по файлам или чтением исходников сначала используй SpannerCG.

- **MCP:** `spannercg_explore` — основной вызов; возвращает verbatim-исходники,
  call path и blast radius за один запрос.
- **CLI:** `spannercg explore "<символы или вопрос>"`.
- **Worktree:** для git worktree обязательно передавать `projectPath` (MCP) /
  `-p` (CLI) = абсолютный путь worktree; не использовать
  `--repo qrconsult/nautilus`, если индекс shared instance отстаёт от ветки.
- Исходник, возвращённый `spannercg_explore`, считать прочитанным; не
  дублировать чтение через `Read`/`Grep`.
- `grep`/`Read` допустимы для не-кодовых файлов, строковых литералов или если
  SpannerCG недоступен; в последнем случае явно сообщить об этом.
- При недоступности SpannerCG проверить `docker ps` (контейнер `spannercg-omni`)
  и `spannercg repos`; не пропускать инструмент молча.
- Локальный `.spannercg/` не коммитить и не добавлять в git. Индексация нового
  worktree — только по решению пользователя.

Полная версия правила: `.agents/rules/spannercg.md`.
