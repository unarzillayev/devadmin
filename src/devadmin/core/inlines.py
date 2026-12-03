import difflib
import inspect
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from devadmin.adapters.base import FieldInfo, FieldType, Order
from devadmin.core.binding import BoundAdmin, is_function, list_problem
from devadmin.core.links import FORM_FIELDS, FORM_MARGIN
from devadmin.core.options import Inline, ModelAdmin
from devadmin.core.paths import PathError, Schema, resolve_path

MAX_ROWS = 500
ROW_EXTRAS = 3
_OPTIONS = frozenset(name for name, value in vars(Inline).items() if not name.startswith("_") and not callable(value))
_UNSORTABLE = frozenset({FieldType.M2M, FieldType.JSON, FieldType.UNSUPPORTED})
_NOT_IN_ROWS = frozenset({FieldType.M2M, FieldType.UNSUPPORTED})


@dataclass(frozen=True)
class BoundInline:
    index: int
    name: str
    model: str
    fk: FieldInfo
    fields: list[str]
    readonly: frozenset[str]
    extra: int
    max_num: int
    can_delete: bool
    ordering: list[Order]
    label: str

    @property
    def prefix(self) -> str:
        return f"_inline{self.index}"


def overrides(options: ModelAdmin, name: str) -> bool:
    return getattr(type(options), name) is not getattr(ModelAdmin, name) or name in vars(options)


def bind_inlines(
    admins: Mapping[str, BoundAdmin],
    schema: Schema,
    sensitive: Mapping[str, set[str]],
    errors: list[str],
    warnings: list[str] | None = None,
    fills: Callable[[Any], bool] | None = None,
) -> None:
    checks = _Checks([] if warnings is None else warnings, fills or _fills_nothing)
    uses: Counter[type] = Counter()
    for admin in admins.values():
        value = inspect.getattr_static(admin.options, "inlines")
        if isinstance(value, (list, tuple)):
            uses.update(entry for entry in set(value) if isinstance(entry, type))
    shared = Counter(type(admin.options) for admin in admins.values())
    for admin in admins.values():
        note = f"[{admin.info.key}] " if shared[type(admin.options)] > 1 else ""
        admin.inlines = _bind_admin(admin, admins, schema, sensitive, errors, uses, note, checks)


def _bind_admin(
    admin: BoundAdmin,
    admins: Mapping[str, BoundAdmin],
    schema: Schema,
    sensitive: Mapping[str, set[str]],
    errors: list[str],
    uses: Counter[type],
    shared_note: str,
    checks: "_Checks",
) -> list["BoundInline"]:
    static = inspect.getattr_static(admin.options, "inlines")
    if is_function(static):
        return []
    value = admin.options.inlines
    owner = type(admin.options).__name__
    if value is None:
        return []
    if not isinstance(value, (list, tuple)) or not all(
        isinstance(entry, type) and issubclass(entry, Inline) for entry in value
    ):
        if isinstance(value, (list, tuple)):
            errors.append(f"{owner}.inlines: {shared_note}must be a list of Inline subclasses")
        else:
            errors.append(f"{owner}.inlines: {shared_note}{list_problem(value, 'Inline subclasses')}")
        return []
    if not value:
        return []
    if not admin.read_only and overrides(admin.options, "save_model") and not admin.options.transactional:
        errors.append(
            f"{owner}.inlines: {shared_note}{owner} overrides save_model without transactional = True;"
            " a form with inlines saves the object and its rows in one transaction, so set transactional = True"
        )
    bound: list[BoundInline] = []
    seen: dict[tuple[str, str], str] = {}
    for index, entry in enumerate(value):
        note = f"[{admin.info.key}] " if uses[entry] > 1 else ""
        result = _InlineBinder(entry, index, admin, admins, schema, sensitive, errors, note, checks).bind()
        if result is None:
            continue
        mark = (result.model, result.fk.name)
        if mark in seen:
            errors.append(
                f"{owner}.inlines: {shared_note}{seen[mark]} and {entry.__name__} both edit"
                f" {result.model} through {result.fk.name!r}"
            )
            continue
        seen[mark] = entry.__name__
        bound.append(result)
    return bound


class _InlineBinder:
    def __init__(
        self,
        cls: type[Inline],
        index: int,
        parent: BoundAdmin,
        admins: Mapping[str, BoundAdmin],
        schema: Schema,
        sensitive: Mapping[str, set[str]],
        errors: list[str],
        note: str,
        checks: "_Checks",
    ) -> None:
        self.checks = checks
        self.cls = cls
        self.index = index
        self.parent = parent
        self.admins = admins
        self.schema = schema
        self.sensitive = sensitive
        self.errors = errors
        self.note = note
        self.owner = cls.__name__
        self.failed = False

    def error(self, option: str, message: str) -> None:
        self.failed = True
        self.errors.append(f"{self.owner}.{option}: {self.note}{message}")

    def bind(self) -> BoundInline | None:
        self.check_unknown_options()
        child = self.child()
        if child is None:
            return None
        fk = self.foreign_key(child)
        if fk is None:
            return None
        names = self.fields(child, fk)
        readonly = self.readonly(child, names)
        max_num, extra = self.bounds(fk)
        can_delete = self.can_delete()
        self.check_hooks(child, can_delete)
        ordering = self.ordering(child)
        label = self.label(child)
        if names is not None and not names:
            self.error("fields", "leaves no field to show")
        if names and max_num:
            self.check_width(child, names, readonly, max_num)
        if names and not self.failed:
            self.check_required(child, fk, names, readonly)
        if self.failed or names is None:
            return None
        return BoundInline(
            index=self.index,
            name=self.owner,
            model=child.info.key,
            fk=fk,
            fields=names,
            readonly=frozenset(readonly),
            extra=extra,
            max_num=max_num,
            can_delete=can_delete,
            ordering=ordering,
            label=label,
        )

    def check_unknown_options(self) -> None:
        for klass in self.cls.__mro__:
            if klass is Inline or klass is object:
                break
            for name, value in vars(klass).items():
                if name.startswith("_") or name in _OPTIONS:
                    continue
                if name == "inlines":
                    self.error(name, "inlines cannot be nested")
                    continue
                if callable(value) or isinstance(value, (staticmethod, classmethod, property)):
                    continue
                close = difflib.get_close_matches(name, sorted(_OPTIONS), n=1)
                hint = f" (did you mean {close[0]!r}?)" if close else ""
                self.error(name, f"not a supported option{hint}; prefix helper constants with an underscore")

    def names(self, option: str) -> list[str] | None:
        value = getattr(self.cls, option)
        if value is None:
            return None
        if isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value):
            return list(value)
        self.error(option, list_problem(value))
        return None

    def child(self) -> BoundAdmin | None:
        key = self.cls.model
        if key is None:
            self.error("model", "is required: the key of the model whose rows the inline edits")
            return None
        if not isinstance(key, str):
            self.error("model", "must be a model key such as 'models.OrderItem'")
            return None
        if key not in self.schema:
            self.error("model", f"unknown model {key!r}")
            return None
        child = self.admins.get(key)
        if child is None:
            self.error("model", f"{key} is not in the panel")
        return child

    def foreign_key(self, child: BoundAdmin) -> FieldInfo | None:
        parent_key = self.parent.info.key
        fields = self.schema[child.info.key]
        name = self.cls.fk_name
        if name is None:
            found = [
                info
                for info in fields.values()
                if info.type is FieldType.FK and info.relation is not None and info.relation.target == parent_key
            ]
            if not found:
                self.error("model", f"{child.info.key} has no foreign key to {parent_key}")
                return None
            if len(found) > 1:
                listed = ", ".join(repr(info.name) for info in found)
                self.error(
                    "fk_name", f"{child.info.key} has more than one foreign key to {parent_key} ({listed}); name one"
                )
                return None
            fk = found[0]
        else:
            if not isinstance(name, str):
                self.error("fk_name", "must be a field name or None")
                return None
            fk = fields.get(name)
            if fk is None:
                self.error("fk_name", f"{child.info.key} has no field {name!r}")
                return None
            if fk.type is not FieldType.FK or fk.relation is None:
                self.error("fk_name", f"{child.info.key}.{name} is a {fk.type} field, not a foreign key")
                return None
            if fk.relation.target != parent_key:
                self.error("fk_name", f"{child.info.key}.{name} points at {fk.relation.target}, not at {parent_key}")
                return None
        if fk.name in child.sensitive:
            self.error("fk_name", f"{fk.name!r} is a sensitive field")
            return None
        if fk.pk:
            self.error(
                "fk_name", f"{child.info.key}.{fk.name} is the primary key of {child.info.key}; an inline cannot set it"
            )
            return None
        if not fk.editable:
            self.error("fk_name", f"{child.info.key}.{fk.name} cannot be written")
            return None
        if self.schema[parent_key].get(fk.relation.target_pk) is None:
            self.error("fk_name", f"{child.info.key}.{fk.name} points at a field {parent_key} does not describe")
            return None
        return fk

    def check_hooks(self, child: BoundAdmin, can_delete: bool) -> None:
        if self.parent.read_only or child.read_only or child.options.transactional:
            return
        child_owner = type(child.options).__name__
        hooks = ("save_model", "delete_model") if can_delete else ("save_model",)
        for hook in hooks:
            if overrides(child.options, hook):
                self.error(
                    "model",
                    f"{child_owner} overrides {hook} without transactional = True; an inline writes its rows"
                    f" in the parent's transaction, so set transactional = True on {child_owner}",
                )

    def fields(self, child: BoundAdmin, fk: FieldInfo) -> list[str] | None:
        fields = self.schema[child.info.key]
        listed = self.names("fields")
        if listed is None:
            names = [
                name
                for name in child.form_fields
                if name != fk.name and name in fields and fields[name].type not in _NOT_IN_ROWS
            ]
        else:
            names = []
            for name in listed:
                info = fields.get(name)
                if name in names:
                    self.error("fields", f"{name!r} is listed twice")
                elif info is None:
                    self.error("fields", f"{child.info.key} has no field {name!r}")
                elif name in child.sensitive:
                    self.error("fields", f"{name!r} is a sensitive field")
                elif name == fk.name:
                    self.error("fields", f"{name!r} is the foreign key to the parent, which the inline sets itself")
                elif info.type is FieldType.M2M:
                    self.error("fields", f"{name!r} is a many-to-many field, which an inline row cannot edit")
                elif info.type is FieldType.UNSUPPORTED:
                    self.error("fields", f"{name!r} is of a type the panel cannot edit")
                elif name not in child.form_fields:
                    self.error("fields", f"{name!r} is not on the form of {type(child.options).__name__}")
                else:
                    names.append(name)
        excluded = set()
        for name in self.names("exclude") or []:
            if name in excluded:
                self.error("exclude", f"{name!r} is listed twice")
            elif name not in fields:
                self.error("exclude", f"{child.info.key} has no field {name!r}")
            else:
                excluded.add(name)
        if self.failed:
            return None
        return [name for name in names if name not in excluded]

    def readonly(self, child: BoundAdmin, names: list[str] | None) -> set[str]:
        shown = set(names or [])
        result = set()
        for name in self.names("readonly_fields") or []:
            if name in result:
                self.error("readonly_fields", f"{name!r} is listed twice")
            elif name not in shown:
                self.error("readonly_fields", f"{name!r} is not in the inline's fields")
            else:
                result.add(name)
        return result | (child.readonly_fields & shown)

    def bounds(self, fk: FieldInfo) -> tuple[int, int]:
        max_num = self.cls.max_num
        extra = self.cls.extra
        if not _whole(max_num) or not 1 <= max_num <= MAX_ROWS:
            self.error("max_num", f"must be a whole number from 1 to {MAX_ROWS}")
            max_num = 0
        if not _whole(extra) or extra < 0:
            self.error("extra", "must be a whole number of at least 0")
            extra = 0
        elif max_num and extra > max_num:
            self.error("extra", f"must be at most max_num ({max_num})")
        if fk.unique:
            return min(max_num, 1), min(extra, 1)
        return max_num, extra

    def can_delete(self) -> bool:
        value = self.cls.can_delete
        if not isinstance(value, bool):
            self.error("can_delete", "must be True or False")
            return False
        return value

    def ordering(self, child: BoundAdmin) -> list[Order]:
        entries = self.names("ordering")
        result: list[Order] = []
        for entry in entries or []:
            descending = entry.startswith("-")
            path = entry[1:] if descending else entry
            try:
                resolved = resolve_path(self.schema, child.info.key, path)
            except PathError as exc:
                self.error("ordering", str(exc))
                continue
            if resolved.field.name in self.sensitive.get(resolved.model_key, set()) and not (resolved.field.pk and not resolved.hops):
                self.error("ordering", f"{path!r} is a sensitive field")
            elif resolved.field.type in _UNSORTABLE:
                self.error("ordering", f"{path!r} is a {resolved.field.type} field and cannot be sorted")
            else:
                result.append(Order(path, descending))
        if not any(order.path == child.pk.name for order in result):
            result.append(Order(child.pk.name, False))
        return result

    def label(self, child: BoundAdmin) -> str:
        value = inspect.getattr_static(self.cls, "label")
        if value is None:
            return child.label_plural
        if isinstance(value, str) and value.strip():
            return value.strip()
        self.error("label", "must be a non-empty string")
        return child.label_plural

    def check_required(self, child: BoundAdmin, fk: FieldInfo, names: list[str], readonly: set[str]) -> None:
        options = child.options
        if self.parent.read_only or child.read_only:
            return
        if overrides(options, "save_model") or overrides(options, "has_add_permission"):
            return
        if self.checks.fills(child.info.model):
            return
        settable = set(names) - readonly
        missing = [
            info.name
            for info in self.schema[child.info.key].values()
            if info.editable
            and not info.nullable
            and not info.has_default
            and info.type not in _NOT_IN_ROWS
            and info.name != fk.name
            and info.name not in settable
            and info.name not in self.sensitive.get(child.info.key, set())
        ]
        if not missing:
            return
        listed = ", ".join(repr(name) for name in missing)
        them = "it" if len(missing) == 1 else "them"
        ways = []
        if all(name in child.form_fields for name in missing):
            ways.append(f"add {them} to the inline's fields (and not to readonly_fields)")
        ways.append(f"set {them} in the child admin's save_model or the model's save()")
        ways.append(f"give {them} a default or allow {them} to be empty")
        advice = ", ".join(ways)
        self.checks.warnings.append(
            f"{self.owner} [{self.parent.info.key}]: a new row needs {listed}, which the inline does not let"
            f" the user set; adding a row fails until you {advice}"
        )

    def check_width(self, child: BoundAdmin, names: list[str], readonly: set[str], max_num: int) -> None:
        fields = self.schema[child.info.key]
        inputs = sum(1 for name in names if name not in readonly and fields[name].editable)
        width = inputs + ROW_EXTRAS
        budget = FORM_FIELDS - FORM_MARGIN - 1
        if max_num * width > budget:
            self.error(
                "max_num",
                f"{max_num} rows of up to {width} inputs each do not fit in one form ({budget} inputs);"
                f" use at most {budget // width} rows or fewer fields",
            )


@dataclass
class _Checks:
    warnings: list[str]
    fills: Callable[[Any], bool]


def _fills_nothing(model: Any) -> bool:
    return False


def _whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)
