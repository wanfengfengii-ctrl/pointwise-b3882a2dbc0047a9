"""Riverside same-address withdrawal drill.

Two independent SQLite databases (release desk and venue) run side by side.
The desk signs a primary release containing 甲七 and a fallback release saying
the in-gallery material is not on display.  Both sides talk over HTTP through
a controllable relay.  The drill:

* holds back the venue's install acknowledgement and sees the desk answer 202
  with ``state: enabling``;
* replays the captured install request and gets the address published;
* reads the primary while connected;
* withdraws while the venue can still serve the primary and sees 202;
* lets the primary eligibility deadline pass and sees the same address serve
  the fallback with its original release number;
* re-delivers a captured, stale install/withdraw control message and confirms
  it cannot revive the primary;
* confirms the desk still serves both original archives, replays of the
  enable request answer 409, and the same withdrawal can be reclaimed after
  both sides reopen.

Run with ``python3 -B withdrawal_drill.py``.
"""

import json
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from exhibition.link import call_json
from release.http import serve as serve_desk
from tests.support import Client
from venue.http import serve as serve_venue
from withdrawal_fixture import relay, sample_releases, send_message, set_tick


@contextmanager
def _running(server):
    thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05})
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield server, f'http://{host}:{port}'
    finally:
        server.shutdown()
        thread.join()


def expect(client, status, path, payload=None):
    reply = client.request(path, payload)
    if reply.status != status:
        raise AssertionError(f'{path}: expected {status}, got {reply.status} {reply.body}')
    return reply.body


def equal(actual, expected):
    if actual != expected:
        raise AssertionError(f'expected {expected!r}, got {actual!r}')


def visit(venue_base, path='/public/P'):
    status, body = call_json(venue_base, 'GET', path)
    equal(status, 200)
    return body


def main():
    with TemporaryDirectory() as directory:
        base = Path(directory)
        clock = base / 'clock.txt'
        set_tick(clock, 10)

        with _running(serve_desk(base / 'desk.sqlite3')) as (desk_server, desk_base):
            desk = Client(desk_base)
            desk_server.options.clock_path = clock
            desk_server.options.primary_ttl = 4
            primary, fallback = sample_releases(desk)
            primary_id = primary['release']
            fallback_id = fallback['release']
            equal(primary['source']['sign'], fallback['source']['sign'])
            equal(primary_id != fallback_id, True)
            equal('甲七' in primary['html'], True)
            equal('馆内资料暂不展出' in fallback['html'], True)

            with _running(serve_venue(base / 'venue.sqlite3',
                                      clock_path=clock, primary_ttl=4)) \
                    as (venue_server, venue_base):
                with relay(int(venue_base.rsplit(':', 1)[1])) as link:
                    desk_server.options.venue_base = f'http://127.0.0.1:{link.port}'
                    set_tick(clock, 14)

                    # The venue installs both archives, but its
                    # acknowledgement is withheld from the desk.
                    link.fault = lambda message: (
                        'drop_response' if message.path == '/internal/install' else 'pass'
                    )
                    held = desk.request('/exhibitions', {
                        'public_id': 'P', 'primary_release': primary_id,
                        'fallback_release': fallback_id,
                    })
                    equal(held.status, 202)
                    equal(held.body['state'], 'enabling')
                    equal('public_path' in held.body, False)
                    install_request = next(
                        message for message in link.captured
                        if message.path == '/internal/install'
                    )

                    # Contact returns: replaying the same install request
                    # settles the enabling without a duplicate archive.
                    link.fault = lambda message: 'pass'
                    send_message(link.port, install_request)
                    active = expect(desk, 200, '/exhibitions', {
                        'public_id': 'P', 'primary_release': primary_id,
                        'fallback_release': fallback_id,
                    })
                    equal(active['state'], 'active')
                    equal(active['public_path'], '/public/P')
                    equal(expect(desk, 200, '/exhibitions/P')['state'], 'active')

                    # Connected and enabled: the primary stays readable.
                    first = visit(venue_base)
                    equal(first['release'], primary_id)
                    equal('甲七' in first['html'], True)
                    set_tick(clock, 20)
                    renewed = visit(venue_base)
                    equal(renewed['release'], primary_id)

                    # Withdrawal is accepted, but the desk has no proof yet
                    # that the venue can never serve the primary again.
                    withdrew = desk.request('/exhibitions/P/withdraw', {'request_id': 'W1'})
                    equal(withdrew.status, 202)
                    equal(withdrew.body['state'], 'withdrawing')
                    equal(withdrew.body['request_id'], 'W1')
                    equal('basis_id' in withdrew.body, False)

                    # The last granted lease still covers this address.
                    during = visit(venue_base)
                    equal(during['release'], primary_id)
                    equal('甲七' in during['html'], True)

                    # Past the deadline the venue decides from its own store
                    # and serves only the fallback.
                    set_tick(clock, 30)
                    after = visit(venue_base)
                    equal(after['release'], fallback_id)
                    equal('馆内资料暂不展出' in after['html'], True)

                    # Re-sending the original enable request cannot restore an
                    # ended eligibility, and the venue ignores the late
                    # control message that arrives after the withdrawal.
                    replay = desk.request('/exhibitions', {
                        'public_id': 'P', 'primary_release': primary_id,
                        'fallback_release': fallback_id,
                    })
                    equal(replay.status, 409)
                    equal(visit(venue_base)['release'], fallback_id)

                    # The desk still serves both originally signed archives.
                    equal(expect(desk, 200, f'/releases/{primary_id}'), primary)
                    equal(expect(desk, 200, f'/releases/{fallback_id}'), fallback)
                    progress = expect(desk, 200, '/exhibitions/P')
                    equal(progress['state'], 'withdrawing')
                    equal(progress['request_id'], 'W1')

                    desk_server.options.venue_base = venue_base
                    finished = expect(desk, 200, '/exhibitions/P/withdraw',
                                      {'request_id': 'W1'})
                    equal(finished['state'], 'withdrawn')
                    basis_id = finished['basis_id']
                    equal(isinstance(basis_id, str) and bool(basis_id), True)
                    equal(expect(desk, 200, '/exhibitions/P/withdraw',
                                 {'request_id': 'W1'}), finished)

                    link.fault = lambda message: 'pass'
                    late = link.captured[0]
                    send_message(link.port, late)
                    equal(visit(venue_base)['release'], fallback_id)

            # Both sides reopen: the withdrawal is reclaimed, not re-run.
            with _running(serve_venue(base / 'venue.sqlite3',
                                      clock_path=clock, primary_ttl=4)) \
                    as (venue_server, venue_base):
                desk_server.options.venue_base = venue_base
                equal(visit(venue_base)['release'], fallback_id)
                equal(expect(desk, 200, '/exhibitions/P/withdraw',
                             {'request_id': 'W1'}), finished)
                equal(expect(desk, 200, '/exhibitions/P'),
                      {**progress, 'state': 'withdrawn', 'basis_id': basis_id})

            with _running(serve_desk(base / 'desk.sqlite3')) as (reopened, reopened_base):
                equal(expect(Client(reopened_base), 200, '/exhibitions/P'),
                      {**progress, 'state': 'withdrawn', 'basis_id': basis_id})

        print(json.dumps({
            'public_id': 'P',
            'withdrawal': 'W1',
            'primary_release': primary_id,
            'fallback_release': fallback_id,
            'basis_id': basis_id,
            'primary_html_has_jiaqi': '甲七' in primary['html'],
            'final_public_release': fallback_id,
        }, ensure_ascii=False))


if __name__ == '__main__':
    main()
