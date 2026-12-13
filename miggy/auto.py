from collections.abc import Sequence
from functools import lru_cache
from graphlib import TopologicalSorter
from typing import Any, NamedTuple

import peewee as pw

from miggy.deconstructor import ModelDeconstructor, fields_not_equal
from miggy.operations import (
    AddCheckConstraint,
    AddField,
    AddIndex,
    AddPrimaryKeyConstraint,
    AlterField,
    CreateModel,
    Dependency,
    DropIndex,
    MigrateOperation,
    RemoveCheckConstraint,
    RemoveField,
    RemoveModel,
    RemovePrimaryKeyConstraint,
    RenameTable,
)
from miggy.state import State
from miggy.utils import ModelIndex, extract_check_meta, indexes_state, resolve_field

from .types import ModelCls

INDENT = "    "
NEWLINE = "\n" + INDENT


class IndexMeta(NamedTuple):
    model: str
    fields: tuple[str, ...]
    name: str
    unique: bool = False
    where: str | None = None

    def as_operation(self) -> AddIndex:
        kwargs: dict[str, Any] = {}

        if self.unique:
            kwargs["unique"] = True

        if self.where is not None:
            kwargs["where"] = pw.SQL(self.where)

        op = AddIndex(self.model, *self.fields, name=self.name, **kwargs)
        # Creating an index has the lowest priority, so it must be executed
        # after all other operations on the model.
        op.deps.append(Dependency(self.model, None, Dependency.Type.MODIFY_MODEL))
        return op


class IndexMetaExtractor:
    def __init__(self, model_cls: ModelCls, index_obj: ModelIndex) -> None:
        self.model_cls = model_cls
        self.index_obj = index_obj

    def resolve_where(self, where: pw.Node | None) -> None | str:
        if isinstance(where, pw.SQL):
            if where.params is not None:
                raise NotImplementedError(
                    "SQL object with params for where condition is not suported. Use SQL object without params instead."
                )
            return where.sql
        if where is None:
            return None
        raise NotImplementedError(
            f"{type(where)} for where condition is not suported. Use SQL object without params instead."
        )

    def validate_fields(self, model_index: pw.ModelIndex) -> None:
        for f in model_index._expressions:  # type: ignore[attr-defined]
            if not isinstance(f, pw.Field):
                raise NotImplementedError(f"{type(f)} for ModelIndex.field is not suported. Use Field object instead.")

    def serialize(self) -> IndexMeta:
        model_index = self.index_obj
        self.validate_fields(model_index)
        return IndexMeta(
            self.model_cls._meta.name,
            tuple(f.name for f in model_index._expressions),  # type: ignore[attr-defined]
            unique=model_index._unique,  # type: ignore[attr-defined]
            where=self.resolve_where(model_index._where),  # type: ignore[attr-defined]
            name=model_index._name,  # type: ignore[attr-defined]
        )


def extract_index_meta(model_cls: ModelCls) -> list[IndexMeta]:
    rebuild_indexes(model_cls)
    indexes = indexes_state(model_cls).values()
    return [IndexMetaExtractor(model_cls, i).serialize() for i in indexes]


def rebuild_indexes(model_cls: ModelCls) -> None:
    def resolve_fields(fields: Sequence[Any]) -> tuple[str | pw.Field, ...]:
        _fields = []
        for field in fields:
            if isinstance(field, str):
                field = resolve_field(model_cls, field)
            if isinstance(field, pw.Field):
                _fields.append(field)
            else:
                raise NotImplementedError
        return tuple(_fields)

    for index_obj in model_cls._meta.indexes:
        # Advanced Indexes
        # https://docs.peewee-orm.com/en/latest/peewee/models.html#advanced-index-creation
        if isinstance(index_obj, pw.ModelIndex):
            indexes_state(model_cls)[index_obj._name] = index_obj  # type: ignore[attr-defined,assignment]

        # Multi-column indexes
        # https://docs.peewee-orm.com/en/latest/peewee/models.html#multi-column-indexes
        elif isinstance(index_obj, (list, tuple)):
            fields, unique = index_obj
            model_index = ModelIndex(model_cls, resolve_fields(fields), unique=unique)  # type: ignore[attr-defined,arg-type]
            indexes_state(model_cls)[model_index._name] = model_index  # type: ignore[attr-defined]
        else:
            raise NotImplementedError(
                f"{type(index_obj)} as Index is not suported. Use ModelIndex, list or tuple instead."
            )
    model_cls._meta.indexes = []


def diff_indexes_from_meta(current: ModelCls, prev: ModelCls) -> tuple[list[AddIndex], list[DropIndex]]:
    create_changes = []
    drop_changes = []
    current_indexes = extract_index_meta(current)
    prev_indexes = extract_index_meta(prev)

    # Iterate in index definition order to keep the generated operations
    # deterministic (sets of index metas are not ordered).
    current_set = set(current_indexes)
    prev_set = set(prev_indexes)
    for index_meta in current_indexes:
        if index_meta not in prev_set:
            create_changes.append(index_meta.as_operation())
    for index_meta in prev_indexes:
        if index_meta not in current_set:
            drop_changes.append(DropIndex(prev._meta.name, index_meta.name))
    return create_changes, drop_changes


def _drop_deps(model_name: str) -> list[Dependency]:
    """Deps to run an operation after all index and check constraint drops on the model."""
    return [
        Dependency(model_name, None, Dependency.Type.DROP_INDEX),
        Dependency(model_name, None, Dependency.Type.DROP_CHECK_CONSTRAINT),
    ]


def _field_ref_model_name(field: pw.Field) -> str | None:
    """Name of the model referenced by a non-deferred FK field, or None."""
    if not isinstance(field, pw.ForeignKeyField) or getattr(field, "deferred", False):
        return None
    rel_model = field.rel_model
    if rel_model is None:
        return None
    if isinstance(rel_model, type) and issubclass(rel_model, pw.Model):
        return rel_model._meta.name
    return str(rel_model).lower()


def _referenced_models(model: ModelCls) -> list[str]:
    """Names of the models referenced by the FK fields of the given model (excluding itself)."""
    names: list[str] = []
    for field in model._meta.fields.values():
        if (name := _field_ref_model_name(field)) and name != model._meta.name and name not in names:
            names.append(name)
    return names


def _referencing_models(state: State, model_name: str) -> list[str]:
    """Names of the models in the state that have FK fields to the given model."""
    names: list[str] = []
    for name, model in state.items():
        if name == model_name:
            continue
        if any(_field_ref_model_name(field) == model_name for field in model._meta.fields.values()):
            names.append(name)
    return names


class OperationTopologicalSorter(TopologicalSorter):
    """
    TopologicalSorter with a deterministic order of independent (mutually
    ready) operations. TopologicalSorter itself keeps ready nodes in a set,
    so their order is arbitrary (hash-based) and not stable across runs.

    Ready operations are sorted by their deconstructed form, so the order
    depends only on the operations' content. This relies on every operation
    keeping a unique string (model_name/name) before any value whose repr
    may embed memory addresses (e.g. pw.SQL has no custom __repr__).
    """

    def get_ready(self):
        return sorted(super().get_ready(), key=lambda op: str(op.deconstruct()))


def _get_primary_keys(m: ModelCls):
    meta = m._meta
    if meta.composite_key:
        return meta.primary_key.field_names  # type: ignore[union-attr]
    if meta.primary_key is not False:
        return meta.primary_key.name
    return None


class MigrationAutodetector:
    def __init__(self, from_state: State, to_state: State) -> None:
        self.from_state = from_state
        self.to_state = to_state

    def _sort_operations(self, operations: list[MigrateOperation]) -> list[MigrateOperation]:
        """
        Reorder to make things possible. Reordering may be needed so FKs work
        nicely inside the same app.
        """
        ts = OperationTopologicalSorter()
        for op in operations:
            ts.add(op)
            for dep in op.deps:
                ts.add(op, *(x for x in operations if self.check_dependency(x, dep)))
        return list(ts.static_order())

    def check_dependency(self, operation: MigrateOperation, dependency: Dependency) -> bool:
        """
        Return True if the given operation depends on the given dependency,
        False otherwise.
        """
        if dependency.type == Dependency.Type.REMOVE_PK:
            if isinstance(operation, RemovePrimaryKeyConstraint):
                return operation.model_name == dependency.model_name
            return (isinstance(operation, RemoveField) or isinstance(operation, AlterField)) and self.is_old_pk(
                operation.name, operation.model_name
            )

        if dependency.type == Dependency.Type.CREATE_FIELD:
            return (
                isinstance(operation, AddField)
                and operation.model_name == dependency.model_name
                and operation.name == dependency.field_name
            )

        if dependency.type == Dependency.Type.CREATE_MODEL:
            return isinstance(operation, CreateModel) and operation.name.lower() == dependency.model_name.lower()

        if dependency.type == Dependency.Type.REMOVE_MODEL:
            return isinstance(operation, RemoveModel) and operation.model_name == dependency.model_name

        if dependency.type == Dependency.Type.DROP_INDEX:
            return isinstance(operation, DropIndex) and operation.model_name == dependency.model_name

        if dependency.type == Dependency.Type.DROP_CHECK_CONSTRAINT:
            return isinstance(operation, RemoveCheckConstraint) and operation.model_name == dependency.model_name

        if dependency.type == Dependency.Type.MODIFY_MODEL:
            return (
                isinstance(
                    operation,
                    (
                        RenameTable,
                        AddField,
                        RemoveField,
                        AlterField,
                        RemovePrimaryKeyConstraint,
                        AddPrimaryKeyConstraint,
                    ),
                )
                and operation.model_name == dependency.model_name
            )

        raise ValueError("Can't handle dependency %r" % (dependency,))

    @lru_cache  # noqa: B019
    def is_old_pk(self, field_name: str, model_name: str) -> bool:
        old_pks = _get_primary_keys(self.from_state[model_name])
        new_pks = _get_primary_keys(self.to_state[model_name])
        return old_pks != new_pks and old_pks == field_name

    @lru_cache  # noqa: B019
    def is_new_pk(self, field_name: str, model_name: str) -> bool:
        old_pks = _get_primary_keys(self.from_state[model_name])
        new_pks = _get_primary_keys(self.to_state[model_name])
        return old_pks != new_pks and new_pks == field_name

    def generate_added_fields(self, model_name: str) -> list[AddField]:
        prev = self.from_state[model_name]
        current = self.to_state[model_name]

        prev_fields = prev._meta.fields
        current_fields = current._meta.fields
        changes = []
        # Iterate in field declaration order to keep the generated
        # operations deterministic.
        for name in current_fields:
            if name not in prev_fields:
                field = current_fields[name]
                o = AddField(model_name=model_name, name=name, field=field)
                if self.is_new_pk(name, model_name):
                    o.deps.append(Dependency(model_name, None, Dependency.Type.REMOVE_PK))
                # An FK field can be added only after the referenced model
                # is created (if it is created in this migration).
                if ref_name := _field_ref_model_name(field):
                    o.deps.append(Dependency(ref_name, None, Dependency.Type.CREATE_MODEL))
                changes.append(o)
        return changes

    def generate_removed_fields(self, model_name: str) -> list[RemoveField]:
        prev = self.from_state[model_name]
        current = self.to_state[model_name]

        prev_fields = prev._meta.fields
        current_fields = current._meta.fields
        changes = []
        # Iterate in field declaration order to keep the generated
        # operations deterministic.
        for name in prev_fields:
            if name not in current_fields:
                op = RemoveField(model_name=model_name, name=name)
                # We make removing pk constraint first before removing fields
                # except the field is the single pk field to avoid cycle dependency
                if not self.is_old_pk(name, model_name):
                    op.deps.append(Dependency(model_name, name, Dependency.Type.REMOVE_PK))
                changes.append(op)
        return changes

    def generate_altered_fields(self, model_name: str) -> list[AlterField]:
        prev = self.from_state[model_name]
        current = self.to_state[model_name]

        prev_fields = prev._meta.fields
        current_fields = current._meta.fields
        changes = []
        # Iterate in field declaration order to keep the generated
        # operations deterministic.
        for name in current_fields:
            if name in prev_fields:
                current_field, prev_field = current_fields[name], prev_fields[name]
                if fields_not_equal(current_field, prev_field):
                    o = AlterField(model_name=model_name, name=name, field=current_field)
                    if self.is_new_pk(name, model_name):
                        o.deps.append(Dependency(model_name, None, Dependency.Type.REMOVE_PK))
                    # An FK field can be altered only after the referenced
                    # model is created (if it is created in this migration).
                    if ref_name := _field_ref_model_name(current_field):
                        o.deps.append(Dependency(ref_name, None, Dependency.Type.CREATE_MODEL))
                    changes.append(o)
        return changes

    def generate_altered_primary_keys(self, model_name: str) -> list[MigrateOperation]:
        prev = self.from_state[model_name]
        current = self.to_state[model_name]

        prev_has_composite = bool(prev._meta.composite_key)
        current_has_composite = bool(current._meta.composite_key)

        ops: list[MigrateOperation] = []

        if prev_has_composite:
            prev_fields = prev._meta.primary_key.field_names  # type: ignore[union-attr]
            if not current_has_composite or prev_fields != current._meta.primary_key.field_names:  # type: ignore[union-attr]
                ops.append(RemovePrimaryKeyConstraint(model_name))

        if current_has_composite:
            current_fields = current._meta.primary_key.field_names  # type: ignore[union-attr]
            if not prev_has_composite or prev._meta.primary_key.field_names != current_fields:  # type: ignore[union-attr]
                op = AddPrimaryKeyConstraint(model_name, *current_fields)
                op.deps.append(Dependency(model_name, None, Dependency.Type.REMOVE_PK))
                for f in current_fields:
                    op.deps.append(Dependency(model_name, f, Dependency.Type.CREATE_FIELD))
                ops.append(op)

        return ops

    def generate_altered_check_constraints(
        self, model_name: str
    ) -> tuple[list[AddCheckConstraint], list[RemoveCheckConstraint]]:
        prev = self.from_state[model_name]
        current = self.to_state[model_name]

        prev_constraints = extract_check_meta(prev)
        current_constraints = extract_check_meta(current)

        # extract_check_meta returns constraints sorted by name, so iterating
        # over the lists (instead of set differences) keeps the generated
        # operations deterministic.
        create_ops: list[AddCheckConstraint] = []
        drop_ops: list[RemoveCheckConstraint] = []
        prev_set = set(prev_constraints)
        current_set = set(current_constraints)
        for check_meta in current_constraints:
            if check_meta not in prev_set:
                op = AddCheckConstraint(model_name, check_meta.name, check_meta.constraint)
                # Creating a check constraint has the lowest priority, so it must be
                # executed after all other operations on the model.
                op.deps.append(Dependency(model_name, None, Dependency.Type.MODIFY_MODEL))
                create_ops.append(op)
        for check_meta in prev_constraints:
            if check_meta not in current_set:
                drop_ops.append(RemoveCheckConstraint(model_name, check_meta.name))
        return create_ops, drop_ops

    def diff_one(self, model_name: str) -> list[MigrateOperation]:
        """Find difference between given peewee models."""

        prev = self.from_state[model_name]
        current = self.to_state[model_name]
        ops: list[MigrateOperation] = []

        if current._meta.table_name != prev._meta.table_name:
            ops.append(RenameTable(model_name, current._meta.table_name))

        ops.extend(self.generate_altered_primary_keys(model_name))
        ops.extend(self.generate_added_fields(model_name))
        ops.extend(self.generate_removed_fields(model_name))
        ops.extend(self.generate_altered_fields(model_name))

        create_index_ops, drop_index_ops = diff_indexes_from_meta(current, prev)
        create_check_ops, drop_check_ops = self.generate_altered_check_constraints(model_name)

        # Dropping indexes and check constraints has the highest priority,
        # creating them - the lowest. The priority is encoded in deps,
        # so the order of the operations list below does not matter.
        ops.extend(drop_index_ops)
        ops.extend(drop_check_ops)
        ops.extend(create_index_ops)
        ops.extend(create_check_ops)
        for op in ops:
            if not isinstance(op, (DropIndex, RemoveCheckConstraint)):
                op.deps.extend(_drop_deps(model_name))

        return self._sort_operations(ops)

    def diff_many(self) -> list[MigrateOperation]:
        """Calculate changes for migrations from models2 to models1."""

        changes: list[MigrateOperation] = []

        for name in self.to_state:
            # Add new models
            if name not in self.from_state:
                model = self.to_state[name]
                create_op = CreateModel(**ModelDeconstructor(model).deconstruct())
                # A model can be created only after the models it references.
                for ref in _referenced_models(model):
                    create_op.deps.append(Dependency(ref, None, Dependency.Type.CREATE_MODEL))
                changes.append(create_op)
                for i in extract_index_meta(model):
                    op = i.as_operation()
                    # A model index can be created only after the model itself.
                    op.deps.append(Dependency(name, None, Dependency.Type.CREATE_MODEL))
                    changes.append(op)
            # Change existing models
            else:
                changes += self.diff_one(name)

        # Remove models. A model can be removed only after the models that
        # reference it are removed.
        for name in self.from_state:
            if name not in self.to_state:
                remove_op = RemoveModel(self.from_state[name]._meta.name)
                for referrer in _referencing_models(self.from_state, name):
                    remove_op.deps.append(Dependency(referrer, None, Dependency.Type.REMOVE_MODEL))
                changes.append(remove_op)

        return self._sort_operations(changes)

    def changes(self) -> list[MigrateOperation]:
        return self.diff_many()
