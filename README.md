# 💰 Finance Dashboard

Dashboard financiero personal generado automáticamente desde Notion.
Lee tus budgets, transacciones y cuentas, y genera un `output/dashboard.html` interactivo.

## Estructura

```
finance-dashboard/
├── .env                    # Tu token de Notion (nunca subir a GitHub)
├── .env.example            # Template del .env
├── .gitignore              # Excluye .env, output/, __pycache__
├── requirements.txt        # Dependencias Python
├── generate_dashboard.py   # Script principal
└── output/                 # Generado automáticamente
    └── dashboard.html
```

## Setup

```bash
# 1. Crear entorno virtual
python3 -m venv .venv
source .venv/bin/activate   # Mac/Linux
# .venv\Scripts\activate    # Windows

# 2. Instalar dependencias
pip install -r requirements.txt

# 3. Crear .env
cp .env.example .env
# Editar .env y añadir tu NOTION_TOKEN

# 4. Ejecutar
python generate_dashboard.py
```

## Variables de entorno

| Variable | Descripción |
|---|---|
| `NOTION_TOKEN` | Token de integración de Notion (`secret_...`) |

## Notion Integration

1. Ve a https://www.notion.so/my-integrations
2. Crea una integración llamada `Finance Dashboard`
3. Copia el token al `.env`
4. Conecta la integración a tu Finance Tracker en Notion

## Bases de datos requeridas

| DB | REST API ID |
|---|---|
| Budgets | `c31f97c2-93ca-83c3-9df3-01f6175acff1` |
| Accounts | `387f97c2-93ca-82a4-bdcb-81c1792ecc4f` |
| Transactions | `bb1f97c2-93ca-8346-9b7c-013d499aa7d9` |

Lee el Finance Tracker 2027. Los importes salen de la fórmula `EUR Amount` de Transactions (Local Amount / FX Rate), sin consultar APIs de tipos de cambio.

## Qué calcula

| Métrica | Cómo |
|---|---|
| Income | Transacciones `Income` del mes (EUR Amount) |
| Expenses | Transacciones `Expense` del mes, agrupadas por Budget (las que no tienen budget salen como "Unbudgeted") |
| Saved | Transacciones `Savings` + `Invest` (el `Transfer In` correspondiente no cuenta como ingreso) |
| Savings rate | Saved ÷ Income (objetivo 30%) |
| Plan | Expected Income, Allocated y Unassigned de la DB Months |
| Saldos | Initial Balance + Account In − Account Out, en la moneda de cada cuenta, convertidos a EUR al tipo de hoy |
| Liquid net worth | Bank, Cash, Savings, Investment (incluye Quirion - Pension), Credit Card y Klarna |
| Total net worth | Liquid + Deposit Flat + a2censo + préstamos (Colfuturo) + pensiones estatales (cuentas con Type "Government Pension") |

La clasificación líquido/total se ajusta en `ACCOUNT_OVERRIDES` y `TOTAL_ONLY_TYPES` dentro de `generate_dashboard.py`.
