import importlib
import logging
import inspect
from collections import Counter
from collections.abc import Callable, Mapping
from datetime import UTC, tzinfo
from typing import TYPE_CHECKING, Any, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from devadmin.adapters.base import FieldInfo, FieldType, ModelInfo
from devadmin.config import AdminConfig
from devadmin.core.binding import ActionSpec, BoundAdmin, Column, bind_admin, list_problem, model_label, plural_label
from devadmin.core.inlines import bind_inlines
from devadmin.core.options import ConfigError, ModelAdmin

if TYPE_CHECKING:
    from starlette.requests import Request

logger = logging.getLogger("devadmin")

__all__ = ["ActionSpec", "BoundAdmin", "Column", "Site", "model_label", "plural_label", "register"]

T = TypeVar("T")

HISTORY_TABLES = frozenset({"devadmin_action", "devadmin_change"})
_EXCEPTION_TEXT_LIMIT = 100
MAX_EXPORT_ROWS = 1_000_000

_registry: list[tuple[str, Any]] = []

_ADAPTER_METHODS = {
    "query_keys": "model, query, limit",
    "count_up_to": "model, query, limit",
    "link_fields": "",
    "count_links": "model, field, keys, side",
    "read_links": "model, field, keys, side, limit",
    "add_links": "model, field, pk, targets",
    "remove_links": "model, field, pk, targets",
    "add_links_many": "model, field, pairs",
    "restore_many": "model, rows",
    "set_many_if": "model, field, expected, values",
    "fk_reprs_many": "objs",
}

_STORE_METHODS = {
    "recent": ("offset", "limit", "per_action"),
    "actions": ("action_ids", "per_action", "skip"),
    "action": ("action_id", "only"),
    "change_count": ("action_id",),
}


def _unindexed_inlines(admins: Mapping[str, BoundAdmin], indexed: Callable[[Any, str], bool]) -> list[str]:
    found = []
    for admin in admins.values():
        for inline in admin.inlines:
            child = admins.get(inline.model)
            if child is None or indexed(child.info.model, inline.fk.name):
                continue
            column = inline.fk.column
            found.append(
                f"{inline.name} [{admin.info.key}]: {inline.model}.{inline.fk.name} (column {column}) has no index,"
                f" so loading the rows of one {admin.info.key} scans the whole table of {inline.model}; add"
                f" db_index=True to the field or an index that starts with {column}"
            )
    return found


def _registration_identity(key: str, cls: Any) -> tuple[str, str | None, str | None]:
    return key, getattr(cls, "__module__", None), getattr(cls, "__qualname__", None)


def register(key: str) -> Callable[[T], T]:
    def decorator(cls: T) -> T:
        identity = _registration_identity(key, cls)
        for index, (existing_key, existing) in enumerate(_registry):
            if existing_key == key and existing is cls:
                return cls
            if None not in identity and _registration_identity(existing_key, existing) == identity:
                _registry[index] = (key, cls)
                return cls
        _registry.append((key, cls))
        return cls

    return decorator


def _registrations_under(entries: list[str]) -> list[tuple[str, Any]]:
    found: list[tuple[str, Any]] = []
    for entry in entries:
        for key, cls in _registry:
            module = getattr(cls, "__module__", None) or ""
            if (module == entry or module.startswith(entry + ".")) and (key, cls) not in found:
                found.append((key, cls))
    return found


def _default_group(module: str) -> str:
    return module.rsplit(".", 1)[-1].replace("_", " ").capitalize()


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _name_list(config: AdminConfig, option: str, errors: list[str]) -> list[str]:
    value = getattr(config, option)
    if isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value):
        return list(value)
    errors.append(f"AdminConfig.{option}: {list_problem(value)}")
    return []


def _sensitive_patterns(config: AdminConfig, errors: list[str]) -> list[str] | None:
    value = config.sensitive_patterns
    if isinstance(value, str):
        errors.append(
            "AdminConfig.sensitive_patterns: must be a tuple of strings, not a string;"
            f" write a single pattern as ({value!r},)"
        )
        return None
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) and item for item in value):
        errors.append("AdminConfig.sensitive_patterns: must be a tuple of non-empty strings")
        return None
    return [pattern.lower() for pattern in value]


def _groups(config: AdminConfig, errors: list[str]) -> dict[str, list[str]]:
    value = config.groups
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(isinstance(name, str) for name in value):
        errors.append("AdminConfig.groups: must be a dict of group name to a list of model keys")
        return {}
    groups = {}
    for name, keys in value.items():
        if isinstance(keys, (list, tuple)) and all(isinstance(key, str) for key in keys):
            groups[name] = list(keys)
        else:
            errors.append(f"AdminConfig.groups: {name!r} {list_problem(keys)}")
    return groups


def _zone(config: AdminConfig, errors: list[str]) -> tuple[tzinfo, str]:
    name = config.timezone
    if not isinstance(name, str):
        errors.append("AdminConfig.timezone: must be a string, a time zone name such as 'Asia/Tashkent'")
        return UTC, "UTC"
    if name == "UTC":
        return UTC, name
    known = available_timezones()
    if not known:
        errors.append("AdminConfig.timezone: no time zone database found; install the tzdata package")
        return UTC, "UTC"
    if name in known:
        try:
            return ZoneInfo(name), name
        except (ZoneInfoNotFoundError, ValueError, OSError):
            pass
    errors.append(f"AdminConfig.timezone: unknown time zone {name!r}")
    return UTC, "UTC"


class Site:
    def __init__(self, config: AdminConfig, overrides: Mapping[str, type[ModelAdmin]] | None = None) -> None:
        self.config = config
        self._overrides: list[tuple[str, Any]] = list((overrides or {}).items())
        self._admins: dict[str, BoundAdmin] = {}
        self._sensitive: dict[str, set[str]] = {}
        self.zone: tzinfo = UTC
        self.zone_name = "UTC"

    def register(self, key: str) -> Callable[[T], T]:
        def decorator(cls: T) -> T:
            self._overrides.append((key, cls))
            return cls

        return decorator

    def build(self) -> None:
        config = self.config
        errors: list[str] = []
        patterns = _sensitive_patterns(config, errors)
        exclude_models = _name_list(config, "exclude_models", errors)
        read_only_models = _name_list(config, "read_only_models", errors)
        admin_modules = _name_list(config, "admin_modules", errors)
        _name_list(config, "allowed_ips", errors)
        zone, zone_name = _zone(config, errors)
        models = config.adapter.list_models()
        schema = {info.key: {field.name: field for field in config.adapter.describe(info.model)} for info in models}
        sensitive = {
            key: {name for name in fields if patterns and any(pattern in name.lower() for pattern in patterns)}
            for key, fields in schema.items()
        }
        config.adapter.hide_from_names(sensitive)
        errors.extend(_config_errors(config, schema))
        for key in exclude_models:
            if key not in schema:
                errors.append(f"AdminConfig.exclude_models: unknown model {key!r}")
        registered = {
            info.key: info for info in models if info.key not in exclude_models and info.table not in HISTORY_TABLES
        }
        for key in read_only_models:
            if key not in registered:
                errors.append(f"AdminConfig.read_only_models: unknown or excluded model {key!r}")
        overrides = self._collect_overrides(registered, admin_modules, errors)
        shared = Counter(overrides.values())
        groups = self._group_names(registered, _groups(config, errors), errors)
        admins = {}
        for key, info in registered.items():
            override = overrides.get(key, ModelAdmin)
            note = f"[{key}] " if shared[override] > 1 else ""
            try:
                options = override()
            except Exception as exc:
                if _needs_arguments(override):
                    problem = f"cannot be instantiated without arguments ({type(exc).__name__}: {exc})"
                else:
                    problem = f"could not be instantiated ({_exception_text(exc)})"
                errors.append(f"{override.__name__}: {note}{problem}")
                continue
            admins[key] = bind_admin(
                info,
                schema,
                sensitive,
                options,
                errors,
                read_only=key in read_only_models,
                group=groups[key],
                shared=shared[override] > 1,
            )
        warnings: list[str] = []
        fills = getattr(config.adapter, "fills_fields", None)
        bind_inlines(admins, schema, sensitive, errors, warnings, fills if callable(fills) else None)
        if errors:
            raise ConfigError("\n".join(errors))
        indexed = getattr(config.adapter, "indexed", None)
        if callable(indexed):
            warnings.extend(_unindexed_inlines(admins, indexed))
        for warning in warnings:
            logger.warning("%s", warning)
        self._sensitive = sensitive
        self._admins = admins
        self.zone, self.zone_name = zone, zone_name

    def get(self, key: str) -> BoundAdmin:
        return self._admins[key]

    def sensitive_fields(self, key: str) -> set[str]:
        return set(self._sensitive[key])

    def groups(self, request: "Request | None") -> list[tuple[str, list[BoundAdmin]]]:
        grouped: dict[str, list[BoundAdmin]] = {}
        for admin in self._admins.values():
            if admin.options.has_view_permission(request):
                grouped.setdefault(admin.group, []).append(admin)
        configured = list(self.config.groups or {})
        position = {name: index for index, name in enumerate(configured)}
        ordered = sorted(grouped.items(), key=lambda item: (position.get(item[0], len(position)), item[0]))
        return [(name, sorted(admins, key=lambda admin: admin.label.lower())) for name, admins in ordered]

    def _collect_overrides(
        self, registered: Mapping[str, ModelInfo], admin_modules: list[str], errors: list[str]
    ) -> dict[str, type[ModelAdmin]]:
        for module in admin_modules:
            importlib.import_module(module)
        overrides: dict[str, type[ModelAdmin]] = {}
        for key, cls in [*_registrations_under(admin_modules), *self._overrides]:
            owner = getattr(cls, "__name__", repr(cls))
            if not (isinstance(cls, type) and issubclass(cls, ModelAdmin)):
                errors.append(f"{owner}.register: must be a subclass of ModelAdmin")
            elif key not in registered:
                errors.append(f"{owner}.register: unknown or excluded model {key!r}")
            elif key in overrides and overrides[key] is not cls:
                errors.append(f"{owner}.register: {key} is already registered with {overrides[key].__name__}")
            else:
                overrides[key] = cls
        return overrides

    def _group_names(
        self, registered: Mapping[str, ModelInfo], configured: dict[str, list[str]], errors: list[str]
    ) -> dict[str, str]:
        groups = {key: _default_group(info.module) for key, info in registered.items()}
        assigned: set[str] = set()
        for name, keys in configured.items():
            for key in keys:
                if key not in registered:
                    errors.append(f"AdminConfig.groups: unknown or excluded model {key!r}")
                elif key in assigned:
                    errors.append(f"AdminConfig.groups: {key} is in more than one group")
                else:
                    assigned.add(key)
                    groups[key] = name
        return groups


def _exception_text(exc: BaseException) -> str:
    lines = str(exc).strip().splitlines()
    first = lines[0].strip()[:_EXCEPTION_TEXT_LIMIT] if lines else ""
    return f"{type(exc).__name__}: {first}" if first else type(exc).__name__


def _needs_arguments(cls: Any) -> bool:
    try:
        inspect.signature(cls).bind()
    except TypeError:
        return True
    except ValueError:
        return False
    return False


def _config_errors(config: AdminConfig, schema: Mapping[str, Mapping[str, FieldInfo]]) -> list[str]:
    errors = []
    names = {"user_model": config.user_model}
    names.update({option: getattr(config, option) for option in ("login_field", "password_field", "access_flag")})
    for option, value in names.items():
        if not isinstance(value, str):
            errors.append(f"AdminConfig.{option}: must be a string")
    user_fields = schema.get(config.user_model) if isinstance(config.user_model, str) else None
    if isinstance(config.user_model, str) and user_fields is None:
        errors.append(f"AdminConfig.user_model: unknown model {config.user_model!r}")
    if user_fields is not None:
        expected_types = {"login_field": FieldType.STR, "password_field": None, "access_flag": FieldType.BOOL}
        for option, expected in expected_types.items():
            name = names[option]
            if not isinstance(name, str):
                continue
            field = user_fields.get(name)
            if field is None:
                errors.append(f"AdminConfig.{option}: {config.user_model} has no field {name!r}")
            elif expected is not None and field.type is not expected:
                errors.append(
                    f"AdminConfig.{option}: must be a {expected} field, {config.user_model}.{name} is {field.type}"
                )
    for method, signature in _ADAPTER_METHODS.items():
        if not callable(getattr(config.adapter, method, None)):
            errors.append(f"AdminConfig.adapter: must provide {method}({signature})")
    store = getattr(config.adapter, "history", None)
    if store is not None:
        for method, names in _STORE_METHODS.items():
            if not _takes(getattr(store, method, None), names):
                errors.append(f"AdminConfig.adapter.history: must provide {method}({', '.join(names)})")
    if not isinstance(config.secret_key, str) or len(config.secret_key) < 16:
        errors.append("AdminConfig.secret_key: must be a string of at least 16 characters")
    for option in ("session_seconds", "exact_count_threshold", "max_cascade_rows", "max_export_rows"):
        if not _is_positive_int(getattr(config, option)):
            errors.append(f"AdminConfig.{option}: must be a positive integer")
    if _is_positive_int(config.max_export_rows) and config.max_export_rows > MAX_EXPORT_ROWS:
        errors.append(f"AdminConfig.max_export_rows: must be at most {MAX_EXPORT_ROWS}")
    for option in ("startup", "shutdown"):
        hook = getattr(config, option)
        if hook is not None and not callable(hook):
            errors.append(f"AdminConfig.{option}: must be a callable or None")
    return errors


def _takes(method: Any, names: tuple[str, ...]) -> bool:
    if not callable(method):
        return False
    try:
        parameters = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return True
    if any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
        return True
    return all(name in parameters for name in names)
