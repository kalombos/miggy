from collections import namedtuple
from collections.abc import Callable
from contextlib import nullcontext
from enum import Enum, auto
from typing import Any

import peewee as pw
from playhouse.migrate import Operation

from miggy import LOGGER, MigrateHistory
from miggy.schema import SchemaMigrator
from miggy.state import State
from miggy.types import ModelCls
from miggy.utils import (
    ModelIndex,
    indexes_state,
    resolve_field,
)

RunPythonF = Callable[["SchemaMigrator", "State"], None]


class Dependency(namedtuple("Dependency", "model_name field_name type")):
    """
    A dependency of a migrate operation on other operations of the same
    migration, used by the autodetector to order operations. An operation
    with this dependency is executed AFTER the operations it matches
    (see MigrationAutodetector.check_dependency). field_name is None for
    model-level dependencies.
    """

    class Type(Enum):
        # Matches RemovePrimaryKeyConstraint(model), and RemoveField/AlterField
        # of the old pk field. Used to remove the pk constraint before creating
        # the new pk field or removing/altering the old pk field.
        REMOVE_PK = auto()
        # Matches AddField(model, field_name). Used to create a field before
        # operations that need it (e.g. AddPrimaryKeyConstraint on that field).
        CREATE_FIELD = auto()
        # Matches CreateModel(model). Used to create a model after the models
        # it references (via FK fields), and to create FK fields after the
        # referenced model is created.
        CREATE_MODEL = auto()
        # Matches DropIndex(model). Used to drop indexes before any other
        # operation on the model (highest priority).
        DROP_INDEX = auto()
        # Matches RemoveCheckConstraint(model). Used to drop check constraints
        # before any other operation on the model (highest priority).
        DROP_CHECK_CONSTRAINT = auto()
        # Matches all operations that modify the model structure: RenameTable,
        # AddField, RemoveField, AlterField, AddPrimaryKeyConstraint and
        # RemovePrimaryKeyConstraint. Used to create indexes and check
        # constraints after all other operations on the model (lowest priority).
        MODIFY_MODEL = auto()
        # Matches RemoveModel(model). Used to remove a model only after the
        # models that reference it (children are dropped before parents).
        REMOVE_MODEL = auto()


class MigrateOperation:
    """
    Base class for a migrate operation
    """

    def __new__(cls, *args, **kwargs):
        self = object.__new__(cls)
        self._constructor_args = (args, kwargs)
        return self

    @property
    def deps(self) -> list[Dependency]:
        # Workaround to avoid initializing deps in the constructor
        # and calling super() in every MigrateOperation subclass.
        if not hasattr(self, "_deps"):
            self._deps: list[Dependency] = []
        return self._deps

    def get_operation_call(self) -> str:
        return f"operations.{self.__class__.__name__}"

    def deconstruct(self):
        """
        Return a 3-tuple of class import path (or just name if it lives
        under django.db.migrations), positional arguments, and keyword
        arguments.
        """
        return (
            self.get_operation_call(),
            self._constructor_args[0],
            self._constructor_args[1],
        )

    def state_forwards(self, state: State) -> None:
        """
        Take the state from the previous migration, and mutate it
        so that it matches what this migration would perform.
        """

        raise NotImplementedError

    def database_forwards(
        self, schema_migrator: "SchemaMigrator", from_state: State, to_state: State
    ) -> list[Operation] | list[Callable]:
        """
        Perform the mutation on the database schema in the normal
        (forwards) direction.
        The method MUST NOT mutate provided states.
        """
        raise NotImplementedError


class RunPython(MigrateOperation):
    """
    Allows to run custom Python code. **func** should be callable object that accept two arguments;
    the first is an instance of :class:`SchemaMigrator` and the second  is an instance of :class:`State`

    Example::

        def save_user(schema_migrator: SchemaMigrator, current_state: State):
            User = current_state["user"]
            User(
                first_name="First",
                last_name="Last",
            ).save()

        migrator.add_operaion(RunPython(save_user))
    """

    def __init__(self, func: RunPythonF) -> None:
        self.func = func

    def state_forwards(self, state: State) -> None:
        pass

    def database_forwards(
        self, schema_migrator: "SchemaMigrator", from_state: State, to_state: State
    ) -> list[Operation] | list[Callable]:
        return [lambda: self.func(schema_migrator, from_state)]


class RunSql(MigrateOperation):
    """
    Allows running of arbitrary SQL on the database -
    useful for more advanced features of database backends that Miggy doesn’t support directly.

    Example::

        migrator.add_operation(
            RunSql(
                'INSERT INTO "user" ("first_name", "last_name") VALUES (%s, %s)',
                (
                    "First",
                    "Last",
                ),
            )
        )
    """

    def __init__(self, sql: str, params: tuple[Any, ...] | None = None) -> None:
        self.sql = sql
        self.params = params

    def state_forwards(self, state: State) -> None:
        pass

    def database_forwards(
        self, schema_migrator: "SchemaMigrator", from_state: State, to_state: State
    ) -> list[Operation] | list[Callable]:
        return [schema_migrator.sql(self.sql, self.params)]


class CreateModel(MigrateOperation):
    """
    Creates a new model in the :class:`State` and a corresponding table in the database to match it.
    """

    def __init__(self, name: str, fields: dict[str, pw.Field], meta: dict[str, Any]) -> None:
        self.name = name
        self.fields = fields
        self.meta = meta

    def state_forwards(self, state: State) -> None:
        state.add_model(self.name, self.fields, self.meta)

    def database_forwards(
        self, schema_migrator: "SchemaMigrator", from_state: State, to_state: State
    ) -> list[Callable]:
        model = to_state[self.name]
        return [schema_migrator.create_table(model)]


class RemoveModel(MigrateOperation):
    """
    Deletes the model from the :class:`State` and its table from the database.
    """

    def __init__(self, model_name: str) -> None:
        self.model_name = model_name

    def state_forwards(self, state: State) -> None:
        state.remove_model(self.model_name)

    def database_forwards(
        self, schema_migrator: "SchemaMigrator", from_state: State, to_state: State
    ) -> list[Callable]:
        model = from_state[self.model_name]
        return [schema_migrator.drop_table(model)]


class AddIndex(MigrateOperation):
    """
    Creates an index in the database table for the model with model_name.
    The index will be saved in **Model._meta.indexes_state** dict
    """

    def __init__(
        self,
        model_name: str,
        *fields: str,
        name: str,
        unique: bool = False,
        where: pw.SQL | None = None,
        safe: bool = False,
        concurrently: bool = False,
    ) -> None:
        self.model_name = model_name
        self.fields = fields
        self.unique = unique
        self.where = where
        self.name = name
        self.safe = safe
        self.concurrently = concurrently
        self._index: ModelIndex | None = None

    def build_index(self, model: ModelCls) -> ModelIndex:
        if not self._index:
            self._index = ModelIndex(
                model=model,
                fields=[resolve_field(model, f) for f in self.fields],
                unique=self.unique,
                where=self.where,
                name=self.name,
                safe=self.safe,
                concurrently=self.concurrently,
            )
        return self._index

    def state_forwards(self, state: State) -> None:
        model = state[self.model_name]
        model_index = self.build_index(model)
        indexes_state(model)[model_index._name] = model_index  # type: ignore[attr-defined]

    def database_forwards(
        self, schema_migrator: "SchemaMigrator", from_state: State, to_state: State
    ) -> list[Operation]:
        model = to_state[self.model_name]
        model_index = self.build_index(model)
        return [schema_migrator.add_model_index(model_index)]


class DropIndex(MigrateOperation):
    """
    Removes the index named name from the model with model_name.
    """

    def __init__(self, model_name: str, name: str) -> None:
        self.model_name = model_name
        self.name = name

    def state_forwards(self, state: State) -> None:
        model = state[self.model_name]
        del indexes_state(model)[self.name]

    def database_forwards(
        self, schema_migrator: "SchemaMigrator", from_state: State, to_state: State
    ) -> list[Operation]:
        model = from_state[self.model_name]
        return [schema_migrator.drop_index(model._meta.table_name, self.name)]


class RenameTable(MigrateOperation):
    """
    Renames the model from the old name to a new one.
    It also renames all single-column indexes, if they exist.

    **Warning:**

    This operation does not rename indexes created via the **Meta** class or the **add_index()** method.
    You should explicitly specify index names if you plan to use this operation.
    Otherwise, you will be prompted to recreate the indexes with a new name in the next migration.
    """

    def __init__(self, model_name: str, new_table_name: str) -> None:
        self.model_name = model_name
        self.new_table_name = new_table_name

    def state_forwards(self, state: State) -> None:
        model = state[self.model_name]
        model._meta.table_name = self.new_table_name

    def database_forwards(
        self, schema_migrator: "SchemaMigrator", from_state: State, to_state: State
    ) -> list[Callable]:
        """Rename table in database."""
        old_model = from_state[self.model_name]
        new_model = to_state[self.model_name]
        ops = [schema_migrator.rename_table(old_model._meta.table_name, self.new_table_name)]
        for old_field in old_model._meta.sorted_fields:
            new_field = getattr(new_model, old_field.name)
            ops.append(schema_migrator.resolve_single_index_name(old_field, new_field))
        return ops


class AddField(MigrateOperation):
    """
    Add a field to a model.
    """

    def __init__(self, model_name: str, name: str, field: pw.Field) -> None:
        self.model_name = model_name
        self.name = name
        self.field = field

    def state_forwards(self, state: State) -> None:
        state.add_field(self.model_name, self.name, self.field)

    def database_forwards(
        self, schema_migrator: "SchemaMigrator", from_state: State, to_state: State
    ) -> list[Operation]:
        model = to_state[self.model_name]
        field = model._meta.fields[self.name]
        return [schema_migrator.add_field(field)]


class AlterField(MigrateOperation):
    """
    Alter a field for a model.
    """

    def __init__(self, model_name: str, name: str, field: pw.Field) -> None:
        self.model_name = model_name
        self.name = name
        self.field = field

    def state_forwards(self, state: State) -> None:
        state.add_field(self.model_name, self.name, self.field)

    def database_forwards(
        self, schema_migrator: "SchemaMigrator", from_state: State, to_state: State
    ) -> list[Operation]:
        name = self.name
        old_field = from_state[self.model_name]._meta.fields[name]
        field = to_state[self.model_name]._meta.fields[name]
        return [schema_migrator.alter_field(old_field, field)]


class RemoveField(MigrateOperation):
    """
    Remove a field from a model
    """

    def __init__(self, model_name: str, name: str) -> None:
        self.model_name = model_name
        self.name = name

    def state_forwards(self, state: State) -> None:
        state.remove_field(self.model_name, self.name)

    def database_forwards(
        self, schema_migrator: "SchemaMigrator", from_state: State, to_state: State
    ) -> list[Operation]:

        model = from_state[self.model_name]
        field = model._meta.fields[self.name]
        return [schema_migrator.drop_column(model._meta.table_name, field.column_name, cascade=False)]


class RenameField(MigrateOperation):
    """
    Changes a field’s name (and, unless **column_name** is set, its column name).
    It also renames a single-column indexe, if it exists.

    **Warning:**

    This operation does not rename indexes created via the **Meta** class or the **add_index()** method.
    You should explicitly specify index names if you plan to use this operation.
    Otherwise, you will be prompted to recreate the index with a new name in the next migration.
    """

    def __init__(self, model_name: str, old_name: str, new_name: str) -> None:
        self.model_name = model_name
        self.old_field_name = old_name
        self.new_field_name = new_name

    def state_forwards(self, state: State) -> None:
        state.rename_field(self.model_name, self.old_field_name, self.new_field_name)

    def database_forwards(
        self, schema_migrator: "SchemaMigrator", from_state: State, to_state: State
    ) -> list[Operation]:
        old_model = from_state[self.model_name]
        new_model = to_state[self.model_name]
        old_field = old_model._meta.fields[self.old_field_name]
        new_field = new_model._meta.fields[self.new_field_name]
        return [schema_migrator.resolve_rename_field(new_model._meta.table_name, old_field, new_field)]


class ChangeNullable(MigrateOperation):
    def __init__(self, model_name: str, *names: str, is_null: bool) -> None:
        self.model_name = model_name
        self.names = names
        self.is_null = is_null

    def state_forwards(self, state: State) -> None:
        model = state[self.model_name]
        for name in self.names:
            field = model._meta.fields[name]
            field.null = self.is_null

    def database_forwards(
        self, schema_migrator: "SchemaMigrator", from_state: State, to_state: State
    ) -> list[Operation]:
        ops = []
        model = to_state[self.model_name]
        for name in self.names:
            field = model._meta.fields[name]
            _operation = schema_migrator.drop_not_null if self.is_null else schema_migrator.add_not_null
            ops.append(_operation(model._meta.table_name, field.column_name))
        return ops


class AddCheckConstraint(MigrateOperation):
    """Add a check constraint."""

    def __init__(self, model_name: str, name: str, constraint: str) -> None:
        self.model_name = model_name
        self.name = name
        self.constraint = constraint

    def state_forwards(self, state: State) -> None:
        state.add_check_constraint(self.model_name, self.name, self.constraint)

    def database_forwards(
        self, schema_migrator: "SchemaMigrator", from_state: State, to_state: State
    ) -> list[Operation]:
        table_name = to_state[self.model_name]._meta.table_name
        return [schema_migrator.add_check_constraint(table_name, self.name, self.constraint)]


class RemoveCheckConstraint(MigrateOperation):
    """Remove a check constraint."""

    def __init__(self, model_name: str, name: str) -> None:
        self.model_name = model_name
        self.name = name

    def state_forwards(self, state: State) -> None:
        state.remove_check_constraint(self.model_name, self.name)

    def database_forwards(
        self, schema_migrator: "SchemaMigrator", from_state: State, to_state: State
    ) -> list[Operation]:
        table_name = to_state[self.model_name]._meta.table_name
        return [schema_migrator.drop_constraint(table_name, self.name)]


class AddPrimaryKeyConstraint(MigrateOperation):
    """Add a primary key constraint."""

    def __init__(self, model_name: str, *fields: str) -> None:
        self.model_name = model_name
        self.fields = fields

    def state_forwards(self, state: State) -> None:
        state.add_composite_key(self.model_name, pw.CompositeKey(*self.fields))

    def database_forwards(
        self, schema_migrator: "SchemaMigrator", from_state: State, to_state: State
    ) -> list[Operation]:
        model = to_state[self.model_name]
        columns = [model._meta.fields[f].column_name for f in self.fields]
        return [schema_migrator.add_primary_key_constraint(model._meta.table_name, *columns)]


class RemovePrimaryKeyConstraint(MigrateOperation):
    """Remove a primary key constraint."""

    def __init__(self, model_name: str) -> None:
        self.model_name = model_name

    def state_forwards(self, state: State) -> None:
        state.remove_composite_key(self.model_name)

    def database_forwards(
        self, schema_migrator: "SchemaMigrator", from_state: State, to_state: State
    ) -> list[Operation]:
        model = from_state[self.model_name]
        return [schema_migrator.drop_primary_key_constraint(model._meta.table_name)]


class Migration:
    # Whether to wrap the whole migration in a transaction.
    atomic = True

    # Fake-apply the migration if all its tables already exist.
    # If any table is missing, apply the migration normally.
    # Only works for the first migration.
    fake_initial = False

    # Fake-apply the migration if the migration history contains any records.
    # Apply the migration normally if the migration history is empty.
    # Only works for the first migration.
    squash = False

    forward: list[MigrateOperation] = []
    backward: list[MigrateOperation] = []

    def __init__(
        self,
        state: State,
        name: str,
        schema_migrator: SchemaMigrator,
        migrate_model: type[MigrateHistory],
    ) -> None:
        self.state = state
        self.name = name
        self.schema_migrator = schema_migrator
        self.migrate_model = migrate_model
        assert not self.squash or self.is_first, "Squash migration name must start with 001."
        assert not self.fake_initial or self.is_first, "Fake-initial migration name must start with 001."

    @property
    def is_first(self) -> bool:
        return self.name[:3] == "001"

    def add_operation(self, op: MigrateOperation) -> list[Operation | Callable]:
        operations: list[Operation | Callable] = []
        self.state.create_snapshot()
        op.state_forwards(self.state)
        from_state = self.state.pop_snapshot()
        operations.extend(op.database_forwards(self.schema_migrator, from_state, self.state))
        return operations

    def add_operations(self, backward: bool) -> list[Operation | Callable]:
        operations = []
        ops = self.backward if backward else self.forward
        for op in ops:
            operations.extend(self.add_operation(op))
        return operations

    def run_operations(self, operations: list[Operation | Callable]) -> None:
        for op in operations:
            if isinstance(op, Operation):
                if hasattr(op, "fn"):
                    fn = op.fn
                else:
                    fn = op.method  # peewee < 4.4
                name = fn if isinstance(fn, str) else fn.__name__
                LOGGER.info("%s %s", name, op.args)
                op.run()
            else:
                op()

    def check_all_models_created(self) -> bool:
        db = self.schema_migrator.database
        return all(db.table_exists(model._meta.table_name) for model in self.state.values())

    def has_history(self) -> bool:
        return self.migrate_model.select().exists()

    def resolve_change_schema(self, change_schema: bool, backward: bool) -> bool:
        if change_schema and not backward:
            if self.fake_initial and self.check_all_models_created():
                change_schema = False
            if self.squash and self.has_history():
                change_schema = False
        return change_schema

    def apply(self, change_schema: bool, change_history: bool, backward: bool) -> None:
        operations = self.add_operations(backward)

        change_schema = self.resolve_change_schema(change_schema, backward)
        atomic = self.schema_migrator.database.atomic() if self.atomic and change_schema else nullcontext()

        with atomic:
            if change_history:
                if self.squash:
                    self.clear_history()
                self.change_history(self.name, backward)
            if change_schema:
                self.run_operations(operations)

    def clear_history(self) -> None:
        self.migrate_model.delete().execute()

    def change_history(self, name: str, backward: bool) -> None:
        if backward:
            self.migrate_model.delete().where(self.migrate_model.name == name).execute()
        else:
            self.migrate_model.create(name=name)
