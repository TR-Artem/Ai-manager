"""Съёмка скриншотов реального запущенного приложения и рендер выводов из evidence/.

Запуск (контур поднят, демо-данные подготовлены `prepare_demo_data.py`):

    presentation/.venv/bin/python presentation/take_screenshots.py

Все страницы снимаются в браузере Chromium (Playwright) с логином через форму:
  admin/admin — всё, tracker/tracker — очередь ручной проверки.
Размер: viewport 1600×1000 CSS px, deviceScaleFactor=2 (итог 3200×2000 px).

Выводы API/моков/CLI (JSON, `evaluate_classifier`, `notifications`) берутся из
presentation/evidence/, куда их сохраняет prepare_demo_data.py из живых ответов.
Они показываются как терминальный/JSON-просмотрщик: содержимое не изменяется,
длинные выводы обрезаются с явной пометкой.
"""

from __future__ import annotations

import html
import json
import subprocess
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "presentation" / "screenshots"
EVIDENCE = ROOT / "presentation" / "evidence"
BASE = "http://localhost:8000"
VIEWPORT = {"width": 1600, "height": 1000}
SCALE = 2

LOGINS = {"admin": ("admin", "admin"), "tracker": ("tracker", "tracker")}


def login(page: Page, user: str) -> None:
    username, password = LOGINS[user]
    page.goto(f"{BASE}/login", wait_until="networkidle")
    page.fill("#username", username)
    page.fill("#password", password)
    page.click("button[type=submit]")
    page.wait_for_url(lambda url: "/login" not in url, timeout=15000)
    page.wait_for_load_state("networkidle")


def shot(page: Page, name: str, path: str | None = None, full: bool = False) -> None:
    if path is not None:
        page.goto(f"{BASE}{path}", wait_until="networkidle")
    page.wait_for_timeout(400)
    target = OUT / f"{name}.png"
    page.screenshot(path=str(target), full_page=full, animations="disabled")
    print("saved", target.name)


def terminal_page(title: str, command: str, body: str, caption: str) -> str:
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<style>
  html,body{{margin:0;background:#F6F3EC;font-family:Menlo,Consolas,monospace;}}
  .win{{width:1360px;height:760px;margin:60px auto;background:#1E211F;border-radius:10px;
        box-shadow:0 1px 0 #d8d2c6,0 12px 30px rgba(29,29,27,.18);overflow:hidden;display:flex;flex-direction:column}}
  .bar{{height:40px;background:#2B2F2C;display:flex;align-items:center;padding:0 16px;gap:8px;color:#9aa39b;font:500 14px Arial,sans-serif}}
  .dot{{width:12px;height:12px;border-radius:50%}}
  .cmd{{padding:16px 22px 0;color:#C9D1C8;font-size:18px}}
  .cmd b{{color:#E9C46A;font-weight:400}}
  pre{{margin:12px 22px 0;color:#DDE3DA;font-family:Menlo,Consolas,monospace;font-size:19px;line-height:1.45;white-space:pre-wrap;overflow:hidden;flex:1}}
  .cap{{width:1360px;margin:14px auto 0;color:#6F6A61;font:400 16px Arial,sans-serif}}
</style></head><body>
<div class="win">
  <div class="bar"><span class="dot" style="background:#C8553D"></span><span class="dot" style="background:#C9A227"></span>
  <span class="dot" style="background:#5C8A6B"></span><span style="margin-left:14px">{html.escape(title)}</span></div>
  <div class="cmd"><b>$</b> {html.escape(command)}</div>
  <pre>{html.escape(body)}</pre>
</div>
<div class="cap">{html.escape(caption)}</div>
</body></html>"""


def clip_lines(text: str, limit: int) -> str:
    lines = text.splitlines()
    if len(lines) <= limit:
        return text
    return "\n".join(lines[:limit]) + f"\n… показаны первые {limit} строк из {len(lines)}"


TERMINAL_LINES = 24


def render_evidence(page: Page) -> None:
    tasks = json.loads((EVIDENCE / "bitrix_tasks.json").read_text(encoding="utf-8"))
    first_task = tasks["tasks"][0]
    body = clip_lines(json.dumps(first_task, ensure_ascii=False, indent=2), TERMINAL_LINES)
    pages = {
        "11_bitrix_task_json": (
            "http://localhost:8002 · mock-bitrix24",
            "curl -s 'localhost:8002/mock/bitrix24/tasks' | jq '.tasks[0]'",
            body,
            "Задача в Mock Bitrix24 из живого API: ответственный 101, DEADLINE, UF_AI_CASE_ID и описание.",
        ),
        "12_wazzup_outbound_json": (
            "http://localhost:8001 · mock-wazzup",
            "curl -s 'localhost:8001/mock/wazzup/messages?limit=100' | jq '.messages[0:3]'",
            clip_lines(
                json.dumps(
                    json.loads((EVIDENCE / "wazzup_messages.json").read_text(encoding="utf-8"))["messages"][:3],
                    ensure_ascii=False,
                    indent=2,
                ),
                TERMINAL_LINES,
            ),
            "Исходящие шаблонные сообщения клиенту из живого Mock Wazzup: подтверждение и уточнение, без свободного текста AI.",
        ),
        "13_webhook_responses": (
            "http://localhost:8001 · mock-wazzup → api",
            "python3 presentation/prepare_demo_data.py  # повтор доставки и неизвестный чат",
            clip_lines((EVIDENCE / "webhook_responses.json").read_text(encoding="utf-8"), TERMINAL_LINES),
            "Один и тот же event_id повторно доставлен → 200 duplicate; событие из неизвестного чата → 202 и ручная проверка chat_not_found.",
        ),
        "14_classifier_output": (
            "ai_runs.parsed_output · stub-deterministic-v1",
            "psql -c \"select parsed_output from ai_runs where is_valid limit 1\"",
            (EVIDENCE / "classifier_output.json").read_text(encoding="utf-8"),
            "Первый валидный ответ классификатора из ai_runs: 12 полей строгого JSON, confidence 0.93 ≥ 0.90 → авто-обработка.",
        ),
        "15_evaluate_classifier": (
            "api · evaluate_classifier --mode stub",
            "docker compose exec -T api python -m app.scripts.evaluate_classifier --mode stub",
            clip_lines((EVIDENCE / "evaluate_classifier_stub.txt").read_text(encoding="utf-8"), TERMINAL_LINES),
            "Реальный вывод оценки на 48 примерах из tests/fixtures: accuracy 1.0 по четырём полям на StubLLM (синтетика, не реальная модель).",
        ),
        "16_notifications": (
            "psql · notifications",
            "select n.kind, co.slug, c.status from notifications n join cases c ...",
            (EVIDENCE / "notifications.txt").read_text(encoding="utf-8"),
            "Уведомления по SLA и контролю качества: создаются один раз на кейс и вид, повторный прогон дублей не даёт.",
        ),
    }
    for name, (title, command, text, caption) in pages.items():
        page.set_content(terminal_page(title, command, text, caption), wait_until="load")
        page.set_viewport_size({"width": 1600, "height": 1000})
        page.screenshot(path=str(OUT / f"{name}.png"), full_page=False)
        print("rendered", name)


def set_kill_switch(value: str) -> None:
    subprocess.run(
        [
            "docker", "compose", "exec", "-T", "db", "psql", "-U", "ai_manager", "-d", "ai_manager", "-c",
            f"update system_settings set value='{value}' where key='automation_enabled';",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport=VIEWPORT, device_scale_factor=SCALE, locale="ru-RU")
        page = context.new_page()

        login(page, "admin")
        shot(page, "01_dashboard", "/")
        shot(page, "04_cases", "/cases", full=False)
        shot(page, "05_analytics", "/analytics", full=True)
        shot(page, "06_admin_settings", "/admin/settings")
        shot(page, "07_admin_routing_rules", "/admin/routing-rules")
        shot(page, "08_admin_categories", "/admin/categories")
        shot(page, "09_admin_companies", "/admin/companies")

        page.goto(f"{BASE}/tracker/review", wait_until="networkidle")
        shot(page, "02_tracker_review")

        render_evidence(page)

        context.close()
        context = browser.new_context(viewport=VIEWPORT, device_scale_factor=SCALE, locale="ru-RU")
        page = context.new_page()
        login(page, "tracker")
        page.goto(f"{BASE}/tracker/review", wait_until="networkidle")
        detail = page.locator("a[href^='/tracker/review/']").first.get_attribute("href")
        shot(page, "03_tracker_detail", detail, full=True)
        context.close()

        context = browser.new_context(viewport=VIEWPORT, device_scale_factor=SCALE, locale="ru-RU")
        page = context.new_page()
        login(page, "admin")
        set_kill_switch("false")
        try:
            shot(page, "10_dashboard_killswitch", "/")
        finally:
            set_kill_switch("true")
        browser.close()


if __name__ == "__main__":
    main()
