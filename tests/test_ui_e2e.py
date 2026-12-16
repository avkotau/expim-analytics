"""E2E-тест интерфейса в настоящем браузере (Playwright). Проверяет сценарий собственника:
открыл дашборд → увидел цифры → раскрыл детализацию → добавил операции → поменял период.

Запуск: pip install -r requirements-dev.txt && playwright install chromium
Если Playwright или браузер не установлены, тест пропускается (skip), остальные тесты от него не зависят.
"""
import os
import socket
import threading
import time

import pytest

pw = pytest.importorskip("playwright.sync_api")


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    import uvicorn
    from app.main import create_app

    app = create_app(str(tmp_path_factory.mktemp("e2e") / "e2e.db"))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    th.join(5)


@pytest.fixture(scope="module")
def browser():
    with pw.sync_playwright() as p:
        exe = os.environ.get("CHROME_PATH")
        try:
            b = p.chromium.launch(executable_path=exe, args=["--no-sandbox"]) if exe else p.chromium.launch()
        except Exception as e:  # браузер не скачан
            pytest.skip(f"Браузер для Playwright недоступен: {e}")
        yield b
        b.close()


@pytest.fixture
def page(browser, server):
    import urllib.request
    urllib.request.urlopen(urllib.request.Request(server + "/api/reset", method="POST"))
    pg = browser.new_page(viewport={"width": 1400, "height": 1000})
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    # ответ 400 — штатная бизнес-ошибка (например, продажа больше остатка), её показывает форма
    pg.on("console", lambda m: errors.append(m.text) if m.type == "error" and "status of 400" not in m.text else None)
    pg.goto(server)
    pg.wait_for_selector(".kpi")
    yield pg
    assert errors == [], f"Ошибки JS в консоли: {errors}"
    pg.close()


def kpi_text(page, i):
    return page.locator(".kpi .value").nth(i).inner_text().replace(" ", " ").replace(" ", " ")


def test_owner_sees_key_numbers(page):
    assert [kpi_text(page, i) for i in range(5)] == ["6 900 ₽", "4 000 ₽", "1 290 ₽", "1 610 ₽", "2 800 ₽"]
    insight = page.locator("#insight").inner_text()
    assert "1 610" in insight.replace(" ", " ") and "Товар А" in insight and "комиссия" in insight
    assert page.locator("#products-table tr").count() == 1 + 2 + 3  # шапка + 2 товара + 3 строки площадок
    assert page.locator("#exp-chart").is_visible() and page.locator("#mp-chart").is_visible()


def test_drilldown_from_kpi(page):
    page.locator(".kpi").nth(3).click()
    modal = page.locator("#modal")
    modal.wait_for()
    text = modal.inner_text().replace(" ", " ")
    assert "Прибыль: 1 610 ₽" in text and "16 операций" in text
    assert "1 шт. из партии от 2026-12-01 × 800 ₽" in text
    page.keyboard.press("Escape")
    assert page.locator("#modal-bg").is_hidden()


def test_drilldown_from_table_cell(page):
    page.locator("#products-table td.link").first.click()  # выручка Товара А
    page.wait_for_selector("#modal h2")
    assert "Выручка: 4 500 ₽" in page.locator("#modal").inner_text().replace("\u00a0", " ")


def test_add_sale_recalculates(page):
    page.click("text=+ Продажа")
    page.select_option("select[name=product_id]", label="Товар Б")
    page.fill("input[name=qty]", "1")
    page.fill("input[name=unit_price]", "1300")
    page.fill("input[name=commission]", "130")
    page.click("button[type=submit]")
    page.wait_for_function("document.querySelector('.kpi .value').innerText.replace(/\\s/g,'') === '8200₽'")
    assert kpi_text(page, 3) == "2 180 ₽"   # 1610 + 1300 − 600 − 130
    assert kpi_text(page, 4) == "2 200 ₽"


def test_oversell_shows_error(page):
    page.click("text=+ Продажа")
    page.select_option("select[name=product_id]", label="Товар А")
    page.fill("input[name=qty]", "5")
    page.fill("input[name=unit_price]", "1500")
    page.click("button[type=submit]")
    page.wait_for_selector("#form-error:has-text('Недостаточно остатка')")
    page.click("text=Отмена")
    assert kpi_text(page, 0) == "6 900 ₽"


def test_add_purchase_recalculates_stock(page):
    page.click("text=+ Поступление")
    page.select_option("select[name=product_id]", label="Товар А")
    page.fill("input[name=qty]", "2")
    page.fill("input[name=unit_cost]", "900")
    page.click("button[type=submit]")
    page.wait_for_function("document.querySelectorAll('.kpi .value')[4].innerText.replace(/\\s/g,'') === '4600₽'")


def test_period_filter(page):
    page.fill("#from", "2026-12-06")
    page.dispatch_event("#from", "change")
    page.wait_for_function("document.querySelector('.kpi .value').innerText.replace(/\\s/g,'') === '3900₽'")
    assert kpi_text(page, 3) == "960 ₽"


def test_operations_and_sync_tabs(page):
    page.click("nav >> text=Операции")
    page.wait_for_selector("#sales-table tr >> nth=3")
    assert page.locator("#sales-table tr").count() == 4
    assert page.locator("#purchases-table tr").count() == 4
    page.click("nav >> text=Остатки")
    page.wait_for_selector("#layers-table tr >> nth=2")
    assert page.locator("#layers-table tr").count() == 3
    page.click("nav >> text=Интеграции")
    page.click("text=Загрузить Ozon")
    page.wait_for_selector(".toast:has-text('новых 0')")
