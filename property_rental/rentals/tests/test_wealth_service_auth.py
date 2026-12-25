"""Exercise the real download route, JWT validation and ownership queries."""
import time
from datetime import date

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from rentals.models import OIDCIdentity, Property_capital_structure
from rentals.tests.factories import PropertyFactory, UserFactory

pytestmark = pytest.mark.django_db

URL = "/api/v1/wealth-export/v1.3/"
ISSUER = "https://auth.example/application/o/wealth-rent/"
OWNER_ISSUER = "https://auth.example/application/o/rent/"
AUDIENCE = "rent-export"
SERVICE = "wealth-machine"


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def token(settings, monkeypatch, signing_key):
    settings.WEALTH_EXPORT_ISSUER = ISSUER
    settings.WEALTH_EXPORT_AUDIENCE = AUDIENCE
    settings.WEALTH_EXPORT_CLIENT_ID = "wealth-client"
    settings.WEALTH_EXPORT_SERVICE_SUBJECT = SERVICE
    settings.WEALTH_EXPORT_ALLOWED_SUBJECTS = frozenset({"owner"})
    settings.OIDC_ISSUER = OWNER_ISSUER

    def jwks(client):
        assert client.uri == ISSUER + "jwks/"
        key = RSAAlgorithm.to_jwk(signing_key.public_key(), as_dict=True)
        return {"keys": [{**key, "kid": "test-key", "alg": "RS256", "use": "sig"}]}

    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", jwks)

    def issue(key=signing_key, **overrides):
        now = int(time.time())
        claims = {
            "iss": ISSUER, "aud": AUDIENCE, "sub": SERVICE, "azp": "wealth-client",
            "iat": now, "exp": now + 300, "scope": "openid", **overrides,
        }
        encoded = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test-key"})
        return {"HTTP_AUTHORIZATION": f"Bearer {encoded}", "HTTP_X_SUBJECT_ID": "owner"}

    return issue


def owner(subject, issuer=OWNER_ISSUER):
    user = UserFactory()
    OIDCIdentity.objects.create(user=user, subject=subject, issuer=issuer)
    prop = PropertyFactory(owned_by=user.landlord, name=f"Flat {user.pk}")
    Property_capital_structure.objects.create(
        property=prop, capital_structure_date=date(2024, 1, 1),
        capital_structure_value=100, capital_structure_debt=0,
    )
    return user, prop


@pytest.mark.parametrize("version", ["v1.3", "v1.4"])
def test_machine_download_uses_rent_issuer_and_requested_owner_only(client, token, settings, version):
    settings.LOCAL_PASSWORD_AUTH_ENABLED = False
    settings.OIDC_CALLBACK_URL = "http://testserver/oidc/callback/"
    settings.OIDC_RP_CLIENT_ID = "rent-browser"
    settings.OIDC_OP_AUTHORIZATION_ENDPOINT = OWNER_ISSUER + "authorize/"
    settings.ROOT_URLCONF = "property_rental.production_urls"
    settings.MIDDLEWARE = [*settings.MIDDLEWARE, "rentals.middleware.HealthCheckSessionRefresh"]
    _, prop = owner("owner")
    owner("other")
    owner("owner", issuer=ISSUER)
    headers = token()
    url = f"/api/v1/wealth-export/{version}/"
    response = client.get(url, **headers)
    assert response.status_code == 200
    assert response["Cache-Control"] == "private, no-store"
    assert "attachment" in response["Content-Disposition"]
    data = response.json()
    assert data["subject_id"] == "owner" and data["version"] == version
    assert [row["id"] for row in data["properties"]] == [str(prop.pk)]
    assert ("sale_date" in data["properties"][0]) == (version == "v1.4")
    assert client.get(url, **{**headers, "HTTP_X_SUBJECT_ID": "other"}).status_code == 403
    assert "sessionid" not in response.cookies
    assert client.get("/api/v1/properties/", **headers).status_code in (401, 403)
    assert client.get(URL.replace("v1.3", "v1.2"), **headers).status_code == 403


@pytest.mark.parametrize("changes", [
    {"aud": "rent-browser"}, {"aud": ["another-service"]}, {"iss": OWNER_ISSUER},
    {"azp": "other-client"}, {"exp": 1}, {"exp": None}, {"scope": None},
])
def test_bad_machine_token_never_falls_back_to_browser(client, token, changes):
    user, _ = owner("owner")
    client.force_login(user)
    response = client.get(URL, **token(**changes))
    assert response.status_code == 401
    assert response["WWW-Authenticate"] == "Bearer"
    assert b"Flat" not in response.content


def test_signature_and_configuration_are_required(client, token, settings):
    owner("owner")
    wrong_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert client.get(URL, **token(key=wrong_key)).status_code == 401
    assert client.get(URL, HTTP_AUTHORIZATION="Bearer invalid").status_code == 401
    settings.WEALTH_EXPORT_SERVICE_SUBJECT = ""
    assert client.get(URL, **token()).status_code == 401


def test_service_and_subject_grants_are_both_required(client, token, settings):
    user, _ = owner("owner")
    owner("other")
    assert client.get(URL, **token(sub="other-machine")).status_code == 403
    headers = token()
    denied = client.get(URL, **{**headers, "HTTP_X_SUBJECT_ID": "other"})
    assert denied.status_code == 403
    for subject in ("missing", "owner,other", ""):
        result = client.get(URL, **{**headers, "HTTP_X_SUBJECT_ID": subject})
        assert result.status_code == 403 and result.content == denied.content
    assert client.get(URL, HTTP_AUTHORIZATION=headers["HTTP_AUTHORIZATION"]).status_code == 403
    settings.WEALTH_EXPORT_ALLOWED_SUBJECTS = frozenset({"owner", "unlinked"})
    owner("unlinked", issuer=ISSUER)
    assert client.get(URL, **{**headers, "HTTP_X_SUBJECT_ID": "unlinked"}).status_code == 403
    settings.WEALTH_EXPORT_ALLOWED_SUBJECTS = frozenset()
    assert client.get(URL, **headers).status_code == 403
    settings.WEALTH_EXPORT_ALLOWED_SUBJECTS = frozenset({"owner"})
    user.is_active = False
    user.save()
    assert client.get(URL, **headers).status_code == 403


def test_subject_header_cannot_delegate_a_browser_session(client, token):
    owner("owner")
    other, _ = owner("other")
    assert client.get(URL, HTTP_X_SUBJECT_ID="owner").status_code == 401
    client.force_login(other)
    assert client.get(URL, HTTP_X_SUBJECT_ID="owner").status_code == 403
    assert client.get(URL).json()["subject_id"] == "other"
    assert client.get(URL, **token()).json()["subject_id"] == "owner"
    assert client.get(URL).json()["subject_id"] == "other"

def test_identity_reassigned_before_snapshot_cannot_redirect_download(client, token, monkeypatch):
    from rentals.api import wealth

    user, _ = owner("owner")
    replacement = UserFactory()
    build = wealth.build_wealth_export

    def reassign_then_export(**kwargs):
        OIDCIdentity.objects.filter(user=user).update(user=replacement)
        return build(**kwargs)

    monkeypatch.setattr(wealth, "build_wealth_export", reassign_then_export)
    assert client.get(URL, **token()).status_code == 403
