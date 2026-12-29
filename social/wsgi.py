"""WSGI entry point for the Nebuly social service."""
import json
import os
import urllib.parse
from http import HTTPStatus
from server.nebuly_server import Api, ApiError, Store, google_verifier, dev_verifier, MAX_BODY, MAX_PROFILE_BODY

api = Api(Store(os.environ.get("NEBULY_DB", "nebuly.db")),
          dev_verifier if os.environ.get("NEBULY_DEV_AUTH") == "1" else google_verifier)


def app(environ, start_response):
    method = environ.get("REQUEST_METHOD", "GET")
    path = environ.get("PATH_INFO", "/")
    try:
        if method == "GET" and path == "/v1/health":
            data = b'{"ok":true}'
            start_response("200 OK", [("Content-Type", "application/json"), ("Content-Length", str(len(data)))])
            return [data]
        length = int(environ.get("CONTENT_LENGTH") or 0)
        limit = MAX_PROFILE_BODY if method == "POST" and path == "/v1/me" else MAX_BODY
        if length > limit:
            raise ApiError(413, "Corpo grande demais")
        raw = environ["wsgi.input"].read(length) if length else b""
        body = json.loads(raw.decode()) if raw else {}
        if not isinstance(body, dict):
            raise ValueError()
        result = api.handle(method, path, urllib.parse.parse_qs(environ.get("QUERY_STRING", "")),
                            body, environ.get("HTTP_AUTHORIZATION"))
        code = 200
    except ApiError as exc:
        code, result = exc.code, {"error": exc.message}
    except (ValueError, UnicodeError):
        code, result = 400, {"error": "JSON inválido"}
    except Exception:
        code, result = 500, {"error": "Erro interno"}
    data = json.dumps(result).encode()
    start_response(f"{code} {HTTPStatus(code).phrase}",
                   [("Content-Type", "application/json; charset=utf-8"), ("Content-Length", str(len(data)))])
    return [data]
