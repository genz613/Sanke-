"""Run the auth service.  python -m server   (AUTH_JWT_SECRET required; DATABASE_URL, AUTH_HOST, AUTH_PORT optional).

Binds to 127.0.0.1 by default. For anything beyond this PC put it behind an HTTPS reverse proxy.
"""

import os

import uvicorn

from server.app import create_app, settings_from_env

if __name__ == "__main__":
    uvicorn.run(create_app(settings_from_env()), host=os.environ.get("AUTH_HOST", "127.0.0.1"),
                port=int(os.environ.get("AUTH_PORT", "8765")))
