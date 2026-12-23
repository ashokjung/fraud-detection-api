import asyncio

from alembic import context
from sqlalchemy import Connection, text

from app.config import get_settings
from app.infrastructure.db.models import Base
from app.infrastructure.db.session import create_engine


def run(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=Base.metadata, compare_type=True)
    with context.begin_transaction():
        # Give up quickly when a table is busy, instead of blocking every query that queues behind the migration.
        connection.execute(text("SET LOCAL lock_timeout = '5s'"))
        connection.execute(text("SET LOCAL statement_timeout = 0"))
        connection.execute(text("SELECT pg_advisory_xact_lock(7301002)"))  # one migration at a time
        context.run_migrations()


async def main() -> None:
    engine = create_engine(get_settings(), pool_size=1)
    async with engine.connect() as connection:
        await connection.run_sync(run)
    await engine.dispose()


asyncio.run(main())
