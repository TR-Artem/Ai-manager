# Презентация к защите практики

Итоговый файл: `Ai-manager_presentation.pptx` (12 слайдов, 16:9, заметки докладчика на каждом).
Рядом — `Ai-manager_presentation.pdf`, отрендеренный LibreOffice для проверки.

Всё, что на слайдах, получено из запущенного контура, его БД/логов и отчётов
репозитория. Ничего не нарисовано вместо интерфейса, цифры сверены с отчётами.

## Состав

| Путь | Назначение |
| --- | --- |
| `Ai-manager_presentation.pptx` | итоговая презентация |
| `Ai-manager_presentation.pdf` | PDF-рендер для проверки |
| `screenshots/*.png` | скриншоты 2x (3200×2000 px), снятые с живого контура |
| `evidence/` | реальные выводы API, CLI и БД, сохранённые скриптом подготовки |
| `prepare_demo_data.py` | подготовка демо-состояния (настройки, компании, сообщения, задачи, SLA) |
| `take_screenshots.py` | съёмка страниц Playwright и рендер выводов из `evidence/` |
| `build_presentation.py` | сборка PPTX из скриншотов и текста слайдов |
| `requirements.txt` | зависимости презентации (в `presentation/.venv`, не в основном `pyproject.toml`) |

## Пересборка с нуля

Нужны Docker, Python 3.12+ и (для PDF) LibreOffice.

```bash
cd "<корень репозитория>"

# 1. окружение презентации (локально, в .gitignore)
python3 -m venv presentation/.venv
presentation/.venv/bin/pip install -r presentation/requirements.txt
presentation/.venv/bin/python -m playwright install chromium

# 2. чистый контур и демо-данные (сброс БД и моков, миграции и seed применятся сами)
python3 presentation/prepare_demo_data.py --reset

# 3. скриншоты и выводы
presentation/.venv/bin/python presentation/take_screenshots.py

# 4. сборка PPTX
presentation/.venv/bin/python presentation/build_presentation.py

# 5. PDF для проверки (опционально)
soffice --headless --convert-to pdf --outdir presentation presentation/Ai-manager_presentation.pptx
```

Если контур уже поднят и с данными, шаг 2 без `--reset` добавит сообщения повторно;
для одних только настроек и выводов есть `--skip-events`.

## Что делает `prepare_demo_data.py`

Через публичные интерфейсы приложения, без правок кода и seed:

1. Настройки: `default_automation_mode=auto`, окно группировки 3 сек, `automation_enabled=true`.
2. Компании «ООО Вектор» и «ИП Громов» с чатами Telegram/MAX; правила маршрутизации
   по категориям (без них `/admin/routing-rules` пуст). Правило «счёт» с обязательными
   полями добавлено глобально, иначе валидатор отклоняет ответ классификатора для новых компаний.
3. Сообщения через Mock Wazzup (19 событий): счёт с реквизитами, акт сверки, УПД-вопрос,
   благодарность, претензия, неоднозначная просьба, счёт без реквизитов → уточнение →
   ответ, два сообщения одного запроса, MAX-чаты, неизвестный чат, повторная доставка.
4. Статусы задач в Mock Bitrix24 через `tasks.task.update`: `STATUS=3`, `STATUS=5` +
   `UF_RESULT_ACTION=prepared`, `UF_RESULT_SENT_TO_CLIENT=true`, `STATUS=5` без результата.
5. Сдвиг `transferred_at`/`sla_due_at` для двух задач и штатный `run_sla_and_sync`.
6. Возврат окна группировки к 45 сек и режима к `test` (как в seed).
7. Сохранение выводов в `evidence/`.

Все имена (`Ольга Смирнова`, `Игорь Лебедев`, `Марина Орлова`, `Денис Коваль`,
`Павел Громов`), компании и сообщения синтетические.

## Откуда цифры

| Слайд | Цифра | Источник |
| --- | --- | --- |
| 3 | 214 тестов, 5 прогонов | `docs/test-report.md` |
| 3 | 3 миграции | `alembic/versions` (0001, 0002, 0003) |
| 3 | 7 сервисов Docker Compose | `docker-compose.yml` |
| 3 | 3 роли веб-интерфейса | `docs/ui-guide.md`, `README.md` (в ТЗ упомянуты «4 роли», в коде три: admin, tracker, manager) |
| 3, 6 | 48 примеров, accuracy 1,0 | `evaluate_classifier --mode stub`, вывод в `evidence/evaluate_classifier_stub.txt` |
| 6 | confidence 0,93, 12 полей | `evidence/classifier_output.json` (из `ai_runs`) |
| 11 | 88,2% (15 из 17), 60% (15 из 25) | `docs/pilot-report.md` |
| 11 | 60,9 событий/с, 450 событий, 300 чатов, 8 потоков, 0 потерь, 0 dead | `docs/load-test-report.md` |
| 2 | «около трёхсот клиентских чатов» | постановка задачи (ТЗ); в репозитории этой цифры нет, в заметках докладчика указано |
| 1, 4, 5, 9 | 16 обращений, 5 открытых проверок, 19 событий | живой дашборд и БД демо-прогона |

## Карта слайдов

1. Титул — дашборд контура.
2. Проблема и цель — роли Wazzup / Битрикс24 / AI.
3. Четыре этапа и ключевые цифры.
4. Архитектура — схема потока и outbox.
5. Приём: `200 duplicate`, `202` и `chat_not_found` (живые ответы API).
6. AI-классификатор: JSON из БД и `evaluate_classifier`.
7. Очередь трекера и форма `confirm/correct`, правила маршрутизации.
8. Задача в Mock Bitrix24 (JSON) и таблица `/cases`.
9. Диалог: шаблон уточнения, переписка, окно группировки.
10. SLA и kill switch: уведомления из БД, баннер.
11. Аналитика и цифры отчётов с оговорками.
12. Итоги, ограничения, дальше.

## Оговорки для защиты

- Wazzup и Битрикс24 — моки; LLM по умолчанию `StubLLM`, accuracy 1,0 — свойство заглушки, не модели.
- Пилот и нагрузка — in-process/локальный контур, без сетевых задержек.
- Рабочие часы SLA хранятся в `system_settings.working_hours` и в UI не редактируются (показано в заметках).
- Окно группировки в демо 3 сек, по ТЗ 30–60 сек.
- Скриншот kill switch сделан переключением `automation_enabled` в БД с возвратом в `true`.
- На титуле нет персональных данных автора, группы и руководителя; при защите их можно добавить вручную.
