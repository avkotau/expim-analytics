"""Общие фикстуры. Каждый тест получает свою чистую БД с тестовыми данными из задания."""
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import create_app


@pytest.fixture
def client(tmp_path):
    """HTTP-клиент поверх приложения с тестовыми данными задания."""
    return TestClient(create_app(str(tmp_path / "test.db")))


@pytest.fixture
def conn(client) -> sqlite3.Connection:
    return client.app.state.conn


@pytest.fixture
def empty_conn(tmp_path):
    """Пустая БД со схемой и двумя товарами, без операций: для юнит-тестов FIFO."""
    c = db.connect(str(tmp_path / "unit.db"))
    db.init_schema(c)
    c.execute("INSERT INTO products(id, sku, name) VALUES (1, 'X', 'Товар X'), (2, 'Y', 'Товар Y')")
    c.commit()
    yield c
    c.close()


def product_id(client, name):
    return next(p["id"] for p in client.get("/api/products").json() if p["name"] == name)


def kpi(client, **params):
    return client.get("/api/summary", params=params).json()["kpi"]
