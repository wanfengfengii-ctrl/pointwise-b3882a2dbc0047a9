"""Venue HTTP service for same-address public reads and internal control calls."""

import argparse
import json
import logging
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from exhibition.policy import DEFAULT_PRIMARY_TTL
from release.database import initialize_database, open_database, write_transaction
from venue.service import VenueOptions, VenueRejected, decide, install, withdraw
from venue.store import create_venue_tables


LOGGER = logging.getLogger(__name__)


class _RequestError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _post(db, route, payload, options):
    match route:
        case ('internal', 'install'):
            return install(db, payload, options)
        case ('internal', 'withdraw'):
            return withdraw(db, payload, options)
        case _:
            raise _RequestError(404, 'unknown endpoint')


def _get(db, route, options):
    match route:
        case ('healthz',):
            return 200, {'status': 'ready'}
        case ('public', public_id) if public_id:
            return decide(db, public_id, options)
        case _:
            raise _RequestError(404, 'unknown endpoint')


class RequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        LOGGER.debug(format, *args)

    def _read_payload(self) -> dict:
        if self.headers.get('Transfer-Encoding') is not None:
            raise _RequestError(400, 'use a content length for JSON requests')
        lengths = self.headers.get_all('Content-Length', ['0'])
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
            raise _RequestError(400, 'invalid content length')
        try:
            length = int(lengths[0])
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise _RequestError(400, 'incomplete JSON body')
            payload = json.loads(raw.decode('utf-8'))
            if not isinstance(payload, dict):
                raise _RequestError(400, 'request body must be a JSON object')
            json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
        except (ValueError, OverflowError, RecursionError) as error:
            raise _RequestError(400, 'invalid UTF-8 JSON body') from error
        return payload

    def _reply(self, status: int, payload: dict, *, no_store: bool = False) -> None:
        data = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        if no_store:
            self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def _handle(self, write: bool) -> None:
        path = self.path.partition('?')[0]
        route = tuple(path[1:].split('/')) if path.startswith('/') else ()
        options = self.server.options
        no_store = len(route) == 2 and route[0] == 'public'
        try:
            payload = self._read_payload() if write else None
            with closing(open_database(self.server.database_path)) as db:
                if write:
                    with write_transaction(db):
                        status, result = _post(db, route, payload, options)
                elif no_store:
                    # A visitor decision renews the eligibility lease, so it
                    # commits before the answer leaves the venue.
                    with write_transaction(db):
                        status, result = _get(db, route, options)
                else:
                    db.execute('BEGIN')
                    status, result = _get(db, route, options)
        except _RequestError as error:
            status, result = error.status, {'error': str(error)}
        except VenueRejected as error:
            status, result = error.status, {'error': str(error)}
        except sqlite3.Error as error:
            LOGGER.warning('SQLite request failed: %s', error)
            status, result = 500, {'error': 'storage operation failed'}
        self._reply(status, result, no_store=no_store)

    def do_POST(self) -> None:
        self._handle(write=True)

    def do_GET(self) -> None:
        self._handle(write=False)


class _VenueServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], database_path: Path, options: VenueOptions):
        self.database_path = database_path
        self.options = options
        super().__init__(address, RequestHandler)


def serve(database_path: str | Path, *, host: str = '127.0.0.1', port: int = 0,
          desk_base: str | None = None, clock_path: str | Path | None = None,
          primary_ttl: int = DEFAULT_PRIMARY_TTL) -> ThreadingHTTPServer:
    path = Path(database_path)
    initialize_database(path)
    with closing(open_database(path)) as db, write_transaction(db):
        create_venue_tables(db)
    options = VenueOptions(desk_base=desk_base, clock_path=clock_path, primary_ttl=primary_ttl)
    return _VenueServer((host, port), path, options)


def main() -> None:
    parser = argparse.ArgumentParser(description='Venue service for same-address exhibition reads')
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8081)
    parser.add_argument('--desk', default=None, help='release desk base URL')
    parser.add_argument('--clock', type=Path, default=None, help='shared monotonic tick file')
    parser.add_argument('--primary-ttl', type=int, default=DEFAULT_PRIMARY_TTL)
    args = parser.parse_args()
    with serve(args.db, host=args.host, port=args.port, desk_base=args.desk,
               clock_path=args.clock, primary_ttl=args.primary_ttl) as httpd:
        host, port = httpd.server_address[:2]
        print(f'Venue service: http://{host}:{port}', flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
