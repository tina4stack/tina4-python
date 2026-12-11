# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tina4 Store Demo — runs on tina4stack/tina4-python:v3
#
# Build:  docker build -t tina4-store .
# Run:    docker run -p 7145:7145 tina4-store
# Browse: http://localhost:7145

FROM tina4stack/tina4-python:v3
WORKDIR /app

# Copy application code
COPY app.py .
COPY .env .
COPY migrations/ migrations/
COPY src/ src/

# Data directory for SQLite + sessions
RUN mkdir -p data data/sessions data/queue data/mailbox

EXPOSE 7146
# Liveness for Docker/Swarm (ADR-0046): GET /health with the Python already
# in the image. A non-2xx or a refused connection raises, which exits 1.
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os,sys,urllib.request as u; sys.exit(0 if u.urlopen('http://127.0.0.1:'+os.environ.get('PORT','7146')+'/health', timeout=2).status < 300 else 1)"]
CMD ["python", "app.py"]
