# Integration API (issued keys + request signing)

> **Programmatic integration only.** Calling write endpoints with a browser cookie session is a WebUI-internal
> path and needs `X-CSRF-Token` since v1.3.3; scripts should use the integration keys below (no cookies, no CSRF).
External programs can: **read EGo's configured components** → **assemble a complete forwarding flow (a source)** → **verify delivery by trace_id**.
Authentication uses *integration keys*: an issued `key_id` + `secret` pair, and every request must carry an HMAC-SHA256 signature.

## 1. Issue a key

Settings → Integration API Keys → name + scopes → Issue.
**The secret is shown once.** If it leaks, use Rotate (key_id stays, secret changes).

## 2. Scopes

| scope | Grants | Endpoint |
|---|---|---|
| `read:components` | Component catalogue (parser / template / channel ids & types) | `GET /api/config` |
| `read:health` | Health check | `GET /api/health` |
| `read:delivery` | Delivery result by trace_id (sanitized) | `GET /api/delivery/<trace_id>` |
| `source:create` | Create a full forwarding flow | `POST /api/sources/full` |
| `source:update` | Update a source | `PUT /api/sources/<id>` |
| `source:delete` | Delete a source | `DELETE /api/sources/<id>` |
| `template:create` | Create a template | `POST /api/templates` |
| `template:update` | Update a template | `PUT /api/templates/<id>` |

The `read:components` values above are **protocol identifiers** (stored in the database, used in calls — never translated);
the WebUI “Scopes” checkboxes show their localized descriptions, and this table is the authoritative mapping.

**Deliberately not exposed** (WebUI only): parser / channel-plugin uploads (that is remote code execution), channel credentials (tokens / webhooks), backup & restore, system settings, log and message administration. An integration key also cannot log in to obtain a WebUI session.

## 3. Signature scheme

Request headers:

```
X-EGo-Key-Id:    <key_id>
X-EGo-Timestamp: <unix seconds>
X-EGo-Nonce:     <random, single use within the window>
X-EGo-Signature: <hex(hmac_sha256(secret, StringToSign))>
```

`StringToSign` joins 6 lines with `\n` (**no trailing newline**):

```
key_id
timestamp
nonce
METHOD            (uppercase, e.g. POST)
/path?query       (query string included when present)
sha256_hex(body)  (for no body use the empty-string digest: e3b0c442…)
```

Clock window ±120s; each nonce may be used once (replay protection).

## 4. Example: read components (GET, no body)

```bash
EGO=http://192.168.2.2:50001
KEY_ID=xxxxxxxxxxxxxxxx; SECRET=xxxxxxxx

TS=$(date +%s); NONCE=$(openssl rand -hex 12); P=/api/config
BODYHASH=$(printf '' | sha256sum | cut -d" " -f1)
SIG=$(printf "%s\n%s\n%s\n%s\n%s\n%s" "$KEY_ID" "$TS" "$NONCE" "GET" "$P" "$BODYHASH" \
      | openssl dgst -sha256 -hmac "$SECRET" -hex | sed "s/^.*= //")

curl -s "$EGO$P" -H "X-EGo-Key-Id: $KEY_ID" -H "X-EGo-Timestamp: $TS" \
          -H "X-EGo-Nonce: $NONCE" -H "X-EGo-Signature: $SIG"
```

## 5. Example: assemble the forwarding flow (POST)

```bash
BODY='{"name":"NAS alerts","slug":"nas-alert","parser_id":3,
       "bindings":[{"channel_id":1,"template_id":1,"priority":10}]}'
TS=$(date +%s); NONCE=$(openssl rand -hex 12); P=/api/sources/full
BODYHASH=$(printf "%s" "$BODY" | sha256sum | cut -d" " -f1)
SIG=$(printf "%s\n%s\n%s\n%s\n%s\n%s" "$KEY_ID" "$TS" "$NONCE" "POST" "$P" "$BODYHASH" \
      | openssl dgst -sha256 -hmac "$SECRET" -hex | sed "s/^.*= //")

curl -s -X POST "$EGO$P" -H "Content-Type: application/json" \
          -H "X-EGo-Key-Id: $KEY_ID" -H "X-EGo-Timestamp: $TS" \
          -H "X-EGo-Nonce: $NONCE" -H "X-EGo-Signature: $SIG" -d "$BODY"
```

Returns `201 {"status":"ok","id":42,"slug":"nas-alert","parser_id":3,"bindings":[…]}`.
One request creates the source **and** its bindings (channels / parsers / templates are referenced by the ids from `GET /api/config`).
If the listener cannot be created, the whole write is **rolled back** — no half-built flow is left behind.

## 6. Example: verify delivery

```bash
curl -s "$EGO/api/delivery/<trace_id>" -H "X-EGo-Key-Id: …" -H "X-EGo-Timestamp: …" \
          -H "X-EGo-Nonce: …" -H "X-EGo-Signature: …"
```

Returns `status`, per-channel results (`ch_name/ch_type/channel_id/ok/error/deferred/defer_seconds`),
queued work and dead-letter records. It never includes the original webhook payload (`raw_body`/`msg_json`) or channel credentials.

## 7. Python client (no dependencies)

```python
import hashlib, hmac, json, time, urllib.request, urllib.error, secrets

class EGoClient:
    def __init__(self, base, key_id, secret):
        self.base, self.key_id, self.secret = base.rstrip("/"), key_id, secret

    def _sign(self, method, target, body):
        ts, nonce = str(int(time.time())), secrets.token_hex(12)
        msg = "\n".join([self.key_id, ts, nonce, method, target,
                       hashlib.sha256(body).hexdigest()])
        sig = hmac.new(self.secret.encode(), msg.encode(), hashlib.sha256).hexdigest()
        return {"X-EGo-Key-Id": self.key_id, "X-EGo-Timestamp": ts,
                "X-EGo-Nonce": nonce, "X-EGo-Signature": sig}

    def call(self, method, path, payload=None):
        raw = b"" if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(self.base + path, data=raw or None, method=method)
        req.add_header("Content-Type", "application/json")
        for k, v in self._sign(method, path, raw).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            body = json.loads(e.read() or b"{}")
            if body.get("error_code") == "missing_scope":
                print("missing scope:", body.get("required_scope"))
            return e.code, body

c = EGoClient("http://192.168.2.2:50001", "KEY_ID", "SECRET")
status, cfg = c.call("GET", "/api/config")
pid = next(p["id"] for p in cfg["parsers"] if p["name"] == "Emby Webhook")
cid, tid = cfg["channels"][0]["id"], cfg["templates"][0]["id"]
status, res = c.call("POST", "/api/sources/full", {
    "name": "NAS alerts", "slug": "nas-alert", "parser_id": pid,
    "bindings": [{"channel_id": cid, "template_id": tid}]})
```

## 8. Error semantics

**`error` is human-facing text and follows the caller's language preference** (session / `Cookie: lang=en`; defaults to Chinese when no preference is set). Observed for the same 401:

```
no cookie         -> {"error":"未授权","error_code":"unauthorized"}
Cookie: lang=en   -> {"error":"Unauthorized","error_code":"unauthorized"}
```

So branch on `status` + `error_code`; never match on the `error` text.

| Case | Status | `error_code` | Extra fields |
|---|---|---|---|
| Missing headers / bad signature / outside window / replayed nonce / key disabled or expired | 401 | `unauthorized` | the concrete reason is logged server-side only |
| Endpoint not exposed to integration keys (plugin uploads, channel credentials, backup…) | 403 | `endpoint_not_exposed` | — |
| Key is missing the required permission | 403 | `missing_scope` | `required_scope` (e.g. `source:create`) |
| slug / name conflict | 409 | — | `error`: `slug already exists` |
