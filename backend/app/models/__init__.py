"""ORM tables. Import everything here so Alembic sees the full metadata."""
from app.models.tables import *  # noqa: F401,F403
from app.database.base import Base  # noqa: F401
