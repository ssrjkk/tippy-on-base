# Деплой Tippy на Base mainnet — пошаговая инструкция

Для знакомства с интерфейсом открой [локальное демо](../README.ru.md#локальное-демо).
Оно работает без ключей и пополнения. Дальше описан запуск сервиса в основной
сети Base с PostgreSQL, Telegram и Cloudflare Tunnel.

_Проект: by @ssrjkk — github.com/ssrjkk_

---

## Этап 0. Подготовка (локально, без сервера)

### 0.1. Бот в Telegram (@BotFather)

1. Открой `@BotFather` → `/newbot` → имя и username (username нужен без `@`).
2. Запиши **токен** (вида `123456:ABC...`).
3. `/mybots` → твой бот → **Edit Bot** → задай:
   - описание (одна строка про USDC-чаевые и рынки),
   - команды (опционально, позже можно через `/setcommands`).
4. Напиши своему боту `/start` — он появится в списке контактов.

> `BOT_USERNAME` без `@` — обязателен для кнопок `t.me/...` на дашборде
> (донат-страницы, «Поставить в Telegram»).

### 0.2. RPC для Base (mainnet)

Публичный `https://mainnet.base.org` rate-limited и нестабилен для
`eth_getLogs` — **для прода нужен свой ключ**:

- **Alchemy**: alchemy.com → бесплатный тариф → сеть Base → URL вида
  `https://base-mainnet.g.alchemy.com/v2/<KEY>`
- или **Infura** / **QuickNode** (бесплатные тарифы тоже подходят).

Запиши URL — он пойдёт в `.env` как `BASE_RPC_URL`.

### 0.3. Настройка кошелька

Для ручного развёртывания начни с чистого клона. Активируй виртуальное окружение
Python 3.12 и выполни команды в корне проекта.

```bash
python -m pip install -r requirements.txt
umask 077
test -e .env || cp .env.example .env
```

В `.env` задай `HOT_WALLET_KEY` отдельного кошелька. Нулевое значение
из шаблона не подходит. Для существующей установки сохрани действующий
ключ. Проверь публичный адрес перед пополнением.

```bash
python -c "from dotenv import dotenv_values; from eth_account import Account; print(Account.from_key(dotenv_values('.env')['HOT_WALLET_KEY']).address)"
```

Пополни его с любого кошелька/биржи (Base network!):

| Что | Зачем | Минимум |
|---|---|---|
| **ETH** | газ на выводы пользователей | ~$5 (0.002 ETH) |
| **USDC** | стартовая ликвидность выплат | $20–50 |

Проверь пополнение на `basescan.org/address/<твой адрес>` (Base mainnet, `8453`):
и баланс USDC, и ETH на газ — бот читает их через `/admin` и `/api/solvency`.

> ⚠️ Нельзя пополнить «потом»: первый же вывод пользователя жжёт газ из
> этого кошелька. Если ETH кончится — выводы будут падать и автоматически
> рефандиться (это корректно, но неприятно).

### 0.4. Конфигурация Compose

Заполни в `.env` следующие поля.

- `BOT_TOKEN` и `BOT_USERNAME` без знака @ возьми из шага 0.1. В `BASE_RPC_URL` укажи адрес из шага 0.2.
- Для новой установки задай разные случайные значения `SECRET_KEY`, `WALLET_ENC_KEY`, `METRICS_TOKEN` и `POSTGRES_PASSWORD`. Для каждого подойдёт отдельный результат `python -c "import secrets; print(secrets.token_hex(32))"`. Сохрани их в менеджере паролей.
- В `DATABASE_URL` замени шаблон пароля тем же значением `POSTGRES_PASSWORD`. Хост `db` доступен только внутри сети Compose. Локальным скриптам нужна строка подключения к доступному им PostgreSQL.
- Укажи `CLOUDFLARE_TUNNEL_TOKEN` своего туннеля. Настрой его публичный HTTPS-адрес с сервисом `http://app:8000` и задай публичный адрес в `MINI_APP_URL`.
- В контейнере оставь `WEB_HOST=0.0.0.0`, `WEB_PORT=8000` и пустой `WEBHOOK_URL`. Стандартный запуск использует polling.

Проверь настройки командой `python scripts/validate_env.py`. До старта контейнеров
выполни `docker compose config --quiet` для проверки обязательных переменных Compose.

Остальные переменные уже с дефолтами: комиссия вывода 1% (`WITHDRAW_FEE_PCT`,
минимум 1 USDC — `MIN_WITHDRAW_USDC`), комиссия выигрыша 2% (`WIN_FEE_PCT`),
лимиты и защита от спама. `.env` в `.gitignore` — убедись, что он не попадёт в git.

#### ИИ-ассистент (`/ask`) — опционально

Модель — любой OpenAI-совместимый API. Бесплатный вариант: Groq
(<https://console.groq.com>, 100K запросов/день).

```
AI_API_URL=https://api.groq.com/openai/v1
AI_API_KEY=gsk_...
AI_MODEL=openai/gpt-oss-120b
```

Запасные провайдеры — если основной уходит в 429 или ключ умирает:

```
AI_PROVIDERS=openrouter|https://openrouter.ai/api/v1|OPENROUTER_API_KEY|meta-llama/llama-3.3-70b-instruct:free
```

Формат: `имя|url|ИМЯ_ПЕРЕМЕННОЙ_С_КЛЮЧОМ|модель`, через запятую. Третье поле —
именно имя переменной, а не сам ключ: состояние провайдеров лежит в таблице
`ai_provider`, секрет в базу попадать не должен.

Без ключа `/ask` не падает и не отказывает: отвечает по данным БД (открытые
рынки и ставки с живыми котировками, список команд) и пишет, что отвечал без
модели.

Для полной проверки релиза установи зависимости разработки командой
`python -m pip install -r requirements-dev.txt`. Подготовь отдельный локальный
PostgreSQL 16 с ролью `tipbot` и правом создания тестовой базы. По умолчанию
скрипт использует `localhost:5432` и тестовые логин и пароль `tipbot`.
Для другого тестового сервера экспортируй в оболочке обе переменные
`TEST_DATABASE_URL` и `TEST_ADMIN_DATABASE_URL` в формате `postgresql://`.
Укажи один и тот же сервер и порт, базы `tipbot_test` и `postgres` соответственно.
**Каждый запуск пересоздаёт `tipbot_test` со всеми её данными.** Дождись
завершения предыдущего прогона, прежде чем запускать следующий.

Оставь рабочий `DATABASE_URL` в `.env` для проверки конфигурации. Тесты
и проверка миграций используют отдельные адреса из переменных окружения.

```bash
bash ./scripts/final_release_check.sh
```

Скрипт проверяет настройки, линт и компиляцию, запускает тесты без обращений
к сайту и проверяет `docker compose config --quiet`, Dockerfile, документацию
и CI. На том же тестовом сервере он создаёт отдельную базу со случайным именем
`tippy_gate_…`, выполняет `alembic upgrade head` и `alembic current --check-heads`,
затем удаляет эту базу. При наличии Foundry сборка контрактов обязательна.
Ошибки `forge test` и `slither` отмечаются предупреждениями. Проверь их даже
при нулевом коде выхода. Любая ошибка обязательной проверки даёт код 1.

---

## Этап 1. Сервер

### 1.1. Минимальные требования

- VPS/VDS с **Ubuntu 22.04/24.04**, 1–2 GB RAM, 10 GB SSD (хватит с запасом).
- Исходящий доступ к Telegram, Base RPC и Cloudflare. Стандартный Compose
  публикует дашборд через туннель и не открывает порт приложения на хосте.
- Домен для публичного HTTPS-адреса.

### 1.1a. Быстрый старт: Cloudflare Pages + VPS

Фронтенд на **Cloudflare Pages** (глобальный CDN, бесплатный тариф), бэкенд на
VPS с Docker. См. [CLOUDFLARE.md](CLOUDFLARE.md) для полной инструкции.

Кратко:
```bash
npm install -g wrangler
wrangler pages deploy web/static --project-name tippy
```

Бэкенд — на VPS через `docker compose up -d` (см. ниже) или любой
PaaS-платформе с Docker-поддержкой.

Это два отдельных ручных действия, и зелёный CI не значит, что сделано оба:
`git push` не публикует Pages, а `wrangler pages deploy` не трогает backend.
Опубликованный бандл сверяется с деревом законом
`tests/test_production_health.py::test_the_published_bundle_is_this_checkouts_bundle`
(байты каждого отдаваемого файла, его тип и окно кеширования из `_headers`), а
`BACKEND_URL` живого проекта указывает не на VPS, а на туннель от этой машины:
`deploy/tunnel.py` поднимает его, `deploy/watchdog.ps1 -Check` читает состояние
не меняя ничего, и `python -m pytest -q -m "not production"` проверяет сам
backend на `127.0.0.1:8000`.

### 1.1b. Первый запуск через `deploy/bootstrap_oracle.sh`

Скрипт для свежего Ubuntu 22.04/24.04 (Oracle Free Tier, x86_64 или ARM):
ставит Docker, клонирует репозиторий, готовит `.env`, поднимает стек
(postgres + app + cloudflared) и сам себя проверяет. Только от root.

Проверь скрипт в локальной копии репозитория на сервере. Для первого запуска
экспортируй `BOT_TOKEN` и `CLOUDFLARE_TUNNEL_TOKEN` из менеджера секретов.
В `MINI_APP_URL` укажи HTTPS-адрес своего сервиса без пути `/app`.

```bash
sudo --preserve-env=BOT_TOKEN,CLOUDFLARE_TUNNEL_TOKEN,MINI_APP_URL bash deploy/bootstrap_oracle.sh
```

При создании `/opt/tippy/.env` скрипт генерирует пароль PostgreSQL.
При повторном запуске пароль должен совпадать с паролем существующей базы.
Скрипт заполняет отсутствующие `HOT_WALLET_KEY`, `WALLET_ENC_KEY` и `SECRET_KEY`
на сервере через `openssl rand -hex 32` и сохраняет файл с правами `600`.

После старта скрипт ждёт `healthy`-статуса контейнера, печатает
`DEPOSIT_ADDRESS` (адрес, который читается из самого приложения, а не из
документации), проверяет туннель и `GET ${MINI_APP_URL}/app`; без
`MINI_APP_URL` прямо говорит, что кнопка Mini App работать не будет.

> ⚠️ Сгенерированный ключ hot wallet существует **только** в `.env` на этой
> VM. Бэкап базы (`scripts/backup_and_monitor.sh`) его не касается, поэтому
> забери `.env` в свой менеджер паролей **до** пополнения адреса.

### 1.2. Установка Docker

```bash
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER
newgrp docker          # или выйти и зайти заново
docker --version       # проверка
```

### 1.3. Перенос проекта

На сервере с установленным Git подготовь новый каталог для первого запуска.

```bash
sudo install -d -m 700 -o "$USER" /opt/tipbot
git clone https://github.com/ssrjkk/tippy-on-base.git /opt/tipbot
```

Из корня локального проекта передай подготовленный `.env` отдельно.
Замени `user@SERVER_IP` на имя пользователя и адрес своего сервера.

```bash
scp .env user@SERVER_IP:/opt/tipbot/.env
ssh user@SERVER_IP 'chmod 600 /opt/tipbot/.env'
```

> ⚠️ После переноса убедись, что `.env` есть на сервере:
> `ls -la /opt/tipbot/.env` — иначе контейнеры не стартуют.

---

## Этап 2. Запуск

```bash
cd /opt/tipbot
docker compose up -d --build
```

Проверка по шагам:

```bash
# 1. все сервисы запущены (db + app + cloudflared)
docker compose ps          # db: Up (healthy), app: Up (healthy)

# 2. В режиме polling в логах появится «bot polling starting».
docker compose logs --tail=50 app

# 3. Обе проверки выполняются внутри контейнера приложения.
docker compose exec -T app python -c "from urllib.request import urlopen; print(urlopen('http://127.0.0.1:8000/api/health', timeout=10).read().decode())"
docker compose exec -T app python -c "from urllib.request import urlopen; print(urlopen('http://127.0.0.1:8000/api/solvency', timeout=15).read().decode())"
```

В ответе `/api/health` проверь поля `status` и `db`. В штатном режиме оба
равны `ok`. Состояние сети Base проверяй отдельно по `chain_head` и
`deposit_lag`. Если значения отсутствуют, проверь доступ к RPC и логи сканера.

---

## Этап 2.5. On-chain казначейство (TipBotVault) — Proof of Reserves

Контракт `contracts/TipBotVault.sol` делает резервы публично проверяемыми:
USDC пользователей лежит в контракте, а не на EOA. Бот-релайер (горячий
кошелёк) получает дневной лимит выплат, владелец (мультисиг) — полный
контроль.

1. Подготовь кошелёк **владельца** (мультисиг-адрес Safe/Gnosis или
   отдельный холодный ключ) с ETH на газ. Скрипт требует dev-зависимости
   (solc 0.8.24) — установи их локально один раз:

   ```bash
   pip install -r requirements-dev.txt
   export OWNER_KEY=0x...   # НЕ клади в .env, только в команду/keystore
   python scripts/deploy_vault.py            # деплой + setDailyLimit + .env
   python scripts/deploy_vault.py --daily-usdc 5000   # лимит релайера, USDC/сутки
   ```

   Скрипт скомпилирует контракт (solc 0.8.24), задеплоит с owner = твой
   адрес и relayer = горячий кошелёк бота, запишет `VAULT_ADDRESS` в `.env`.

2. Переведи стартовый пул USDC с горячего кошелька **на адрес vault**
   (все будущие депозиты пользователи шлют на vault — адрес показывается
   в `/deposit` и на дашборде).

3. Проверь: `/api/solvency` теперь отдаёт `reserves_source: "vault"` и
   `vault_balance_usdc` — баланс читается напрямую из контракта.

4. (Опционально) передай владение мультисигу (двухшаговый процесс):

   ```bash
   # Шаг 1: владелец предлагает нового владельца
   python -c "from web3 import Web3; ..."
   # или через Safe UI: vault.transferOwnership(newOwner)
   # Шаг 2: новый владелец подтверждает
   # vault.acceptOwnership() из адреса нового владельца
   ```

> Взлом релайера ≠ потеря денег: без ключа владельца он не может
> распределить больше дневного лимита и не может вывести резерв.
> Лимит использует скользящее 24-часовое окно (не календарные сутки),
> поэтому обход через полночть невозможен.

---

## Этап 3. Публичный доступ к дашборду

Бот работает без веб-порта, но дашборд нужен публично (страницы рынков,
QR-донаты, solvency — всё это для гранта и для пользователей).

### 3.1. Cloudflare Tunnel в Compose

Сервис `cloudflared` обращается к `http://app:8000` по внутренней сети.
Проверь, что маршрут домена указывает на этот адрес. На сервере достаточно
проверок из этапа 2. Подключение к `localhost:8000` с хоста в этой
конфигурации не работает, поскольку Compose не публикует порт.

### 3.2. Проверка публичного домена

Подставь свой домен и проверь доступ снаружи.

```bash
curl -fsS https://tipbot.example.com/api/health
```

Сравни результат с проверкой внутри `app`. Если она проходит, а публичная
страница недоступна, посмотри `docker compose logs cloudflared` и проверь
маршрут. После изменения `.env` примени настройки через `docker compose up -d`.

### 3.3. Отдельный запуск в режиме webhook

Штатный `deploy/run.py` запускает polling. Для webhook используй отдельный
запуск `python -m bot.main` с доступной базой и публичным HTTPS-адресом,
направленным на этот процесс. Не запускай одновременно второй экземпляр
бота с тем же токеном.

Задай `WEBHOOK_PATH=/telegram-webhook`, полный
`WEBHOOK_URL=https://tipbot.example.com/telegram-webhook` со своим доменом
и отдельный случайный `WEBHOOK_SECRET` длиной не менее 16 символов.
При старте `bot/main.py` передаёт полный URL в Telegram и запускает FastAPI.
Проверь запись `webhook registered` в логе и отправь боту команду `/start`.

### 3.4. Без домена: cloudflared-туннель (тест мини-аппа с телефона)

`deploy/launch.py` поднимает туннель, дашборд и бота одним процессом и
перезапускает туннель, когда edge его роняет (quick-туннели нестабильны):

```bash
python deploy/launch.py     # в логах: tunnel ready: https://xxxx.trycloudflare.com
```

Нужен бинарник cloudflared — берётся (в этом порядке) из `CLOUDFLARED_BIN`,
`deploy/cloudflared.exe`, `cloudflared.exe` в корне проекта или из `PATH`.
Туннель открывается на `http://localhost:8000` (`WEB_PORT`), а полученный URL
скрипт сам подставляет в `MINI_APP_URL` детям; если `MINI_APP_URL` уже задан
на `http(s)://…`, туннель не поднимается вообще и запускаются только web+бот.

За туннелем каждый клиент приходит с 127.0.0.1, поэтому для проверки лимитов
поставь в `.env` `TRUST_PROXY_XFF=1` — иначе rate limiter видит один адрес на
всех. Только туннель, без бота и дашборда: `python deploy/tunnel.py` — печатает
`TUNNEL_URL=` и ждёт Ctrl+C.

---

## Этап 4. Финальный E2E-прогон на mainnet

Проверяется **реальная работа** (не «ответил ли сервер», а прошли ли деньги):

| Шаг | Действие | Ожидаемый результат |
|---|---|---|
| 1 | Отправь своему боту `/start` | меню бота, ты в базе |
| 2 | `/deposit` | QR-фото с адресом бота + кнопка на basescan |
| 3 | Отправь **1 USDC** на адрес, который показывает `/deposit` (не из доки) со своего кошелька (Base) | в течение ~15–30 c приходит **DM: «✅ Депозит зачислен: 1 USDC»** |
| 4 | `/balance` | «1 USDC» |
| 5 | `/tip 0.5` кому-нибудь (или `/link` + `/withdraw`) | мгновенный перевод внутри бота |
| 6 | Создай группу и `/rain 1 2` в ней | участники получили USDC, тебе написали кого |
| 7 | `/settings` → выключи «Уведомления о депозитах» | следующие депозиты без DM |
| 8 | `/withdraw <твой адрес> 1` → нажми **✅ Подтвердить** | бот сначала показывает сводку (адрес, сумма, комиссия, «спишется») и ничего не списывает; только после тапа tx появляется на basescan.org, через минуту USDC на твоём кошельке |
| 9 | Открой `https://<домен>/api/solvency` | обязательства ≤ резервов (vault или hot wallet; сходятся с шагом 8) |
| 10 | Проверь логи: `docker compose logs app` | «deposit» и «withdraw» без ошибок |

Если на шаге 3 DM не пришёл за минуту — см. «Траблшутинг» ниже.

Тестовые средства верни себе (шаг 6) — на сервере не держи лишнего.

---

## Этап 4.5. Ончейн-рынки (OutcomeMarket, Polymarket-слой) — опционально

Офчейн-рынки (`/market`, `/bet`) работают из коробки. Ончейн-слой
(`/oc_*`, доли ERC-1155, расчёты в USDC прямо в контракте) требует
задеплоенного OutcomeMarket.

**1. Деплой контракта** (с отдельного ключа; владелец = multisig/Safe, НЕ hot wallet):

```bash
python scripts/deploy_outcome_market.py --network base --dry-run   # сначала репетиция
python scripts/deploy_outcome_market.py --network base
```

**2. .env** — адрес контракта и ОТДЕЛЬНЫЙ оракул-ключ:

```bash
OUTCOME_MARKET_ADDRESS=0x...
ORACLE_ADDRESS=0x...            # адрес оракула (можно = владельцу)
ORACLE_PRIVATE_KEY=0x...        # ключ оракула; пусто -> резолв от владельца
GAS_DRIP_DAILY_MAX=50           # суточный бюджет газ-дрипов (по умолчанию 50)
```

**3. Проверка** — смок-тест читает контракт и рынки без ключей:

```bash
python scripts/smoke_onchain.py
```

Полный цикл на Sepolia (свой ключ в окружении, скрипт деплоит TestUSDC +
OutcomeMarket и прогоняет create → buy → ownerResolve → redeem):

```bash
SMOKE_KEY=<deployer hex> SMOKE_RPC=https://sepolia.base.org python scripts/smoke_full_cycle.py
```

**4. Жизненный цикл:** создание `/oc_create 50 Вопрос | Да | Нет 7d`
(субсидия блокируется в контракте с личного кошелька создателя) →
торговля кнопками из `/oc <id>` или `/oc_buy` → после дедлайна бот шлёт
создателю кнопки выбора исхода → `/oc_resolve` фиксирует результат
ОН-ЦЕПИ → победителям DM → `/oc_redeem` платит $1 за долю из контракта.
Рынок без резолюции через 24 ч + 1 ч бот отменяет сам (возвраты по $1/доля,
неиспользованная субсидия возвращается создателю dust-sweep'ом).

**5. Владелец может оспорить** резолв оракула в течение 2 ч
(`disputeResolution`); спор сдвигает и окно авто-отмены.

---

## Этап 4.7. Base App mini app (дистрибуция в ленте Base)

Mini app = наш дашборд `/app` внутри ленты Base App. Чтобы Base App
принял приложение:

**1. Подпиши манифест** в [Base Build portal](https://dashboard.base.org)
(`base.dev` туда же; или fc-домен верификацией Farcaster-ключом): возьми `deploy/farcaster_manifest.example.json`,
подставь свой публичный хост и подпись, сохрани как `deploy/farcaster_manifest.json`.

**2. Проверь** — `GET /.well-known/farcaster.json` должен отдать твой JSON (404 =
файл не создан), а `GET /app` — HTML с тегами `fc:miniapp` (URL подставляется
автоматически из MINI_APP_URL/WEBHOOK_URL).

**3. Картинки** уже сгенерированы (`web/static/miniapp-hero.png`, `icon.png`,
`splash.png`) — замени на свои, если хочешь.

**4. Webhook** мини-аппа: `POST /api/webhook-miniaction` — события платформы
пишутся в лог; деньги через него не ходят.

---

## Обслуживание

### Логи

```bash
docker compose logs -f app      # бот + дашборд в одном сервисе
```

### Обновление

```bash
cd /opt/tipbot
git pull                        # или скопировать новую версию
docker compose up -d --build
```

### Бэкап БД (PostgreSQL)

В стеке три сервиса — `db`, `app`, `cloudflared` — и **никакого сервиса бэкапа в
compose нет**: `docker compose up -d` сам ничего не снимает. Автоматизация — это
cron-строка поверх `scripts/backup_and_monitor.sh`, и поставить её должен
оператор:

```bash
crontab -e
# каждые 6 часов, 14 копий, максимум 30 дней
0 */6 * * * bash /opt/tipbot/scripts/backup_and_monitor.sh --compose /opt/tipbot/backups >> /var/log/tippy-backup.log 2>&1
```

Флаг `--compose` запускает `pg_dump` внутри сервиса `db`. Порт PostgreSQL
остаётся закрыт для хоста. Архив попадает в каталог на хосте. В этом режиме
передай `ALERT_WEBHOOK` и `BACKUP_REMOTE` через окружение процесса cron.
Для rsync выдели отдельный каталог, так как синхронизация удаляет лишние файлы.
Если стек запущен с особым именем проекта, передай то же `COMPOSE_PROJECT_NAME`.

Ручной запуск из корня проекта

```bash
bash ./scripts/backup_and_monitor.sh --compose ./backups
```

Для PostgreSQL вне Compose задай доступный с хоста `DATABASE_URL`.
Скрипт `scripts/backup_db.sh` хранит семь архивов и работает без rsync и оповещений.
Для чтения пропущенных настроек из `.env` требуется Python 3 с `python-dotenv`.

Перед восстановлением проверь архив на отдельной базе по
[инструкции](OPERATIONS.md#backup-verification). В рабочей базе восстановление
перезапишет данные. Укажи проверенный файл в `BACKUP_FILE`, останови процессы
записи и проверь имя базы в приглашении. Команды для штатного стека

```bash
(
  set -euo pipefail
  : "${BACKUP_FILE:?Укажи проверенный архив}"
  docker compose stop cloudflared app
  bash ./scripts/restore_db.sh --compose tippy "$BACKUP_FILE"
  docker compose exec -T db psql -X -U tippy -v ON_ERROR_STOP=1 -d tippy \
    -c "SELECT current_database(), version_num FROM alembic_version" \
    -c "SELECT count(*) FROM users"
)
```

Сверь версию схемы, количество пользователей, остатки и незавершённые
переводы. После сверки и необходимых миграций верни сервисы командой
`docker compose up -d app cloudflared`.

### Безопасность (коротко)

- `.env` — `chmod 600`, никогда в git/чаты/скриншоты.
- SSH — только по ключу, `ufw` закрыт кроме 22/443/80.
- Обновления ОС: `sudo apt update && sudo apt upgrade`.

---

## Траблшутинг

| Симптом | Причина | Решение |
|---|---|---|
| Сервис app не стартует | пустой `BOT_TOKEN` / нет `.env` | заполни `.env`, `docker compose up -d` |
| `KeyError: 'BOT_TOKEN'` в логах | `.env` не подхватился | проверь `docker compose config` |
| Депозит не зачисляется | RPC публичный/rate-limited | поставь Alchemy/Infura в `BASE_RPC_URL` |
| `deposit_lag` растёт | сканер отстаёт от head | см. `docker compose logs app`; проверь RPC |
| Вывод «Ошибка отправки» + рефанд | нет ETH на hot wallet | пополни кошелёк, повтори |
| Дашборд не открывается снаружи | нет связи с туннелем | проверь `docker compose logs cloudflared` и маршрут домена (3.2) |
| healthcheck Failed | `/api/health` недоступен внутри | `docker compose logs app` |
| Часы сервера ушли | подписи nonce «устарели» | `timedatectl set-ntp true` |

---

## Этап 5. CREATE2 персональные депозитные адреса (Base Sepolia)

Вместо общего hot-адреса каждый юзер получает детерминированный USDC-адрес
(EIP-1167 прокси за `Create2Factory`). Отправка USDC на прокси `forward()`-ится
на hot wallet, а сканер зачисляет по `owner = tg_id_of_proxy(sender)`.

Два адреса ниже — результат деплоя на Base Sepolia, а не константы: после своего
`python scripts/deploy_create2_factory.py` впиши свои (завод детерминирован, но
адрес зависит от ключа деплоера и сети).

```env
CREATE2_FACTORY_ADDRESS=<from the deploy output>
CREATE2_FACTORY_FORWARDER=<from the deploy output>
CREATE2_PROXY_BYTECODE=<EIP-1167 init: 3d602d…f3>
CREATE2_SAFE_DEPOSITS=1
```

- Деплой (идемпотентный): `scripts/deploy_create2_factory.py` (флаги `--wire-env`, `--dry-run`).
- Схема БД — таблица `create2_proxies` (миграция `004_create2_proxies`).
- Sweep: `create2_sweep_watcher` каждые `POLL_SECONDS` форвардит прокси с балансом >0.
- Диагностика E2E: `python -m pytest tests/test_create2.py -q -m "not production"` и `python scripts/deploy_create2_factory.py --dry-run`.
- **Комиссия за деплой прокси** платит hot wallet (ETH на Sepolia), юзер платит только gas сети за Swift USDC.

## Этап 6. Telecom API через прокси

Если `api.telegram.org` заблокирован на уровне сети, бот может ходить через
HTTP(S)/SOCKS-прокси. Задайте в `.env` (перезапустить после этого):

```env
TELEGRAM_API_PROXY=socks5h://user:pass@host:1080   # или http://host:8080
# TELEGRAM_API_IP=149.154.167.220                  # пининг IP при отравленном DNS (опция)
```

Без `TELEGRAM_API_PROXY` бот использует прямое подключение (обычный случай).

## Этап 8. Батчинг выводов (опционально, для масштаба)

Пока выводы идут с одного hot wallet, всё работает из коробки. Очередь
`/withdraw` можно флашить одним `batchDistribute` через vault:

```env
# Батчинг очереди /withdraw (флаш по любому порогу):
WITHDRAW_BATCH_FLUSH_USDC=50
WITHDRAW_BATCH_FLUSH_COUNT=20
WITHDRAW_BATCH_FLUSH_SECONDS=60
WITHDRAW_BATCH_FALLBACK_DIRECT=1   # батч не удался -> прямые отправки
```

Проверка окружения — **перед каждым деплоем**:

```bash
python scripts/validate_env.py     # exit 0 = всё ок; печатает [ERROR]/[WARN]
```

Суточный кап на `/withdraw` (MAX_WITHDRAWS_PER_DAY) проверяется в БД **в одной
транзакции** с дебетом — гонки между процессами невозможны.

`/withdraw` двухшаговый: команда только кладёт запрос в таблицу
`withdraw_confirmations`, списание происходит по тапу **✅ Подтвердить**.
Заявка одноразовая (`DELETE ... RETURNING`), привязана к `tg_id` и живёт
`WITHDRAW_CONFIRM_TTL_SECONDS` (по умолчанию 600 с). Комиссия фиксируется на
шаге заявки — та цифра, которую пользователь подтвердил, и есть та, что
списывается. Отмена или истечение TTL ничего не стоят: денег в промежуточном
состоянии не лежит.

## Этап 9. Автономный агент (опционально)

Отдельный процесс, который сам создаёт рынки/ставки/сигналы:

```bash
python -m agent.main --status   # текущие капы/состояние
python -m agent.main            # один цикл
python -m agent.main --loop     # постоянный цикл
```

```env
AGENT_TG_ID=<tg id агента>      # 0 = выключен
AGENT_DAILY_CAP=50              # USDC/сутки
AGENT_TX_CAP=10                 # USDC/тх (должно быть <= DAILY; иначе агент не стартует)
AGENT_ACTIONS_PER_HOUR=20
AGENT_MAX_ERRORS=3              # подряд ошибок -> cooldown
AGENT_COOLDOWN_SECS=300
# Модель по умолчанию — та, что указана в AI_MODEL / AI_PROVIDERS; имена
# моделей различаются у провайдеров, поэтому принудительно задавай только если
# вся цепочка говорит на одном.
AGENT_LLM_MODEL=                         # этап «сильная модель»
AGENT_FILTER_MODEL=                      # этап дешёвого фильтра новостей
AGENT_NEWS_INTERVAL=300
TIPPY_BASE_URL=http://localhost:8000      # в докере: http://app:8000
# EAS-аттестации: отдельный ключ (НЕ WALLET_ENC_KEY) + зарегистрированный UID.
AGENT_EAS_KEY=
EAS_SCHEMA_UID=
```

Агент **fail-closed**: ошибка LLM = нет действия; при некорректных капах
`agent.main` завершается с ошибкой; без `EAS_SCHEMA_UID` аттестации пишутся
в локальный `agent_attestations.jsonl` с предупреждением в логе.

Для демонстрационного ролика: `python scripts/agent_demo.py "Заголовок" --base https://хост`
заводит paywall-пост от имени агента и печатает шаги оплаты через x402 (шаги 2–4
с реальными деньгами только печатаются, не исполняются). Строка paywall при этом
**пишется в ledger** владельцем `tg_id=0` — на живом проде это заметный мусор.

## Required secrets

- `BOT_TOKEN`, `HOT_WALLET_KEY` — see `.env.example`.
- `WALLET_ENC_KEY` — **dedicated 32-byte random key** for encrypting user
  custodial wallets at rest. Generate with
  `python -c "import secrets; print(secrets.token_hex(32))"`. Do NOT reuse
  `HOT_WALLET_KEY`. `config.validate()` warns (not fatally) if it is missing,
  but a leaked `.env` + DB dump would otherwise expose every user's wallet.
  Back it up separately from the database.
