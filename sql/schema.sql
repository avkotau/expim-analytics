-- EXPIM: ядро товарного учёта и управленческой аналитики.
-- Все денежные суммы хранятся в копейках (INTEGER), чтобы не было ошибок округления float.
-- SQL написан в переносимом подмножестве: схема без правок переносится на PostgreSQL
-- (INTEGER PRIMARY KEY -> BIGSERIAL / GENERATED ALWAYS AS IDENTITY, TEXT-даты -> DATE).

PRAGMA foreign_keys = ON;

-- ---------- Справочники ----------

CREATE TABLE IF NOT EXISTS marketplaces (
    code        TEXT PRIMARY KEY,              -- 'ozon', 'wb'
    name        TEXT NOT NULL
);

-- Внутренний товар компании: единый ключ для всех модулей (склад, закупки, продажи, ИИ).
CREATE TABLE IF NOT EXISTS products (
    id          INTEGER PRIMARY KEY,
    sku         TEXT NOT NULL UNIQUE,           -- внутренний артикул
    name        TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Карточка товара на площадке: у одного товара на Ozon и WB разные идентификаторы.
CREATE TABLE IF NOT EXISTS marketplace_listings (
    id              INTEGER PRIMARY KEY,
    product_id      INTEGER NOT NULL REFERENCES products(id),
    marketplace     TEXT    NOT NULL REFERENCES marketplaces(code),
    external_sku    TEXT    NOT NULL,           -- Ozon SKU / WB nmID
    UNIQUE (marketplace, external_sku)
);

-- ---------- Первичные операции (источник истины) ----------

-- Поступление = партия закупки. Каждая партия становится FIFO-слоем.
CREATE TABLE IF NOT EXISTS purchases (
    id              INTEGER PRIMARY KEY,
    date            TEXT    NOT NULL,           -- YYYY-MM-DD
    product_id      INTEGER NOT NULL REFERENCES products(id),
    qty             INTEGER NOT NULL CHECK (qty > 0),
    unit_cost       INTEGER NOT NULL CHECK (unit_cost >= 0),   -- копейки
    supplier        TEXT,
    source          TEXT    NOT NULL DEFAULT 'manual',          -- manual / 1c / api
    external_id     TEXT,
    created_at      TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (source, external_id)
);

-- Продажа на маркетплейсе. external_id + marketplace делают загрузку идемпотентной.
CREATE TABLE IF NOT EXISTS sales (
    id              INTEGER PRIMARY KEY,
    date            TEXT    NOT NULL,
    marketplace     TEXT    NOT NULL REFERENCES marketplaces(code),
    product_id      INTEGER NOT NULL REFERENCES products(id),
    qty             INTEGER NOT NULL CHECK (qty > 0),
    unit_price      INTEGER NOT NULL CHECK (unit_price >= 0),  -- копейки
    external_id     TEXT    NOT NULL,           -- posting_number / srid / 'manual-…'
    source          TEXT    NOT NULL DEFAULT 'manual',
    updated_at      TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (marketplace, external_id)
);

-- Возврат покупателем части продажи.
CREATE TABLE IF NOT EXISTS returns (
    id              INTEGER PRIMARY KEY,
    date            TEXT    NOT NULL,
    sale_id         INTEGER NOT NULL REFERENCES sales(id),
    qty             INTEGER NOT NULL CHECK (qty > 0),
    external_id     TEXT    NOT NULL,
    source          TEXT    NOT NULL DEFAULT 'manual',
    UNIQUE (source, external_id)
);

-- Расходы: комиссия, логистика, реклама, хранение, штрафы...
-- sale_id заполнен, если расход относится к конкретной продаже (комиссия, логистика),
-- и пуст, если расход относится к товару/площадке за период (реклама, хранение).
CREATE TABLE IF NOT EXISTS expenses (
    id              INTEGER PRIMARY KEY,
    date            TEXT    NOT NULL,
    marketplace     TEXT    NOT NULL REFERENCES marketplaces(code),
    product_id      INTEGER REFERENCES products(id),
    sale_id         INTEGER REFERENCES sales(id),
    type            TEXT    NOT NULL,           -- commission / logistics / advertising / storage / penalty
    amount          INTEGER NOT NULL,           -- копейки, расход > 0
    external_id     TEXT    NOT NULL,
    source          TEXT    NOT NULL DEFAULT 'manual',
    UNIQUE (marketplace, external_id)
);

-- ---------- Производные данные (пересчитываются детерминированно) ----------

-- Слои себестоимости: партии закупки + товар, вернувшийся от покупателя.
CREATE TABLE IF NOT EXISTS inventory_layers (
    id              INTEGER PRIMARY KEY,
    product_id      INTEGER NOT NULL REFERENCES products(id),
    date            TEXT    NOT NULL,
    source_type     TEXT    NOT NULL CHECK (source_type IN ('purchase', 'return')),
    source_id       INTEGER NOT NULL,
    qty             INTEGER NOT NULL,
    unit_cost       INTEGER NOT NULL
);

-- Списание себестоимости по FIFO: какая продажа из какого слоя сколько штук забрала.
-- Это и есть «детализация» себестоимости любой продажи.
CREATE TABLE IF NOT EXISTS fifo_allocations (
    id              INTEGER PRIMARY KEY,
    sale_id         INTEGER NOT NULL REFERENCES sales(id),
    layer_id        INTEGER NOT NULL REFERENCES inventory_layers(id),
    qty             INTEGER NOT NULL CHECK (qty > 0),
    unit_cost       INTEGER NOT NULL,
    amount          INTEGER NOT NULL            -- qty * unit_cost
);

-- Себестоимость, сторнированная возвратом (возвращённые штуки уходят обратно в остаток).
CREATE TABLE IF NOT EXISTS return_cost (
    return_id       INTEGER PRIMARY KEY REFERENCES returns(id),
    amount          INTEGER NOT NULL
);

-- ---------- Интеграции ----------

-- Журнал загрузок из API: когда, за какой период, сколько записей, чем закончилось.
CREATE TABLE IF NOT EXISTS sync_runs (
    id              INTEGER PRIMARY KEY,
    marketplace     TEXT    NOT NULL,
    started_at      TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    period_from     TEXT,
    period_to       TEXT,
    status          TEXT    NOT NULL,           -- ok / error
    received        INTEGER NOT NULL DEFAULT 0,
    inserted        INTEGER NOT NULL DEFAULT 0,
    updated         INTEGER NOT NULL DEFAULT 0,
    message         TEXT
);

-- Сырые ответы API: можно перепарсить без повторного запроса и разобрать спорные цифры.
CREATE TABLE IF NOT EXISTS raw_api_events (
    id              INTEGER PRIMARY KEY,
    sync_run_id     INTEGER REFERENCES sync_runs(id),
    marketplace     TEXT    NOT NULL,
    external_id     TEXT    NOT NULL,
    payload         TEXT    NOT NULL,           -- JSON (в PostgreSQL — JSONB)
    received_at     TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS ix_sales_date        ON sales(date);
CREATE INDEX IF NOT EXISTS ix_sales_product     ON sales(product_id, date);
CREATE INDEX IF NOT EXISTS ix_purchases_product ON purchases(product_id, date);
CREATE INDEX IF NOT EXISTS ix_expenses_date     ON expenses(date);
CREATE INDEX IF NOT EXISTS ix_expenses_sale     ON expenses(sale_id);
CREATE INDEX IF NOT EXISTS ix_alloc_sale        ON fifo_allocations(sale_id);
CREATE INDEX IF NOT EXISTS ix_alloc_layer       ON fifo_allocations(layer_id);
