"""Cross-model operation ordering tests (see issues #271 and #283)."""

from graphlib import CycleError

import peewee as pw
import pytest

from miggy.auto import MigrationAutodetector
from miggy.state import State
from tests.helpers import operation_to_one_line


def test_create_models_fk_order() -> None:
    """A model with an FK must be created after the referenced model (issue #283)."""

    class Role(pw.Model):
        code = pw.CharField(unique=True)
        label = pw.CharField()

    class User(pw.Model):
        login = pw.CharField(unique=True)
        role = pw.ForeignKeyField(Role, null=True)

    diffs = MigrationAutodetector(State(), State({"role": Role, "user": User})).diff_many()
    assert [type(c).__name__ for c in diffs] == ["CreateModel", "CreateModel"]
    assert [c.name for c in diffs] == ["Role", "User"]


def test_remove_models_fk_order() -> None:
    """A model must be removed after the models that reference it (issue #283)."""

    class Role(pw.Model):
        code = pw.CharField(unique=True)
        label = pw.CharField()

    class User(pw.Model):
        login = pw.CharField(unique=True)
        role = pw.ForeignKeyField(Role, null=True)

    diffs = MigrationAutodetector(State({"role": Role, "user": User}), State()).diff_many()
    assert [operation_to_one_line(c) for c in diffs] == [
        "operations.RemoveModel('user',),",
        "operations.RemoveModel('role',),",
    ]


def test_m2m_creation_and_removal_order() -> None:
    """The through model must be created after both sides and removed before them (issue #271)."""

    class User(pw.Model):
        login = pw.CharField(unique=True)

    class Role(pw.Model):
        name = pw.CharField(unique=True)
        users = pw.ManyToManyField(User, backref="roles")

    class ThroughUserRole(pw.Model):
        user = pw.ForeignKeyField(User)
        role = pw.ForeignKeyField(Role)

        class Meta:
            indexes = ((("user", "role"), True),)

    forward = MigrationAutodetector(
        State({"user": User}), State({"user": User, "role": Role, "throughuserrole": ThroughUserRole})
    ).diff_many()
    assert [type(c).__name__ for c in forward] == ["CreateModel", "CreateModel", "AddIndex"]
    assert [c.name for c in forward[:2]] == ["Role", "ThroughUserRole"]

    backward = MigrationAutodetector(
        State({"user": User, "role": Role, "throughuserrole": ThroughUserRole}), State({"user": User})
    ).diff_many()
    assert [operation_to_one_line(c) for c in backward] == [
        "operations.RemoveModel('throughuserrole',),",
        "operations.RemoveModel('role',),",
    ]


def test_add_fk_field_after_referenced_model_created() -> None:
    """An FK field added to an existing model must be created after the referenced model."""

    class Role(pw.Model):
        code = pw.CharField(unique=True)

    class UserPrev(pw.Model):
        login = pw.CharField(unique=True)

        class Meta:
            table_name = "user"

    class UserCurr(pw.Model):
        login = pw.CharField(unique=True)
        role = pw.ForeignKeyField(Role, null=True)

        class Meta:
            table_name = "user"

    diffs = MigrationAutodetector(State({"user": UserPrev}), State({"role": Role, "user": UserCurr})).diff_many()
    assert [type(c).__name__ for c in diffs] == ["CreateModel", "AddField"]
    assert diffs[0].name == "Role"
    assert (diffs[1].model_name, diffs[1].name) == ("user", "role")


def test_create_model_with_self_reference() -> None:
    class Category(pw.Model):
        name = pw.CharField()
        parent = pw.ForeignKeyField("self", null=True)

    diffs = MigrationAutodetector(State(), State({"category": Category})).diff_many()
    assert [type(c).__name__ for c in diffs] == ["CreateModel"]


def test_remove_model_with_self_reference() -> None:
    class Category(pw.Model):
        name = pw.CharField()
        parent = pw.ForeignKeyField("self", null=True)

    diffs = MigrationAutodetector(State({"category": Category}), State()).diff_many()
    assert [operation_to_one_line(c) for c in diffs] == ["operations.RemoveModel('category',),"]


def test_remove_models_with_circular_fk_raises() -> None:
    """Mutually referencing models cannot be dropped, so the autodetector must fail early."""

    class A(pw.Model):
        pass

    class B(pw.Model):
        a = pw.ForeignKeyField(A, null=True)

    # Forward FK references can't be declared in the class body, so the
    # circular reference is added explicitly.
    A._meta.add_field("b", pw.ForeignKeyField(B, null=True))

    with pytest.raises(CycleError):
        MigrationAutodetector(State({"a": A, "b": B}), State()).diff_many()
