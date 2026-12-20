# AI Gateway 2.0

A Flask and SQLite text API with administrator-issued customer keys, configurable models, free daily usage, prepaid credits and manual KBZPay or WavePay verification. Designed for one administrator and a single persistent SQLite database shared by the web workers.

| Page | Purpose |
| --- | --- |
| `/` | Public homepage with published models, pricing, API example and access instructions |
| `/login` and `/dashboard` | Admin console, revenue and provider status |
| `/portal` and `/portal/playground` | Customer sign-in, balances and model selection |
| `/portal/models` and `/portal/history` | Published catalog, latest 100 calls and latest 100 credit events |
| `/pricing` and `/portal/billing` | Buy credits, view orders and follow payment verification |
| `/docs` | Public integration guide and copyable examples for the current host |

Existing installation? Follow [the upgrade procedure](#upgrade-an-existing-pythonanywhere-installation) before launching the new app.

## Local setup

Use Python 3.10 or newer. Install dependencies and generate unique secrets **only for a new installation**.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -c 'import secrets; print(secrets.token_urlsafe(48))'
python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

Set `FLASK_SECRET_KEY` to the first output and `ENCRYPTION_KEY` to the Fernet key. Keep both outside version control, back up the encryption key separately and never regenerate it during deployment. Losing it makes the provider credentials unreadable. `DATABASE_PATH` can point to an absolute SQLite path. It defaults to `instance/gateway.sqlite3`.

```bash
export FLASK_SECRET_KEY='your-random-session-secret'
export ENCRYPTION_KEY='your-generated-fernet-key'
export COOKIE_SECURE=0
flask --app app:create_app set-admin-password
flask --app app:create_app run
```

Use `COOKIE_SECURE=0` only for local HTTP. Production requires HTTPS with secure cookies. The password command also resets the single administrator password. The first application startup creates or migrates the database.

## Public homepage

Visitors to `/` can browse published models and prices without a key. Customers and administrators with active sessions go straight to their dashboards. The developer API still requires bearer authentication. When no live models or packages exist, the page explains availability without displaying draft offers.

Set the optional `GATEWAY_CONTACT_EMAIL` environment variable to a **public** support address before importing `wsgi` to show an email link under **Get started**. With no address set, the page directs visitors to their administrator. All keys remain admin-issued. For the JSON WSGI example below, add the address to the private configuration file and assign `os.environ["GATEWAY_CONTACT_EMAIL"] = values.get("GATEWAY_CONTACT_EMAIL", "")` before importing the app.

The homepage serves its resources locally. [Manrope](https://github.com/googlefonts/manrope) is included under the [SIL Open Font License](static/manrope-LICENSE.txt). OpenAI, Gemini and Claude icons are from [Lobe Icons](https://github.com/lobehub/lobe-icons) under the [MIT license](static/lobe-icons-LICENSE.txt).

## Configure the gateway

1. Open **AI Providers**. OpenAI Chat Completions, Google Gemini GenerateContent and Anthropic Messages are preconfigured without credentials. For another service add its display name, optional logo, connection format, full HTTPS endpoint, authentication header, optional scheme and timeout (1–120 seconds). For OpenAI-compatible APIs the default is `Authorization` with `Bearer`. Gemini uses `x-goog-api-key` and Anthropic uses `x-api-key`, both with a blank scheme. Use only services you trust with prompts and credentials.
2. Under **API Keys**, save a named credential for that provider. The same key can power many models. Keys are encrypted with Fernet and cannot be read back from the UI. Each credential stays with its original provider. To change the endpoint or connector once keys have been assigned, create a separate provider and enter a credential for it.
3. Under **AI Models**, create a draft with a stable public ID, the upstream model ID your account can access, assigned credential, description, category, input limit (1–16,000 characters) and output token limit (1–131,072, within the upstream model's capabilities). Use a bare Gemini model ID. Standard requests cost one credit after free usage. Premium costs are positive whole credits.
4. Choose **Test model**, then **Publish** after a successful response. Each test makes a real, potentially billable provider call with a short fixed prompt outside customer accounting. Provider and key test buttons use the first linked model with an enabled credential. Test each individual model before publishing. Editing a model, changing a connection, disabling a key or rotating its secret invalidates affected tests and takes those models offline. Re-test and publish again. Use a second tested standard route when changing the only live one.
5. The first published standard model becomes the default. **Settings** lets you choose another one and set the free allowance for new customers (initially 20, range 1–10,000). Disabling the default promotes another published standard model when possible. With no standard model, prompt-only calls return 503. An explicit disabled model always returns 404.
6. In **Customers**, register an application by name and set its daily limit. Send the one-time `gw_…` key privately with your `/portal` and `/docs` URLs. Only a hash is saved. Customers sign in with the same key for up to eight hours. **Replace** preserves the account, history and balances. **Revoke** disables access. Both invalidate the previous key and sessions on subsequent requests. Replace any key that has appeared in chat, logs or a repository.

### Custom JSON services

Use a single HTTPS POST with static JSON and literal placeholders as entire string values. Supply a response path such as `results.0.text` to extract text from `{"results":[{"text":"Hello"}]}`. For example, save this request template.

```json
{"engine":"{model}","inputs":[{"text":"{prompt}"}],"limit":"{max_tokens}"}
```

The gateway inserts the prompt as a JSON string and the output limit as an integer. Both placeholders are required. `{model}` is optional and can also appear in an endpoint path. No code or template expressions run. Use an authentication header for the key. Images accept PNG or JPEG, at most four megapixels within a 2 MiB admin form, and are re-encoded as PNG.

Only public HTTPS hosts on port 443 are accepted. URLs with embedded credentials, queries or fragments are rejected. Custom hosts are resolved again at call time and all returned addresses must be public. The connection pins a validated IP while verifying the hostname over TLS. Redirects are rejected. Responses are capped at 2 MiB. Built-in endpoints can use the host's HTTPS proxy. Other endpoints need direct outbound HTTPS for IP pinning. Test from the deployed host before promising access. Streaming, multi-step authentication and other protocols require additional connectors.

## Credits and payments

**Pricing Plans** starts with three unpublished drafts, Starter (100 credits), Professional (500) and Business (1,000). Set a positive whole MMK price before publishing. Pricing shows the standard request count and what the package would buy if spent entirely on each premium model at current costs. Set prices with the provider's input and output costs in mind.

In **Payment Methods**, enter the merchant recipient, number, optional QR and instructions for KBZPay or WavePay, then enable the wallet. Customers choose a package and wallet at `/pricing`. Every order gets a unique ID and keeps a snapshot of the price, credits and payment details including the QR image. The customer transfers the exact amount, then submits the wallet transaction ID (5–80 letters, digits, dots, underscores or hyphens, starting with a letter or digit). References are compared case-insensitively per wallet. The customer sees only the last four characters.

**Check the incoming transfer in your merchant account.** Match the reference, amount, recipient and wallet to the order in **Payment Orders**. Check the verification box and approve only confirmed payments. Reject mismatches with a reason the customer can see. Pending and approved orders cannot reuse a reference on the same wallet. Approval and the unique purchase ledger entry commit in one transaction. There is no automatic wallet integration, recurring payment or subscription.

- Free standard attempts reset at 00:00 UTC (06:30 Myanmar). The API and playground share usage. Attempts sent to a provider count even when the provider fails.
- Purchased credits accumulate and never expire. Premium requests always require credits. Standard calls use one purchased credit when free requests run out.
- The app reserves the current cost under a short SQLite write lock, then releases the lock before contacting the provider. Success captures the hold. Failure or timeout restores it. An abandoned request expires after five minutes, recovered on subsequent traffic or by running `flask --app app:create_app recover-credits`. A late completion cannot spend or return credits twice.
- Usage logs store metadata including customer, time, channel, model, provider, charge, duration and status. The app does not persist prompts or generated text. Provider data handling depends on the selected service. The credit ledger is permanent. Monitor database size and back up regularly.

## Developer API

Store your administrator-issued key in the calling server's `GATEWAY_KEY` environment variable. Keep it out of client-side JavaScript, URLs and source control. All calls require HTTPS and `Authorization: Bearer YOUR_CLIENT_KEY`. Browser sign-in does not authenticate API requests. Replace the sample host as needed.

| Method | Path | Response |
| --- | --- | --- |
| GET | `/api/v1/models` | Published model IDs, names, providers, costs, descriptions, limits and default flag |
| GET | `/api/v1/usage` | Free usage, next UTC reset, default model and available paid credits |
| GET | `/api/v1/plans` | Published packages with integer MMK prices and credit quantities |
| POST | `/api/v1/generate` | One generated text response and the resulting balances |

```bash
BASE=https://domak.pythonanywhere.com/api/v1
curl "$BASE/models" -H "Authorization: Bearer $GATEWAY_KEY"
curl "$BASE/usage" -H "Authorization: Bearer $GATEWAY_KEY"
curl "$BASE/plans" -H "Authorization: Bearer $GATEWAY_KEY"
curl "$BASE/generate" \
  -H "Authorization: Bearer $GATEWAY_KEY" \
  -H "Content-Type: application/json" \
  -d '{"prompt":"Write a short greeting"}'
```

Discovery and balance reads are free. Example responses use illustrative model names and prices.

```json
{"models":[{"id":"gateway-pro","name":"Gateway Pro","provider":"OpenAI","category":"premium","credit_cost":3,"supports_free_requests":false,"default":false,"max_input_chars":16000,"max_output_tokens":2048,"description":"Detailed answers","logo_url":null,"revision":1}]}
```
```json
{"name":"Support","daily_limit":20,"used":0,"remaining":20,"paid_credits":100,"total_available":120,"provider":"openai","model":"upstream-model","model_id":"gateway-fast","configured":true,"resets_at":"2026-12-21T00:00:00Z"}
```
```json
{"plans":[{"id":1,"name":"Starter","credits":100,"price":5000,"currency":"MMK"}]}
```

Use a non-empty string `prompt` within the selected model's character limit and a maximum 64 KiB JSON body. Omit `model` for the administrator's standard default. To select a specific model, use its public ID from the catalog.

```bash
curl https://domak.pythonanywhere.com/api/v1/generate \
  -H "Authorization: Bearer $GATEWAY_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"gateway-pro","prompt":"Write a short greeting"}'
```

```json
{"output":"Hello!","provider":"openai","model":"upstream-model","model_id":"gateway-pro","billing":{"source":"paid","credits_used":3,"credits_remaining":97,"free_remaining":20}}
```

The response retains `provider` and upstream `model` for existing integrations. Use `model_id` for future requests. Free attempts have `source: "free"` and `credits_used: 0`. In usage, `total_available` is the number of standard requests possible at the current balance.

### Python

```python
import os
import requests

response = requests.post(
    "https://domak.pythonanywhere.com/api/v1/generate",
    headers={"Authorization": "Bearer " + os.environ["GATEWAY_KEY"]},
    json={"prompt": "Write a short greeting"},
    timeout=130,
)
data = response.json()
if response.ok:
    print(data["output"], data["billing"])
else:
    print(response.status_code, data["error"])
```

### Server-side JavaScript

```javascript
async function generate(prompt, model) {
  const response = await fetch("https://domak.pythonanywhere.com/api/v1/generate", {
    method: "POST",
    headers: {
      "Authorization": "Bearer " + process.env.GATEWAY_KEY,
      "Content-Type": "application/json"
    },
    body: JSON.stringify({prompt, model})
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error.message);
  return data;
}
generate("Write a short greeting").then(console.log).catch(console.error);
```

### JSON errors

```json
{"error":{"code":"insufficient_credits","message":"This model requires 3 credits.","required":3,"available":1,"purchase_url":"/pricing"}}
```

| HTTP | Code | Action |
| --- | --- | --- |
| 400 | `invalid_request` | Check JSON object, prompt length, encoding and model format. |
| 401 | `unauthorized` | Check the bearer key or request a replacement. |
| 402 | `insufficient_credits` | Buy credits for the premium model or choose another model. |
| 404 | `model_unavailable` | Refresh the catalog. No silent fallback or charge occurs. |
| 413 | `payload_too_large` | Reduce the JSON body to 64 KiB or less. |
| 429 | `rate_limit_exceeded` | Standard access is exhausted. Buy credits or wait the `Retry-After` seconds. |
| 502 | `provider_error` | Check provider availability, authentication, quota and response format. |
| 503 | `provider_unavailable` | Check the published default and encrypted credential. |
| 504 | `provider_timeout` | Check usage before resubmitting. Each submission is a new request. |

## Upgrade an existing PythonAnywhere installation

1. Schedule a quiet maintenance window, stop incoming writes and allow in-flight calls to finish. Record the current Git commit with `git rev-parse HEAD`. Check the WSGI configuration for the **actual** database path, virtual environment and secrets. Preserve the current `ENCRYPTION_KEY` and `FLASK_SECRET_KEY`. Verify the latest backup is available separately.
2. In the PythonAnywhere Bash console, activate the virtual environment configured in the Web tab. Pull the files and run the standalone backup utility **before reloading, importing the app or running a Flask command**. Pulling code alone does not migrate the database. If the site automatically restarts on source changes, stop it first.

```bash
cd /home/domak/ai-proxy-app
git pull --ff-only origin main
export DATABASE_PATH=/home/domak/ai-proxy-app/instance/gateway.sqlite3
python backup.py --database "$DATABASE_PATH"
```

3. If the site uses a different database, substitute that path above. The script opens the source read-only, creates a private timestamped snapshot in `~/gateway-backups` and checks its integrity. Stop on any error. Retain that snapshot with the old commit ID. Install dependencies with `python -m pip install -r requirements.txt`. Run `python -m unittest discover -s tests` in the project root. Tests use disposable databases.
4. Reload the Web app with the original secrets and database path. Startup upgrades SQLite to schema version 3 in a transaction. It preserves the administrator, customer hashes, revocations, daily limits and current daily counters. Legacy per-minute counts are discarded. Existing encrypted provider keys become named credentials. A previously active model with a saved key is carried forward as the published standard default so prompt-only clients continue working. Other models require successful live tests. New balances start at zero, plans are drafts and wallets are disabled.
5. Follow the verification checklist below before reopening sales. **Rollback** requires stopping workers, retaining a copy of the new database, restoring the previous code and pointing `DATABASE_PATH` at a separate restored copy of the verified pre-upgrade backup. Use the original secrets. Never run old workers against the upgraded database. Reconcile any intervening orders and charges before resuming service.

## First PythonAnywhere deployment

1. Clone [ai-proxy-app](https://github.com/PhyoeKyawThan/ai-proxy-app) into your home directory. Create a virtual environment matching your selected Python version and install `requirements.txt`.
2. Configure both secrets outside the repository in the WSGI environment before importing the application. A Bash console's exports do not automatically reach web workers. Set the same variables and absolute `DATABASE_PATH` in your console. Run `flask --app app:create_app set-admin-password` once.
3. In the Web tab choose manual configuration, the matching interpreter and virtual environment. For example, create a private file `/home/domak/gateway-secrets.json` with mode `600` containing `FLASK_SECRET_KEY`, `ENCRYPTION_KEY` and `DATABASE_PATH` as JSON strings. Use this WSGI file, adjusting the paths for your username.

```python
import json
import os
import sys

sys.path.insert(0, "/home/domak/ai-proxy-app")
with open("/home/domak/gateway-secrets.json", encoding="utf-8") as config:
    values = json.load(config)
for name in ("FLASK_SECRET_KEY", "ENCRYPTION_KEY", "DATABASE_PATH"):
    os.environ[name] = values[name]
from wsgi import application
```

4. Enable HTTPS, leave secure cookies enabled and point any `/static/` mapping at the project's `static/` directory. Keep secrets, backups and databases outside public mappings. Reload and configure models and wallets. See [PythonAnywhere's Flask guide](https://help.pythonanywhere.com/pages/Flask/).

### Deployment verification

- Sign in at `/login`. Verify the migrated customers, daily usage, default model and named keys. Run **Test model** for OpenAI, Gemini, Claude and each custom service you intend to offer **from this deployment**. Live tests use your upstream quota. [Free PythonAnywhere accounts restrict outbound connections](https://help.pythonanywhere.com/pages/403ForbiddenError/). Custom hosts using pinned direct TLS require hosting that permits direct outbound connections. Keep unreachable routes unpublished.
- On 404 from a provider, check the upstream ID and account access. On 401 or 403, check credentials, permissions and hosting restrictions. On 429, check provider quota. The app logs the provider and HTTP status without the credential or prompt.
- Issue a test customer key. In a private browser, check `/portal`, switch models and compare a free call against `GET /api/v1/usage`. Verify an existing client can still send only a prompt. Check that unknown models fail without charging.
- On a staging copy, test both wallet methods, masked references, rejection and one approval. Verify exactly one credit increase, a premium debit and a failed paid request returning the held credits. Never approve an unverified production payment. Confirm pricing, QR images, wallet numbers and instructions before publishing.
- Run `python -m unittest discover -s tests -v` for offline checks. Provider traffic is mocked. Automated checks do not verify that a live model or merchant account is accessible.
