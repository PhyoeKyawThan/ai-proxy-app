# AI Provider Gateway

Serve text generation from your own OpenAI or Gemini account using Flask and SQLite. An administrator selects one shared provider and model and issues a gateway key for each customer application. Customers can run prompts from their browser or their server. The same daily quota covers both.

| Path | Purpose |
| --- | --- |
| `/` and `/portal` | Customer sign-in, playground and daily usage |
| `/docs` | Public API reference and copyable examples |
| `/login` and `/dashboard` | Administrator sign-in, provider configuration and access management |
| `POST /api/v1/generate` | Send a text prompt with a bearer key |
| `GET /api/v1/usage` | Read the current key’s quota and active model |

## Local setup

Use Python 3.10 or newer. Create a virtual environment and install dependencies:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Create two secrets and store their output securely. Do not commit them:

```bash
python -c 'import secrets; print(secrets.token_urlsafe(48))'
python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

Set `FLASK_SECRET_KEY` to the first value and `ENCRYPTION_KEY` to the second. Keep `ENCRYPTION_KEY` unchanged: losing it makes saved provider keys unreadable. `DATABASE_PATH` optionally sets an absolute SQLite path; by default the database is under `instance/`. For local HTTP testing only, set `COOKIE_SECURE=0`. Production should use HTTPS with the default secure cookie setting.

```bash
export FLASK_SECRET_KEY='your-random-session-secret'
export ENCRYPTION_KEY='your-generated-fernet-key'
export COOKIE_SECURE=0
flask --app app:create_app set-admin-password
flask --app app:create_app run
```

Back up the SQLite database and encryption key separately. Use the same `set-admin-password` command to reset the administrator password.

## Serving customers

1. Open `/login`, save a provider key and select a model available to that account. Save the route, then use **Test saved route** to send one small live request. It can incur provider charges. It does not use a customer's quota.
2. Under **Register a customer**, enter the customer's application name and daily limit. Send the one-time key privately with your `/portal` URL. Anyone holding that key can generate text and see that application's usage.
3. The customer signs in at `/portal` with the gateway key. A signed browser session lasts up to eight hours. The playground runs single prompts and displays the result. Refresh the dashboard to see requests made by other software. Use **Sign out** on shared computers.
4. The admin dashboard shows usage by customer. **Replace** issues a new key for the same application and preserves the counter and daily limit. **Revoke** disables the application. Both invalidate the previous key and associated browser sessions on their next request.

The gateway sends prompts to the configured provider and stores usage counters without saving the prompt or generated text. Provider data handling and charges depend on your account. The service uses administrator-issued access and does not collect customer payments.

## Developer API

Store the customer key in the calling server’s `GATEWAY_KEY` environment variable. Keep it out of client-side code, URLs and source control. Use HTTPS for your deployment. The public guide at `/docs` includes examples for the current host.

```bash
curl -X POST "https://YOUR_USERNAME.pythonanywhere.com/api/v1/generate" \
  -H "Authorization: Bearer $GATEWAY_KEY" \
  -H "Content-Type: application/json" \
  -d '{"prompt":"Write a short greeting"}'
```

Send a non-empty prompt of at most 16,000 characters within a 64 KiB JSON request body. The response is a single JSON object.

```json
{"output":"Hello!","provider":"openai","model":"gpt-4o-mini"}
```

### Checking usage

```bash
curl "https://YOUR_USERNAME.pythonanywhere.com/api/v1/usage" \
  -H "Authorization: Bearer $GATEWAY_KEY"
```

```json
{
  "name": "Support assistant",
  "provider": "openai",
  "model": "gpt-4o-mini",
  "configured": true,
  "daily_limit": 20,
  "used": 3,
  "remaining": 17,
  "resets_at": "2026-12-21T00:00:00Z"
}
```

The `configured` field indicates that a provider key is saved. Each customer gets 1–10,000 requests per day, default 20. Usage resets at midnight UTC. Attempts sent to the provider count even if the provider fails. Usage checks, invalid prompts, missing or unreadable provider credentials and requests blocked by the daily limit do not consume requests.

Errors use `{"error":{"code":"...","message":"..."}}`. The API returns `400 invalid_request`, `401 unauthorized`, `413 payload_too_large`, `429 rate_limit_exceeded`, `502 provider_error`, `503 provider_unavailable` or `504 provider_timeout`. On HTTP 429, wait the number of seconds given by the `Retry-After` header.

### Python client

```python
import os
import requests

response = requests.post(
    "https://YOUR_USERNAME.pythonanywhere.com/api/v1/generate",
    headers={"Authorization": "Bearer " + os.environ["GATEWAY_KEY"]},
    json={"prompt": "Write a short greeting"},
    timeout=40,
)
response.raise_for_status()
print(response.json()["output"])
```

## PythonAnywhere deployment

### Updating an existing installation

Back up the database. In the project's Bash console run `git pull --ff-only origin main`, then reload the Web app. Keep the same encryption key, session secret and database path. Existing keys, limits and counters from the daily quota version continue to work. If you configured a static mapping, make sure `/static/` points to this project's `static/` directory. Enable HTTPS before distributing customer keys.

Sign in at `/login` and use **Test saved route**. Create a test key and use a private browser window to verify `/portal`, submit one prompt, then check `/api/v1/usage` using that key. Check the reported model and count before inviting customers.

### First deployment

1. Upload this project to your PythonAnywhere home directory. Create a virtual environment for the Python version selected in the Web tab and run `pip install -r requirements.txt` in it.
2. Set `FLASK_SECRET_KEY` and `ENCRYPTION_KEY` as environment variables for the web app. In a Bash console with those variables set, run `flask --app app:create_app set-admin-password`. Use the same `DATABASE_PATH` for the console and web app if you override it. Keep the database in a writable, persistent directory.
3. Create a **Manual configuration** web app in the Web tab, select the same Python version and virtual environment, and edit its WSGI file to add your project directory to `sys.path` and import `application` from `wsgi.py`:

   ```python
   import sys
   sys.path.insert(0, '/home/YOUR_USERNAME/ai-proxy-app')
   from wsgi import application
   ```

4. Reload the web app. Log in at `/login`, save provider keys, select a model, and register a client. Test `/api/v1/generate` using the issued key. Keep `COOKIE_SECURE` unset or `1` on HTTPS.

PythonAnywhere [documents Flask WSGI setup](https://help.pythonanywhere.com/pages/Flask/). Its [free accounts restrict outbound internet access](https://help.pythonanywhere.com/pages/403ForbiddenError); verify calls to both provider endpoints on your own account. Live provider calls require valid provider keys and available account quota.

### Troubleshooting provider failures

If `/api/v1/generate` returns `502 provider_error`, check the PythonAnywhere web app error log for `Provider HTTP error: provider=... status=...`. A provider HTTP status can point to an invalid key, unavailable model, quota, or outbound access issue. The app logs the provider name and status, not the API key or prompt. If the endpoint returns `504 provider_timeout`, check that the selected provider's endpoint is reachable from your PythonAnywhere account and that its key and model are configured. Reload the web app after pulling code updates.

For a Gemini HTTP 404, check the **Active provider** section of the dashboard. Set provider to Gemini and enter a Gemini model ID available to your API key, such as `gemini-3.5-flash-lite`, then save. A model selected for OpenAI will not work with Gemini. Existing saved settings are not overwritten by code updates.

## Tests

```bash
python -m unittest discover -s tests -v
```
