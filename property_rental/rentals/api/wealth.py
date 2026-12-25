"""Owner downloads and explicitly delegated Wealth snapshots."""
from dataclasses import dataclass
from urllib.parse import urlsplit

import jwt
from django.conf import settings
from django.http import JsonResponse
from rest_framework.authentication import BaseAuthentication, SessionAuthentication
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from rentals.models import OIDCIdentity
from rentals.oidc_keys import get_jwk_client
from rentals.services.wealth_export import WealthExportError, WealthIdentityError, build_wealth_export


@dataclass(frozen=True)
class WealthService:
    subject: str
    is_authenticated = True


class WealthBearerAuthentication(BaseAuthentication):
    """Authenticate the caller separately from the owner named by X-Subject-Id."""

    def authenticate_header(self, request):
        return "Bearer"

    def authenticate(self, request):
        header = request.headers.get("Authorization")
        if header is None:
            return None
        parts = header.split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise AuthenticationFailed("Expected a bearer access token.")
        issuer = settings.WEALTH_EXPORT_ISSUER
        audience = settings.WEALTH_EXPORT_AUDIENCE
        client_id = settings.WEALTH_EXPORT_CLIENT_ID
        service = settings.WEALTH_EXPORT_SERVICE_SUBJECT
        if not (issuer and audience and client_id and service and getattr(settings, "OIDC_ISSUER", None)):
            raise AuthenticationFailed("Service access is unavailable.")

        token = parts[1]
        try:
            url = urlsplit(issuer)
            if url.scheme != "https" or not url.hostname or url.query or url.fragment or url.username:
                raise AuthenticationFailed("Service access is unavailable.")
            keys = get_jwk_client(issuer.rstrip("/") + "/jwks/")
            key = keys.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token, key.key, algorithms=["RS256"], issuer=issuer, audience=audience,
                options={"require": ["iss", "aud", "exp", "iat", "sub", "azp", "scope"]},
            )
        except (jwt.PyJWTError, ValueError, TypeError, OverflowError, OSError):
            raise AuthenticationFailed("Invalid bearer access token.") from None
        if not isinstance(claims["scope"], str) or claims["azp"] != client_id:
            raise AuthenticationFailed("Invalid bearer access token.")
        if claims["sub"] != service:
            raise PermissionDenied("Service access denied.")
        return WealthService(service), None


class WealthDownload(APIView):
    authentication_classes = [WealthBearerAuthentication, SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request, version):
        subject = request.headers.get("X-Subject-Id")
        if isinstance(request.user, WealthService):
            if version not in ("v1.3", "v1.4") or not subject or subject not in settings.WEALTH_EXPORT_ALLOWED_SUBJECTS:
                raise PermissionDenied("Service access denied.")
            identity = OIDCIdentity.objects.filter(
                issuer=settings.OIDC_ISSUER, subject=subject, user__is_active=True,
            ).first()
            if identity is None:
                raise PermissionDenied("Service access denied.")
        else:
            if subject is not None:
                raise PermissionDenied("Subject selection requires service authentication.")
            try:
                identity = request.user.oidc_identity
            except OIDCIdentity.DoesNotExist:
                raise PermissionDenied("A linked OIDC identity is required.")
        try:
            data = build_wealth_export(
                subject=identity.subject, issuer=identity.issuer, version=version, owner_id=identity.user_id,
            )
        except WealthIdentityError:
            raise PermissionDenied("Service access denied.") from None
        except WealthExportError as error:
            raise ValidationError(str(error))
        response = JsonResponse(data)
        response["Content-Disposition"] = f'attachment; filename="rent-{version}.json"'
        response["Cache-Control"] = "private, no-store"
        return response
