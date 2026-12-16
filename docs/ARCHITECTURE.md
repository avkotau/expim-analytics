# Задание 1. Архитектура и структура данных

## Ключевые решения

1. **Первичные операции — источник истины, всё остальное производное.** Поступления, продажи,
   возвраты и расходы хранятся как есть. Слои остатков и списания себестоимости по FIFO
   (`inventory_layers`, `fifo_allocations`) — производные данные, которые детерминированно
   пересчитываются. Поэтому изменение задним числом (новая закупка 1-го числа, исправленная
   маркетплейсом продажа) автоматически даёт правильную себестоимость всех последующих продаж.
2. **Один внутренний товар, много внешних идентификаторов.** `products` — единый справочник
   для всех модулей, `marketplace_listings` сопоставляет его с Ozon SKU и WB nmID.
3. **Идемпотентность загрузок.** У каждой операции маркетплейса есть внешний ID
   (`posting_number` Ozon, `srid`/`rrd_id` WB) и уникальный ключ `(marketplace, external_id)`.
   Повторная загрузка ничего не дублирует, изменённая операция обновляется (upsert).
4. **Каждая цифра раскладывается на операции.** `fifo_allocations` хранит, какая продажа из какой
   партии сколько штук списала. Из этого строится детализация любого показателя.
5. **Деньги в копейках (INTEGER).** Никаких ошибок округления float в финансовой отчётности.
6. **Переносимый SQL.** Прототип на SQLite, схема без изменений логики переносится на PostgreSQL.

## Схема архитектуры

```mermaid
flowchart LR
    subgraph Sources[Источники]
        OZ[Ozon Seller API]
        WB[Wildberries API]
        MAN[Ручной ввод / 1С / Excel]
    end

    subgraph Integrations[Слой интеграций]
        AOZ[Адаптер Ozon]
        AWB[Адаптер WB]
        LOAD[Идемпотентная загрузка<br/>upsert по external_id]
        RAW[(raw_api_events<br/>sync_runs)]
    end

    subgraph Core[Ядро учёта]
        DB[(Первичные операции:<br/>purchases, sales,<br/>returns, expenses)]
        FIFO[FIFO-движок<br/>пересчёт по товару]
        DER[(inventory_layers<br/>fifo_allocations)]
    end

    subgraph Apps[Модули]
        API[REST API FastAPI]
        UI[Дашборд собственника]
        NEXT[Будущие модули:<br/>закупки, склад,<br/>ИИ-ассистент, алерты]
    end

    OZ --> AOZ --> LOAD
    WB --> AWB --> LOAD
    MAN --> API
    LOAD --> RAW
    LOAD --> DB
    API --> DB
    DB --> FIFO --> DER
    DER --> API
    DB --> API
    API --> UI
    API --> NEXT
    DB -. события .-> NEXT
```

## Схема таблиц

Полное SQL-описание: [`sql/schema.sql`](../sql/schema.sql).

```mermaid
erDiagram
    products ||--o{ marketplace_listings : "ID на площадках"
    marketplaces ||--o{ marketplace_listings : ""
    products ||--o{ purchases : "партии закупки"
    products ||--o{ sales : ""
    marketplaces ||--o{ sales : ""
    sales ||--o{ returns : "возвраты"
    sales ||--o{ expenses : "комиссия, логистика"
    products ||--o{ expenses : "реклама, хранение за период"
    purchases ||--|| inventory_layers : "партия = слой"
    returns ||--o{ inventory_layers : "возврат = слой"
    inventory_layers ||--o{ fifo_allocations : "списано"
    sales ||--o{ fifo_allocations : "себестоимость"
    sync_runs ||--o{ raw_api_events : "сырые ответы"

    products {
        int id PK
        text sku UK
        text name
    }
    marketplace_listings {
        int id PK
        int product_id FK
        text marketplace FK
        text external_sku
    }
    purchases {
        int id PK
        date date
        int product_id FK
        int qty
        int unit_cost_kop
    }
    sales {
        int id PK
        date date
        text marketplace FK
        int product_id FK
        int qty
        int unit_price_kop
        text external_id
    }
    returns {
        int id PK
        date date
        int sale_id FK
        int qty
        text external_id
    }
    expenses {
        int id PK
        date date
        text marketplace
        int product_id FK
        int sale_id FK
        text type
        int amount_kop
        text external_id
    }
    inventory_layers {
        int id PK
        int product_id FK
        date date
        text source_type
        int source_id
        int qty
        int unit_cost_kop
    }
    fifo_allocations {
        int id PK
        int sale_id FK
        int layer_id FK
        int qty
        int unit_cost_kop
        int amount_kop
    }
    sync_runs {
        int id PK
        text marketplace
        text status
        int received
        int inserted
        int updated
    }
    raw_api_events {
        int id PK
        int sync_run_id FK
        text external_id
        text payload
    }
```

## Как связаны поступления, товары, продажи и финансы

```
purchases (партия 03.12, 3 шт × 1000)  ──►  inventory_layers (слой, 3 шт × 1000)
                                                │
sales (05.12, Ozon, 2 шт × 1500) ──► fifo_allocations: 1 шт из слоя 01.12 × 800
                                                         1 шт из слоя 03.12 × 1000
        │
        ├── expenses: комиссия 300, логистика 100, реклама 150 (sale_id)
        └── returns ──► новый слой по исходной себестоимости + сторно выручки
```

Прибыль продажи = выручка − Σ fifo_allocations.amount − Σ expenses.amount.
Отчёт P&L — один SQL-запрос `pnl_by_product_marketplace` в [`sql/reports.sql`](../sql/reports.sql).

**Пересчёт FIFO.** При любой записи (ручной или из API) в одной транзакции пересчитывается FIFO
по затронутым товарам. Если операция делает учёт невозможным (продажа больше остатка), транзакция
откатывается и пользователь видит понятную ошибку. На больших объёмах пересчёт идёт не с начала
истории, а с даты самого раннего изменения (снимок остатков на начало дня + проигрывание событий).

## Интеграция с Ozon и Wildberries

- Для каждой площадки свой **адаптер** (`app/integrations/ozon.py`, `wildberries.py`): он получает
  данные из API и превращает их в канонические записи `SaleRec`, `ExpenseRec`, `ReturnRec`.
  Общий загрузчик (`base.py`) сопоставляет внешний SKU с товаром, делает upsert, пишет сырые ответы
  и журнал загрузки, пересчитывает FIFO.
- Источники: Ozon `/v3/finance/transaction/list` (продажи, комиссии, услуги, реклама, возвраты),
  WB `reportDetailByPeriod` (отчёт реализации) + API рекламы. В прототипе ответы имитируются
  файлами `data/mock_*.json`.
- В проде загрузка идёт по расписанию (cron / очередь задач) **скользящим окном с перекрытием**,
  например последние 30–45 дней, потому что площадки задним числом корректируют операции.
  Ключ идемпотентности не даёт дублей, а изменённые операции обновляются.
- Неизвестный SKU не теряется молча: загрузка падает с понятной ошибкой в журнале, и товар нужно
  сопоставить в справочнике.

## Как подключать новые модули без переработки основы

- **Новая площадка** (Яндекс Маркет, сайт) — новый адаптер плюс запись в `marketplaces`. Ядро и отчёты
  не меняются.
- **Закупки и склад** — свои таблицы (`suppliers`, `purchase_orders`, `warehouses`, `stock_moves`),
  которые ссылаются на `products` и при оприходовании создают `purchases`. FIFO продолжит работать.
- **Новые статьи расходов** (хранение, штрафы, налоги) — новое значение `expenses.type`, без миграций.
- **ИИ-ассистент** работает поверх того же API или read-only реплики БД: «почему упала маржа WB?»
  решается запросом к `drilldown` и P&L, а не отдельной копией данных.
- **Событийная шина** (на следующем этапе): после каждой загрузки публиковать события
  `sale.created`, `cogs.recalculated`, на которые подписываются алерты, n8n-сценарии и агенты.
