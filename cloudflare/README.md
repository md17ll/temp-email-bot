# Cloudflare staging connectivity check

This branch is intentionally limited to a connectivity probe. It is not a replacement for the production Telegram bot. It does not open, read, migrate, or modify any of the production user tables.

## Staging setup

1. Create a separate empty D1 database named `temp-email-db-test`. Never bind the production database to this Worker.
2. Create a Worker named `temp-email-bot-test` and upload/copy `staging-worker.mjs` as the module source.
3. Add a D1 binding named `DB` targeting the separate test database.
4. Add encrypted secrets `BOT_TOKEN` (test BotFather token), `WEBHOOK_SECRET` (random 32+ characters made of A-Z, a-z, 0-9, underscore or hyphen) and `TESTER_ID` (your own Telegram numeric user ID). Keep these out of the repository and chat.
5. Deploy. Set the **test bot's** webhook to `<worker-url>/telegram` with the same secret_token. Do not configure production bot webhook.
6. Open the test bot and send `/start`, `/db`, `/mail`. The Worker rejects missing/incorrect webhook secrets and ignores non-test users. `/db` performs `SELECT 1`; `/mail` just checks accessible active domains, it creates no accounts.

## Local checks

`node --test staging.test.mjs`

This test suite uses mocked D1 and Telegram/mail network calls; it verifies routing and authorization, not a live Cloudflare deployment. Production still requires porting every database query, Telegram flow, background analytics job, admin operation, and concurrency semantics before traffic is moved. Do not stop Railway at this stage.
