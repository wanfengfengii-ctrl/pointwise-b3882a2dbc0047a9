import json
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPConnection, RemoteDisconnected
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock, Thread

from demo import equal, expect
from tests.support import running_service


@dataclass(frozen=True)
class Message:
    method: str
    path: str
    headers: tuple
    body: bytes


@dataclass(frozen=True)
class Response:
    status: int
    headers: tuple
    body: bytes


EXCLUDED_HEADERS = {"connection", "content-length", "host", "keep-alive", "transfer-encoding"}


def end_to_end(headers):
    excluded = set(EXCLUDED_HEADERS)
    for name, value in headers:
        if name.lower() == "connection":
            excluded.update(token.strip().lower() for token in value.split(","))
    return tuple((name, value) for name, value in headers if name.lower() not in excluded)


def send_message(port, message):
    connection = HTTPConnection("127.0.0.1", port, timeout=4)
    try:
        connection.request(message.method, message.path, body=message.body,
                           headers=dict(end_to_end(message.headers)))
        reply = connection.getresponse()
        return Response(reply.status, end_to_end(reply.getheaders()), reply.read())
    finally:
        connection.close()


class Link:
    def __init__(self):
        self.captured = []
        self.fault = lambda message: "pass"
        self.lock = Lock()

    def receive(self, message):
        with self.lock:
            self.captured.append(message)
            return self.fault(message)


@contextmanager
def relay(target_port):
    link = Link()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def handle_message(self):
            self.close_connection = True
            if self.headers.get("Transfer-Encoding") is not None:
                self.send_error(400, "fixture requires Content-Length")
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 0:
                    raise ValueError("negative length")
            except ValueError:
                self.send_error(400, "invalid Content-Length")
                return
            body = self.rfile.read(length)
            message = Message(self.command, self.path, tuple(self.headers.items()), body)
            mode = link.receive(message)
            if mode == "drop_request":
                return
            if mode not in {"pass", "drop_response"}:
                self.send_error(500, "unknown fixture mode")
                return
            try:
                reply = send_message(target_port, message)
            except OSError:
                self.send_error(502, "fixture target unavailable")
                return
            if mode == "drop_response":
                return
            self.send_response_only(reply.status)
            for name, value in reply.headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(reply.body)))
            self.end_headers()
            self.wfile.write(reply.body)

        do_GET = handle_message
        do_POST = handle_message

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        link.port = server.server_port
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield link
        finally:
            server.shutdown()
            thread.join()


def set_tick(path, tick):
    if type(tick) is not int or tick < 0:
        raise ValueError("expected a nonnegative integer tick")
    if path.exists() and tick < int(path.read_text(encoding="ascii")):
        raise ValueError("fixture clock cannot go backwards")
    pending = path.with_suffix(path.suffix + ".next")
    pending.write_text(f"{tick}\n", encoding="ascii")
    pending.replace(path)


def sample_releases(client):
    asset = expect(client, 201, "/assets", {
        "name": "借展说明", "kind": "text", "body": "馆内档案",
    })
    draft = expect(client, 201, "/templates/drafts", {
        "title": "借展说明",
        "slots": [{"key": "main", "label": "正文", "default": "甲七", "width": 16, "max_lines": 1}],
    })
    template = expect(client, 201, f"/templates/drafts/{draft['draft']}/publish", {})
    state = expect(client, 201, "/signs", {"template": template["template"], "assets": [asset["revision"]]})
    base = "/signs/" + state["sign"]

    def issue(revision):
        proof = expect(client, 201, base + "/proofs", {"revision": revision})
        issued = expect(client, 201, base + "/releases", {"proof": proof["proof"]})
        return expect(client, 200, "/releases/" + issued["release"])

    primary = issue(state["revision"])
    updated = expect(client, 200, base + "/edits", {
        "op": "write", "key": "main", "text": "馆内资料暂不展出",
    })
    return primary, issue(updated["revision"])


def main():
    with TemporaryDirectory() as directory:
        db = Path(directory) / "archive.sqlite3"
        clock = Path(directory) / "clock.txt"
        set_tick(clock, 10)
        set_tick(clock, 14)
        equal(int(clock.read_text(encoding="ascii")), 14)
        with running_service(db) as client:
            primary, fallback = sample_releases(client)
            equal(primary["source"]["sign"], fallback["source"]["sign"])
            equal(primary["release"] != fallback["release"], True)
            equal("甲七" in primary["html"], True)
            equal("馆内资料暂不展出" in fallback["html"], True)
        with running_service(db) as client:
            target_port = int(client.base.rsplit(":", 1)[1])
            with relay(target_port) as link:
                request = Message("GET", "/releases/" + primary["release"], (), b"")
                link.fault = lambda message: "drop_response"
                try:
                    send_message(link.port, request)
                except RemoteDisconnected:
                    pass
                else:
                    raise AssertionError("fixture did not drop the first response")
                link.fault = lambda message: "pass"
                reply = send_message(link.port, link.captured[0])
                equal(reply.status, 200)
                equal(json.loads(reply.body), primary)
            equal(expect(client, 200, "/releases/" + fallback["release"]), fallback)
        print(json.dumps({"sample_archives": [primary, fallback], "fixture_tick": 14}, ensure_ascii=False))


if __name__ == "__main__":
    main()
