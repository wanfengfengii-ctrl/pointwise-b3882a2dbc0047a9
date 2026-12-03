"""Venue-local database bootstrap."""

from contextlib import closing
from os import PathLike

from release.database import open_database, write_transaction
from venue.store import create_venue_tables


def initialize_venue(path: str | PathLike[str]) -> None:
    with closing(open_database(path)) as db, write_transaction(db):
        create_venue_tables(db)
