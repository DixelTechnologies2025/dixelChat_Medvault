"""Verify the short-lived sign-in token minted by the chat server (stdlib only)."""
import base64, hashlib, hmac, json, time

_seen = {}  # nonce -> exp, so a token can be used only once (per worker)


def _unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def verify(token, secret):
    """Return {'email','name'} for a valid, unexpired, unused token, else None."""
    try:
        payload, sig = token.split(".", 1)
        good = base64.urlsafe_b64encode(
            hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
        if not hmac.compare_digest(sig, good):
            return None
        data = json.loads(_unb64(payload))
        now = time.time()
        for k in [k for k, v in _seen.items() if v < now]:
            _seen.pop(k, None)
        if data["exp"] < now or data["n"] in _seen:
            return None
        _seen[data["n"]] = data["exp"]
        email = str(data["email"]).strip().lower()
        return {"email": email, "name": str(data.get("name") or email)} if email else None
    except Exception:
        return None
