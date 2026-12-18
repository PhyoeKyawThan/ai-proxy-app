# AI Provider Gateway

A Flask app for one administrator to manage OpenAI and Gemini keys and issue API keys to external software. External clients send text prompts to one JSON endpoint. The administrator chooses the active provider and model.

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

Open `/login`. Add a provider key, select its provider and model, and register a client. The newly issued client key is displayed once. Back up the SQLite database and encryption key separately. A password reset can be done with the same `set-admin-password` command.

## Client registration and API

The administrator registers each external application by name in `/dashboard`, then privately supplies its generated API key to the application owner. The key is a bearer credential and must be stored server-side. The administrator can revoke a client in the dashboard; a replacement requires a new registration. Public API documentation is also available at `/docs`.

```bash
curl -X POST 'https://YOUR_USERNAME.pythonanywhere.com/api/v1/generate' \
  -H 'Authorization: Bearer YOUR_CLIENT_KEY' \
  -H 'Content-Type: application/json' \
  -d '{"prompt":"Write a short greeting"}'
```

The request body is `{"prompt":"..."}`. The prompt must contain non-whitespace text and be at most 16,000 characters. A successful request returns HTTP 200:

```json
{"output":"Hello!","provider":"openai","model":"gpt-4o-mini"}
```

Errors return `{"error":{"code":"...","message":"..."}}`: `400 invalid_request`, `401 unauthorized`, `413 payload_too_large`, `429 rate_limit_exceeded`, `502 provider_error`, `503 provider_unavailable`, or `504 provider_timeout`. The selected provider and model are controlled by the administrator. Requests are non-streaming.

The administrator can set each client's limit when registering it and change it later in the dashboard. The default for new clients is 20 requests per day; allowed values are 1–10,000. Limits reset at midnight UTC. Existing clients keep their saved numeric limit, now interpreted per day; adjust them in the dashboard after deploying. Valid prompt requests count even if the provider fails. A `429 rate_limit_exceeded` response includes a `Retry-After` header containing seconds until the next UTC day.

Python client example:

```python
import requests

response = requests.post(
    "https://YOUR_USERNAME.pythonanywhere.com/api/v1/generate",
    headers={"Authorization": "Bearer YOUR_CLIENT_KEY"},
    json={"prompt": "Write a short greeting"},
    timeout=40,
)
response.raise_for_status()
print(response.json()["output"])
```

## PythonAnywhere deployment

1. Upload this project to your PythonAnywhere home directory. Create a virtual environment for the Python version selected in the Web tab and run `pip install -r requirements.txt` in it.
2. Set `FLASK_SECRET_KEY` and `ENCRYPTION_KEY` as environment variables for the web app. In a Bash console with those variables set, run `flask --app app:create_app set-admin-password`. Use the same `DATABASE_PATH` for the console and web app if you override it. Keep the database in a writable, persistent directory.
3. Create a **Manual configuration** web app in the Web tab, select the same Python version and virtual environment, and edit its WSGI file to add your project directory to `sys.path` and import `application` from `wsgi.py`:

   ```python
   import sys
   sys.path.insert(0, '/home/YOUR_USERNAME/ai-provider')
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
