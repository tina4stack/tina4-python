# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A line break in a mail field never leaves its header (mail_line_break_contract.json).

Every send goes through the real Messenger to a real local SMTP listener that
records each byte it is sent.
"""
import json
import socket
import threading
from pathlib import Path

import pytest

from tina4_python.messenger import Messenger

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "mail_line_break_contract.json").read_text(encoding="utf-8"))


class Listener:
    def __init__(self):
        self.received = b""
        self._server = socket.create_server(("127.0.0.1", 0))
        self.port = self._server.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                client, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client):
        in_data = False
        try:
            client.sendall(b"220 ready\r\n")
            for line in client.makefile("rb"):
                self.received += line
                if in_data:
                    if line == b".\r\n":
                        in_data = False
                        client.sendall(b"250 queued\r\n")
                elif line.upper().startswith(b"DATA"):
                    in_data = True
                    client.sendall(b"354 go\r\n")
                elif line.upper().startswith(b"QUIT"):
                    client.sendall(b"221 bye\r\n")
                    return
                else:
                    client.sendall(b"250 ok\r\n")
        except OSError:
            pass

    def close(self):
        self._server.close()


@pytest.fixture
def listener(monkeypatch):
    for name in ("TINA4_DEBUG", "TINA4_MAIL_REDIRECT_TO", "TINA4_MAIL_HOST"):
        monkeypatch.delenv(name, raising=False)
    server = Listener()
    yield server
    server.close()


def _send(listener, field=None, value=None):
    mailer = {"from_address": "a@b.test", "from_name": "Shop"}
    message = {"to": "v@x.test", "subject": "Hello", "body": "the body", "headers": {}}
    if field in mailer:
        mailer[field] = value
    elif field == "header_value":
        message["headers"] = {"X-Note": value}
    elif field == "header_name":
        message["headers"] = {value: "one"}
    elif field:
        message[field] = value
    return Messenger(host="127.0.0.1", port=listener.port, encryption="none", **mailer).send(**message)


def test_a_line_break_in_any_field_refuses_the_send_before_connecting(listener):
    for case in FIXTURE["refused"]:
        for line_break in FIXTURE["breaks"]:
            answer = _send(listener, case["field"], case["value"] + line_break + "X-Injected: 1")
            where = (case["field"], line_break, answer)
            assert answer["success"] is False, where
            assert case["refusal"] in answer["message"], where
            assert "line break" in answer["message"], where
    assert listener.received == b""


def test_an_attachment_name_with_a_line_break_is_refused(listener):
    answer = Messenger(host="127.0.0.1", port=listener.port, encryption="none", from_address="a@b.test").send(
        "v@x.test", "Hello", "the body",
        attachments=[{"filename": "a.txt\r\nX-Injected: 1", "content": b"x", "mime": "text/plain"}])
    assert answer["success"] is False
    assert "an attachment file name or type" in answer["message"]
    assert listener.received == b""


def test_a_folded_header_value_and_plain_values_still_send(listener):
    for case in FIXTURE["accepted"]:
        answer = _send(listener, "header_value", case["header_value"])
        assert answer["success"] is True, answer
        wire = listener.received.decode().split("\r\n")
        for line in case["wire"]:
            assert line in wire, (line, wire)
