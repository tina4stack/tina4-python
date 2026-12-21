# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from tina4_python.auth import is_identity_payload, valid_token


class AdminAuth:
    @staticmethod
    async def before_admin(request, response):
        token = request.session.get("token")
        payload = valid_token(token) if token else None
        # valid_token() also accepts the form token any page can carry.
        if not is_identity_payload(payload):
            return response.redirect("/login")

        if payload.get("role") != "admin":
            return response({"error": "Forbidden: admin access required"}, status_code=403)

        return request, response
