"""The migrations as files: one line from the first to the last. That they run
is checked on Postgres, not here."""

from pathlib import Path

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect

from app.models.link import LinkOperation


def _scripts() -> ScriptDirectory:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parents[1] / "alembic"))
    return ScriptDirectory.from_config(config)


def test_there_is_one_migration_head():
    """Two branches with a migration each: after the merge one of them has to
    name the other as its down_revision."""
    assert len(_scripts().get_heads()) == 1


def test_the_models_have_their_migration():
    migration = _scripts().get_revision("017").module
    table = LinkOperation.__table__
    with create_engine("sqlite://").begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            made = inspect(connection)
            assert {c["name"]: c["nullable"] for c in made.get_columns("link_operations")} == {
                c.name: c.nullable for c in table.columns
            }
            assert made.get_pk_constraint("link_operations")["constrained_columns"] == ["op"]
            assert [(i["name"], i["column_names"]) for i in made.get_indexes("link_operations")] == [
                (i.name, [c.name for c in i.columns]) for i in table.indexes
            ]
            migration.downgrade()
            assert inspect(connection).get_table_names() == []
