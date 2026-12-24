# Staging deployment

Cloudflare build root: `cloudflare`.
Build command: `npm test`.
Deploy command: `npx wrangler deploy`.
Branch: `cloudflare-staging` only.

The initial connectivity probe performs only `SELECT 1` against its D1 binding and never accesses application tables. A user-approved connection to the already imported database is suitable for this read-only check only. No production Telegram token or database credentials belong in the repository. Do not stop Railway or switch its webhook at this stage.
