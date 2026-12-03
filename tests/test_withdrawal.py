"""Same-address withdrawal regression tests (desk + venue, independent DBs)."""

import json
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from exhibition.link import call_json
from release.http import serve as serve_desk
from tests.support import Client
from venue.http import serve as serve_venue
from withdrawal_fixture import relay, set_tick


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


def _sign_pair(desk):
    asset = desk.request('/assets', {
        'name': '借展说明', 'kind': 'text', 'body': '馆内档案',
    }).body
    draft = desk.request('/templates/drafts', {
        'title': '借展说明',
        'slots': [{'key': 'main', 'label': '正文', 'default': '甲七',
                   'width': 16, 'max_lines': 1}],
    }).body
    template = desk.request(f"/templates/drafts/{draft['draft']}/publish", {}).body
    sign = desk.request('/signs', {
        'template': template['template'], 'assets': [asset['revision']],
    }).body
    base = '/signs/' + sign['sign']

    def issue(revision):
        proof = desk.request(base + '/proofs', {'revision': revision}).body
        issued = desk.request(base + '/releases', {'proof': proof['proof']}).body
        return desk.request('/releases/' + issued['release']).body

    primary = issue(sign['revision'])
    updated = desk.request(base + '/edits', {
        'op': 'write', 'key': 'main', 'text': '馆内资料暂不展出',
    }).body
    return primary, issue(updated['revision'])


class WithdrawalCase(unittest.TestCase):
    def setUp(self):
        stack = TemporaryDirectory()
        self.addCleanup(stack.cleanup)
        self.base = Path(stack.name)
        self.clock = self.base / 'clock.txt'
        set_tick(self.clock, 10)

    def start(self):
        self.desk_server = serve_desk(self.base / 'desk.sqlite3')
        self.desk_server.options.clock_path = self.clock
        self.desk_server.options.primary_ttl = 4
        self.venue_server = serve_venue(self.base / 'venue.sqlite3',
                                        clock_path=self.clock, primary_ttl=4)
        for server in (self.desk_server, self.venue_server):
            thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05})
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(thread.join)
            self.addCleanup(server.shutdown)
        host, port = self.desk_server.server_address[:2]
        self.desk = Client(f'http://{host}:{port}')
        host, port = self.venue_server.server_address[:2]
        self.venue_base = f'http://{host}:{port}'
        self.desk_server.options.venue_base = self.venue_base
        self.primary, self.fallback = _sign_pair(self.desk)

    def enable(self, public_id='P'):
        return self.desk.request('/exhibitions', {
            'public_id': public_id,
            'primary_release': self.primary['release'],
            'fallback_release': self.fallback['release'],
        })

    def visit(self, public_id='P'):
        status, body = call_json(self.venue_base, 'GET', f'/public/{public_id}')
        self.assertEqual(status, 200)
        return body

    def withdraw(self, request_id='W1', public_id='P'):
        return self.desk.request(f'/exhibitions/{public_id}/withdraw',
                                 {'request_id': request_id})


class HostingTests(WithdrawalCase):
    def test_enable_requires_two_releases_from_one_sign(self):
        self.start()
        _, other_fallback = _sign_pair(self.desk)
        reply = self.desk.request('/exhibitions', {
            'public_id': 'P',
            'primary_release': self.primary['release'],
            'fallback_release': other_fallback['release'],
        })
        self.assertEqual(reply.status, 409, reply.body)
        self.assertEqual(self.desk.request('/exhibitions/P').status, 404)

    def test_enable_rejects_same_or_unknown_release(self):
        self.start()
        for fallback in (self.primary['release'], 'release-missing', ''):
            with self.subTest(fallback=fallback):
                reply = self.desk.request('/exhibitions', {
                    'public_id': 'P',
                    'primary_release': self.primary['release'],
                    'fallback_release': fallback,
                })
                expected = {self.primary['release']: 409, '': 400}.get(fallback, 404)
                self.assertEqual(reply.status, expected, reply.body)
        self.assertEqual(self.desk.request('/exhibitions/P').status, 404)

    def test_bad_public_id(self):
        self.start()
        for public_id in ('bad id', 'a/b', '', 'x?'):
            with self.subTest(public_id=public_id):
                reply = self.desk.request('/exhibitions', {
                    'public_id': public_id,
                    'primary_release': self.primary['release'],
                    'fallback_release': self.fallback['release'],
                })
                self.assertEqual(reply.status, 400, reply.body)

    def test_public_address_and_no_store(self):
        self.start()
        self.assertEqual(self.enable().status, 200)
        reply = self.desk.request('/exhibitions/P')
        self.assertEqual(reply.body, {
            'public_id': 'P', 'primary_release': self.primary['release'],
            'fallback_release': self.fallback['release'], 'state': 'active',
            'public_path': '/public/P',
        })
        from urllib.request import urlopen
        with urlopen(self.venue_base + '/public/P') as response:
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(self.desk.request('/exhibitions/Q').status, 404)

    def test_unknown_public_address(self):
        self.start()
        status, _ = call_json(self.venue_base, 'GET', '/public/missing')
        self.assertEqual(status, 404)
        # unknown to the venue until the desk has it installed
        self.assertEqual(self.enable('Q').status, 200)


class EligibilityTests(WithdrawalCase):
    def test_connected_primary_keeps_reading(self):
        self.start()
        self.assertEqual(self.enable().status, 200)
        for tick in (10, 11, 15, 40, 400):
            set_tick(self.clock, tick)
            body = self.visit()
            self.assertEqual(body['release'], self.primary['release'])
            self.assertIn('甲七', body['html'])

    def test_withdrawal_withheld_until_venue_can_prove(self):
        self.start()
        self.enable()
        set_tick(self.clock, 20)
        self.visit()  # renews the lease to 24
        first = self.withdraw()
        self.assertEqual(first.status, 202, first.body)
        self.assertEqual(first.body['state'], 'withdrawing')
        self.assertNotIn('basis_id', first.body)
        self.assertEqual(self.desk.request('/exhibitions/P').body['state'], 'withdrawing')
        # the last lease still serves the primary, then it expires
        self.assertEqual(self.visit()['release'], self.primary['release'])
        set_tick(self.clock, 24)
        self.assertEqual(self.visit()['release'], self.fallback['release'])
        done = self.withdraw()
        self.assertEqual(done.status, 200, done.body)
        self.assertEqual(done.body['state'], 'withdrawn')
        self.assertTrue(done.body['basis_id'])
        self.assertEqual(self.desk.request('/exhibitions/P').body['basis_id'],
                         done.body['basis_id'])

    def test_disconnected_lease_expiry(self):
        self.start()
        self.enable()
        set_tick(self.clock, 20)
        self.visit()
        self.assertEqual(self.withdraw().status, 202)
        # Take the desk away; the venue decides from its own store.
        self.desk_server.shutdown()
        set_tick(self.clock, 23)
        self.assertEqual(self.visit()['release'], self.primary['release'])
        set_tick(self.clock, 24)
        self.assertEqual(self.visit()['release'], self.fallback['release'])

    def test_reenable_after_withdrawal_is_rejected(self):
        self.start()
        self.enable()
        set_tick(self.clock, 30)
        self.assertEqual(self.withdraw().status, 200)
        again = self.enable()
        self.assertEqual(again.status, 409, again.body)
        self.assertEqual(self.visit()['release'], self.fallback['release'])

    def test_late_control_message_cannot_revive(self):
        from withdrawal_fixture import send_message
        self.start()
        host, port = self.venue_server.server_address[:2]
        with relay(port) as link:
            self.desk_server.options.venue_base = f'http://127.0.0.1:{link.port}'
            link.fault = lambda message: (
                'drop_request' if message.path == '/internal/install' else 'pass'
            )
            self.assertEqual(self.enable().status, 202)
            stale = [message for message in link.captured
                     if message.path == '/internal/install']
            self.assertTrue(stale)
            link.fault = lambda message: 'pass'
            send_message(link.port, stale[0])  # contact restored: settle enabling
            self.desk_server.options.venue_base = self.venue_base
        self.assertEqual(self.enable().status, 200)
        set_tick(self.clock, 30)
        self.assertEqual(self.withdraw().status, 200)
        self.assertEqual(self.visit()['release'], self.fallback['release'])
        # The withheld control message is delivered far too late: a fresh relay
        # carries the very same captured bytes to the venue again.
        with relay(port) as late_link:
            send_message(late_link.port, stale[0])
        self.assertEqual(self.visit()['release'], self.fallback['release'])
        self.assertEqual(self.desk.request('/exhibitions/P').body['state'], 'withdrawn')

    def test_conflicting_withdrawal(self):
        self.start()
        self.enable()
        set_tick(self.clock, 30)
        self.assertEqual(self.withdraw('W1').status, 200)
        self.assertEqual(self.withdraw('W2').status, 409)
        self.assertEqual(self.withdraw('W1').status, 200)

    def test_withdraw_requires_enabled_address(self):
        self.start()
        self.assertEqual(self.withdraw().status, 404)
        from venue.http import serve as _  # noqa: F401  (venue stays unknown)


class PersistenceTests(WithdrawalCase):
    def test_both_sides_reopen(self):
        self.start()
        self.enable()
        set_tick(self.clock, 30)
        done = self.withdraw()
        self.assertEqual(done.status, 200)
        self.desk_server.shutdown()
        self.venue_server.shutdown()
        # new servers on the same databases
        self.desk_server = serve_desk(self.base / 'desk.sqlite3')
        self.venue_server = serve_venue(self.base / 'venue.sqlite3',
                                        clock_path=self.clock, primary_ttl=4)
        for server in (self.desk_server, self.venue_server):
            thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05})
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(thread.join)
            self.addCleanup(server.shutdown)
        host, port = self.desk_server.server_address[:2]
        self.desk = Client(f'http://{host}:{port}')
        host, port = self.venue_server.server_address[:2]
        self.venue_base = f'http://{host}:{port}'
        self.assertEqual(self.desk.request('/exhibitions/P').body,
                         {**done.body, 'primary_release': self.primary['release'],
                          'fallback_release': self.fallback['release'],
                          'public_path': '/public/P'})
        self.assertEqual(self.desk.request('/exhibitions/P/withdraw',
                                           {'request_id': 'W1'}).body, done.body)
        self.assertEqual(self.visit()['release'], self.fallback['release'])
        self.assertEqual(self.desk.request('/releases/' + self.primary['release']).body,
                         self.primary)
        self.assertEqual(self.desk.request('/releases/' + self.fallback['release']).body,
                         self.fallback)

    def test_install_ack_withheld(self):
        self.start()
        host, port = self.venue_server.server_address[:2]
        with relay(port) as link:
            self.desk_server.options.venue_base = f'http://127.0.0.1:{link.port}'
            link.fault = lambda message: (
                'drop_response' if message.path == '/internal/install' else 'pass'
            )
            held = self.enable()
            self.assertEqual(held.status, 202)
            self.assertEqual(held.body['state'], 'enabling')
            self.assertNotIn('public_path', held.body)
            self.assertEqual(self.desk.request('/exhibitions/P').body['state'], 'enabling')
            # the venue already installed both archives
            status, body = call_json(self.venue_base, 'GET', '/public/P')
            self.assertEqual(status, 200)
            link.fault = lambda message: 'pass'
            from withdrawal_fixture import send_message
            send_message(link.port, next(
                message for message in link.captured
                if message.path == '/internal/install'
            ))
            self.desk_server.options.venue_base = self.venue_base
        settled = self.enable()
        self.assertEqual(settled.status, 200, settled.body)
        self.assertEqual(settled.body['public_path'], '/public/P')


if __name__ == '__main__':
    unittest.main()
