# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import time
import logging
from contextvars import ContextVar

logger = logging.getLogger("store")

# When this request started. A request has fixed attributes, so a hook keeps its
# own per-request value in a ContextVar.
started = ContextVar("request_started", default=None)


class RequestLogger:
    @staticmethod
    async def before_log(request, response):
        started.set(time.time())
        logger.info(f"--> {request.method} {request.url}")
        return request, response

    @staticmethod
    async def after_log(request, response):
        duration = (time.time() - (started.get() or time.time())) * 1000
        logger.info(f"<-- {request.method} {request.url} {response.status_code} {duration:.1f}ms")
        return None   # keep the response
