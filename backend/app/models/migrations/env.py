from alembic import context

from app.models.database import mysql_engine
from app.models.schema import Base


with mysql_engine().connect() as connection:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
