# Independent morning recovery

Cloudflare checks the published morning receipt at 07:30, 07:36, 07:57 and 08:17 KST. At 09:07 it requests a GitHub audit of both the forecast and the market data deployment, including on days with a published forecast. The Worker has scheduled triggers only. GitHub Actions performs recovery under the existing publication lock, including when its own 07:30 run and the Worker dispatch arrive together. A failure that affects both GitHub's dispatch API and its schedule can still prevent a run. Cloudflare records the dispatch failure independently.

## Activate

1. Deploy the updated GitHub workflows to `master`. In the account that owns `Junhyuk/stock_pred`, create a private GitHub App with Actions read/write and install it for `stock_pred` only. Use its client ID and installation ID. Convert its downloaded PEM to unencrypted PKCS#8 with `openssl pkcs8 -topk8 -nocrypt`.
2. Authenticate Wrangler to the production Cloudflare account. Store `GITHUB_APP_CLIENT_ID`, `GITHUB_APP_INSTALLATION_ID` and `GITHUB_APP_PRIVATE_KEY` in a temporary secrets file outside the checkout. Use JSON string values and preserve the PEM line breaks. Deploy the smoke environment first.

   ```sh
   npx --yes wrangler@4.171.1 deploy --config ops/morning-recovery/wrangler.toml --env smoke --secrets-file "$STOCK_RECOVERY_SECRET_FILE"
   ```

3. Check the smoke Worker's Cron Trigger result and the matching `Official margin credit` run. It must run `Check the daily recovery receipts` while recovery, credit publication and audit stay skipped. Remove the test Worker with `wrangler delete --config ops/morning-recovery/wrangler.toml --env smoke`, then activate the production schedule.

   ```sh
   npx --yes wrangler@4.171.1 deploy --config ops/morning-recovery/wrangler.toml --env="" --secrets-file "$STOCK_RECOVERY_SECRET_FILE"
   ```

4. On the first operating morning, verify the current KST receipt and its archived B checksum, the A/B/C assessment, and the successful GitHub Pages check of Android SQLite. The receipt's `complete` field is the forecast outcome. A successful market-only workflow updates data independently of that outcome.
