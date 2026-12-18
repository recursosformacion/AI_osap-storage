from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable

import httpx
import jwt
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

logger = logging.getLogger(__name__)

# Scopes de servicio definidos en service-auth-v1 / osap-auth.
SCOPE_READ = "storage:read"
SCOPE_WRITE = "storage:write"
SCOPE_ADMIN = "storage:admin"

# Rutas exentas de autenticación (salud y métricas). Los shells de gestión (`/admin`,
# `/admin/maestros`, `/admin/obras`) NO se eximen: exigen un service token con
# `storage:admin`, que la pantalla recibe mediante POST y cookie HttpOnly.
EXEMPT_PATHS = {"/api/v1/health", "/metrics", "/api/v1/public/statistics", "/statistics"}

# Assets estáticos del admin (JS/CSS): no contienen datos, no requieren token.
_ADMIN_ASSET_PREFIX = "/admin/assets/"
_ADMIN_SHELL_PREFIX = "/admin"
_ADMIN_SESSION_PATH = "/admin/session"
_ADMIN_LOGOUT_PATH = "/admin/logout"
_ADMIN_SESSION_COOKIE = "osap_storage_admin"


def is_exempt_path(path: str) -> bool:
    """True si la ruta no exige service token.

    Exención por **ruta exacta**: la superficie pública de catálogo
    (`/api/v1/public/statistics`, `/statistics`) queda abierta, mientras que el endpoint
    interno `/api/v1/statistics` y el resto del host siguen protegidos (protect-all).
    """
    return path in EXEMPT_PATHS or path.startswith(_ADMIN_ASSET_PREFIX)


class ServiceTokenValidator:
    """Valida JWT de servicio emitidos por osap-auth.

    Reglas (service-auth-v1):
    - firma verificada (RS256) contra el JWKS de osap-auth (o clave pública configurada);
    - `iss` == issuer configurado;
    - `aud` == audience configurada;
    - `token_use` == "service" (rechaza tokens de usuario);
    - `exp` válido (con tolerancia de clock skew);
    - `scope` debe contener el scope requerido.
    """

    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        jwks_url: str = "",
        public_key: str = "",
        kid: str = "",
        clock_skew_seconds: int = 60,
    ) -> None:
        self._issuer = issuer
        self._audience = audience
        self._jwks_url = jwks_url
        self._public_key = public_key
        self._kid = kid
        self._clock_skew = clock_skew_seconds
        self._jwks_cache: dict[str, object] | None = None
        self._jwks_fetched_at = 0.0
        self._lock = asyncio.Lock()

    async def _get_verification_key(self, kid: str | None) -> object | None:
        if self._public_key:
            return self._public_key
        if not self._jwks_url:
            return None
        jwks = await self._load_jwks()
        if not jwks:
            return None
        keys = jwks.get("keys", [])
        if kid:
            for key in keys:
                if key.get("kid") == kid:
                    return jwt.algorithms.RSAAlgorithm.from_jwk(key)
            # A supplied but unknown kid must never silently fall back to another key.
            return None
        # Without a kid, accept only an unambiguous single-key JWKS.
        if len(keys) == 1:
            return jwt.algorithms.RSAAlgorithm.from_jwk(keys[0])
        return None

    async def _load_jwks(self) -> dict | None:
        now = time.monotonic()
        if self._jwks_cache is not None and now - self._jwks_fetched_at < 3600:
            return self._jwks_cache
        async with self._lock:
            if self._jwks_cache is not None and now - self._jwks_fetched_at < 3600:
                return self._jwks_cache
            try:
                # User-Agent de navegador: el WAF de Cloudflare bloquea (403) los
                # User-Agents de librerías (python-httpx) en auth.openmusicrepository.com.
                # Sin él, el JWKS no se obtiene y toda autenticación de servicio falla.
                headers = {
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                    )
                }
                async with httpx.AsyncClient(timeout=15) as client:
                    resp = await client.get(self._jwks_url, headers=headers)
                    resp.raise_for_status()
                    self._jwks_cache = resp.json()
                    self._jwks_fetched_at = time.monotonic()
                    return self._jwks_cache
            except Exception:
                logger.warning("no se pudo obtener el JWKS de %s", self._jwks_url)
                return None

    async def validate(self, token: str, required_scope: str) -> dict:
        """Valida el token y devuelve sus claims si cumple el scope requerido.

        Lanza `ServiceAuthError` si el token no es un service token válido o no tiene scope.
        """
        try:
            header = jwt.get_unverified_header(token)
        except jwt.InvalidTokenError as exc:
            raise ServiceAuthError(401, "token inválido") from exc
        # El `kid` vive en la cabecera JWT, no en el payload: seleccionar por él es lo que
        # permite publicar varias claves (rotación con solape).
        kid = header.get("kid") or self._kid
        try:
            key = await self._get_verification_key(kid)
        except Exception as exc:  # noqa: BLE001
            logger.warning("clave de verificación no disponible: %s", exc)
            key = None
        if key is None:
            raise ServiceAuthError(503, "verification key unavailable")

        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                issuer=self._issuer,
                audience=self._audience,
                options={"require": ["exp", "iss", "aud"]},
                leeway=self._clock_skew,
            )
        except jwt.ExpiredSignatureError as exc:
            raise ServiceAuthError(401, "token expirado") from exc
        except jwt.InvalidTokenError as exc:
            raise ServiceAuthError(401, "token inválido") from exc

        if claims.get("token_use") != "service":
            raise ServiceAuthError(403, "se requiere un service token")

        scopes = (claims.get("scope") or "").split()
        if required_scope not in scopes:
            raise ServiceAuthError(403, f"falta el scope {required_scope}")
        return claims


class ServiceAuthError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def _required_scope(path: str, method: str) -> str:
    # Operaciones administrativas -> storage:admin (lectura y escritura del área admin).
    if path.startswith("/api/admin/"):
        return SCOPE_ADMIN
    # Escritura -> storage:write; lectura -> storage:read. Protect-all-by-default.
    if method in {"POST", "PUT", "PATCH", "DELETE"}:
        return SCOPE_WRITE
    return SCOPE_READ


class ServiceAuthMiddleware(BaseHTTPMiddleware):
    """Protege todas las rutas por defecto con un service token.

    Exime `/api/v1/health` y `/metrics`. El resto exige un JWT de servicio válido con el
    scope según método/ruta (read/write/admin). Ningún endpoint futuro queda desprotegido.
    """

    def __init__(self, app, validator: ServiceTokenValidator, admin_sessions=None) -> None:
        super().__init__(app)
        self._validator = validator
        self._admin_sessions = admin_sessions

    async def dispatch(self, request: Request, call_next: Callable):
        path = request.url.path
        if path == "/robots.txt":
            return PlainTextResponse("User-agent: *\\nDisallow: /\\n", headers={"X-Robots-Tag": "noindex"})
        if is_exempt_path(path):
            return await call_next(request)

        # No admitir credenciales en query strings, ni siquiera con una cookie válida.
        if (
            path == _ADMIN_SHELL_PREFIX
            or path.startswith(_ADMIN_SHELL_PREFIX + "/")
            or path.startswith("/api/admin/")
        ) and "token" in request.query_params:
            return JSONResponse(status_code=400, content={"detail": "no se admiten tokens en la URL"})
        # El endpoint de handoff valida el token de servicio y establece la cookie;
        # /admin/logout la revoca desde app/storage aunque ya estuviera caducada.
        if path in {_ADMIN_SESSION_PATH, _ADMIN_LOGOUT_PATH} and request.method == "POST":
            return await call_next(request)

        auth_header = request.headers.get("Authorization", "")
        bearer = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""
        cookie_token = request.cookies.get(_ADMIN_SESSION_COOKIE, "").strip()
        token = bearer or cookie_token

        # La cookie puede ser una sesión local del panel (vida larga) o, durante el
        # despliegue, el antiguo service token M2M (vida corta). El bearer NUNCA se
        # interpreta como sesión local.
        session_claims = None
        if cookie_token and not bearer and self._admin_sessions is not None:
            session_claims = self._admin_sessions.validate(cookie_token)

        # Las cookies son credenciales ambient: las mutaciones exigen Origin same-origin.
        if cookie_token and not bearer and request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            origin = request.headers.get("origin", "").rstrip("/")
            expected = f"{request.url.scheme}://{request.url.netloc}".rstrip("/")
            if not origin or origin != expected:
                return JSONResponse(status_code=403, content={"detail": "origen no permitido"})

        # Una cookie con forma de sesión local pero caducada/falseada no debe caer al
        # validador RS256: damos un error explícito en lugar de "token inválido".
        if (
            cookie_token
            and not bearer
            and self._admin_sessions is not None
            and session_claims is None
            and self._admin_sessions.is_session_token(cookie_token)
        ):
            return JSONResponse(status_code=401, content={"detail": "sesión admin expirada"})

        if path == _ADMIN_SHELL_PREFIX or path.startswith(_ADMIN_SHELL_PREFIX + "/"):
            if not token:
                return JSONResponse(status_code=401, content={"detail": "se requiere sesión admin"})
            if session_claims is not None:
                return await call_next(request)
            try:
                await self._validator.validate(token, SCOPE_ADMIN)
            except ServiceAuthError as exc:
                return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})
            return await call_next(request)

        if not token:
            return JSONResponse(status_code=401, content={"detail": "se requiere service token"})
        if session_claims is not None:
            return await call_next(request)
        required = _required_scope(path, request.method)
        try:
            await self._validator.validate(token, required)
        except ServiceAuthError as exc:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})
        return await call_next(request)
