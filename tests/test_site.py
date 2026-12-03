import pytest

import dataclasses
import importlib
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from devadmin import AdminConfig, ConfigError, ModelAdmin, SimpleFilter, action, display
from devadmin.adapters.base import FieldInfo, ModelInfo, Relation
from devadmin.adapters.base import Filter, FieldType, Order
from devadmin.core.site import ActionSpec, Site, model_label, plural_label
from tests.app.admin import BookAdmin


def test_every_model_is_registered_with_defaults(db, site):
    book = site.get("models.Book")
    assert [c.name for c in book.list_columns] == ["id", "title", "isbn", "price", "status", "published_on"]
    with pytest.raises(KeyError):
        site.get("models.DevadminAction")


def test_default_search_and_filters(db, site):
    book = site.get("models.Book")
    assert book.search_fields == ["=id", "^isbn"]
    assert book.filter_names == ["status"]
    assert site.get("models.Author").search_fields == ["=id"]
    assert site.get("models.Account").filter_names == ["is_superuser", "is_active"]


def test_sensitive_fields_follow_the_patterns(db, site):
    assert site.sensitive_fields("models.Account") == {"password_hash", "api_token"}
    assert "password_hash" not in [c.name for c in site.get("models.Account").list_columns]


def test_override_class_replaces_defaults(db, site_with_overrides):
    book = site_with_overrides.get("models.Book")
    assert [c.name for c in book.list_columns] == ["id", "title", "author__name", "is_cheap"]
    assert book.list_columns[2].kind == "path" and book.list_columns[3].kind == "method"


def test_read_only_models_cannot_be_changed(db, make_site):
    site = make_site(read_only_models=["models.Review"])
    review = site.get("models.Review")
    assert review.read_only and not review.options.has_delete_permission(None)


def test_groups_follow_the_defining_module(db, site):
    assert [name for name, _ in site.groups(None)] == ["Models"]


@pytest.mark.parametrize("attrs, option", [
    ({"list_display": ["nope"]}, "list_display"),
    ({"list_display": ["tags"]}, "list_display"),
    ({"search_fields": ["author__nope"]}, "search_fields"),
    ({"list_filter": ["meta"]}, "list_filter"),
])
def test_bad_options_stop_startup(db, make_site, attrs, option):
    with pytest.raises(ConfigError, match=option):
        make_site(overrides={"models.Book": type("BookAdmin", (ModelAdmin,), attrs)})


def _errors(make_site, **kwargs) -> list[str]:
    with pytest.raises(ConfigError) as caught:
        make_site(**kwargs)
    return str(caught.value).splitlines()


def _override_errors(make_site, key, attrs, **config) -> list[str]:
    name = {"models.Book": "BookAdmin", "models.Account": "AccountAdmin"}.get(key, "OtherAdmin")
    return _errors(make_site, overrides={key: type(name, (ModelAdmin,), attrs)}, **config)


def test_default_columns_skip_text_json_relations_and_sensitive(db, site):
    assert [c.name for c in site.get("models.Account").list_columns] == ["id", "email", "is_superuser", "is_active"]
    assert [c.name for c in site.get("models.Author").list_columns] == ["id", "name"]
    assert [c.name for c in site.get("models.Review").list_columns] == ["id", "rating"]


def test_default_ordering_and_per_page(db, site):
    book = site.get("models.Book")
    assert book.ordering == [Order("id", True)]
    assert book.list_per_page == 50


def test_default_filters_map_to_field_infos(db, site):
    account = site.get("models.Account")
    assert account.filters["is_active"].type is FieldType.BOOL
    assert site.get("models.Author").filter_names == []


def test_default_columns_describe_fields(db, site):
    columns = {c.name: c for c in site.get("models.Account").list_columns}
    assert columns["is_active"].boolean and columns["is_active"].kind == "field"
    assert columns["email"].label == "Email" and columns["email"].sortable_path == "email"
    assert not columns["email"].boolean
    assert site.get("models.Account").link_columns == {"id"}


def test_override_columns_carry_labels_sorting_and_booleans(db, site_with_overrides):
    columns = site_with_overrides.get("models.Book").list_columns
    path, method = columns[2], columns[3]
    assert (path.label, path.sortable_path, path.boolean) == ("Author name", "author__name", False)
    assert (method.label, method.sortable_path, method.boolean) == ("Cheap", None, True)


def test_override_search_and_filters_are_kept(db, site_with_overrides):
    book = site_with_overrides.get("models.Book")
    assert book.search_fields == ["=id", "^isbn", "title"]
    assert book.filter_names == ["status"]
    assert book.ordering == [Order("id", True)]


def test_display_ordering_and_unsortable_columns(db, make_site):
    class PricedBookAdmin(ModelAdmin):
        list_display = ["title", "meta", "author", "price_label"]
        list_display_links = ["title", "price_label"]

        @display(ordering="price")
        def price_label(self, obj):
            return f"{obj.price} USD"

    book = make_site(overrides={"models.Book": PricedBookAdmin}).get("models.Book")
    columns = {c.name: c for c in book.list_columns}
    assert columns["meta"].sortable_path is None
    assert columns["author"].sortable_path == "author" and columns["author"].kind == "field"
    assert columns["price_label"].sortable_path == "price" and columns["price_label"].label == "Price label"
    assert book.link_columns == {"title", "price_label"}


def test_a_field_wins_over_a_method_of_the_same_name(db, make_site):
    class TitleAdmin(ModelAdmin):
        list_display = ["title"]

        def title(self, obj):
            return "method"

    column = make_site(overrides={"models.Book": TitleAdmin}).get("models.Book").list_columns[0]
    assert column.kind == "field"


def test_unknown_display_ordering_is_rejected(db, make_site):
    class BadOrderingAdmin(ModelAdmin):
        list_display = ["label"]

        @display(ordering="author__nope")
        def label(self, obj):
            return ""

    errors = _errors(make_site, overrides={"models.Book": BadOrderingAdmin})
    assert len(errors) == 1 and errors[0].startswith("BadOrderingAdmin.list_display: ")


def test_list_display_links_must_be_columns(db, make_site):
    errors = _override_errors(make_site, "models.Book", {"list_display": ["id"], "list_display_links": ["title"]})
    assert errors[0].startswith("BookAdmin.list_display_links: ")


@pytest.mark.parametrize("entry", ["^price", "price", "=author", "tags__name", "=meta", "author__books__title"])
def test_search_fields_reject_unsearchable_paths(db, make_site, entry):
    errors = _override_errors(make_site, "models.Book", {"search_fields": [entry]})
    assert len(errors) == 1 and errors[0].startswith("BookAdmin.search_fields: ")


def test_search_fields_accept_exact_numbers_and_paths(db, make_site):
    book = make_site(
        overrides={"models.Book": type("BookAdmin", (ModelAdmin,), {"search_fields": ["=price", "author__name", "=author__id"]})}
    ).get("models.Book")
    assert book.search_fields == ["=price", "author__name", "=author__id"]


def test_search_through_a_nullable_fk_on_reviews(db, make_site):
    review = make_site(
        overrides={"models.Review": type("ReviewAdmin", (ModelAdmin,), {"search_fields": ["book__author__name"]})}
    ).get("models.Review")
    assert review.search_fields == ["book__author__name"]


@pytest.mark.parametrize("entry", ["published_on", "title", "price", "meta", "author__name", "nope"])
def test_list_filter_rejects_unsupported_entries(db, make_site, entry):
    errors = _override_errors(make_site, "models.Book", {"list_filter": [entry]})
    assert len(errors) == 1 and errors[0].startswith("BookAdmin.list_filter: ")


def test_list_filter_names_the_allowed_types(db, make_site):
    errors = _override_errors(make_site, "models.Book", {"list_filter": ["published_on"]})
    assert "bool, enum, fk" in errors[0]


class CheapFilter(SimpleFilter):
    title = "Cheap"
    parameter = "cheap"

    def lookups(self, request):
        return [("yes", "Yes")]

    def filters(self, value):
        return [Filter("price", "eq", 1)]


def test_list_filter_accepts_fk_and_simple_filters(db, make_site):
    book = make_site(
        overrides={"models.Book": type("BookAdmin", (ModelAdmin,), {"list_filter": ["author", CheapFilter, "status"]})}
    ).get("models.Book")
    assert book.filter_names == ["author", "cheap", "status"]
    assert book.filters["author"].type is FieldType.FK
    assert isinstance(book.filters["cheap"], CheapFilter)


def test_filter_parameters_must_be_unique_and_not_reserved(db, make_site):
    class QueryFilter(CheapFilter):
        parameter = "q"

    class StatusFilter(CheapFilter):
        parameter = "status"

    errors = _override_errors(make_site, "models.Book", {"list_filter": ["status", QueryFilter, StatusFilter]})
    assert len(errors) == 2 and all(e.startswith("BookAdmin.list_filter: ") for e in errors)


def test_incomplete_simple_filter_is_rejected(db, make_site):
    class Incomplete(SimpleFilter):
        parameter = "x"

    errors = _override_errors(make_site, "models.Book", {"list_filter": [Incomplete]})
    assert len(errors) == 1 and errors[0].startswith("BookAdmin.list_filter: ")


def test_ordering_override_is_resolved(db, make_site):
    book = make_site(
        overrides={"models.Book": type("BookAdmin", (ModelAdmin,), {"ordering": ["title", "-author__name"]})}
    ).get("models.Book")
    assert book.ordering == [Order("title", False), Order("author__name", True)]


@pytest.mark.parametrize("entry", ["tags", "meta", "-nope", "author__bio__x"])
def test_ordering_rejects_unsortable_paths(db, make_site, entry):
    errors = _override_errors(make_site, "models.Book", {"ordering": [entry]})
    assert len(errors) == 1 and errors[0].startswith("BookAdmin.ordering: ")


@pytest.mark.parametrize("option, value", [
    ("list_display", ["password_hash"]),
    ("search_fields", ["^api_token"]),
    ("list_filter", ["password_hash"]),
    ("ordering", ["-password_hash"]),
    ("fields", ["email", "password_hash"]),
    ("readonly_fields", ["api_token"]),
    ("fieldsets", [(None, {"fields": ["email", "api_token"]})]),
])
def test_sensitive_fields_are_never_exposed_by_overrides(db, make_site, option, value):
    errors = _override_errors(make_site, "models.Account", {option: value})
    assert len(errors) == 1 and errors[0].startswith(f"AccountAdmin.{option}: ") and "sensitive" in errors[0]


@pytest.mark.parametrize("option, value", [
    ("list_display", ["author__name"]),
    ("search_fields", ["^author__name"]),
    ("ordering", ["author__name"]),
])
def test_paths_ending_in_a_sensitive_field_are_rejected(db, make_site, option, value):
    patterns = ("password", "secret", "token", "hash", "name")
    errors = _override_errors(make_site, "models.Book", {option: value}, sensitive_patterns=patterns)
    assert len(errors) == 1 and errors[0].startswith(f"BookAdmin.{option}: ") and "sensitive" in errors[0]


def test_sensitive_patterns_are_case_insensitive(db, make_site):
    site = make_site(sensitive_patterns=("PASSWORD", "Token"))
    assert site.sensitive_fields("models.Account") == {"password_hash", "api_token"}
    assert site.get("models.Account").sensitive == {"password_hash", "api_token"}


def test_default_form_fields_leave_out_sensitive_fields(db, site):
    account = site.get("models.Account")
    assert account.form_fields == ["id", "email", "is_superuser", "is_active"]
    assert account.readonly_fields == set() and account.fieldsets is None
    book = site.get("models.Book")
    assert book.form_fields == [
        "id", "title", "isbn", "price", "status", "published_on", "meta", "author", "publisher", "tags"
    ]


def test_form_options_shape_the_form(db, make_site):
    class FormBookAdmin(ModelAdmin):
        fields = ["title", "isbn", "price", "status"]
        exclude = ["isbn"]
        readonly_fields = ["status"]

    book = make_site(overrides={"models.Book": FormBookAdmin}).get("models.Book")
    assert book.form_fields == ["title", "price", "status"]
    assert book.readonly_fields == {"status"}


def test_fieldsets_give_the_form_order(db, make_site):
    class FieldsetBookAdmin(ModelAdmin):
        fieldsets = [("Main", {"fields": ["title", "isbn"]}), (None, {"fields": ["price", "author"]})]
        exclude = ["isbn"]

    book = make_site(overrides={"models.Book": FieldsetBookAdmin}).get("models.Book")
    assert book.form_fields == ["title", "price", "author"]
    assert book.fieldsets == [("Main", ["title"]), (None, ["price", "author"])]


@pytest.mark.parametrize("attrs, option", [
    ({"fields": ["title"], "fieldsets": [(None, {"fields": ["isbn"]})]}, "fields"),
    ({"fields": ["title", "title"]}, "fields"),
    ({"fieldsets": [("A", {"fields": ["title"]}), ("B", {"fields": ["title"]})]}, "fieldsets"),
    ({"fieldsets": [("A", ["title"])]}, "fieldsets"),
    ({"fields": ["nope"]}, "fields"),
    ({"exclude": ["nope"]}, "exclude"),
    ({"readonly_fields": ["nope"]}, "readonly_fields"),
    ({"fieldsets": [("A", {"fields": ["nope"]})]}, "fieldsets"),
])
def test_bad_form_options_are_rejected(db, make_site, attrs, option):
    errors = _override_errors(make_site, "models.Book", attrs)
    assert len(errors) == 1 and errors[0].startswith(f"BookAdmin.{option}: ")


def test_actions_are_bound_from_decorated_methods(db, make_site):
    async def archive(admin, request, objects):
        return admin

    archive = action(description="Archive", permission="delete")(archive)

    class ActionBookAdmin(ModelAdmin):
        transactional = True

        @action(description="Publish", confirm=True)
        async def publish(self, request, objects):
            return self

        actions = ["publish", archive]

    book = make_site(overrides={"models.Book": ActionBookAdmin}).get("models.Book")
    assert list(book.actions) == ["publish", "archive"]
    publish = book.actions["publish"]
    assert isinstance(publish, ActionSpec)
    assert (publish.description, publish.confirm, publish.permission, publish.transactional) == (
        "Publish", True, "change", True
    )
    assert publish.handler.__self__ is book.options
    assert book.actions["archive"].handler.__self__ is book.options
    assert book.actions["archive"].permission == "delete"


def test_action_transactional_comes_from_the_action_or_the_class(db, make_site):
    class ActionBookAdmin(ModelAdmin):
        @action(description="Quick", transactional=True)
        async def quick(self, request, objects): ...

        @action(description="Slow")
        async def slow(self, request, objects): ...

        actions = ["quick", "slow"]

    actions = make_site(overrides={"models.Book": ActionBookAdmin}).get("models.Book").actions
    assert actions["quick"].transactional and not actions["slow"].transactional


def test_default_admin_has_no_actions(db, site):
    assert site.get("models.Book").actions == {}


@pytest.mark.parametrize("member", ["plain", "missing", "bad_permission", "delete_selected"])
def test_bad_actions_are_rejected(db, make_site, member):
    class ActionBookAdmin(ModelAdmin):
        async def plain(self, request, objects): ...

        @action(description="Bad", permission="own")
        async def bad_permission(self, request, objects): ...

        @action(description="Shadow")
        async def delete_selected(self, request, objects): ...

    ActionBookAdmin.actions = [member]
    errors = _errors(make_site, overrides={"models.Book": ActionBookAdmin})
    assert len(errors) == 1 and errors[0].startswith("ActionBookAdmin.actions: ")


def test_read_only_ignores_permissive_overrides(db, make_site):
    class OpenReviewAdmin(ModelAdmin):
        def has_add_permission(self, request):
            return True

        def has_change_permission(self, request, obj=None):
            return True

        def has_view_permission(self, request, obj=None):
            return False

    review = make_site(overrides={"models.Review": OpenReviewAdmin}, read_only_models=["models.Review"]).get(
        "models.Review"
    )
    options = review.options
    assert not options.has_add_permission(None)
    assert not options.has_change_permission(None)
    assert not options.has_change_permission(None, obj=object())
    assert not options.has_delete_permission(None, None)
    assert not options.has_view_permission(None)


def test_models_are_editable_by_default(db, site):
    options = site.get("models.Review").options
    assert not site.get("models.Review").read_only
    assert options.has_view_permission(None) and options.has_add_permission(None)
    assert options.has_change_permission(None) and options.has_delete_permission(None)


async def test_model_admin_defaults(db, site):
    options = site.get("models.Book").options
    assert type(options) is ModelAdmin and options.get_queryset_filters(None) == []
    assert ModelAdmin.transactional is False
    with pytest.raises(NotImplementedError, match="handled by the panel"):
        await options.save_model(None, None, {}, True)
    with pytest.raises(NotImplementedError, match="handled by the panel"):
        await options.delete_model(None, None)


def test_excluded_models_are_not_registered(db, make_site):
    site = make_site(exclude_models=["models.Tag"])
    with pytest.raises(KeyError):
        site.get("models.Tag")
    with pytest.raises(KeyError):
        site.get("models.DevadminChange")
    assert site.sensitive_fields("models.Tag") == set()


def test_excluded_models_can_still_be_joined(db, make_site):
    site = make_site(
        exclude_models=["models.Author"],
        overrides={"models.Book": type("BookAdmin", (ModelAdmin,), {"list_display": ["author__name"]})},
    )
    assert site.get("models.Book").list_columns[0].kind == "path"


def test_unknown_model_keys_in_the_config_are_rejected(db, make_site):
    errors = _errors(make_site, exclude_models=["models.Nope"], read_only_models=["models.Typo"])
    assert sorted(errors) == [
        "AdminConfig.exclude_models: unknown model 'models.Nope'",
        "AdminConfig.read_only_models: unknown or excluded model 'models.Typo'",
    ]


def test_register_on_an_unknown_or_excluded_model_is_rejected(db, make_site):
    errors = _errors(make_site, overrides={"models.Nope": BookAdmin, "models.DevadminAction": BookAdmin})
    assert errors == [
        "BookAdmin.register: unknown or excluded model 'models.Nope'",
        "BookAdmin.register: unknown or excluded model 'models.DevadminAction'",
    ]


def test_site_register_and_double_registration(db, config):
    site = Site(config)

    @site.register("models.Book")
    class FirstBookAdmin(ModelAdmin):
        list_display = ["title"]

    assert FirstBookAdmin.list_display == ["title"]
    site.build()
    assert [c.name for c in site.get("models.Book").list_columns] == ["title"]

    @site.register("models.Book")
    class SecondBookAdmin(ModelAdmin):
        pass

    with pytest.raises(ConfigError, match=r"SecondBookAdmin\.register: models\.Book is already registered with FirstBookAdmin"):
        site.build()


def test_register_needs_a_model_admin(db, make_site):
    errors = _errors(make_site, overrides={"models.Book": object})
    assert errors == ["object.register: must be a subclass of ModelAdmin"]


def test_admin_modules_are_imported_and_stay_registered(db, make_site):
    first = make_site(admin_modules=["tests.app.registered_admin"])
    second = make_site(admin_modules=["tests.app.registered_admin"])
    for built in (first, second):
        assert type(built.get("models.Author").options).__name__ == "AuthorAdmin"
    assert type(make_site().get("models.Author").options) is ModelAdmin


def test_unknown_options_are_rejected(db, make_site):
    errors = _override_errors(make_site, "models.Book", {"list_displays": ["title"], "per_page": 10})
    assert sorted(errors) == [
        "BookAdmin.list_displays: not a supported option (did you mean 'list_display'?);"
        " prefix helper constants with an underscore",
        "BookAdmin.per_page: not a supported option (did you mean 'list_per_page'?);"
        " prefix helper constants with an underscore",
    ]


@pytest.mark.parametrize("attrs, option", [
    ({"list_display": "title"}, "list_display"),
    ({"list_display": []}, "list_display"),
    ({"list_display": ["title", "title"]}, "list_display"),
    ({"list_per_page": 0}, "list_per_page"),
    ({"list_per_page": True}, "list_per_page"),
    ({"list_select_related": ["title"]}, "list_select_related"),
    ({"list_filter": "status"}, "list_filter"),
    ({"actions": "publish"}, "actions"),
])
def test_option_values_are_type_checked(db, make_site, attrs, option):
    errors = _override_errors(make_site, "models.Book", attrs)
    assert len(errors) == 1 and errors[0].startswith(f"BookAdmin.{option}: ")


def test_list_select_related_accepts_fk_paths(db, make_site):
    review = make_site(
        overrides={"models.Review": type("ReviewAdmin", (ModelAdmin,), {"list_select_related": ["book__author"]})}
    ).get("models.Review")
    assert review.select_related == ["book__author"]


def test_every_problem_is_reported_at_once(db, make_site):
    errors = _override_errors(
        make_site,
        "models.Book",
        {"list_display": ["nope"], "search_fields": ["nope"], "ordering": ["nope"]},
        user_model="models.Nope",
    )
    assert len(errors) == 4
    assert {e.split(":")[0] for e in errors} == {
        "BookAdmin.list_display", "BookAdmin.search_fields", "BookAdmin.ordering", "AdminConfig.user_model"
    }


@pytest.mark.parametrize("overrides, expected", [
    ({"user_model": "models.Nope"}, "AdminConfig.user_model: unknown model 'models.Nope'"),
    ({"login_field": "login"}, "AdminConfig.login_field: models.Account has no field 'login'"),
    ({"login_field": "is_active"}, "AdminConfig.login_field: must be a str field, models.Account.is_active is bool"),
    ({"password_field": "pw"}, "AdminConfig.password_field: models.Account has no field 'pw'"),
    ({"access_flag": "is_staff"}, "AdminConfig.access_flag: models.Account has no field 'is_staff'"),
    ({"access_flag": "email"}, "AdminConfig.access_flag: must be a bool field, models.Account.email is str"),
    ({"secret_key": "short"}, "AdminConfig.secret_key: must be a string of at least 16 characters"),
    ({"secret_key": ""}, "AdminConfig.secret_key: must be a string of at least 16 characters"),
    ({"session_seconds": 0}, "AdminConfig.session_seconds: must be a positive integer"),
    ({"exact_count_threshold": -1}, "AdminConfig.exact_count_threshold: must be a positive integer"),
    ({"max_cascade_rows": 0}, "AdminConfig.max_cascade_rows: must be a positive integer"),
    ({"max_export_rows": 0}, "AdminConfig.max_export_rows: must be a positive integer"),
    ({"max_export_rows": True}, "AdminConfig.max_export_rows: must be a positive integer"),
    ({"max_export_rows": "100"}, "AdminConfig.max_export_rows: must be a positive integer"),
    ({"max_export_rows": 1_000_001}, "AdminConfig.max_export_rows: must be at most 1000000"),
    ({"sensitive_patterns": ("password", "")}, "AdminConfig.sensitive_patterns: must be a tuple of non-empty strings"),
])
def test_config_errors(db, make_site, overrides, expected):
    assert _errors(make_site, **overrides) == [expected]


def test_groups_from_config(db, make_site):
    site = make_site(groups={"Catalogue": ["models.Book", "models.Author"], "Access": ["models.Account"]})
    groups = [(name, [admin.info.name for admin in admins]) for name, admins in site.groups(None)]
    assert groups == [
        ("Catalogue", ["Author", "Book"]),
        ("Access", ["Account"]),
        ("Models", ["Publisher", "Review", "Tag"]),
    ]


async def test_configured_groups_keep_the_config_order_before_the_other_groups(kinds_db, make_config):
    site = Site(
        make_config(
            groups={
                "Zoo": ["models.Tag", "models.Author"],
                "Access": ["models.Account"],
                "Middle": ["kinds.Slot", "kinds.Gadget"],
            }
        )
    )
    site.build()
    groups = [(name, [admin.info.name for admin in admins]) for name, admins in site.groups(None)]
    assert [name for name, _ in groups] == ["Zoo", "Access", "Middle", "Kinds", "Models"]
    assert groups[0] == ("Zoo", ["Author", "Tag"])
    assert groups[2] == ("Middle", ["Gadget", "Slot"])
    assert groups[4] == ("Models", ["Book", "Publisher", "Review"])


def test_groups_with_unknown_or_repeated_keys_are_rejected(db, make_site):
    errors = _errors(make_site, groups={"A": ["models.Book", "models.Nope"], "B": ["models.Book"]})
    assert sorted(errors) == [
        "AdminConfig.groups: models.Book is in more than one group",
        "AdminConfig.groups: unknown or excluded model 'models.Nope'",
    ]


def test_groups_hide_models_the_request_cannot_view(db, make_site):
    class HiddenAdmin(ModelAdmin):
        def has_view_permission(self, request, obj=None):
            return request == "allowed"

    site = make_site(
        groups={"Hidden": ["models.Tag"]},
        overrides={"models.Tag": HiddenAdmin},
    )
    assert [name for name, _ in site.groups(None)] == ["Models"]
    assert [name for name, _ in site.groups("allowed")] == ["Hidden", "Models"]
    models = dict(site.groups(None))["Models"]
    assert [admin.info.name for admin in models] == ["Account", "Author", "Book", "Publisher", "Review"]


def test_bound_admin_labels(db, site):
    book = site.get("models.Book")
    assert (book.label, book.label_plural, book.group) == ("Book", "Books", "Models")
    assert site.get("models.Account").pk.name == "id"


@pytest.mark.parametrize("name, label, plural", [
    ("OrderItem", "Order item", "Order items"),
    ("Address", "Address", "Addresses"),
    ("Category", "Category", "Categories"),
    ("Key", "Key", "Keys"),
    ("Box", "Box", "Boxes"),
    ("Batch", "Batch", "Batches"),
    ("APIKey", "API key", "API keys"),
    ("Status", "Status", "Statuses"),
])
def test_model_labels(name, label, plural):
    assert model_label(name) == label and plural_label(label) == plural


async def test_unusual_models_get_working_defaults(kinds_db, make_config):
    site = Site(make_config())
    site.build()
    profile = site.get("kinds.Profile")
    assert profile.search_fields == ["=gadget"] and [c.name for c in profile.list_columns] == ["gadget", "note"]
    assert site.get("kinds.CharKey").search_fields == ["=code"]
    gadget = site.get("kinds.Gadget")
    assert gadget.search_fields == ["=id", "^code"]
    assert [c.name for c in gadget.list_columns] == ["id", "code", "count", "big", "small", "ratio"]
    assert gadget.filter_names == ["level"]
    assert [name for name, _ in site.groups(None)] == ["Kinds", "Models"]
    assert site.get("kinds.Gadget").label_plural == "Gadgets"


def test_site_get_before_build_raises(config):
    with pytest.raises(KeyError):
        Site(config).get("models.Book")


def test_admin_package_submodules_are_applied_on_every_build(db, make_site):
    for _ in range(2):
        built = make_site(admin_modules=["tests.app.admin_package"])
        assert type(built.get("models.Book").options).__name__ == "PackageBookAdmin"


def test_stray_registrations_do_not_reach_a_site(db, make_site):
    importlib.import_module("tests.app.stray_admin")
    built = make_site(admin_modules=["tests.app.admin_package"])
    assert type(built.get("models.Tag").options) is ModelAdmin
    assert type(make_site().get("models.Book").options) is ModelAdmin


def test_a_failed_build_does_not_lose_registrations(db, make_site):
    with pytest.raises(ConfigError):
        make_site(admin_modules=["tests.app.admin_package"], secret_key="short")
    built = make_site(admin_modules=["tests.app.admin_package"])
    assert type(built.get("models.Book").options).__name__ == "PackageBookAdmin"


def test_sites_with_different_admin_modules_get_only_their_own(db, make_site):
    books = make_site(admin_modules=["tests.app.admin_package"])
    authors = make_site(admin_modules=["tests.app.registered_admin"])
    assert type(books.get("models.Book").options).__name__ == "PackageBookAdmin"
    assert type(books.get("models.Author").options) is ModelAdmin
    assert type(authors.get("models.Author").options).__name__ == "AuthorAdmin"
    assert type(authors.get("models.Book").options) is ModelAdmin


def test_a_module_name_prefix_is_not_a_package(db, make_site):
    importlib.import_module("tests.app.admin_package")
    built = make_site(admin_modules=["tests.app.admin"])
    assert type(built.get("models.Book").options) is ModelAdmin


@pytest.mark.parametrize("overrides, expected", [
    (
        {"sensitive_patterns": "password"},
        "AdminConfig.sensitive_patterns: must be a tuple of strings, not a string; write a single pattern as ('password',)",
    ),
    ({"sensitive_patterns": (None,)}, "AdminConfig.sensitive_patterns: must be a tuple of non-empty strings"),
    (
        {"admin_modules": "tests.app.registered_admin"},
        "AdminConfig.admin_modules: must be a list, not a string; write a single entry as ['tests.app.registered_admin']",
    ),
    (
        {"read_only_models": "models.Review"},
        "AdminConfig.read_only_models: must be a list, not a string; write a single entry as ['models.Review']",
    ),
    (
        {"exclude_models": "models.Tag"},
        "AdminConfig.exclude_models: must be a list, not a string; write a single entry as ['models.Tag']",
    ),
    (
        {"allowed_ips": "10.0.0.0/8"},
        "AdminConfig.allowed_ips: must be a list, not a string; write a single entry as ['10.0.0.0/8']",
    ),
    (
        {"groups": {"A": "models.Book"}},
        "AdminConfig.groups: 'A' must be a list, not a string; write a single entry as ['models.Book']",
    ),
    ({"groups": ["models.Book"]}, "AdminConfig.groups: must be a dict of group name to a list of model keys"),
    ({"user_model": ["models.Account"]}, "AdminConfig.user_model: must be a string"),
    ({"login_field": None}, "AdminConfig.login_field: must be a string"),
])
def test_config_values_are_checked_before_use(db, make_site, overrides, expected):
    assert _errors(make_site, **overrides) == [expected]


@pytest.mark.parametrize("option", [
    "list_display", "list_display_links", "search_fields", "list_filter", "ordering",
    "fields", "exclude", "readonly_fields", "actions", "list_select_related",
])
def test_a_bare_string_is_not_a_list(db, make_site, option):
    errors = _override_errors(make_site, "models.Book", {option: "title"})
    assert errors == [f"BookAdmin.{option}: must be a list, not a string; write a single entry as ['title']"]


def test_a_raising_property_in_list_display_is_reported(db, make_site):
    class PropertyAdmin(ModelAdmin):
        list_display = ["title", "broken"]

        @property
        def broken(self):
            raise RuntimeError("boom")

    errors = _errors(make_site, overrides={"models.Book": PropertyAdmin})
    assert errors == ["PropertyAdmin.list_display: 'broken' is a property; a column needs a method that takes the object"]


def test_permission_properties_are_reported_on_read_only_models(db, make_site):
    class PropertyPermissionAdmin(ModelAdmin):
        @property
        def has_delete_permission(self):
            return lambda request, obj=None: True

    errors = _errors(make_site, overrides={"models.Review": PropertyPermissionAdmin}, read_only_models=["models.Review"])
    assert errors == ["PropertyPermissionAdmin.has_delete_permission: must be a method, not a property"]


def test_a_permission_that_cannot_be_replaced_is_reported(db, make_site):
    class FrozenAdmin(ModelAdmin):
        def __setattr__(self, name, value):
            raise AttributeError("frozen")

    errors = _errors(make_site, overrides={"models.Review": FrozenAdmin}, read_only_models=["models.Review"])
    assert [error.split(":")[0] for error in errors] == [
        "FrozenAdmin.has_add_permission", "FrozenAdmin.has_change_permission", "FrozenAdmin.has_delete_permission"
    ]
    assert "cannot be replaced to make the model read-only" in errors[0]


def test_classes_that_need_arguments_are_reported(db, make_site):
    class NeedsArgsAdmin(ModelAdmin):
        def __init__(self, required):
            self.required = required

    class NeedsArgsFilter(CheapFilter):
        def __init__(self, required):
            self.required = required

    errors = _errors(
        make_site,
        overrides={"models.Book": NeedsArgsAdmin, "models.Tag": type("TagAdmin", (ModelAdmin,), {"list_filter": [NeedsArgsFilter]})},
    )
    assert len(errors) == 2
    assert errors[0].startswith("NeedsArgsAdmin: cannot be instantiated without arguments (TypeError: ")
    assert errors[1].startswith("TagAdmin.list_filter: NeedsArgsFilter: cannot be instantiated without arguments (")


def test_column_methods_must_take_the_object(db, make_site):
    class SignatureAdmin(ModelAdmin):
        list_display = ["no_object", "two_objects", "async_label", "static_label", "flexible"]

        def no_object(self):
            return ""

        def two_objects(self, obj, other):
            return ""

        async def async_label(self, obj):
            return ""

        @staticmethod
        def static_label(obj):
            return ""

        def flexible(self, obj, extra=None, *args, **kwargs):
            return ""

    errors = _errors(make_site, overrides={"models.Book": SignatureAdmin})
    assert [error.split(" must")[0] for error in errors] == [
        "SignatureAdmin.list_display: 'no_object'",
        "SignatureAdmin.list_display: 'two_objects'",
    ]


def test_column_methods_with_valid_signatures_are_accepted(db, make_site):
    class SignatureAdmin(ModelAdmin):
        list_display = ["async_label", "static_label"]

        async def async_label(self, obj):
            return ""

        @staticmethod
        def static_label(obj):
            return ""

    columns = make_site(overrides={"models.Book": SignatureAdmin}).get("models.Book").list_columns
    assert [column.kind for column in columns] == ["method", "method"]


def _fake_field(name, kind, *, pk=False, unique=False, target=None):
    relation = Relation("fk", target, "token") if target else None
    return FieldInfo(
        name=name, label=name.replace("_", " ").capitalize(), type=kind, nullable=False, pk=pk, unique=unique,
        editable=not pk, max_length=None, choices=None, has_default=False, relation=relation, column=name,
    )


FAKE_SCHEMA = {
    "fake.Account": [
        _fake_field("id", FieldType.INT, pk=True),
        _fake_field("email", FieldType.STR, unique=True),
        _fake_field("password_hash", FieldType.STR),
        _fake_field("is_superuser", FieldType.BOOL),
    ],
    "fake.Session": [_fake_field("token", FieldType.STR, pk=True), _fake_field("label", FieldType.STR)],
    "fake.Login": [
        _fake_field("id", FieldType.INT, pk=True),
        _fake_field("session", FieldType.FK, target="fake.Session"),
    ],
    "fake.Thing": [
        _fake_field("id", FieldType.INT, pk=True),
        _fake_field("q", FieldType.BOOL),
        _fake_field("p", FieldType.ENUM),
        _fake_field("o", FieldType.BOOL),
        _fake_field("flag", FieldType.BOOL),
    ],
}


class FakeAdapter:
    def list_models(self):
        return [ModelInfo(key, key.split(".")[1], "fake.models", key.lower(), key) for key in FAKE_SCHEMA]

    def describe(self, model):
        return FAKE_SCHEMA[model]

    def hide_from_names(self, sensitive):
        pass

    def indexed(self, model, field):
        return True

    async def query_keys(self, model, query, limit):
        return []

    async def count_up_to(self, model, query, limit):
        return 0

    async def restore(self, model, data):
        raise NotImplementedError

    async def set_if(self, model, pk, field, expected, value):
        raise NotImplementedError

    def link_fields(self):
        return []

    async def count_links(self, model, field, keys, side):
        return {}

    async def read_links(self, model, field, keys, side, limit):
        return []

    async def add_links(self, model, field, pk, targets):
        return 0

    async def remove_links(self, model, field, pk, targets):
        return 0

    async def add_links_many(self, model, field, pairs):
        return 0

    async def restore_many(self, model, rows):
        raise NotImplementedError

    async def set_many_if(self, model, field, expected, values):
        raise NotImplementedError

    async def fk_reprs_many(self, objs):
        return [{} for _ in objs]


def _fake_site(overrides=None) -> Site:
    config = AdminConfig(
        adapter=FakeAdapter(),
        user_model="fake.Account",
        login_field="email",
        password_field="password_hash",
        verify_password=lambda plain, hashed: False,
        secret_key="fake-secret-key-0123456789",
    )
    built = Site(config, overrides=overrides)
    built.build()
    return built


def _fake_errors(key, attrs) -> list[str]:
    with pytest.raises(ConfigError) as caught:
        _fake_site({key: type("FakeAdmin", (ModelAdmin,), attrs)})
    return str(caught.value).splitlines()


def test_default_filters_never_use_reserved_parameters():
    thing = _fake_site().get("fake.Thing")
    assert thing.filter_names == ["flag"]
    assert [column.name for column in thing.list_columns] == ["id", "q", "p", "o", "flag"]


def test_a_sensitive_primary_key_is_shown_by_default_but_never_in_forms():
    session = _fake_site().get("fake.Session")
    assert session.sensitive == {"token"}
    assert [column.name for column in session.list_columns] == ["token", "label"]
    assert session.search_fields == ["=token"]
    assert session.form_fields == ["label"]


def test_overrides_may_name_their_own_sensitive_primary_key():
    session = _fake_site(
        {"fake.Session": type("SessionAdmin", (ModelAdmin,), {
            "list_display": ["token", "label"], "search_fields": ["=token"], "ordering": ["-token"],
        })}
    ).get("fake.Session")
    assert [column.name for column in session.list_columns] == ["token", "label"]
    assert session.search_fields == ["=token"]
    assert session.ordering == [Order("token", True)]


@pytest.mark.parametrize("key, option, value", [
    ("fake.Session", "search_fields", ["^token"]),
    ("fake.Session", "search_fields", ["token"]),
    ("fake.Session", "fields", ["token", "label"]),
    ("fake.Session", "readonly_fields", ["token"]),
    ("fake.Login", "list_display", ["session__token"]),
    ("fake.Login", "search_fields", ["=session__token"]),
    ("fake.Login", "ordering", ["session__token"]),
])
def test_a_sensitive_primary_key_stays_sensitive_elsewhere(key, option, value):
    errors = _fake_errors(key, {option: value})
    assert len(errors) == 1 and errors[0].startswith(f"FakeAdmin.{option}: ") and "sensitive" in errors[0]


def test_unknown_option_hints_and_private_names(db, make_site):
    errors = _override_errors(make_site, "models.Book", {"colour": "red", "_helper": 1, "_HELPERS": [1]})
    assert errors == ["BookAdmin.colour: not a supported option; prefix helper constants with an underscore"]


def test_a_shared_override_names_the_model_in_its_errors(db, make_site):
    shared = type("SharedAdmin", (ModelAdmin,), {"list_display": ["name"]})
    errors = _errors(make_site, overrides={"models.Author": shared, "models.Book": shared, "models.Tag": shared})
    assert errors == [
        "SharedAdmin.list_display: [models.Book] 'name' is not a field, a path or a method of SharedAdmin"
    ]


def test_a_bad_column_does_not_also_break_its_link(db, make_site):
    errors = _override_errors(make_site, "models.Book", {"list_display": ["nope"], "list_display_links": ["nope"]})
    assert errors == ["BookAdmin.list_display: 'nope' is not a field, a path or a method of BookAdmin"]


def test_an_empty_ordering_means_the_default(db, make_site):
    book = make_site(overrides={"models.Book": type("BookAdmin", (ModelAdmin,), {"ordering": []})}).get("models.Book")
    assert book.ordering == [Order("id", True)]


def test_readonly_fields_must_be_in_the_form(db, make_site):
    errors = _override_errors(make_site, "models.Book", {"fields": ["title"], "readonly_fields": ["isbn"]})
    assert errors == ["BookAdmin.readonly_fields: 'isbn' is not in the form"]
    errors = _override_errors(make_site, "models.Book", {"exclude": ["isbn"], "readonly_fields": ["isbn"]})
    assert errors == ["BookAdmin.readonly_fields: 'isbn' is not in the form"]


def test_lambdas_and_invalid_names_are_not_actions(db, make_site):
    anonymous = action(description="Anonymous")(lambda admin, request, objects: None)
    errors = _override_errors(make_site, "models.Book", {"actions": [anonymous, "not valid"]})
    assert len(errors) == 2 and all(error.startswith("BookAdmin.actions: ") for error in errors)
    assert "lambda" in errors[0]


def test_search_entries_resolve_every_search_field(db, make_site, site):
    from devadmin.core.binding import SearchEntry

    book = site.get("models.Book")
    fields = {field.name: field for field in book.fields}
    assert book.search_entries == [
        SearchEntry("exact", "id", fields["id"], fields["id"]),
        SearchEntry("startswith", "isbn", fields["isbn"], fields["isbn"]),
    ]
    custom = make_site(
        overrides={
            "models.Book": type(
                "BookAdmin", (ModelAdmin,), {"search_fields": ["^author__name", "title", "=author__id"]}
            )
        }
    ).get("models.Book")
    author_id = next(f for f in site.get("models.Author").fields if f.name == "id")
    author_name = next(f for f in site.get("models.Author").fields if f.name == "name")
    assert [(e.mode, e.path, e.field.name, e.value_field) for e in custom.search_entries] == [
        ("startswith", "author__name", "name", author_name),
        ("contains", "title", "title", fields["title"]),
        ("exact", "author__id", "id", author_id),
    ]
    assert custom.search_fields == ["^author__name", "title", "=author__id"]


def test_filter_targets_name_the_stored_key(kinds_db, make_config):
    site = Site(
        make_config(),
        overrides={
            "kinds.Sticker": type("StickerAdmin", (ModelAdmin,), {"list_filter": ["gadget"]}),
            "kinds.Chain": type("ChainAdmin", (ModelAdmin,), {"list_filter": ["parent"]}),
        },
    )
    site.build()
    sticker = site.get("kinds.Sticker")
    assert sticker.filter_targets["gadget"].name == "code" and sticker.filter_targets["gadget"].type is FieldType.STR
    chain = site.get("kinds.Chain").filter_targets["parent"]
    assert (chain.name, chain.type, chain.max_value) == ("id", FieldType.INT, 2**63 - 1)
    profile = site.get("kinds.Profile")
    assert profile.search_entries[0].field.type is FieldType.FK
    assert profile.search_entries[0].value_field.type is FieldType.UUID
    assert site.get("kinds.Gadget").filter_targets == {}


def test_path_columns_carry_their_hops(db, make_site):
    review = make_site(
        overrides={"models.Review": type("ReviewAdmin", (ModelAdmin,), {"list_display": ["id", "book__author__name"]})}
    ).get("models.Review")
    assert review.list_columns[0].hops == ()
    assert [hop.name for hop in review.list_columns[1].hops] == ["book", "author"]


def test_fieldsets_keep_their_collapsed_flag_alongside(db, make_site):
    class CollapsingBookAdmin(ModelAdmin):
        fieldsets = [
            ("Main", {"fields": ["title", "isbn"]}),
            ("More", {"fields": ["price"], "collapsed": True}),
            (None, {"fields": ["author"], "collapsed": False}),
            ("Hidden", {"fields": ["status"], "collapsed": 1}),
        ]

    book = make_site(overrides={"models.Book": CollapsingBookAdmin}).get("models.Book")
    assert book.fieldsets == [("Main", ["title", "isbn"]), ("More", ["price"]), (None, ["author"]), ("Hidden", ["status"])]
    assert book.fieldset_collapsed == [False, True, False, True]
    assert make_site().get("models.Book").fieldset_collapsed is None


async def test_stored_key_names_the_field_an_fk_stores(kinds_db, adapter):
    from devadmin.core.binding import stored_key

    schema = {info.key: {field.name: field for field in adapter.describe(info.model)} for info in adapter.list_models()}
    book_author = schema["models.Book"]["author"]
    assert stored_key(schema, book_author) is schema["models.Author"]["id"]
    sticker_gadget = schema["kinds.Sticker"]["gadget"]
    assert stored_key(schema, sticker_gadget) is schema["kinds.Gadget"]["code"]
    pairing_left = schema["kinds.Pairing"]["left"]
    found = stored_key(schema, pairing_left)
    assert found is schema["kinds.Gadget"]["id"] and found.type is FieldType.UUID
    profile_key = schema["kinds.Profile"]["gadget"]
    assert stored_key(schema, profile_key) is schema["kinds.Gadget"]["id"]
    title = schema["models.Book"]["title"]
    assert stored_key(schema, title) is title
    assert stored_key({"models.Book": schema["models.Book"]}, book_author) is None


def test_a_reloaded_admin_module_replaces_its_registrations(db, make_site):
    from devadmin.core import site as site_module

    module = importlib.import_module("tests.app.reloaded_admin")
    first = module.PublisherAdmin
    reloaded = importlib.reload(module)
    assert reloaded.PublisherAdmin is not first
    built = make_site(admin_modules=["tests.app.reloaded_admin"])
    assert type(built.get("models.Publisher").options) is reloaded.PublisherAdmin
    entries = [cls for key, cls in site_module._registry if cls.__module__ == "tests.app.reloaded_admin"]
    assert entries == [reloaded.PublisherAdmin]


@pytest.mark.parametrize("hook", ["startup", "shutdown"])
def test_startup_and_shutdown_must_be_callable(db, make_site, hook):
    async def ready():
        return None

    assert _errors(make_site, **{hook: "init_db"}) == [f"AdminConfig.{hook}: must be a callable or None"]
    assert _errors(make_site, **{hook: 5}) == [f"AdminConfig.{hook}: must be a callable or None"]
    make_site(**{hook: ready})
    make_site(**{hook: None})


def test_a_shared_override_that_cannot_be_instantiated_names_each_model(db, make_site):
    class BrokenAdmin(ModelAdmin):
        def __init__(self):
            raise RuntimeError("database not ready")

    class NeedsArgsAdmin(ModelAdmin):
        def __init__(self, required):
            self.required = required

    errors = _errors(
        make_site,
        overrides={"models.Book": BrokenAdmin, "models.Tag": BrokenAdmin, "models.Author": NeedsArgsAdmin},
    )
    assert sorted(errors) == [
        "BrokenAdmin: [models.Book] could not be instantiated (RuntimeError: database not ready)",
        "BrokenAdmin: [models.Tag] could not be instantiated (RuntimeError: database not ready)",
        "NeedsArgsAdmin: cannot be instantiated without arguments (TypeError: "
        "test_a_shared_override_that_cannot_be_instantiated_names_each_model.<locals>.NeedsArgsAdmin.__init__()"
        " missing 1 required positional argument: 'required')",
    ]


def test_a_shared_override_that_needs_arguments_names_each_model(db, make_site):
    class NeedsArgsAdmin(ModelAdmin):
        def __init__(self, required):
            self.required = required

    errors = _errors(make_site, overrides={"models.Book": NeedsArgsAdmin, "models.Tag": NeedsArgsAdmin})
    assert len(errors) == 2
    assert errors[0].startswith("NeedsArgsAdmin: [models.Book] cannot be instantiated without arguments (TypeError: ")
    assert errors[1].startswith("NeedsArgsAdmin: [models.Tag] cannot be instantiated without arguments (TypeError: ")


def test_an_override_that_fails_for_another_reason_keeps_its_message(db, make_site):
    class BrokenAdmin(ModelAdmin):
        def __init__(self):
            raise RuntimeError("first line " + "x" * 200 + "\nsecond line")

    class SilentAdmin(ModelAdmin):
        def __init__(self):
            raise LookupError()

    errors = _errors(make_site, overrides={"models.Book": BrokenAdmin, "models.Tag": SilentAdmin})
    assert errors == [
        "BrokenAdmin: could not be instantiated (RuntimeError: " + ("first line " + "x" * 200)[:100] + ")",
        "SilentAdmin: could not be instantiated (LookupError)",
    ]


def _book_admin(**attrs) -> dict:
    return {"models.Book": type("BookAdmin", (ModelAdmin,), attrs)}


def test_labels_replace_the_names_derived_from_the_class(db, make_site):
    book = make_site(overrides=_book_admin(label="Volume", label_plural="Library")).get("models.Book")
    assert (book.label, book.label_plural) == ("Volume", "Library")


def test_a_label_alone_gives_its_own_plural(db, make_site):
    book = make_site(overrides=_book_admin(label=" Prohibited product ")).get("models.Book")
    assert (book.label, book.label_plural) == ("Prohibited product", "Prohibited products")


def test_a_plural_label_alone_keeps_the_singular_from_the_class(db, make_site):
    book = make_site(overrides=_book_admin(label_plural="Library")).get("models.Book")
    assert (book.label, book.label_plural) == ("Book", "Library")


@pytest.mark.parametrize("attrs, expected", [
    ({"label": ""}, ["BookAdmin.label: must be a non-empty string"]),
    ({"label": "   "}, ["BookAdmin.label: must be a non-empty string"]),
    ({"label": 3}, ["BookAdmin.label: must be a non-empty string"]),
    ({"label_plural": "\t"}, ["BookAdmin.label_plural: must be a non-empty string"]),
    ({"label_plural": ["Books"]}, ["BookAdmin.label_plural: must be a non-empty string"]),
    (
        {"label": None, "label_plural": ""},
        ["BookAdmin.label_plural: must be a non-empty string"],
    ),
    (
        {"label": "", "label_plural": None},
        ["BookAdmin.label: must be a non-empty string"],
    ),
])
def test_labels_must_be_non_empty_strings(db, make_site, attrs, expected):
    assert _override_errors(make_site, "models.Book", attrs) == expected


def test_a_shared_class_names_the_model_in_a_label_error(db, make_site):
    shared = type("SharedAdmin", (ModelAdmin,), {"label": ""})
    errors = _errors(make_site, overrides={"models.Book": shared, "models.Tag": shared})
    assert errors == [
        "SharedAdmin.label: [models.Book] must be a non-empty string",
        "SharedAdmin.label: [models.Tag] must be a non-empty string",
    ]


def test_groups_order_models_by_their_label(db, make_site):
    site = make_site(overrides=_book_admin(label="Volume", label_plural="Bookshelf"))
    models = dict(site.groups(None))["Models"]
    assert [admin.label for admin in models] == ["Account", "Author", "Publisher", "Review", "Tag", "Volume"]


def _stub_admin(name: str) -> SimpleNamespace:
    label = model_label(name)
    return SimpleNamespace(label=label, label_plural=plural_label(label), group="Shop", options=ModelAdmin())


def test_groups_keep_a_model_before_the_models_named_after_it(config):
    site = Site(config)
    names = ["OrderItem", "Order", "OrderLine", "Address", "Category"]
    site._admins = {name: _stub_admin(name) for name in names}
    assert [admin.label for admin in dict(site.groups(None))["Shop"]] == [
        "Address", "Category", "Order", "Order item", "Order line",
    ]


def test_the_time_zone_is_utc_by_default(db, site):
    assert site.zone_name == "UTC"
    assert datetime(2026, 1, 1, tzinfo=timezone.utc).astimezone(site.zone).utcoffset() == timedelta(0)


def test_the_time_zone_is_read_when_the_registry_is_built(db, make_site):
    site = make_site(timezone="Asia/Tashkent")
    assert site.zone_name == "Asia/Tashkent" and site.zone == ZoneInfo("Asia/Tashkent")


@pytest.mark.parametrize("value, expected", [
    ("Mars/Olympus", "AdminConfig.timezone: unknown time zone 'Mars/Olympus'"),
    ("", "AdminConfig.timezone: unknown time zone ''"),
    ("/etc/localtime", "AdminConfig.timezone: unknown time zone '/etc/localtime'"),
    ("../zoneinfo/UTC", "AdminConfig.timezone: unknown time zone '../zoneinfo/UTC'"),
    ("asia/tashkent", "AdminConfig.timezone: unknown time zone 'asia/tashkent'"),
    ("utc", "AdminConfig.timezone: unknown time zone 'utc'"),
    ("Asia/Tashkent ", "AdminConfig.timezone: unknown time zone 'Asia/Tashkent '"),
    (None, "AdminConfig.timezone: must be a string, a time zone name such as 'Asia/Tashkent'"),
    (5, "AdminConfig.timezone: must be a string, a time zone name such as 'Asia/Tashkent'"),
])
def test_an_unknown_time_zone_stops_startup(db, make_site, value, expected):
    assert _errors(make_site, timezone=value) == [expected]


def test_a_method_named_label_stays_a_column(db, make_site):
    class ColumnAdmin(ModelAdmin):
        list_display = ["title", "label", "label_plural"]

        def label(self, obj):
            return obj.title.upper()

        def label_plural(self, obj):
            return obj.title.lower()

    book = make_site(overrides={"models.Book": ColumnAdmin}).get("models.Book")
    assert [c.kind for c in book.list_columns] == ["field", "method", "method"]
    assert (book.label, book.label_plural) == ("Book", "Books")


def test_the_label_option_is_not_a_column(db, make_site):
    errors = _override_errors(make_site, "models.Book", {"label": "Volume", "list_display": ["title", "label"]})
    assert errors == ["BookAdmin.list_display: 'label' is not a field, a path or a method of BookAdmin"]


def test_export_is_on_by_default_and_can_be_turned_off(db, make_site):
    assert make_site().get("models.Book").export is True
    assert make_site(overrides=_book_admin(export=False)).get("models.Book").export is False
    assert make_site(max_export_rows=1).config.max_export_rows == 1
    assert make_site(max_export_rows=1_000_000).config.max_export_rows == 1_000_000


@pytest.mark.parametrize("value", [0, 1, "no", None])
def test_export_must_be_a_boolean(db, make_site, value):
    assert _override_errors(make_site, "models.Book", {"export": value}) == ["BookAdmin.export: must be True or False"]


def test_a_method_named_export_stays_a_column_and_an_action(db, make_site):
    class ColumnAdmin(ModelAdmin):
        list_display = ["title", "export"]
        actions = ["export"]

        @action(description="Export elsewhere")
        def export(self, request, objects=None):
            return None

    book = make_site(overrides={"models.Book": ColumnAdmin}).get("models.Book")
    assert [c.kind for c in book.list_columns] == ["field", "method"]
    assert list(book.actions) == ["export"] and book.export is True


def test_a_method_named_inlines_stays_a_column_and_an_action(db, make_site):
    class ColumnAdmin(ModelAdmin):
        list_display = ["title", "inlines"]
        actions = ["inlines"]

        @action(description="Inline elsewhere")
        def inlines(self, request, objects=None):
            return None

    book = make_site(overrides={"models.Book": ColumnAdmin}).get("models.Book")
    assert [c.kind for c in book.list_columns] == ["field", "method"]
    assert list(book.actions) == ["inlines"] and book.inlines == []


def test_the_fields_of_0_1_0_keep_their_positions():
    names = [field.name for field in dataclasses.fields(AdminConfig)]
    assert names[:22] == [
        "adapter", "user_model", "login_field", "password_field", "verify_password", "secret_key",
        "access_flag", "title", "allowed_ips", "client_ip", "login_rate_limiter", "admin_modules",
        "read_only_models", "exclude_models", "groups", "sensitive_patterns", "session_seconds",
        "secure_cookies", "exact_count_threshold", "max_cascade_rows", "startup", "shutdown",
    ]
    assert set(names[22:]) == {"max_export_rows", "timezone"}


def test_a_missing_time_zone_database_is_named(db, make_site, monkeypatch):
    monkeypatch.setattr("devadmin.core.site.available_timezones", lambda: set())
    assert _errors(make_site, timezone="Asia/Tashkent") == [
        "AdminConfig.timezone: no time zone database found; install the tzdata package"
    ]
    assert make_site(timezone="UTC").zone_name == "UTC"


def test_an_adapter_without_query_keys_stops_startup():
    class OldAdapter(FakeAdapter):
        query_keys = None

    config = AdminConfig(
        adapter=OldAdapter(),
        user_model="fake.Account",
        login_field="email",
        password_field="password_hash",
        verify_password=lambda plain, hashed: False,
        secret_key="fake-secret-key-0123456789",
    )
    with pytest.raises(ConfigError) as caught:
        Site(config).build()
    assert str(caught.value).splitlines() == ["AdminConfig.adapter: must provide query_keys(model, query, limit)"]


def test_an_adapter_without_the_link_methods_stops_startup():
    class AdapterWithoutLinks(FakeAdapter):
        link_fields = None
        read_links = None
        add_links = None

    config = AdminConfig(
        adapter=AdapterWithoutLinks(),
        user_model="fake.Account",
        login_field="email",
        password_field="password_hash",
        verify_password=lambda plain, hashed: False,
        secret_key="fake-secret-key-0123456789",
    )
    with pytest.raises(ConfigError) as caught:
        Site(config).build()
    assert str(caught.value).splitlines() == [
        "AdminConfig.adapter: must provide link_fields()",
        "AdminConfig.adapter: must provide read_links(model, field, keys, side, limit)",
        "AdminConfig.adapter: must provide add_links(model, field, pk, targets)",
    ]


def test_a_history_store_without_the_0_3_methods_stops_startup():
    class OldStore:
        async def recent(self, offset, limit):
            return []

        async def action(self, action_id):
            return None

    class AdapterWithOldStore(FakeAdapter):
        history = OldStore()

    config = AdminConfig(
        adapter=AdapterWithOldStore(),
        user_model="fake.Account",
        login_field="email",
        password_field="password_hash",
        verify_password=lambda plain, hashed: False,
        secret_key="fake-secret-key-0123456789",
    )
    with pytest.raises(ConfigError) as caught:
        Site(config).build()
    assert str(caught.value).splitlines() == [
        "AdminConfig.adapter.history: must provide recent(offset, limit, per_action)",
        "AdminConfig.adapter.history: must provide actions(action_ids, per_action, skip)",
        "AdminConfig.adapter.history: must provide action(action_id, only)",
        "AdminConfig.adapter.history: must provide change_count(action_id)",
    ]
