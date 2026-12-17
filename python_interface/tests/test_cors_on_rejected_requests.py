"""
Las respuestas de rechazo también necesitan cabeceras CORS.

Starlette aplica los middleware en orden INVERSO al de registro: el último
registrado es el más externo. `add_request_context` (la comprobación de API key)
se registra con `@app.middleware("http")` después de las llamadas a
`add_middleware`, así que quedaba POR FUERA de CORSMiddleware. Consecuencias:

1. Su `JSONResponse(401)` no pasaba por CORS y salía sin
   `Access-Control-Allow-Origin`. Un navegador no puede leer una respuesta
   opaca: la UI mostraba un error de red genérico en lugar del 401, y no había
   forma de saber que el problema era la clave.

2. El preflight `OPTIONS` de cualquier petición cross-origin a `/api/*` llegaba
   a la comprobación de API key. Un preflight no lleva cabeceras propias, así
   que se respondía 401 y la petición real nunca se enviaba.

CORSMiddleware debe ser el más externo, que es además la disposición estándar.
"""
import pytest
from fastapi.testclient import TestClient

import config
import web_server
from web_server import app

ORIGIN = config.CORS_ALLOWED_ORIGINS[0]
API_KEY = "clave-de-prueba"


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def with_api_key(monkeypatch):
    """Activa la autenticación por clave (por defecto está desactivada)."""
    monkeypatch.setattr(config, "API_KEY", API_KEY)
    monkeypatch.setattr(web_server.config, "API_KEY", API_KEY)
    return API_KEY


def test_unauthorized_response_carries_cors_headers(client, with_api_key):
    response = client.get(
        "/api/connection-status",
        headers={"Origin": ORIGIN, "host": "localhost"},
    )

    assert response.status_code == 401
    assert response.headers.get("access-control-allow-origin") == ORIGIN, (
        "el 401 salió sin Access-Control-Allow-Origin: el navegador lo ve como "
        "un error de red opaco y la UI no puede decir que falta la clave"
    )


def test_preflight_is_not_blocked_by_the_api_key_check(client, with_api_key):
    """
    El preflight no puede llevar X-API-Key (el navegador lo emite sin cabeceras
    de aplicación), así que la comprobación de clave no debe verlo.
    """
    response = client.options(
        "/api/send-to-arduino",
        headers={
            "Origin": ORIGIN,
            "host": "localhost",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-api-key",
        },
    )

    assert response.status_code < 400, (
        f"el preflight fue rechazado con {response.status_code}: la petición "
        f"real nunca se llegaría a enviar"
    )
    assert response.headers.get("access-control-allow-origin") == ORIGIN


def test_authorized_request_still_works(client, with_api_key):
    """El fix de orden no debe abrir la puerta: con clave válida pasa."""
    response = client.get(
        "/api/connection-status",
        headers={"Origin": ORIGIN, "host": "localhost", "X-API-Key": API_KEY},
    )
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == ORIGIN


def test_wrong_key_is_still_rejected(client, with_api_key):
    response = client.get(
        "/api/connection-status",
        headers={"Origin": ORIGIN, "host": "localhost", "X-API-Key": "incorrecta"},
    )
    assert response.status_code == 401


def test_public_endpoints_stay_public(client, with_api_key):
    """health y ready deben seguir accesibles sin clave para el orquestador."""
    for path in ("/api/health", "/api/ready"):
        response = client.get(path, headers={"host": "localhost"})
        assert response.status_code == 200, f"{path} dejó de ser público"


def test_security_headers_survive_on_rejected_requests(client, with_api_key):
    """
    Las cabeceras de seguridad se añaden después de `call_next`, así que en la
    rama del 401 (que retorna antes) no se aplicaban. Tras el fix la respuesta
    la genera un middleware interno y sí las recibe.
    """
    response = client.get(
        "/api/connection-status",
        headers={"Origin": ORIGIN, "host": "localhost"},
    )
    assert response.status_code == 401
    assert response.headers.get("x-content-type-options") == "nosniff"
