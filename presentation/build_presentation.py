"""Сборка презентации «AI-диспетчер клиентских обращений» (12 слайдов, 16:9).

Запуск:
    presentation/.venv/bin/python presentation/build_presentation.py

Вход: presentation/screenshots/*.png (снимает take_screenshots.py) и текст слайдов ниже.
Выход: presentation/Ai-manager_presentation.pptx
Цифры в слайдах сверяются с docs/test-report.md, docs/pilot-report.md,
docs/load-test-report.md и выводами presentation/evidence/ (см. presentation/README.md).
"""

from __future__ import annotations

import io
from pathlib import Path

from lxml import etree
from PIL import Image
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE
from pptx.enum.text import PP_ALIGN, MSO_ANCHOR
from pptx.oxml.ns import qn
from pptx.util import Emu, Inches, Pt

HERE = Path(__file__).resolve().parent
SHOTS = HERE / "screenshots"
OUT = HERE / "Ai-manager_presentation.pptx"

PAPER = "F6F3EC"
INK = "1D1D1B"
ACCENT = "C8553D"
MUTED = "6F6A61"
LINE = "D8D2C6"
PAPER_DEEP = "ECE6D9"

SERIF = "Georgia"
SANS = "Arial"
MONO = "Menlo"

FOOTER = "AI-диспетчер · производственная практика · 2026"
TOTAL = 12


def rgb(hex_value: str) -> RGBColor:
    return RGBColor.from_string(hex_value)


# --- низкоуровневые помощники -------------------------------------------------

def set_background(slide) -> None:
    fill = slide.background.fill
    fill.solid()
    fill.fore_color.rgb = rgb(PAPER)


def text(slide, x, y, w, h, paragraphs, anchor=MSO_ANCHOR.TOP):
    """paragraphs: список dict(runs=[(text, style)], align, space_after, line)."""
    box = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
    tf = box.text_frame
    tf.word_wrap = True
    tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
    tf.vertical_anchor = anchor
    for index, para in enumerate(paragraphs):
        p = tf.paragraphs[0] if index == 0 else tf.add_paragraph()
        p.alignment = para.get("align", PP_ALIGN.LEFT)
        p.space_after = Pt(para.get("space_after", 0))
        if "line" in para:
            p.line_spacing = para["line"]
        for chunk, style in para["runs"]:
            run = p.add_run()
            run.text = chunk
            font = run.font
            font.name = style.get("font", SANS)
            font.size = Pt(style.get("size", 14))
            font.bold = style.get("bold", False)
            font.italic = style.get("italic", False)
            font.color.rgb = rgb(style.get("color", INK))
    return box


def P(*runs, align=PP_ALIGN.LEFT, space_after=0, line=None):
    item = {"runs": list(runs), "align": align, "space_after": space_after}
    if line is not None:
        item["line"] = line
    return item


def S(font=SANS, size=14, color=INK, bold=False, italic=False):
    return {"font": font, "size": size, "color": color, "bold": bold, "italic": italic}


def bullet(body: str, space_after=10, size=15):
    return P(("—  ", S(SANS, size, ACCENT, bold=True)), (body, S(SANS, size, INK)), space_after=space_after, line=1.15)


def strip_style(shape) -> None:
    """Убрать стиль темы (тени/эффекты), чтобы фигуры и линии рисовались ровно."""
    style = shape._element.find(qn("p:style"))
    if style is not None:
        shape._element.remove(style)


def rule(slide, x1, y1, x2, y2, color=LINE, width=0.75):
    line = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, Inches(x1), Inches(y1), Inches(x2), Inches(y2))
    strip_style(line)
    line.line.color.rgb = rgb(color)
    line.line.width = Pt(width)
    return line


def arrow(slide, x1, y1, x2, y2, color=INK):
    line = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, Inches(x1), Inches(y1), Inches(x2), Inches(y2))
    strip_style(line)
    line.line.color.rgb = rgb(color)
    line.line.width = Pt(1)
    ln = line.line._get_or_add_ln()
    tail = etree.SubElement(ln, qn("a:tailEnd"))
    tail.set("type", "triangle")
    tail.set("w", "med")
    tail.set("len", "med")
    return line


def box(slide, x, y, w, h, paragraphs, fill=None, border=INK, border_width=1.0):
    shape = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(x), Inches(y), Inches(w), Inches(h))
    strip_style(shape)
    if fill:
        shape.fill.solid()
        shape.fill.fore_color.rgb = rgb(fill)
    else:
        shape.fill.background()
    shape.line.color.rgb = rgb(border)
    shape.line.width = Pt(border_width)
    tf = shape.text_frame
    tf.word_wrap = True
    tf.margin_left = tf.margin_right = Inches(0.1)
    tf.margin_top = tf.margin_bottom = Inches(0.05)
    tf.vertical_anchor = MSO_ANCHOR.MIDDLE
    for index, para in enumerate(paragraphs):
        p = tf.paragraphs[0] if index == 0 else tf.add_paragraph()
        p.alignment = para.get("align", PP_ALIGN.CENTER)
        for chunk, style in para["runs"]:
            run = p.add_run()
            run.text = chunk
            run.font.name = style.get("font", SANS)
            run.font.size = Pt(style.get("size", 12))
            run.font.bold = style.get("bold", False)
            run.font.italic = style.get("italic", False)
            run.font.color.rgb = rgb(style.get("color", INK))
    return shape


def picture_from_image(slide, image: Image.Image, x, y, w, border=True):
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    buffer.seek(0)
    pic = slide.shapes.add_picture(buffer, Inches(x), Inches(y), width=Inches(w))
    if border:
        pic.line.color.rgb = rgb(LINE)
        pic.line.width = Pt(0.75)
    return pic, pic.height / 914400


def shot(name: str) -> Image.Image:
    return Image.open(SHOTS / f"{name}.png").convert("RGB")


def crop(name: str, box_px: tuple[int, int, int, int]) -> Image.Image:
    return shot(name).crop(box_px)


def term(name: str) -> Image.Image:
    """Окно терминала без полей и подписи внутри PNG (окно 1360×760 css px при scale 2)."""
    return crop(name, (230, 110, 2970, 1650))


def chrome(slide, number: int, kicker: str, title: str | None = None) -> None:
    set_background(slide)
    text(slide, 0.75, 0.46, 9.0, 0.3, [P((kicker.upper(), S(SANS, 10.5, ACCENT, bold=True)))])
    if title:
        text(slide, 0.75, 0.8, 11.9, 0.9, [P((title, S(SERIF, 30, INK)))])
    rule(slide, 0.75, 6.86, 12.58, 6.86)
    text(slide, 0.75, 6.98, 9.0, 0.3, [P((FOOTER, S(SANS, 9, MUTED)))])
    text(slide, 11.58, 6.98, 1.0, 0.3, [P((f"{number:02d} / {TOTAL}", S(SANS, 9, MUTED)), align=PP_ALIGN.RIGHT)])


def caption(slide, x, y, w, body: str, size=11.5):
    text(slide, x, y, w, 0.6, [P((body, S(SERIF, size, MUTED, italic=True)), line=1.1)])


def set_notes(slide, body: str) -> None:
    slide.notes_slide.notes_text_frame.text = body


# --- содержимое ---------------------------------------------------------------

NOTES = [
    # 1. Титул
    "Добрый день. Тема работы — AI-диспетчер клиентских обращений: сервис, который принимает сообщения "
    "из клиентских чатов Telegram и MAX, разбирает их и создаёт задачи в Битрикс24. На экране — дашборд "
    "запущенного контура, все цифры в презентации взяты из приложения, его базы и отчётов репозитория. "
    "Сразу оговорка: Wazzup и Битрикс24 в работе — моки, а LLM по умолчанию заглушка. Дальше — зачем это "
    "нужно и как устроено.",

    # 2. Проблема и цель
    "Исходная проблема: трекер вручную читает около трёхсот клиентских чатов, сам решает, где задача, и "
    "передаёт её в отдел, поэтому задачи теряются или дублируются. Цель практики — разделить роли: Wazzup "
    "отвечает за канал, Битрикс24 — за учёт, AI — только за понимание текста. AI не выносит бухгалтерских "
    "и налоговых заключений и не пишет клиенту произвольный текст: клиент получает только шаблонные "
    "сообщения. Число чатов взято из постановки задачи, в репозитории его нет — так и стоит говорить.",

    # 3. Что сделано
    "За практику прошли четыре этапа: фундамент с моками, приём событий и классификатор, маршрутизация с "
    "задачами и интерфейсом, затем SLA, аналитика, безопасность и пилот. Внизу цифры, которые можно "
    "проверить: 214 тестов, которые прогонялись пять раз подряд без падений, три миграции, семь сервисов "
    "Docker Compose. В веб-интерфейсе три роли — admin, tracker и manager; отдельная dev-учётка нужна только "
    "для разработки. Сорок восемь примеров оценки классификатора — синтетическая выборка.",

    # 4. Архитектура
    "Схема читается слева направо. Событие приходит в Mock Wazzup, FastAPI проверяет подпись HMAC и "
    "записывает событие с ключом идемпотентности channel:chat_id:message_id. Всё внешнее идёт через таблицу "
    "outbox: при сбое повторяется с паузой, после лимита уходит в dead и попадает в ручную проверку. Worker "
    "группирует сообщения, классификатор возвращает JSON, а выбирает отдел, исполнителя и срок правило "
    "маршрутизации, а не модель. Ответы клиенту уходят только по шаблонам.",

    # 5. Приём
    "Здесь реальные ответы API, сохранённые скриптом подготовки демо. Первый — повторная доставка того же "
    "события: сервер отвечает 200 duplicate и не создаёт вторую запись. Второй — сообщение из чата, которого "
    "нет в справочнике: оно принимается с кодом 202 и попадает в ручную проверку с причиной chat_not_found, "
    "а не теряется. Подпись HMAC-SHA256 считается по сырому телу запроса, неверная подпись даёт 401. Lease, "
    "backoff и dead относятся к outbox и показаны на предыдущей схеме.",

    # 6. Классификатор
    "Классификатор возвращает строгий JSON из двенадцати полей, как в техническом задании; слева реальный "
    "ответ из ai_runs с confidence 0,93. Ответ проверяется схемой и бизнес-правилами, при ошибке делается одна "
    "попытка repair, дальше — ручная проверка. Порог автообработки 0,90, ниже 0,70 — трекеру. Справа оценка на "
    "48 примерах: точность 1,0. Важно: это StubLLM, детерминированная заглушка, поэтому единица подтверждает "
    "корректность пайплайна, а не качество реальной модели.",

    # 7. Очередь трекера
    "Это очередь ручной проверки, которую видит трекер. Претензия с высоким риском поднята наверх, ниже — "
    "низкая уверенность: УПД, консультация по налогам, просьба «как в прошлый раз». Трекер подтверждает "
    "предложение или исправляет класс, категорию и действие и при необходимости переопределяет исполнителя. "
    "Маршрут строится по правилам: компания и категория дают отдел, основной, заместитель и резервный дают "
    "исполнителя. Если правила или исполнителя нет, элемент уходит на разбор, а не назначается случайному "
    "сотруднику.",

    # 8. Битрикс24
    "Слева — реальная задача из Mock Bitrix24: ответственный 101, дедлайн, описание с исходным сообщением и "
    "поля UF_AI_CASE_ID и UF_AI_CATEGORY. Справа — таблица обращений того же прогона. Перед созданием система "
    "ищет задачу по UF_AI_CASE_ID, а комментарии помечаются маркером ai-case с идентификатором кейса, поэтому "
    "повтор вебхука или ретрай не создаёт дубль. Клиенту подтверждение уходит только после регистрации задачи.",

    # 9. Диалог
    "Клиент пишет «Выставите счёт на оплату» без реквизитов, система отвечает шаблоном: уточните сумму, "
    "контрагента и основание. Ответ в той же переписке привязывается к тому же кейсу, и задача создаётся, "
    "когда обязательные поля заполнены. Справа переписка из карточки трекера: несколько сообщений подряд "
    "и ответ с суммой. В демо окно группировки три секунды; по техническому заданию это 30–60 секунд, по "
    "умолчанию 45. Два независимых запроса в одной пачке дают два обращения.",

    # 10. SLA и kill switch
    "Слева реальные уведомления из базы: напоминание о неначатой задаче, приближение срока, нарушение SLA с "
    "эскалацией руководителю и предупреждение result_validation_failed, когда задача закрыта без результата. "
    "Срок считается по рабочим часам Europe/Moscow, 09:00–18:00 по будням; эти часы лежат в системных "
    "настройках и в интерфейсе пока не редактируются. «Выполнено» в Битрикс24 не означает, что клиент получил "
    "результат — это две отдельные проверки. Справа баннер kill switch: при выключении новые обращения не "
    "создают задач и не отправляют сообщений.",

    # 11. Аналитика
    "Аналитика собрана из тех же данных, что и страницы. Крупная цифра — 88,2 процента: авто-обработка "
    "типовых сценариев пилота, 15 из 17. Общая доля — 60 процентов, потому что выборка намеренно содержит "
    "претензии, неоднозначные и неполные обращения; разрыв показываю, а не прячу. Нагрузка 60,9 события в "
    "секунду получена на одном ноутбуке с заглушкой LLM, без сетевых задержек. Всё здесь — синтетика и моки, "
    "и это стоит говорить вслух.",

    # 12. Итоги
    "Итог: работает полный контур на моках — от вебхука до задачи, уточнений, SLA и аналитики, с тестами и "
    "документацией. За рамками осталось: проверка реальных Wazzup и Битрикс24, реальные лимиты API, реальные "
    "персональные данные, а модель по умолчанию — заглушка. Дальше логичны четыре шага: подключить реальные "
    "API, включить LLM_MODE=real и откалибровать пороги на выборке заказчика, затем пилот на 20–30 клиентах. "
    "Код и отчёты — в репозитории TR-Artem/Ai-manager, спасибо, готов ответить на вопросы.",
]


def slide_title(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    chrome(slide, 1, "Производственная практика")
    text(slide, 0.75, 1.95, 5.9, 2.6, [P(("AI-диспетчер клиентских обращений", S(SERIF, 44, INK)), line=1.02)])
    text(slide, 0.75, 4.3, 5.4, 1.0, [
        P(("Автоматизация разбора и маршрутизации сообщений из Telegram и MAX в задачи Битрикс24",
           S(SANS, 16, MUTED)), line=1.2)
    ])
    text(slide, 0.75, 5.6, 5.7, 1.2, [
        P(("Учебный проект для ООО «АудитКонсалт»", S(SANS, 14, MUTED)), space_after=4),
        P(("2026", S(SANS, 14, MUTED))),
    ])
    hero = crop("01_dashboard", (560, 0, 3200, 2000))
    _, height = picture_from_image(slide, hero, 6.55, 1.35, 6.05)
    caption(slide, 6.55, 1.35 + height + 0.12, 6.05,
            "Дашборд запущенного контура: 16 обращений за день, 5 открытых позиций ручной проверки.")
    set_notes(slide, NOTES[0])


def slide_problem(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    chrome(slide, 2, "02 · Проблема и цель", "Сообщение в чате — ещё не задача")
    text(slide, 0.75, 2.0, 5.0, 0.3, [P(("СЕЙЧАС", S(SANS, 10.5, MUTED, bold=True)))])
    text(slide, 0.75, 2.45, 5.2, 3.3, [
        bullet("Трекер читает около трёхсот клиентских чатов и сам определяет, где задача.", 14, 17),
        bullet("Передача в отдел зависит от того, кто заметил сообщение.", 14, 17),
        bullet("Задачи теряются или заводятся дважды.", 14, 17),
    ])
    text(slide, 6.6, 2.0, 6.0, 0.3, [P(("ЦЕЛЬ: РАЗДЕЛИТЬ РОЛИ", S(SANS, 10.5, MUTED, bold=True)))])
    roles = [
        ("01", "Wazzup — канал", "принимает сообщения из Telegram и MAX и отправляет шаблоны клиенту."),
        ("02", "Битрикс24 — учёт", "задачи, исполнители, сроки и статусы; единственный источник правды."),
        ("03", "AI — понимание", "превращает текст в строгий JSON. Решений о сроках и исполнителях не принимает."),
    ]
    y = 2.45
    for number, name, desc in roles:
        rule(slide, 6.6, y, 12.58, y)
        text(slide, 6.6, y + 0.14, 0.8, 0.7, [P((number, S(SERIF, 26, ACCENT, italic=True)))])
        text(slide, 7.45, y + 0.2, 5.1, 1.0, [
            P((name, S(SANS, 16, INK, bold=True)), space_after=3),
            P((desc, S(SANS, 13, MUTED)), line=1.15),
        ])
        y += 1.1
    rule(slide, 6.6, y, 12.58, y)
    caption(slide, 0.75, 5.95, 11.8,
            "AI не даёт бухгалтерских и налоговых заключений и не пишет клиенту свободный текст — только шаблоны.",
            size=14)
    set_notes(slide, NOTES[1])


def slide_done(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    chrome(slide, 3, "03 · Что реализовано", "Четыре этапа: от моков до пилота")
    stages = [
        ("Этап 1", "Фундамент и моки", "Docker, схема БД, миграции и seed, моки Wazzup и Битрикс24."),
        ("Этап 2", "Приём и классификация", "Вебхук с HMAC, raw_events, AI-классификатор, валидация и repair."),
        ("Этап 3", "Маршрутизация и UI", "Правила, задачи в Битрикс24, группировка, уточнения, очередь трекера, админка."),
        ("Этап 4", "SLA и проверка", "Рабочие часы, эскалации, аналитика и выгрузки, безопасность, нагрузка, пилот."),
    ]
    rule(slide, 0.75, 2.62, 12.58, 2.62, INK, 1.0)
    for index, (label, name, desc) in enumerate(stages):
        x = 0.75 + index * 3.0
        text(slide, x, 2.0, 2.8, 0.3, [P((label.upper(), S(SANS, 10, ACCENT, bold=True)))])
        dot = slide.shapes.add_shape(MSO_SHAPE.OVAL, Inches(x), Inches(2.54), Inches(0.16), Inches(0.16))
        strip_style(dot)
        dot.fill.solid()
        dot.fill.fore_color.rgb = rgb(ACCENT)
        dot.line.fill.background()
        text(slide, x, 2.95, 2.75, 0.5, [P((name, S(SERIF, 17, INK)))])
        text(slide, x, 3.5, 2.7, 1.2, [P((desc, S(SANS, 12.5, MUTED)), line=1.15)])
    rule(slide, 0.75, 4.85, 12.58, 4.85)
    numbers = [
        ("214", "тестов pytest; прогон 5 раз подряд без падений"),
        ("3", "миграции Alembic: 0001, 0002, 0003"),
        ("7", "сервисов Docker Compose: db, redis, api, worker, beat, два мока"),
        ("3", "роли веб-интерфейса: admin, tracker, manager"),
        ("48", "примеров для оценки классификатора (синтетика)"),
    ]
    for index, (value, label) in enumerate(numbers):
        x = 0.75 + index * 2.4
        text(slide, x, 5.05, 2.2, 0.9, [P((value, S(SERIF, 42, ACCENT)))])
        text(slide, x, 5.98, 2.15, 0.8, [P((label, S(SANS, 11.5, MUTED)), line=1.15)])
    set_notes(slide, NOTES[2])


def slide_architecture(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    chrome(slide, 4, "04 · Архитектура", "Поток от сообщения до задачи")
    names = [
        ("Mock Wazzup", ":8001 · события", False),
        ("FastAPI", "HMAC · idempotency_key", False),
        ("PostgreSQL", "raw_events · outbox", True),
        ("Celery worker, beat", "lease · backoff · dead", True),
        ("Группировка и AI", "классификатор (stub)", False),
        ("Маршрутизация", "routing_rules · SLA", False),
    ]
    width, gap, top, height = 1.7, 0.4, 2.1, 1.05
    xs = [0.75 + i * (width + gap) for i in range(len(names))]
    for x, (title, sub, accent) in zip(xs, names):
        box(slide, x, top, width, height, [
            P((title, S(SANS, 12.5, INK, bold=True)), align=PP_ALIGN.CENTER),
            P((sub, S(SANS, 10.5, MUTED)), align=PP_ALIGN.CENTER),
        ], fill=PAPER_DEEP if accent else None, border=ACCENT if accent else INK)
    mid = top + height / 2
    for i in range(len(xs) - 1):
        arrow(slide, xs[i] + width, mid, xs[i + 1], mid)
    row2 = 3.95
    box(slide, xs[2], row2, width, 0.9, [
        P(("Очередь трекера", S(SANS, 12, INK, bold=True))),
        P(("админка · аналитика", S(SANS, 10.5, MUTED))),
    ], border=INK)
    box(slide, xs[3], row2, width, 0.9, [
        P(("Mock Wazzup", S(SANS, 12, INK, bold=True))),
        P(("исходящие шаблоны", S(SANS, 10.5, MUTED))),
    ], border=INK)
    box(slide, xs[5], row2, width, 0.9, [
        P(("Mock Bitrix24", S(SANS, 12, INK, bold=True))),
        P((":8002 · задачи, комментарии", S(SANS, 10.5, MUTED))),
    ], border=INK)
    arrow(slide, xs[2] + width / 2, top + height, xs[2] + width / 2, row2)
    arrow(slide, xs[3] + width / 2, top + height, xs[3] + width / 2, row2)
    arrow(slide, xs[5] + width / 2, top + height, xs[5] + width / 2, row2)
    text(slide, 0.75, 5.35, 11.8, 0.5, [
        P(("Идемпотентность и ретраи — на уровне БД и outbox, а не надежды на сеть.",
           S(SERIF, 21, INK, italic=True)))
    ])
    text(slide, 0.75, 5.95, 11.8, 0.5, [
        P(("Все внешние вызовы идут через outbox: lease, backoff, после лимита — dead и ручная проверка.   "
           "Маршрут выбирает правило, не модель.   Клиенту уходят только шаблоны.",
           S(SANS, 12.5, MUTED)), line=1.2)
    ])
    set_notes(slide, NOTES[3])


def slide_webhook(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    chrome(slide, 5, "05 · Приём сообщений", "Одно событие — одна запись, даже при повторной доставке")
    _, height = picture_from_image(slide, term("13_webhook_responses"), 0.75, 1.85, 7.5)
    caption(slide, 0.75, 1.85 + height + 0.1, 7.5,
            "Живые ответы API из демо-прогона: повтор события и неизвестный чат.")
    text(slide, 8.85, 1.9, 3.75, 4.6, [
        bullet("HMAC-SHA256 по сырому телу запроса; неверная подпись — 401.", 14, 14),
        bullet("Ключ idempotency_key = channel:chat_id:message_id.", 14, 14),
        bullet("Повтор — 200 duplicate, вторая запись не создаётся.", 14, 14),
        bullet("Неизвестный чат принимается и уходит в ручную проверку chat_not_found, а не теряется.", 14, 14),
        bullet("Lease, backoff и dead — у outbox: повтор после сбоя, без дубля.", 14, 14),
    ])
    set_notes(slide, NOTES[4])


def slide_classifier(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    chrome(slide, 6, "06 · AI-классификатор", "Модель отвечает строгим JSON, а не текстом")
    _, height = picture_from_image(slide, term("14_classifier_output"), 0.75, 1.85, 6.9)
    caption(slide, 0.75, 1.85 + height + 0.1, 6.9,
            "Первый валидный ответ из ai_runs: 12 полей ТЗ, confidence 0,93 ≥ 0,90 → автообработка.")
    text(slide, 8.1, 1.85, 4.5, 1.2, [P(("1,0", S(SERIF, 60, ACCENT)))])
    text(slide, 8.1, 3.0, 4.5, 0.9, [
        P(("точность по четырём полям на 48 примерах. StubLLM — детерминированная заглушка, "
           "не реальная модель.", S(SANS, 12, MUTED)), line=1.15)
    ])
    text(slide, 8.1, 4.1, 4.5, 2.6, [
        bullet("Схема json_schema (strict), Pydantic и бизнес-правила.", 9, 13),
        bullet("Одна попытка repair, затем ручная проверка.", 9, 13),
        bullet("Порог авто ≥ 0,90; ниже 0,70 — трекеру.", 9, 13),
        bullet("Режимы test / manual / auto; kill switch отдельно.", 9, 13),
        bullet("Маскирование реквизитов в копии контекста; ID не портятся.", 9, 13),
    ])
    set_notes(slide, NOTES[5])


def slide_queue(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    chrome(slide, 7, "07 · Маршрутизация и проверка", "Претензия и сомнение идут человеку, а не в задачу")
    _, height = picture_from_image(slide, shot("02_tracker_review"), 0.75, 1.85, 7.25)
    caption(slide, 0.75, 1.85 + height + 0.1, 7.25,
            "Очередь ручной проверки: претензия и низкая уверенность идут трекеру, а не в CRM.")
    text(slide, 8.45, 1.85, 4.15, 2.5, [
        bullet("claim_high_risk поднимается наверх очереди.", 10, 13.5),
        bullet("Уверенность ниже 0,90 — трекер подтверждает или исправляет.", 10, 13.5),
        bullet("Правило «компания + категория → отдел → основной / заместитель / резервный».", 10, 13.5),
        bullet("Нет правила или исполнителя — исключение, а не случайный сотрудник.", 10, 13.5),
    ])
    crop_form = crop("03_tracker_detail", (600, 2250, 2260, 3160))
    _, form_h = picture_from_image(slide, crop_form, 8.7, 4.55, 3.7)
    caption(slide, 8.45, 4.55 + form_h + 0.08, 4.15,
            "Решение трекера: confirm или correct.", size=11)
    set_notes(slide, NOTES[6])


def slide_bitrix(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    chrome(slide, 8, "08 · Задачи и комментарии", "Задача в Битрикс24 создаётся один раз")
    _, height = picture_from_image(slide, term("11_bitrix_task_json"), 0.75, 1.85, 6.5)
    caption(slide, 0.75, 1.85 + height + 0.1, 6.5,
            "Задача из живого Mock Bitrix24: ответственный 101, дедлайн по рабочим часам, UF_AI_CASE_ID.")
    _, cases_h = picture_from_image(slide, crop("04_cases", (560, 280, 3200, 1400)), 7.6, 1.85, 4.98)
    caption(slide, 7.6, 1.85 + cases_h + 0.08, 4.98,
            "Таблица обращений: статусы transferred_to_crm, in_progress, closed.", size=11)
    text(slide, 7.6, 1.85 + cases_h + 0.7, 4.98, 2.4, [
        bullet("Перед созданием ищем задачу по UF_AI_CASE_ID.", 9, 13),
        bullet("Комментарий с маркером [ai-case:{id}]: повтор обновляет, а не дублирует.", 9, 13),
        bullet("Подтверждение клиенту — только после регистрации задачи.", 9, 13),
    ])
    set_notes(slide, NOTES[7])


def slide_dialog(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    chrome(slide, 9, "09 · Диалог с клиентом", "Одна просьба — одна задача, даже если пришла по частям")
    _, h1 = picture_from_image(slide, term("12_wazzup_outbound_json"), 0.75, 1.85, 5.6)
    caption(slide, 0.75, 1.85 + h1 + 0.08, 5.6,
            "Шаблонное уточнение и подтверждение из Mock Wazzup: AI не пишет текст клиенту.", size=11)
    _, h2 = picture_from_image(slide, crop("03_tracker_detail", (580, 720, 2270, 2160)), 6.75, 1.85, 3.85)
    caption(slide, 6.75, 1.85 + h2 + 0.08, 3.85,
            "Переписка из карточки трекера: ответ с суммой привязан к тому же кейсу.", size=11)
    text(slide, 10.85, 1.85, 1.75, 4.0, [
        P(("ОКНО", S(SANS, 10, MUTED, bold=True)), space_after=4),
        P(("3 с", S(SERIF, 26, ACCENT)), space_after=2),
        P(("в демо. По ТЗ — 30–60 с, по умолчанию 45.", S(SANS, 11, MUTED)), line=1.15),
    ])
    steps = [
        ("1", "«Выставите счёт» без реквизитов — запрос ждёт данных"),
        ("2", "Шаблон: уточните сумму, контрагента, основание"),
        ("3", "Ответ клиента привязан к тому же кейсу"),
        ("4", "Задача в Битрикс24, затем подтверждение клиенту"),
    ]
    rule(slide, 0.75, 5.9, 12.58, 5.9)
    for index, (number, body) in enumerate(steps):
        x = 0.75 + index * 3.0
        text(slide, x, 6.0, 0.5, 0.5, [P((number, S(SERIF, 22, ACCENT, italic=True)))])
        text(slide, x + 0.42, 6.06, 2.4, 0.8, [P((body, S(SANS, 11.5, INK)), line=1.1)])
    set_notes(slide, NOTES[8])


def slide_sla(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    chrome(slide, 10, "10 · SLA и kill switch", "Срок идёт по рабочим часам, выключатель — один")
    _, height = picture_from_image(slide, term("16_notifications"), 0.75, 1.85, 7.0)
    caption(slide, 0.75, 1.85 + height + 0.08, 7.0,
            "Уведомления из базы демо-контура: SLA, эскалация руководителю, result_validation_failed.", size=11)
    _, bh = picture_from_image(slide, crop("10_dashboard_killswitch", (560, 0, 3200, 900)), 8.4, 1.85, 4.18)
    caption(slide, 8.4, 1.85 + bh + 0.08, 4.18,
            "Баннер kill switch на дашборде: автоматизация выключена.", size=11)
    text(slide, 8.4, 1.85 + bh + 0.7, 4.18, 3.2, [
        bullet("SLA — по рабочим часам Europe/Moscow, 09:00–18:00, будни.", 9, 13),
        bullet("«Выполнено» ≠ «клиент получил»: проверяются UF_RESULT_ACTION и UF_RESULT_SENT_TO_CLIENT.", 9, 13),
        bullet("Статус 5 без результата — result_validation_failed, кейс остаётся в работе.", 9, 13),
        bullet("Kill switch: новые обращения без задач и сообщений, сразу в ручную проверку.", 9, 13),
    ])
    set_notes(slide, NOTES[9])


def slide_analytics(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    chrome(slide, 11, "11 · Аналитика и проверка", "Цифры из отчётов — с оговорками")
    _, height = picture_from_image(slide, crop("05_analytics", (560, 580, 3200, 1400)), 0.75, 1.85, 7.6)
    caption(slide, 0.75, 1.85 + height + 0.08, 7.6,
            "Аналитика за период на демо-данных: карточки метрик, точность и время до задачи.", size=11)
    text(slide, 8.85, 1.85, 3.75, 2.4, [
        P(("ОГОВОРКИ", S(SANS, 10, MUTED, bold=True)), space_after=6),
        P(("Пилот и нагрузка — на StubLLM, моках и синтетике. Общая авто-обработка пилота — 60% (15 из 25): "
           "выборка намеренно содержит сложные кейсы. Нагрузка — один локальный контур без сетевых задержек.",
           S(SANS, 12, MUTED)), line=1.2),
    ])
    metrics = [
        ("88,2%", "типовых сценариев обработано автоматически: 15 из 17 (пилот, 26 сценариев)"),
        ("60,9", "событий в секунду: 450 событий, 300 чатов, 8 потоков"),
        ("0", "потерянных raw_events и dead-задач в нагрузочном прогоне"),
        ("214", "тестов; прогон 5 раз подряд без падений"),
    ]
    rule(slide, 0.75, 4.75, 12.58, 4.75)
    for index, (value, label) in enumerate(metrics):
        x = 0.75 + index * 3.0
        text(slide, x, 4.9, 2.8, 0.9, [P((value, S(SERIF, 40, ACCENT)))])
        text(slide, x, 5.85, 2.6, 0.9, [P((label, S(SANS, 11.5, MUTED)), line=1.15)])
    set_notes(slide, NOTES[10])


def slide_summary(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    chrome(slide, 12, "12 · Итоги", None)
    text(slide, 0.75, 0.8, 11.5, 1.1, [P(("Рабочий контур на моках — и понятный путь к реальным системам",
                                         S(SERIF, 30, INK)), line=1.05)])
    columns = [
        ("СДЕЛАНО", [
            "Приём вебхуков с HMAC и идемпотентностью; outbox с ретраями.",
            "AI-классификатор в строгом JSON, маршрутизация по правилам.",
            "Задачи, уточнения, SLA, очередь трекера, аналитика и выгрузки.",
            "214 тестов, документация и демо-сценарий.",
        ]),
        ("НЕ ВХОДИЛО В РАМКИ", [
            "Wazzup и Битрикс24 — моки; реальные API, лимиты и ошибки не проверялись.",
            "LLM по умолчанию — StubLLM; пилот синтетический.",
            "Реальные персональные данные не использовались.",
        ]),
        ("ДАЛЬШЕ", [
            "Подключить реальные Wazzup и Битрикс24 (REST, токен).",
            "LLM_MODE=real и калибровка порогов на выборке заказчика.",
            "Вложения с антивирусом, бэкапы и HSM.",
            "Пилот на 20–30 клиентах.",
        ]),
    ]
    for index, (heading, items) in enumerate(columns):
        x = 0.75 + index * 4.05
        rule(slide, x, 2.35, x + 3.6, 2.35, INK, 1.0)
        text(slide, x, 2.5, 3.6, 0.3, [P((heading, S(SANS, 10.5, ACCENT, bold=True)))])
        text(slide, x, 2.9, 3.6, 3.0, [bullet(item, 8, 13) for item in items])
    rule(slide, 0.75, 5.95, 12.58, 5.95)
    text(slide, 0.75, 6.08, 11.8, 0.4, [
        P(("Код и отчёты:  ", S(SANS, 13, MUTED)), ("github.com/TR-Artem/Ai-manager", S(SANS, 13, INK, bold=True)))
    ])
    set_notes(slide, NOTES[11])


def build() -> None:
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    prs.core_properties.author = ""
    prs.core_properties.last_modified_by = ""
    prs.core_properties.comments = ""
    prs.core_properties.title = "AI-диспетчер клиентских обращений"
    builders = [
        slide_title, slide_problem, slide_done, slide_architecture, slide_webhook, slide_classifier,
        slide_queue, slide_bitrix, slide_dialog, slide_sla, slide_analytics, slide_summary,
    ]
    for builder in builders:
        builder(prs)
    assert len(prs.slides) == TOTAL, len(prs.slides)
    prs.save(OUT)
    print("saved", OUT, "slides:", len(prs.slides))


if __name__ == "__main__":
    build()
