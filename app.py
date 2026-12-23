"""Vercel ASGI entry point for the shared desktop authorization service."""

from sqlalchemy.engine import make_url

from server.app import create_app, settings_from_env

settings = settings_from_env()
database_url = make_url(settings.database_url)
if database_url.drivername not in {"postgres", "postgresql", "postgresql+psycopg"}:
    raise RuntimeError("Set DATABASE_URL to a PostgreSQL connection URL.")

settings.database_url = database_url.set(drivername="postgresql+psycopg").render_as_string(hide_password=False)
settings.behind_vercel = True        # rate limits use the client address Vercel sets
app = create_app(settings)
