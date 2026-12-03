"""Small stdlib HTTP/JSON client used for desk <-> venue control traffic."""

import json
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlsplit


class LinkError(Exception):
    """The other side could not be reached or did not answer with JSON."""


def call_json(base_url: str, method: str, path: str, payload: dict | None = None,
              *, timeout: float = 2.0) -> tuple[int, dict]:
    parts = urlsplit(base_url)
    if parts.scheme not in {'http', ''} or not parts.hostname:
        raise LinkError(f'unsupported venue address: {base_url}')
    port = parts.port or 80
    prefix = parts.path.rstrip('/')
    body = None
    headers = {'Accept': 'application/json'}
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        headers['Content-Type'] = 'application/json; charset=utf-8'
    connection = HTTPConnection(parts.hostname, port, timeout=timeout)
    try:
        connection.request(method, prefix + path, body=body, headers=headers)
        reply = connection.getresponse()
        raw = reply.read()
        try:
            decoded = json.loads(raw.decode('utf-8')) if raw else {}
        except (ValueError, UnicodeDecodeError) as error:
            raise LinkError('peer did not return JSON') from error
        if not isinstance(decoded, dict):
            raise LinkError('peer returned a non-object JSON value')
        return reply.status, decoded
    except HTTPException as error:
        raise LinkError(str(error)) from error
    except OSError as error:
        raise LinkError(str(error)) from error
    finally:
        connection.close()
