"""Text generation adapters. Service configuration is admin-only."""

import ipaddress
import json
import re
import socket
import ssl
from urllib.parse import urlsplit

import requests
import urllib3

from storage import db

PRESETS = {
    "openai": ("OpenAI", "https://api.openai.com/v1/chat/completions", "Authorization", "Bearer"),
    "gemini": (
        "Gemini",
        "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        "x-goog-api-key",
        "",
    ),
    "anthropic": ("Claude", "https://api.anthropic.com/v1/messages", "x-api-key", ""),
}
ROUTES = """
    SELECT m.*, c.encrypted_key, c.enabled AS key_enabled, p.enabled AS service_enabled,
           p.id AS provider_id,p.name AS provider,p.kind,p.endpoint,p.header,p.scheme,
           p.timeout,p.template,p.response_path,p.logo_id
    FROM ai_models m JOIN provider_credentials c ON m.credential_id=c.id
    JOIN providers p ON p.id=c.provider_id
"""
VISIBLE = " WHERE m.published=1 AND c.enabled=1 AND p.enabled=1"
MAX_RESPONSE = 2 * 1024 * 1024


def models():
    rows = db().execute(ROUTES + VISIBLE + " ORDER BY m.is_default DESC,m.name")
    return [
        dict(
            id=r["slug"],
            name=r["name"],
            provider=r["provider"],
            category=r["category"],
            revision=r["revision"],
            credit_cost=r["cost"],
            supports_free_requests=r["category"] == "standard",
            default=bool(r["is_default"]),
            description=r["description"],
            max_input_chars=r["input_limit"],
            max_output_tokens=r["output_limit"],
            logo_url=f"/logos/{r['provider_id']}" if r["logo_id"] else None,
        )
        for r in rows
    ]


def check_header(header, scheme):
    if (
        not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,63}", header)
        or header.lower()
        in {
            "host",
            "cookie",
            "content-length",
            "content-type",
            "transfer-encoding",
            "connection",
            "upgrade",
            "te",
            "trailer",
            "expect",
            "accept-encoding",
            "proxy-authorization",
            "forwarded",
            "anthropic-version",
        }
        or header.lower().startswith(("proxy-", "x-forwarded-"))
        or not re.fullmatch(r"[A-Za-z0-9._-]{0,32}", scheme)
    ):
        raise ValueError("Use a valid authentication header and optional scheme.")


def public_address(host):
    try:
        records = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise ValueError("Cannot resolve the provider host.") from exc
    addresses = [ipaddress.ip_address(r[4][0]) for r in records]
    for ip in addresses:
        if (
            not ip.is_global
            or ip.is_multicast
            or ip.is_reserved
            or (
                ip.version == 6
                and (
                    ip.ipv4_mapped
                    or ip.sixtofour
                    or ip.teredo
                    or ip in ipaddress.ip_network("64:ff9b::/96")
                )
            )
        ):
            raise ValueError("Only public Internet endpoints are allowed.")
    if not addresses:
        raise ValueError("Cannot resolve the provider host.")
    return str(addresses[0])


def validate_endpoint(endpoint, kind):
    if not endpoint.isascii() or re.search(r"[\s\\?#\x00-\x1f\x7f]", endpoint):
        raise ValueError("Enter an HTTPS endpoint without query parameters or fragments.")
    url = urlsplit(endpoint)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.port not in (None, 443)
        or not re.fullmatch(r"[A-Za-z0-9.-]+(?::443)?", url.netloc)
        or "." not in url.hostname
        or url.path.startswith("//")
        or ".." in url.path.split("/")
        or any(s in url.path.replace("{model}", "") for s in "{}")
    ):
        raise ValueError("Use a public HTTPS URL on port 443 without embedded credentials.")
    if kind == "gemini" and "{model}" not in url.path:
        raise ValueError("Include {model} in the Gemini path.")
    if endpoint not in [v[1] for v in PRESETS.values()]:
        return public_address(url.hostname)
    return None


def validate_template(template, path):
    if not re.fullmatch(r"[\w-]+(?:\.[\w-]+)*", path):
        raise ValueError("Enter a dot-separated path to the response text.")
    found = set()

    def visit(value):
        if isinstance(value, dict):
            for v in value.values():
                visit(v)
        elif isinstance(value, list):
            for v in value:
                visit(v)
        elif isinstance(value, str):
            if value in ("{prompt}", "{model}", "{max_tokens}"):
                found.add(value)
            elif "{" in value or "}" in value:
                raise ValueError("Placeholders must be whole JSON string values.")

    try:
        data = json.loads(template)
        if not isinstance(data, dict):
            raise ValueError("Use a JSON object for the request.")
        visit(data)
        json.dumps(data, allow_nan=False)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("Invalid JSON request template.") from exc
    if not {"{prompt}", "{max_tokens}"} <= found:
        raise ValueError("Include {prompt} and {max_tokens} values in the JSON body.")


def substitute(value, fields):
    if isinstance(value, list):
        return [substitute(v, fields) for v in value]
    if isinstance(value, dict):
        return {k: substitute(v, fields) for k, v in value.items()}
    return fields.get(value, value) if isinstance(value, str) else value


def post_json(url, headers, payload, timeout, address):
    # Pinned built-in URLs can use the hosting platform's HTTPS proxy.
    if address is None:
        with requests.post(
            url, headers=headers, json=payload, timeout=timeout, allow_redirects=False, stream=True
        ) as response:
            if not 200 <= response.status_code < 300:
                raise requests.HTTPError(response=response)
            data = bytearray()
            for block in response.iter_content(16384):
                data.extend(block)
                if len(data) > MAX_RESPONSE:
                    raise ValueError("Oversize response")
            return json.loads(data)

    # Connect to the validated address, while keeping TLS/SNI and Host tied
    # to the service name. No second DNS lookup and no redirects or retries.
    parts = urlsplit(url)
    pool = urllib3.HTTPSConnectionPool(
        address,
        port=443,
        server_hostname=parts.hostname,
        assert_hostname=parts.hostname,
        cert_reqs=ssl.CERT_REQUIRED,
        timeout=urllib3.Timeout(total=timeout),
        retries=False,
    )
    try:
        headers.update(
            {"Host": parts.hostname, "Content-Type": "application/json", "Accept-Encoding": "identity"}
        )
        with pool.urlopen(
            "POST",
            parts.path or "/",
            headers=headers,
            body=json.dumps(payload).encode(),
            redirect=False,
            retries=False,
            preload_content=False,
        ) as response:
            if not 200 <= response.status < 300:
                error = requests.Response()
                error.status_code = response.status
                raise requests.HTTPError(response=error)
            data = response.read(MAX_RESPONSE + 1, decode_content=False)
            if len(data) > MAX_RESPONSE:
                raise ValueError("Oversize response")
            return json.loads(data)
    except urllib3.exceptions.TimeoutError as exc:
        raise requests.Timeout() from exc
    except urllib3.exceptions.HTTPError as exc:
        raise requests.ConnectionError() from exc
    finally:
        pool.close()


def call_provider(route, key, prompt):
    kind, model, limit = route["kind"], route["upstream"], route["output_limit"]
    if kind == "gemini":
        model = model.removeprefix("models/")
    validate_model(model, kind, route["endpoint"])
    check_header(route["header"], route["scheme"])
    address = validate_endpoint(route["endpoint"], kind)
    url = route["endpoint"].replace("{model}", model)
    headers = {route["header"]: (route["scheme"] + " " + key).strip()}
    messages = [{"role": "user", "content": prompt}]
    if kind == "gemini":
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"maxOutputTokens": limit},
        }
    elif kind == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
        payload = {"model": model, "messages": messages, "max_tokens": limit}
    elif kind == "openai":
        field = "max_completion_tokens" if urlsplit(url).hostname == "api.openai.com" else "max_tokens"
        payload = {"model": model, "messages": messages, field: limit}
    else:
        payload = substitute(
            json.loads(route["template"]), {"{model}": model, "{max_tokens}": limit, "{prompt}": prompt}
        )
    data = post_json(url, headers, payload, route["timeout"], address)
    if kind == "openai":
        text = data["choices"][0]["message"]["content"]
    elif kind == "gemini":
        text = "".join(
            p.get("text", "") for p in data["candidates"][0]["content"]["parts"] if not p.get("thought")
        )
    elif kind == "anthropic":
        text = "".join(p["text"] for p in data["content"] if p["type"] == "text")
    else:
        text = data
        for part in route["response_path"].split("."):
            text = text[int(part)] if isinstance(text, list) else text[part]
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Provider did not return text")
    # A misconfigured custom service might return a credential in its payload.
    if len(key) >= 8 and key in text:
        raise ValueError("Credential present in service output")
    text.encode("utf-8")
    return text


def validate_model(model, kind, endpoint):
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}", model)
        or ".." in model
        or (("/" in model or ":" in model) and (kind == "gemini" or "{model}" in endpoint))
    ):
        raise ValueError("Invalid upstream model ID. Use a bare model ID for path-based APIs.")
