"""Venue-local persistence: both fixed archives and the eligibility lease."""

from sqlite3 import Connection


def create_venue_tables(db: Connection) -> None:
    db.execute('''
        CREATE TABLE IF NOT EXISTS venue_exhibitions (
            public_id TEXT PRIMARY KEY,
            primary_release TEXT NOT NULL,
            fallback_release TEXT NOT NULL,
            desk_base TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('enabled', 'withdrawn')),
            primary_deadline INTEGER,
            request_id TEXT,
            basis_id TEXT
        )
    ''')
    db.execute('''
        CREATE TABLE IF NOT EXISTS venue_archives (
            public_id TEXT NOT NULL,
            role TEXT NOT NULL CHECK (role IN ('primary', 'fallback')),
            release TEXT NOT NULL,
            html BLOB NOT NULL,
            PRIMARY KEY (public_id, role)
        )
    ''')


def load_exhibition(db: Connection, public_id: str):
    return db.execute(
        'SELECT * FROM venue_exhibitions WHERE public_id = ?', (public_id,)
    ).fetchone()


def insert_installation(db: Connection, *, public_id: str, primary_release: str,
                        fallback_release: str, desk_base: str, deadline: int,
                        archives: list[tuple[str, str, bytes]]) -> None:
    db.execute('''
        INSERT INTO venue_exhibitions(
            public_id, primary_release, fallback_release, desk_base, state,
            primary_deadline
        ) VALUES (?, ?, ?, ?, 'enabled', ?)
    ''', (public_id, primary_release, fallback_release, desk_base, deadline))
    db.executemany('''
        INSERT INTO venue_archives(public_id, role, release, html) VALUES (?, ?, ?, ?)
    ''', [(public_id, role, release, html) for role, release, html in archives])


def save_deadline(db: Connection, public_id: str, deadline: int) -> None:
    db.execute(
        'UPDATE venue_exhibitions SET primary_deadline = ? WHERE public_id = ?',
        (deadline, public_id),
    )


def save_withdrawal(db: Connection, public_id: str, request_id: str,
                    basis_id: str | None) -> None:
    db.execute('''
        UPDATE venue_exhibitions
        SET state = 'withdrawn', request_id = ?, basis_id = ?
        WHERE public_id = ?
    ''', (request_id, basis_id, public_id))


def load_archive(db: Connection, public_id: str, role: str):
    return db.execute('''
        SELECT release, html FROM venue_archives WHERE public_id = ? AND role = ?
    ''', (public_id, role)).fetchone()
