# Tippy

> **Языки:** [English](README.md) · [Русский](README.ru.md)

Telegram-бот, Mini App и веб-панель для экономики сообщества в USDC на Base:
чаевые, донаты, прогнозные рынки, платный контент и кошельки пользователей.

**Сайт:** https://tippy-on-base.pages.dev/

[Демо (EN)](https://tippy-on-base.pages.dev/review/) — симуляция без реальных денег.
**Бот:** https://t.me/tippy_on_base_bot  
**Исходники:** https://github.com/ssrjkk/tippy-on-base

> **Кастодиальность:** встроенные кошельки и Smart Accounts управляются оператором.
> Не храните у бота средства, которые не готовы доверить оператору. Перед запуском
> прочитайте [документацию по безопасности](docs/SECURITY.md).

## Локальное демо

Для просмотра интерфейса достаточно Git и Python 3.12. Аккаунт, ключи,
база данных и пополнение кошелька не нужны.

```bash
git clone https://github.com/ssrjkk/tippy-on-base.git
cd tippy-on-base
python -m http.server 8000 --bind 127.0.0.1 --directory web/static
```

1. Откройте [панель](http://127.0.0.1:8000/?demo=1) и посмотрите примеры рынков.
2. В [Mini App](http://127.0.0.1:8000/app.html?demo=1) проверьте баланс и историю операций.

Оставьте `?demo=1` в обоих адресах. Все данные вымышлены. Войти в аккаунт
или перевести деньги в демо нельзя. Для остановки нажмите Ctrl+C.

## Возможности

- Чаевые `/tip`, распределение `/rain` и донатные страницы.
- Рынки LMSR с живыми коэффициентами, покупкой и продажей долей.
- Паримутуэльные опросы и on-chain рынки OutcomeMarket.
- Пополнение, вывод, привязка внешнего кошелька и проверка Basenames.
- Платный контент, платные каналы и x402 HTTP-платежи.
- AI-помощник с OpenAI-совместимыми провайдерами и fallback.
- Публичный dashboard, Proof of Reserves и JSON API.
- Автономный агент с лимитами расходов и журналом действий.
- Регулярные платежи и creator revenue shares во внутреннем учёте PostgreSQL; это не ERC-20 и не on-chain активы.
- Gasless Smart Account и спонсируемые транзакции, когда paymaster развёрнут и включён.

## Установка и запуск

Для серверной части склонируйте проект, как показано выше. В корне проекта
активируйте виртуальное окружение Python 3.12. Подготовьте отдельную базу
PostgreSQL 16, которой владеет роль приложения. Миграции пройдут при запуске.

```bash
python -m pip install -r requirements.txt
test -e .env || cp .env.example .env
```

В `DATABASE_URL` укажите адрес своей базы. Имя `db` из примера работает внутри
Compose. Для локального запуска задайте `WEB_HOST=127.0.0.1` и
`METRICS_ALLOW_LOOPBACK=1`. Заполните `BOT_TOKEN`, `BOT_USERNAME`, `BASE_RPC_URL`
и `HOT_WALLET_KEY` отдельного кошелька. Сгенерируйте независимые случайные значения
для `WALLET_ENC_KEY` и `SECRET_KEY` по инструкции в `.env.example`.
Оставьте `WEBHOOK_URL` пустым для polling. Для открытия Mini App из Telegram нужен
публичный HTTPS-адрес в `MINI_APP_URL`. Шаблон настроен на основную сеть Base.

Проверьте настройки командой `python scripts/validate_env.py` и выберите один режим.

```bash
python -m deploy.run               # бот и панель
python -m bot.main                 # только бот при пустом WEBHOOK_URL
python -m deploy.run --web-only    # панель и API с полной конфигурацией
```

При локальном запуске панели проверьте [состояние](http://127.0.0.1:8000/api/health).
Значения `status` и `db` должны быть равны `ok`.

## Проверки

```bash
python -m pip install -r requirements-dev.txt
python -m ruff check bot web tests deploy agent scripts alembic
python -m pytest -q -m "not production"
```

Для тестов нужна PostgreSQL 16 и отдельная тестовая база; production-проверки
запускаются отдельным workflow против опубликованного сервиса.

## Документация

- [Whitepaper](docs/WHITEPAPER.md)
- [Руководство пользователя](docs/USER_GUIDE.md)
- [Архитектура](docs/ARCHITECTURE.md)
- [Деплой](docs/DEPLOY.md)
- [Cloudflare](docs/CLOUDFLARE.md)
- [Безопасность](SECURITY.md)

## Лицензия

MIT — см. [LICENSE](LICENSE).

**Сделано [ssrjkk](https://github.com/ssrjkk).**
