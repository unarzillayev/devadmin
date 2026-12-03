import difflib
import inspect
import re
import types
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field as dataclass_field
from typing import Any, Literal

from devadmin.adapters.base import FieldInfo, FieldType, ModelInfo, Order
from devadmin.core.options import ActionOptions, DisplayOptions, ModelAdmin, SimpleFilter
from devadmin.core.paths import PathError, ResolvedPath, Schema, resolve_path

_NOT_SCALAR = frozenset({FieldType.FK, FieldType.M2M, FieldType.JSON, FieldType.TEXT, FieldType.UNSUPPORTED})
_UNSORTABLE = frozenset({FieldType.M2M, FieldType.JSON, FieldType.UNSUPPORTED})
_DEFAULT_FILTERS = frozenset({FieldType.BOOL, FieldType.ENUM})
_FILTERABLE = (FieldType.BOOL, FieldType.ENUM, FieldType.FK)
_CONTAINS_SEARCH = frozenset({FieldType.STR, FieldType.TEXT})
_EXACT_SEARCH = frozenset({FieldType.STR, FieldType.TEXT, FieldType.INT, FieldType.UUID, FieldType.DECIMAL})
_RESERVED_PARAMETERS = frozenset({"q", "p", "o"})
_PERMISSIONS = ("change", "delete", "view")
_BUILT_IN_ACTIONS = frozenset({"delete_selected"})
_DEFAULT_COLUMNS = 5
_OPTIONS = frozenset(
    name for name, value in vars(ModelAdmin).items() if not name.startswith("_") and not callable(value)
)
_HOOKS = (
    "has_view_permission",
    "has_add_permission",
    "has_change_permission",
    "has_delete_permission",
    "get_queryset_filters",
    "save_model",
    "delete_model",
)
_WRITE_PERMISSIONS = ("has_add_permission", "has_change_permission", "has_delete_permission")
_METHOD_NAMED_OPTIONS = ("label", "label_plural", "export", "inlines")
_MISSING = object()
_SEARCH_MODES: dict[str, Literal["exact", "startswith", "contains"]] = {
    "=": "exact",
    "^": "startswith",
    "": "contains",
}
_WORD_BREAK = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


@dataclass(frozen=True)
class Column:
    name: str
    label: str
    kind: Literal["field", "path", "method"]
    sortable_path: str | None
    boolean: bool
    field: FieldInfo | None = None
    hops: tuple[FieldInfo, ...] = ()


@dataclass(frozen=True)
class SearchEntry:
    mode: Literal["exact", "startswith", "contains"]
    path: str
    field: FieldInfo
    value_field: FieldInfo


@dataclass(frozen=True)
class ActionSpec:
    name: str
    description: str
    confirm: bool
    permission: Literal["view", "change", "delete"]
    transactional: bool
    handler: Callable[..., Any]


@dataclass(eq=False)
class BoundAdmin:
    info: ModelInfo
    fields: list[FieldInfo]
    options: ModelAdmin
    pk: FieldInfo
    sensitive: set[str]
    list_columns: list[Column]
    link_columns: set[str]
    search_fields: list[str]
    filter_names: list[str]
    filters: dict[str, FieldInfo | SimpleFilter]
    ordering: list[Order]
    list_per_page: int
    select_related: list[str]
    form_fields: list[str]
    readonly_fields: set[str]
    fieldsets: list[tuple[str | None, list[str]]] | None
    actions: dict[str, ActionSpec]
    read_only: bool
    group: str
    label: str
    label_plural: str
    search_entries: list[SearchEntry] = dataclass_field(default_factory=list)
    filter_targets: dict[str, FieldInfo] = dataclass_field(default_factory=dict)
    fieldset_collapsed: list[bool] | None = None
    export: bool = True
    inlines: list[Any] = dataclass_field(default_factory=list)


def model_label(name: str) -> str:
    first, *rest = _WORD_BREAK.sub(" ", name).split(" ")
    return " ".join([first, *(word if len(word) > 1 and word.isupper() else word.lower() for word in rest)])


def plural_label(label: str) -> str:
    if label.endswith(("s", "x", "z", "ch", "sh")):
        return label + "es"
    if label.endswith("y") and len(label) > 1 and label[-2].lower() not in "aeiou":
        return label[:-1] + "ies"
    return label + "s"


def list_problem(value: Any, items: str = "strings") -> str:
    if isinstance(value, str):
        return f"must be a list, not a string; write a single entry as [{value!r}]"
    return f"must be a list of {items}"


def bind_admin(
    info: ModelInfo,
    schema: Schema,
    sensitive: Mapping[str, set[str]],
    options: ModelAdmin,
    errors: list[str],
    *,
    read_only: bool,
    group: str,
    shared: bool = False,
) -> BoundAdmin:
    binder = _Binder(info, schema, sensitive, options, errors, shared)
    binder.check_unknown_options()
    label, label_plural = binder.labels(info.name)
    broken_hooks = binder.check_hooks()
    columns = binder.columns()
    link_columns = binder.links(columns)
    search_fields = binder.search()
    filters = binder.filters()
    ordering = binder.ordering()
    list_per_page = binder.per_page()
    select_related = binder.select_related()
    form_fields, readonly_fields, fieldsets = binder.form()
    bound = BoundAdmin(
        info=info,
        fields=list(binder.fields.values()),
        options=options,
        pk=binder.pk,
        sensitive=set(binder.sensitive),
        list_columns=columns,
        link_columns=link_columns,
        search_fields=search_fields,
        filter_names=list(filters),
        filters=filters,
        ordering=ordering,
        list_per_page=list_per_page,
        select_related=select_related,
        form_fields=form_fields,
        readonly_fields=readonly_fields,
        fieldsets=fieldsets,
        actions=binder.actions(),
        read_only=read_only,
        group=group,
        label=label,
        label_plural=label_plural,
        search_entries=binder.search_entries,
        filter_targets=binder.filter_targets(filters),
        fieldset_collapsed=binder.fieldset_collapsed(fieldsets),
        export=binder.export(),
    )
    if read_only:
        for hook in _WRITE_PERMISSIONS:
            if hook in broken_hooks:
                continue
            try:
                setattr(options, hook, _deny)
            except Exception as exc:
                binder.error(hook, f"cannot be replaced to make the model read-only ({type(exc).__name__}: {exc})")
    return bound


def _deny(*args: Any, **kwargs: Any) -> bool:
    return False


def stored_key(schema: Schema, field: FieldInfo) -> FieldInfo | None:
    seen: set[str] = set()
    while field.type is FieldType.FK and field.relation is not None:
        target = schema.get(field.relation.target)
        if target is None or field.relation.target in seen:
            return None
        seen.add(field.relation.target)
        key = target.get(field.relation.target_pk)
        field = key if key is not None else next(candidate for candidate in target.values() if candidate.pk)
    return field


class _Binder:
    def __init__(
        self,
        info: ModelInfo,
        schema: Schema,
        sensitive: Mapping[str, set[str]],
        options: ModelAdmin,
        errors: list[str],
        shared: bool,
    ) -> None:
        self.key = info.key
        self.schema = schema
        self.fields = schema[info.key]
        self.pk = next(field for field in self.fields.values() if field.pk)
        self.sensitive_by_model = sensitive
        self.sensitive = sensitive[info.key]
        self.options = options
        self.owner = type(options).__name__
        self.errors = errors
        self.note = f"[{info.key}] " if shared else ""
        self.written_columns: list[str] = []
        self.search_entries: list[SearchEntry] = []

    def error(self, option: str, message: str) -> None:
        self.errors.append(f"{self.owner}.{option}: {self.note}{message}")

    def names(self, option: str) -> list[str] | None:
        value = getattr(self.options, option)
        if value is None:
            return None
        if isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value):
            return list(value)
        self.error(option, list_problem(value))
        return None

    def resolve(self, option: str, path: str, context: str = "", own_pk: bool = False) -> ResolvedPath | None:
        try:
            resolved = resolve_path(self.schema, self.key, path)
        except PathError as exc:
            self.error(option, f"{context}{exc}")
            return None
        exempt = own_pk and not resolved.hops and resolved.field.pk
        if resolved.field.name in self.sensitive_by_model[resolved.model_key] and not exempt:
            self.error(option, f"{context}{path!r} is a sensitive field")
            return None
        return resolved

    def sortable(self, option: str, path: str, context: str = "", own_pk: bool = False) -> ResolvedPath | None:
        resolved = self.resolve(option, path, context, own_pk)
        if resolved is not None and resolved.field.type in _UNSORTABLE:
            self.error(option, f"{context}{path!r} is a {resolved.field.type} field and cannot be sorted")
            return None
        return resolved

    def check_unknown_options(self) -> None:
        for klass in type(self.options).__mro__:
            if klass is ModelAdmin or klass is object:
                break
            for name, value in vars(klass).items():
                if name.startswith("_") or name in _OPTIONS:
                    continue
                if callable(value) or isinstance(value, (staticmethod, classmethod, property)):
                    continue
                close = difflib.get_close_matches(name, sorted(_OPTIONS), n=1)
                hint = f" (did you mean {close[0]!r}?)" if close else ""
                self.error(name, f"not a supported option{hint}; prefix helper constants with an underscore")

    def labels(self, name: str) -> tuple[str, str]:
        label = self.label_option("label")
        plural = self.label_option("label_plural")
        singular = model_label(name) if label is None else label
        return singular, plural_label(singular) if plural is None else plural

    def label_option(self, option: str) -> str | None:
        value = inspect.getattr_static(self.options, option)
        if value is None or is_function(value):
            return None
        if isinstance(value, str) and value.strip():
            return value.strip()
        self.error(option, "must be a non-empty string")
        return None

    def export(self) -> bool:
        value = inspect.getattr_static(self.options, "export")
        if is_function(value):
            return True
        if isinstance(value, bool):
            return value
        self.error("export", "must be True or False")
        return True

    def check_hooks(self) -> set[str]:
        broken = set()
        for hook in _HOOKS:
            value = inspect.getattr_static(self.options, hook)
            if _is_method(value):
                continue
            self.error(hook, f"must be a method, not a {type(value).__name__}")
            broken.add(hook)
        return broken

    def columns(self) -> list[Column]:
        names = self.names("list_display")
        if names is None:
            scalar = [
                field
                for field in self.fields.values()
                if not field.pk and field.type not in _NOT_SCALAR and field.name not in self.sensitive
            ]
            defaults = [self.pk, *scalar[:_DEFAULT_COLUMNS]]
            self.written_columns = [field.name for field in defaults]
            return [self.field_column(field.name, ResolvedPath(self.key, field, [])) for field in defaults]
        self.written_columns = names
        if not names:
            self.error("list_display", "must name at least one column")
        columns: list[Column] = []
        for index, name in enumerate(names):
            if name in names[:index]:
                self.error("list_display", f"{name!r} is listed twice")
                continue
            column = self.column(name)
            if column is not None:
                columns.append(column)
        return columns

    def column(self, name: str) -> Column | None:
        if name in self.fields or "__" in name:
            resolved = self.resolve("list_display", name, own_pk=True)
            if resolved is None:
                return None
            if resolved.field.type is FieldType.M2M:
                self.error("list_display", f"{name!r} is a many-to-many field and cannot be a column")
                return None
            return self.field_column(name, resolved)
        method = self.method(name)
        if method is None:
            return None
        meta = getattr(method, "devadmin_display", None)
        if not isinstance(meta, DisplayOptions):
            meta = DisplayOptions(None, None, False)
        sortable_path = None
        if meta.ordering is not None:
            if self.sortable("list_display", meta.ordering, f"{name} ordering: ") is None:
                return None
            sortable_path = meta.ordering
        label = meta.label if meta.label is not None else name.replace("_", " ").capitalize()
        return Column(name, label, "method", sortable_path, meta.boolean)

    def field_column(self, name: str, resolved: ResolvedPath) -> Column:
        field = resolved.field
        label = " ".join([hop.label for hop in resolved.hops] + [field.label]).capitalize()
        sortable_path = None if field.type in _UNSORTABLE else name
        kind = "path" if resolved.hops else "field"
        return Column(name, label, kind, sortable_path, field.type is FieldType.BOOL, field, tuple(resolved.hops))

    def method(self, name: str) -> Callable[..., Any] | None:
        static = _MISSING
        if not name.startswith("_") and (not hasattr(ModelAdmin, name) or name in _METHOD_NAMED_OPTIONS):
            static = inspect.getattr_static(self.options, name, _MISSING)
        if static is _MISSING:
            self.error("list_display", f"{name!r} is not a field, a path or a method of {self.owner}")
            return None
        if isinstance(static, property):
            self.error("list_display", f"{name!r} is a property; a column needs a method that takes the object")
            return None
        if not (callable(static) or isinstance(static, (staticmethod, classmethod))):
            self.error("list_display", f"{name!r} is not a field, a path or a method of {self.owner}")
            return None
        try:
            method = getattr(self.options, name)
        except Exception as exc:
            self.error("list_display", f"{name!r}: reading it raised {type(exc).__name__}: {exc}")
            return None
        try:
            signature = inspect.signature(method)
        except (TypeError, ValueError):
            return method
        try:
            signature.bind(None)
        except TypeError:
            self.error("list_display", f"{name!r} must take exactly one argument, the object: {name}{signature}")
            return None
        return method

    def links(self, columns: list[Column]) -> set[str]:
        names = self.names("list_display_links")
        if names is None:
            return {columns[0].name} if columns else set()
        for name in names:
            if name not in self.written_columns:
                self.error("list_display_links", f"{name!r} is not in list_display")
        return set(names) & {column.name for column in columns}

    def search(self) -> list[str]:
        entries = self.names("search_fields")
        if entries is None:
            unique = [
                field
                for field in self.fields.values()
                if field.type is FieldType.STR and field.unique and not field.pk and field.name not in self.sensitive
            ]
            self.search_entries = [self.search_entry("=", self.pk.name, self.pk)]
            self.search_entries += [self.search_entry("^", field.name, field) for field in unique]
            return [f"={self.pk.name}", *(f"^{field.name}" for field in unique)]
        result = []
        for entry in entries:
            prefix = entry[:1] if entry[:1] in ("^", "=") else ""
            resolved = self.resolve("search_fields", entry[len(prefix):], own_pk=prefix == "=")
            if resolved is None:
                continue
            field = resolved.field
            if prefix == "=":
                if field.type not in _EXACT_SEARCH and not field.pk:
                    self.error("search_fields", f"{entry!r}: a {field.type} field cannot be searched")
                    continue
            elif field.type not in _CONTAINS_SEARCH:
                self.error(
                    "search_fields",
                    f"{entry!r}: a {field.type} field cannot be searched by text; use '=' for an exact match",
                )
                continue
            result.append(entry)
            self.search_entries.append(self.search_entry(prefix, entry[len(prefix):], field))
        return result

    def search_entry(self, prefix: str, path: str, field: FieldInfo) -> SearchEntry:
        mode = _SEARCH_MODES[prefix]
        value_field = self.stored_key(field) if mode == "exact" else field
        return SearchEntry(mode, path, field, value_field or field)

    def stored_key(self, field: FieldInfo) -> FieldInfo | None:
        return stored_key(self.schema, field)

    def filter_targets(self, filters: Mapping[str, FieldInfo | SimpleFilter]) -> dict[str, FieldInfo]:
        targets = {}
        for parameter, target in filters.items():
            if isinstance(target, FieldInfo) and target.type is FieldType.FK:
                key = self.stored_key(target)
                if key is not None:
                    targets[parameter] = key
        return targets

    def filters(self) -> dict[str, FieldInfo | SimpleFilter]:
        value = self.options.list_filter
        if value is None:
            return {
                field.name: field
                for field in self.fields.values()
                if field.type in _DEFAULT_FILTERS
                and field.name not in self.sensitive
                and field.name not in _RESERVED_PARAMETERS
            }
        if not isinstance(value, (list, tuple)):
            self.error("list_filter", list_problem(value, "field names or SimpleFilter subclasses"))
            return {}
        result: dict[str, FieldInfo | SimpleFilter] = {}
        for entry in value:
            named = self.filter_entry(entry)
            if named is None:
                continue
            parameter, target = named
            if parameter in _RESERVED_PARAMETERS:
                self.error("list_filter", f"parameter {parameter!r} is reserved by the list page")
            elif parameter in result:
                self.error("list_filter", f"parameter {parameter!r} is used twice")
            else:
                result[parameter] = target
        return result

    def filter_entry(self, entry: Any) -> tuple[str, FieldInfo | SimpleFilter] | None:
        if isinstance(entry, str):
            field = self.fields.get(entry)
            if "__" in entry:
                self.error("list_filter", f"{entry!r}: paths are not supported, name a field of {self.key}")
            elif field is None:
                self.error("list_filter", f"{self.key} has no field {entry!r}")
            elif entry in self.sensitive:
                self.error("list_filter", f"{entry!r} is a sensitive field")
            elif field.type not in _FILTERABLE:
                allowed = ", ".join(_FILTERABLE)
                self.error("list_filter", f"{entry!r} is a {field.type} field; only {allowed} fields can be filtered")
            else:
                return entry, field
            return None
        if isinstance(entry, type) and issubclass(entry, SimpleFilter):
            missing = [name for name in ("title", "parameter") if not _non_empty_str(getattr(entry, name, None))]
            missing += [name for name in ("lookups", "filters") if getattr(entry, name) is getattr(SimpleFilter, name)]
            if missing:
                self.error("list_filter", f"{entry.__name__} must define {', '.join(missing)}")
                return None
            try:
                instance = entry()
            except Exception as exc:
                self.error(
                    "list_filter",
                    f"{entry.__name__}: cannot be instantiated without arguments ({type(exc).__name__}: {exc})",
                )
                return None
            return instance.parameter, instance
        self.error("list_filter", f"{entry!r} is neither a field name nor a SimpleFilter subclass")
        return None

    def ordering(self) -> list[Order]:
        entries = self.names("ordering")
        if not entries:
            return [Order(self.pk.name, True)]
        result = []
        for entry in entries:
            descending = entry.startswith("-")
            path = entry[1:] if descending else entry
            if self.sortable("ordering", path, own_pk=True) is not None:
                result.append(Order(path, descending))
        return result

    def per_page(self) -> int:
        value = self.options.list_per_page
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            self.error("list_per_page", "must be a positive integer")
            return ModelAdmin.list_per_page
        return value

    def select_related(self) -> list[str]:
        result = []
        for path in self.names("list_select_related") or []:
            resolved = self.resolve("list_select_related", path)
            if resolved is None:
                continue
            if resolved.field.type is not FieldType.FK:
                self.error("list_select_related", f"{path!r} is a {resolved.field.type} field, not a foreign key")
                continue
            result.append(path)
        return result

    def form(self) -> tuple[list[str], set[str], list[tuple[str | None, list[str]]] | None]:
        fields = self.names("fields")
        fieldsets = self.fieldsets()
        if fields is not None and fieldsets is not None:
            self.error("fields", "cannot be used together with fieldsets")
            fieldsets = None
        if fieldsets is not None:
            listed = self.form_names("fieldsets", [name for _, names in fieldsets for name in names])
        elif fields is not None:
            listed = self.form_names("fields", fields)
        else:
            listed = [name for name in self.fields if name not in self.sensitive]
        excluded = set(self.form_names("exclude", self.names("exclude") or [], allow_sensitive=True))
        form_fields = [name for name in listed if name not in excluded]
        readonly = set()
        for name in self.form_names("readonly_fields", self.names("readonly_fields") or []):
            if name in form_fields:
                readonly.add(name)
            else:
                self.error("readonly_fields", f"{name!r} is not in the form")
        if fieldsets is not None:
            fieldsets = [(title, [name for name in names if name not in excluded]) for title, names in fieldsets]
        return form_fields, readonly, fieldsets

    def form_names(self, option: str, names: list[str], allow_sensitive: bool = False) -> list[str]:
        result: list[str] = []
        for name in names:
            if name in result:
                self.error(option, f"{name!r} is listed twice")
            elif name not in self.fields:
                self.error(option, f"{self.key} has no field {name!r}")
            elif name in self.sensitive and not allow_sensitive:
                self.error(option, f"{name!r} is a sensitive field")
            else:
                result.append(name)
        return result

    def fieldset_collapsed(self, fieldsets: list[tuple[str | None, list[str]]] | None) -> list[bool] | None:
        if fieldsets is None:
            return None
        return [bool(spec.get("collapsed")) for _, spec in self.options.fieldsets]

    def fieldsets(self) -> list[tuple[str | None, list[str]]] | None:
        value = self.options.fieldsets
        if value is None:
            return None
        if isinstance(value, (list, tuple)) and all(_is_fieldset(entry) for entry in value):
            return [(title, list(spec["fields"])) for title, spec in value]
        self.error("fieldsets", "must be a list of (title, {'fields': [names]}) pairs")
        return None

    def actions(self) -> dict[str, ActionSpec]:
        value = self.options.actions
        if value is None:
            return {}
        if not isinstance(value, (list, tuple)):
            self.error("actions", list_problem(value, "method names or functions"))
            return {}
        result: dict[str, ActionSpec] = {}
        for entry in value:
            spec = self.action(entry)
            if spec is None:
                continue
            if spec.name in result:
                self.error("actions", f"{spec.name!r} is listed twice")
            else:
                result[spec.name] = spec
        return result

    def action(self, entry: Any) -> ActionSpec | None:
        if isinstance(entry, str):
            name, function = entry, getattr(type(self.options), entry, None) if entry.isidentifier() else None
            if not callable(function):
                self.error("actions", f"{entry!r} is not a method of {self.owner}")
                return None
        elif callable(entry):
            name, function = getattr(entry, "__name__", None), entry
            if not isinstance(name, str) or not name.isidentifier():
                self.error("actions", f"{entry!r}: an action must be a named function, not a lambda")
                return None
        else:
            self.error("actions", f"{entry!r} is neither a method name nor a function")
            return None
        meta = getattr(function, "devadmin_action", None)
        if not isinstance(meta, ActionOptions):
            self.error("actions", f"{name!r} is not decorated with @action")
            return None
        if name in _BUILT_IN_ACTIONS:
            self.error("actions", f"{name!r} is the name of a built-in action")
            return None
        if meta.permission not in _PERMISSIONS:
            self.error("actions", f"{name!r}: permission must be one of {', '.join(_PERMISSIONS)}")
            return None
        if not _non_empty_str(meta.description):
            self.error("actions", f"{name!r}: description must be a non-empty string")
            return None
        if getattr(type(self.options), name, None) is function:
            handler = getattr(self.options, name)
        else:
            handler = types.MethodType(function, self.options)
        transactional = bool(meta.transactional or self.options.transactional)
        return ActionSpec(name, meta.description, meta.confirm, meta.permission, transactional, handler)


def _is_method(value: Any) -> bool:
    return callable(value) or isinstance(value, (staticmethod, classmethod))


def is_function(value: Any) -> bool:
    return inspect.isroutine(value) or isinstance(value, (staticmethod, classmethod))


def _non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def _is_fieldset(entry: Any) -> bool:
    if not isinstance(entry, (list, tuple)) or len(entry) != 2:
        return False
    title, spec = entry
    if title is not None and not isinstance(title, str):
        return False
    if not isinstance(spec, dict):
        return False
    names = spec.get("fields")
    return isinstance(names, (list, tuple)) and all(isinstance(name, str) for name in names)
