"""Base class for repositories that work with an async database session."""

from sqlalchemy.ext.asyncio import AsyncSession


class BaseRepository:
    """Share the current request's database session with a repository."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
