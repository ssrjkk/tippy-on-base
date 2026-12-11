# Tippy on one EC2 instance

This layout runs the website, FastAPI, Telegram polling, and PostgreSQL on one Linux VM. A named Cloudflare Tunnel provides HTTPS without exposing the app or PostgreSQL directly. It is independent of Amplify and does not change the existing Pages website or the Telegram menu.

## Before starting

- Confirm in AWS Billing that the intended EC2 instance and EBS disk are eligible for the active plan, and note its expiration. EC2 is not a permanent free server. Do not upgrade a Free account or create paid-only resources for this staging run.
- Install Docker Engine with the Compose v2 plugin on the instance. Allow only necessary administration access; do not open 8000 or 5432. The tunnel uses an outbound connection. Use adequate memory and disk headroom for the application, database, and image build; test capacity before inviting users.
- Create a dedicated staging hostname and tunnel in a Cloudflare zone you control. Configure its origin as `http://app:8000`, the Compose service name, not `localhost`. Keep the current `pages.dev` deployment unchanged.
- Use a fresh staging database and a separate test bot and unfunded test configuration; do not reuse real funds or enable the autonomous agent or optional payment features. Keep the existing bot menu and any existing database untouched. If migrating a previous deployment later, inventory and back up its database, encryption material, and configuration first. No data is transferred by this procedure.

## Deploy the staging build

1. Check out the reviewed revision of this repository on the instance.
2. In the checkout, run `umask 077; cp deploy/prod.env.example .env` and edit the new file privately. Set a random URL-safe hex `POSTGRES_PASSWORD`, independent staging secrets, the staging bot credentials, the tunnel token and the correct staging hostname. Set both `TIPPY_BASE_URL` and `MINI_APP_URL` to the same HTTPS origin, without `/app`; the bot appends `/app`. Keep `WEB_PORT=8000`, and leave any override `PORT` unset. Match the approved staging chain and RPC. Never commit `.env` or paste it into chat.
3. Run `docker compose config --quiet`. Avoid printing the rendered configuration, which contains secrets.
4. Run `docker compose up -d --build`, then `docker compose ps`. Both `db` and `app` should become healthy before the tunnel starts. If the health check fails, inspect `docker compose logs --tail=80 app db` privately before retrying. Do not start a second poller for the same Telegram bot.

## Verify before connecting Telegram

- Check that the staging origin serves the landing page at `/` and the Mini App at `/app`.
- Fetch `/api/health` over HTTPS. The result must be JSON with `status: "ok"` and `db: "ok"`; a 200 HTML page does not pass. Run the same check after an application restart. This check does not prove Telegram delivery or background jobs are healthy.
- Verify `/start` with the test bot and open its Mini App in Telegram on a phone. Verify expected empty states on a fresh database. Never use a production wallet or user funds to smoke-test.
- Keep the staging tunnel and staging volume separate. To stop the stack without deleting its data, use `docker compose down` without `-v`. Do not cut over the existing bot or frontend until the separate checks succeed.
