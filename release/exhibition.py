"""Desk-side exhibition registry, enabling and same-address withdrawal.

The desk registers two fixed releases from one sign under a public ID, asks
the venue to install both of them, and only then reports the address as
active.  While the exhibition is enabled the desk keeps extending the venue's
primary-release eligibility; after a withdrawal is accepted it stops, and it
reports completion only once the venue can prove the primary release can no
longer be served voluntarily.
"""

from dataclasses import dataclass
from sqlite3 import Connection

from exhibition.link import LinkError, call_json
from exhibition.policy import DEFAULT_PRIMARY_TTL, is_public_id, read_tick
from release.retrieval import ReleaseNotFound, get_release


class ExhibitionRejected(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass
class ServiceOptions:
    venue_base: str | None = None
    desk_base: str | None = None
    clock_path: object | None = None
    primary_ttl: int = DEFAULT_PRIMARY_TTL


ENABLE_FIELDS = {'public_id', 'primary_release', 'fallback_release'}
WITHDRAW_FIELDS = {'request_id'}
ELIGIBILITY_FIELDS = {'public_id'}


def create_exhibition_tables(db: Connection) -> None:
    db.execute('''
        CREATE TABLE IF NOT EXISTS exhibitions (
            public_id TEXT PRIMARY KEY,
            primary_release TEXT NOT NULL,
            fallback_release TEXT NOT NULL,
            state TEXT NOT NULL CHECK
                (state IN ('enabling', 'active', 'withdrawing', 'withdrawn')),
            public_path TEXT,
            request_id TEXT,
            basis_id TEXT
        )
    ''')


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ExhibitionRejected(400, f'{field} must be a non-empty string')
    return value


def _fields(payload: dict, expected: set[str]) -> None:
    if payload.keys() != expected:
        raise ExhibitionRejected(400, 'expected fields: ' + ', '.join(sorted(expected)))


def _load(db: Connection, public_id: str):
    return db.execute(
        'SELECT * FROM exhibitions WHERE public_id = ?', (public_id,)
    ).fetchone()


def _public_id(value: object) -> str:
    if not is_public_id(value):
        raise ExhibitionRejected(
            400, 'public_id must use ASCII letters, digits, underscores or hyphens'
        )
    return value


def _register_releases(db: Connection, primary_id: str, fallback_id: str) -> None:
    if primary_id == fallback_id:
        raise ExhibitionRejected(409, 'the fallback must be a different fixed release')
    try:
        primary = get_release(db, primary_id)
        fallback = get_release(db, fallback_id)
    except ReleaseNotFound as error:
        raise ExhibitionRejected(404, 'unknown release') from error
    if primary.package.source.proof == fallback.package.source.proof:
        raise ExhibitionRejected(409, 'the fallback must be a different fixed release')
    if primary.package.source.sign != fallback.package.source.sign:
        raise ExhibitionRejected(409, 'both fixed releases must come from the same sign')


def _call_venue(options: ServiceOptions, method: str, path: str,
                payload: dict) -> tuple[int, dict]:
    if not options.venue_base:
        return 202, {}
    try:
        return call_json(options.venue_base, method, path, payload)
    except LinkError:
        return 202, {}


def _enable_body(row, state: str, path: str | None) -> dict:
    body = {
        'public_id': row['public_id'],
        'primary_release': row['primary_release'],
        'fallback_release': row['fallback_release'],
        'state': state,
    }
    if path is not None:
        body['public_path'] = path
    return body


def enable_exhibition(db: Connection, payload: dict,
                      options: ServiceOptions) -> tuple[int, dict]:
    _fields(payload, ENABLE_FIELDS)
    public_id = _public_id(payload['public_id'])
    primary_id = _text(payload['primary_release'], 'primary_release')
    fallback_id = _text(payload['fallback_release'], 'fallback_release')
    _register_releases(db, primary_id, fallback_id)

    row = _load(db, public_id)
    if row is not None:
        if (row['primary_release'], row['fallback_release']) != (primary_id, fallback_id):
            raise ExhibitionRejected(
                409, 'public_id is already registered for other fixed releases'
            )
        if row['state'] in ('withdrawing', 'withdrawn'):
            raise ExhibitionRejected(
                409, 'withdrawal has permanently ended the primary eligibility'
            )
        if row['state'] == 'active':
            return 200, _enable_body(row, 'active', row['public_path'])
    else:
        db.execute('''
            INSERT INTO exhibitions(public_id, primary_release, fallback_release, state)
            VALUES (?, ?, ?, 'enabling')
        ''', (public_id, primary_id, fallback_id))
        row = _load(db, public_id)

    status, report = _call_venue(options, 'POST', '/internal/install', {
        'public_id': public_id,
        'primary_release': primary_id,
        'fallback_release': fallback_id,
        'desk_base': options.desk_base or '',
        'primary_ttl': options.primary_ttl,
    })
    if status == 200 and report.get('state') == 'withdrawn':
        raise ExhibitionRejected(409, 'the venue has already withdrawn this address')
    if status == 200 and isinstance(report.get('public_path'), str):
        path = report['public_path']
        db.execute('''
            UPDATE exhibitions SET state = 'active', public_path = ? WHERE public_id = ?
        ''', (path, public_id))
        return 200, _enable_body(_load(db, public_id), 'active', path)
    if status == 409:
        raise ExhibitionRejected(409, 'the venue rejected the fixed releases')
    return 202, _enable_body(row, 'enabling', None)


def _withdraw_body(row, request_id: str, basis_id: str | None) -> dict:
    body = {
        'public_id': row['public_id'],
        'request_id': request_id,
        'state': 'withdrawn' if basis_id is not None else 'withdrawing',
    }
    if basis_id is not None:
        body['basis_id'] = basis_id
    return body


def withdraw_exhibition(db: Connection, public_id: str, payload: dict,
                        options: ServiceOptions) -> tuple[int, dict]:
    _fields(payload, WITHDRAW_FIELDS)
    request_id = _text(payload['request_id'], 'request_id')
    row = _load(db, public_id)
    if row is None:
        raise ExhibitionRejected(404, 'unknown public exhibition')
    state = row['state']
    if state == 'enabling':
        raise ExhibitionRejected(409, 'only an enabled public address can be withdrawn')
    if row['request_id'] is not None and row['request_id'] != request_id:
        raise ExhibitionRejected(409, 'this public address has another withdrawal')
    if state == 'withdrawn' and row['basis_id'] is not None:
        return 200, _withdraw_body(row, request_id, row['basis_id'])
    if state == 'active':
        db.execute('''
            UPDATE exhibitions SET state = 'withdrawing', request_id = ? WHERE public_id = ?
        ''', (request_id, public_id))
        row = _load(db, public_id)

    status, report = _call_venue(options, 'POST', '/internal/withdraw', {
        'public_id': public_id,
        'request_id': request_id,
        'desk_base': options.desk_base or '',
    })
    if status == 200 and isinstance(report.get('basis_id'), str) and report['basis_id']:
        basis_id = report['basis_id']
        db.execute('''
            UPDATE exhibitions SET state = 'withdrawn', basis_id = ? WHERE public_id = ?
        ''', (basis_id, public_id))
        return 200, _withdraw_body(_load(db, public_id), request_id, basis_id)
    if status == 409:
        raise ExhibitionRejected(409, 'the venue reports a conflicting withdrawal')
    return 202, _withdraw_body(row, request_id, None)


def exhibition_progress(db: Connection, public_id: str) -> tuple[int, dict]:
    row = _load(db, public_id)
    if row is None:
        raise ExhibitionRejected(404, 'unknown public exhibition')
    body = {
        'public_id': row['public_id'],
        'primary_release': row['primary_release'],
        'fallback_release': row['fallback_release'],
        'state': row['state'],
    }
    if row['public_path'] is not None:
        body['public_path'] = row['public_path']
    if row['request_id'] is not None:
        body['request_id'] = row['request_id']
    if row['basis_id'] is not None:
        body['basis_id'] = row['basis_id']
    return 200, body


def eligibility_grant(db: Connection, payload: dict,
                      options: ServiceOptions) -> tuple[int, dict]:
    _fields(payload, ELIGIBILITY_FIELDS)
    public_id = _text(payload['public_id'], 'public_id')
    row = _load(db, public_id)
    if row is None:
        raise ExhibitionRejected(404, 'unknown public exhibition')
    if row['state'] not in ('enabling', 'active'):
        return 200, {'public_id': public_id, 'eligible': False}
    deadline = read_tick(options.clock_path) + options.primary_ttl
    return 200, {'public_id': public_id, 'eligible': True, 'deadline': deadline}
