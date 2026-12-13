"""Verify the Access assertion at the CRM origin. Only remote access needs PyJWT."""
import re
from functools import lru_cache


LEEWAY = 60  # seconds of clock difference tolerated (a Mac whose clock is a few seconds fast would otherwise fail "iat" / "nbf")


@lru_cache(maxsize=2)
def _keys(issuer):
    from jwt import PyJWKClient
    return PyJWKClient(issuer + "/cdn-cgi/access/certs", timeout=5)


def authorized(assertion, team, audience, email):
    if not assertion or not audience or not email or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", team):
        return False
    issuer = f"https://{team}.cloudflareaccess.com"
    try:
        import jwt
    except ImportError:
        return False
    try:
        public_key = _keys(issuer).get_signing_key_from_jwt(assertion).key
        claims = jwt.decode(assertion, public_key, algorithms=["RS256"], issuer=issuer, audience=audience,
                            leeway=LEEWAY, options={"require": ["exp", "iss", "aud", "email"]})
    except (jwt.PyJWTError, ValueError, TypeError):
        return False
    identity = claims.get("email")
    return isinstance(identity, str) and identity.casefold() == email.casefold()
