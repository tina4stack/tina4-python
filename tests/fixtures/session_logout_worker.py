# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""One process of tests/test_session_logout_contract.py. The store comes from the
environment, as it does for an application."""

import json
import os
import sys
import time

sys.path.insert(0, os.getcwd())

from tina4_python.session import Session  # noqa: E402

mode = sys.argv[1]
if mode == "seed":
    ids = []
    for _ in range(int(sys.argv[2])):
        session = Session()
        session.start()
        session.set("user", "alice")
        if not session.save():
            sys.exit("the session was not stored")
        ids.append(session.session_id)
    print(json.dumps(ids))
    sys.exit()

ids = sys.argv[2].split(",")


def resume(session_id):
    session = Session()
    session.start(session_id)
    return session if session.get("user") == "alice" else None


if mode == "read":
    print(json.dumps([session_id for session_id in ids if resume(session_id)]))
    sys.exit()

slot = float(sys.argv[3])
resume("0" * 32)  # connect before the clock starts
print("READY", flush=True)
start = float(sys.stdin.readline())
saves = 0
for index, session_id in enumerate(ids):
    begins = start + index * slot
    if mode == "logout":
        time.sleep(max(0.0, begins + slot / 2 - time.time()))
        session = resume(session_id)
        if session:
            session.destroy()
        continue
    time.sleep(max(0.0, begins - time.time()))
    while time.time() < begins + slot:
        session = resume(session_id)
        if session is None:
            break
        saves += 1
        session.set("saves", saves)
        session.save()
print(json.dumps(saves))
