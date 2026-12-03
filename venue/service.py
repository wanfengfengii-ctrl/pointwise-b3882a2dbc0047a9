"""Venue decisions: install two fixed archives, acknowledge withdrawal, and
answer visitor requests from what the venue itself can prove at decision time.
"""

from dataclasses import dataclass
from sqlite3 import Connection

from exhibition.link import LinkError, call_json
from exhibition.policy import DEFAULT_PRIMARY_TTL, is_public_id, read_tick
from venue.store import (
    insert_installation,
    load_archive,
    load_exhibition,
    save_deadline,
    save_withdrawal,
)


class VenueRejected(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass
class VenueOptions:
    desk_base: str | None = None
    clock_path: object | None = None
    primary_ttl: int = DEFAULT_PRIMARY_TTL


INSTALL_FIELDS = {'public_id', 'primary_release', 'fallback_release', 'desk_base', 'primary_ttl'}
WITHDRAW_FIELDS = {'public_id', 'request_id'}


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise VenueRejected(400, f'{field} must be a non-empty string')
    return value


def _fields(payload: dict, expected: set[str]) -> None:
    if payload.keys() != expected:
        raise VenueRejected(400, 'expected fields: ' + ', '.join(sorted(expected)))


def _fetch_release(desk_base: str, release_id: str) -> tuple[dict, bytes]:
    if not desk_base:
        raise VenueRejected(500, 'no release desk address is configured')
    try:
        status, body = call_json(desk_base, 'GET', '/releases/' + release_id)
    except LinkError as error:
        raise VenueRejected(500, 'the release desk is unreachable') from error
    if status != 200:
        raise VenueRejected(500, 'the release desk did not return the fixed release')
    if not isinstance(body.get('html'), str) or not isinstance(body.get('source'), dict):
        raise VenueRejected(500, 'the fixed release reply is malformed')
    return body, body['html'].encode('utf-8')


def install(db: Connection, payload: dict, options: VenueOptions) -> tuple[int, dict]:
    _fields(payload, INSTALL_FIELDS)
    public_id = payload['public_id']
    if not is_public_id(public_id):
        raise VenueRejected(
            400, 'public_id must use ASCII letters, digits, underscores or hyphens'
        )
    primary_id = _text(payload['primary_release'], 'primary_release')
    fallback_id = _text(payload['fallback_release'], 'fallback_release')
    if primary_id == fallback_id:
        raise VenueRejected(409, 'the two fixed releases must differ')
    desk_base = options.desk_base or payload['desk_base']
    ttl = payload['primary_ttl']
    if type(ttl) is not int or ttl <= 0:
        raise VenueRejected(400, 'primary_ttl must be a positive integer')

    existing = load_exhibition(db, public_id)
    if existing is not None:
        if existing['state'] == 'withdrawn':
            raise VenueRejected(409, 'withdrawal permanently ended this installation')
        if (existing['primary_release'], existing['fallback_release']) != (primary_id, fallback_id):
            raise VenueRejected(409, 'this public address is installed for other releases')
        return 200, {
            'public_id': public_id,
            'public_path': '/public/' + public_id,
            'state': existing['state'],
        }

    primary, primary_html = _fetch_release(desk_base, primary_id)
    fallback, fallback_html = _fetch_release(desk_base, fallback_id)
    primary_source = primary['source']
    fallback_source = fallback['source']
    if primary_source.get('sign') != fallback_source.get('sign'):
        raise VenueRejected(409, 'both fixed releases must come from the same sign')
    if primary_source.get('proof') == fallback_source.get('proof'):
        raise VenueRejected(409, 'the fallback must be a different fixed release')

    deadline = read_tick(options.clock_path) + ttl
    insert_installation(
        db,
        public_id=public_id,
        primary_release=primary_id,
        fallback_release=fallback_id,
        desk_base=desk_base,
        deadline=deadline,
        archives=[('primary', primary_id, primary_html),
                  ('fallback', fallback_id, fallback_html)],
    )
    return 200, {
        'public_id': public_id,
        'public_path': '/public/' + public_id,
        'state': 'enabled',
    }


def withdraw(db: Connection, payload: dict, options: VenueOptions) -> tuple[int, dict]:
    if payload.keys() - {'desk_base'} != WITHDRAW_FIELDS:
        raise VenueRejected(400, 'expected fields: public_id, request_id')
    public_id = _text(payload['public_id'], 'public_id')
    request_id = _text(payload['request_id'], 'request_id')
    row = load_exhibition(db, public_id)
    if row is None:
        raise VenueRejected(404, 'unknown public address')
    if row['request_id'] is not None and row['request_id'] != request_id:
        raise VenueRejected(409, 'another withdrawal already owns this address')
    if row['state'] == 'withdrawn' and row['basis_id'] is not None:
        return 200, {
            'public_id': public_id,
            'request_id': row['request_id'],
            'state': 'withdrawn',
            'basis_id': row['basis_id'],
        }
    # Stopping here is what ends the venue's own renewal of the lease.  The
    # desk only gets a completion basis once the last deadline the venue
    # already held has passed: until then the venue could still serve the
    # primary from that lease, so it cannot prove the opposite.
    deadline = row['primary_deadline'] or 0
    if read_tick(options.clock_path) < deadline:
        save_withdrawal(db, public_id, request_id, None)
        return 202, {
            'public_id': public_id,
            'request_id': request_id,
            'state': 'withdrawing',
        }
    basis_id = f'basis-{public_id}-{request_id}-{deadline}'
    save_withdrawal(db, public_id, request_id, basis_id)
    return 200, {
        'public_id': public_id,
        'request_id': request_id,
        'state': 'withdrawn',
        'basis_id': basis_id,
    }


def _grant(desk_base: str, public_id: str) -> int | None:
    if not desk_base:
        return None
    try:
        status, body = call_json(desk_base, 'POST', '/internal/eligibility',
                                 {'public_id': public_id})
    except LinkError:
        return None
    if status != 200 or body.get('eligible') is not True:
        return None
    deadline = body.get('deadline')
    if type(deadline) is not int or deadline < 0:
        return None
    return deadline


def decide(db: Connection, public_id: str, options: VenueOptions) -> tuple[int, dict]:
    row = load_exhibition(db, public_id)
    if row is None:
        raise VenueRejected(404, 'unknown public address')
    tick = read_tick(options.clock_path)
    deadline = row['primary_deadline']
    if row['state'] == 'enabled':
        # While the exhibition is enabled the venue renews its lease from the
        # desk on every visitor decision, so connected traffic keeps the
        # primary readable indefinitely.  After a withdrawal the venue stops
        # asking and can only rely on the last deadline it already holds.
        grant = _grant(options.desk_base or row['desk_base'], public_id)
        if grant is not None:
            deadline = max(deadline or 0, grant)
            save_deadline(db, public_id, deadline)
    role = 'primary' if deadline is not None and tick < deadline else 'fallback'
    return 200, _archive_reply(db, row, role)


def _archive_reply(db: Connection, row, role: str) -> dict:
    archive = load_archive(db, row['public_id'], role)
    if archive is None:
        raise VenueRejected(500, 'the venue archive is incomplete')
    return {
        'public_id': row['public_id'],
        'release': archive['release'],
        'html': archive['html'].decode('utf-8'),
    }
