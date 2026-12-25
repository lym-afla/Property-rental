"""Cached signing-key lookup for trusted Authentik providers."""

from functools import lru_cache

import jwt


JWKS_USER_AGENT = "LifeOS-Rent-OIDC/1.0"


@lru_cache(maxsize=8)
def get_jwk_client(endpoint: str) -> jwt.PyJWKClient:
    return jwt.PyJWKClient(
        endpoint,
        lifespan=300,
        timeout=5,
        headers={"User-Agent": JWKS_USER_AGENT},
    )
