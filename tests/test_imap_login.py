"""IMAP ID after the login, against a real imapclient with a scripted server."""
import socketserver
import threading

import pytest
from imapclient import IMAPClient

from newskill.imap_login import sign_in


@pytest.fixture
def server():
    """Tiny IMAP server. Returns a function (capabilities, answer to ID) -> (port, received commands)."""
    running = []

    def _start(capabilities, id_answer="OK"):
        seen = []

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.wfile.write(b"* OK ready\r\n")
                for raw in self.rfile:
                    tag, command, *_rest = raw.decode().split()
                    seen.append(command.upper())
                    if command.upper() == "CAPABILITY":
                        self.wfile.write(f"* CAPABILITY IMAP4rev1 {capabilities}\r\n".encode())
                    if command.upper() == "ID":
                        self.wfile.write(b'* ID ("name" "test")\r\n')
                        self.wfile.write(f"{tag} {id_answer} done\r\n".encode())
                    else:
                        self.wfile.write(f"{tag} OK done\r\n".encode())

        srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        running.append(srv)
        return srv.server_address[1], seen

    yield _start
    for srv in running:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize("capabilities,answer,sent", [("ID", "OK", True), ("", "OK", False), ("ID", "NO", True)])
def test_id_is_sent_after_the_login_if_offered(server, capabilities, answer, sent):
    port, seen = server(capabilities, answer)
    client = IMAPClient("127.0.0.1", port=port, ssl=False, timeout=5)
    sign_in(client, "kim", "secret")
    client.noop()
    client.shutdown()
    assert ("ID" in seen) is sent
    assert "LOGIN" in seen and seen[-1] == "NOOP"
    if sent:
        assert seen.index("ID") > seen.index("LOGIN")
