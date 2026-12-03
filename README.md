# devadmin

devadmin is a developer admin panel for FastAPI projects, in the spirit of Django's admin. You mount it
at a URL and every model of your project gets a list page, search, filters, forms and delete pages,
with per-model overrides in a `ModelAdmin` class. Every change made through the panel is recorded in a
per-object history that stores the old and the new values.

The core does not depend on an ORM. It ships one adapter, for Tortoise ORM.

## Contents

- [Requirements and install](#requirements-and-install)
- [Quick start](#quick-start)
- [Upgrading from 0.2](#upgrading-from-02)
- [Configuration reference](#configuration-reference)
- [Customising a model](#customising-a-model)
- [How the panel writes](#how-the-panel-writes)
- [How the panel deletes](#how-the-panel-deletes)
- [Exporting a list](#exporting-a-list)
- [History](#history)
- [Access and security](#access-and-security)
- [Command line](#command-line)
- [Large tables](#large-tables)
- [Limitations](#limitations)
- [Development](#development)

## Requirements and install

- Python 3.12 or newer.
- FastAPI, Jinja2, itsdangerous and python-multipart are installed with the package.
- Tortoise ORM 0.25.x comes with the `tortoise` extra. Install the package with that extra.

```bash
pip install "devadmin[tortoise]"
```

With Poetry:

```bash
poetry add "devadmin[tortoise]"
```

## Quick start

The examples use a project package `myproject` with a Tortoise app labelled `models` that contains a
`User` model with the fields `email`, `password_hash`, `is_superuser` and `is_active`.

**1. Add the history models to your Tortoise app.** devadmin keeps its history in two tables, defined
as Tortoise models in `devadmin.adapters.tortoise.models`. Add that module to the same app (and so the
same connection) as your own models:

```python
TORTOISE_ORM = {
    "connections": {"default": DATABASE_URL},
    "apps": {
        "models": {
            "models": ["myproject.models", "devadmin.adapters.tortoise.models", "aerich.models"],
            "default_connection": "default",
        },
    },
}
```

**2. Write the configuration** in a module of its own, so the web application and the command line can
both import it:

```python
# myproject/admin_panel.py
from tortoise import Tortoise, connections

from devadmin import AdminConfig
from devadmin.adapters.tortoise import TortoiseAdapter
from myproject.security import verify_password
from myproject.settings import DEVADMIN_SECRET_KEY, TORTOISE_ORM


async def init_db() -> None:
    await Tortoise.init(config=TORTOISE_ORM)


config = AdminConfig(
    adapter=TortoiseAdapter(),
    user_model="models.User",
    login_field="email",
    password_field="password_hash",
    verify_password=verify_password,
    secret_key=DEVADMIN_SECRET_KEY,
    admin_modules=["myproject.admin"],
    exclude_models=["models.Aerich"],
    startup=init_db,
    shutdown=connections.close_all,
)
```

`verify_password(plain, hashed)` is your project's own password check. `secret_key` must be at least
16 characters; keep it secret, it signs the panel's cookies. `exclude_models=["models.Aerich"]` keeps
aerich's bookkeeping table out of the panel; leave it out if you do not use aerich, because an unknown
model name stops the application. `startup` and `shutdown` are used only by the command line.

**3. Mount the panel:**

```python
# myproject/main.py
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from tortoise import connections

from devadmin import create_admin
from myproject.admin_panel import config, init_db

admin = create_admin(config)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    await init_db()
    await admin.state.devadmin.ready()
    yield
    await connections.close_all()


app = FastAPI(lifespan=lifespan)
app.mount("/dev-admin", admin)
```

`create_admin` returns a FastAPI application. It does not read the models yet, because a host normally
starts its ORM in a lifespan handler, after import. The panel builds its registry on the first request.
`await admin.state.devadmin.ready()` builds it at startup instead, so a configuration error stops the
application before it serves anything. The panel has no environment switches of its own: it behaves the
same wherever it is mounted.

**4. Create the two history tables** with your migration tool. The package ships models, not
migrations. With aerich:

```bash
aerich migrate --name devadmin_history
aerich upgrade
```

**5. Grant yourself access.** Access is one boolean column on your user table (`is_superuser` by
default). Set it with the command line; see [Command line](#command-line):

```bash
devadmin grant you@example.com --config myproject.admin_panel:config
```

**6. Open the panel** at `https://<your host>/dev-admin/` and log in with your own email and password.

The session cookie is `Secure` by default, so the browser returns it only over HTTPS (browsers make an
exception for `localhost`). To use the panel over plain HTTP on another host, pass
`secure_cookies=False`.

## Upgrading from 0.2

Read this before you run 0.3 against the database of a 0.2 panel.

- Many-to-many fields declared on a model are now editable in the add and change forms, by anyone who
  may change the object. To keep the 0.2 behaviour for a field, list it in `readonly_fields` or
  `exclude` of that model's `ModelAdmin`.
- An overridden `save_model` is now also called for a save that changes only many-to-many links, with
  an empty `data` mapping; see [Hooks](#hooks). A method that refuses or audits writes therefore sees
  link edits too.
- Browser tabs that were open on a 0.2 panel must be reloaded once after the upgrade. From 0.3 on a tab
  reloads itself when the panel's static files changed; see [Network and requests](#network-and-requests).
- An adapter written outside this package must provide the new methods `link_fields`, `count_links`,
  `read_links`, `add_links` and `remove_links`.
- Do not serve a database that 0.3 has written with 0.2 again. Nothing crashes, but 0.2 shows changes of
  links as raw JSON, shows the change without fields that an inline save records for its object as an
  empty change, and cannot restore some deletes that 0.3 recorded.
- List pages that start beyond row 10 000 (page × rows per page) answer 400 with a message to narrow
  the search or the filters. 0.2 allowed up to row 1 000 000, so a bookmarked deep list page URL now
  fails. Recent actions and history pages still open pages up to row 1 000 000.
- A list with a search or a filter (including `get_queryset_filters`) counts at most
  `exact_count_threshold` rows; beyond that it shows "more than N rows" with previous/next links instead
  of page numbers and an exact total.
- A restore page refuses a delete entry whose action has more than `max_cascade_rows` + 1000 changes
  (more than any delete made through the panel records); see
  [Restoring a deleted object](#restoring-a-deleted-object).
- An inline whose foreign key has no index logs a warning at startup; see [Large tables](#large-tables).
- An adapter written outside this package must also provide `count_up_to`, `restore_many`,
  `set_many_if`, `add_links_many` and `fk_reprs_many`, and its history store `actions`, `change_count`,
  the `per_action` argument of `recent` and the `only` argument of `action`.

## Configuration reference

Configuration is a Python object, not environment variables: your project reads its own settings and
passes the values in.

| Field | Type | Default | Meaning |
|---|---|---|---|
| `adapter` | adapter object | required | `TortoiseAdapter()`. `TortoiseAdapter(connection_name=...)` selects a named connection. |
| `user_model` | `str` | required | Model key of your user table, `"<app label>.<ModelName>"`, for example `"models.User"`. |
| `login_field` | `str` | required | String field typed into the login form. |
| `password_field` | `str` | required | Field holding the stored password hash. |
| `verify_password` | `Callable[[str, str], bool]` | required | `verify_password(plain, hashed)`. Only a return value of `True` lets the user in. May be `async def`. |
| `secret_key` | `str` | required | At least 16 characters. Signs the session, CSRF and message cookies. |
| `access_flag` | `str` | `"is_superuser"` | Boolean field that must be true to enter the panel. |
| `title` | `str` | `"devadmin"` | Shown in the page header and the browser tab. |
| `timezone` | `str` | `"UTC"` | Time zone name from the IANA database, for example `"Asia/Tashkent"`. The panel shows date-times in this zone and reads the date-times typed into forms in it; see below. |
| `allowed_ips` | `list[str]` | `[]` | Addresses or networks (`"10.0.0.0/8"`) allowed to reach the panel. Empty means no restriction. |
| `client_ip` | `Callable[[Request], str] \| None` | `None` | Returns the real client address of a request. Without it the panel uses the address of the direct peer. |
| `login_rate_limiter` | `Callable[[Request, str], Awaitable[bool]] \| None` | `None` | Called with the request and the typed login, stripped of surrounding whitespace and case-folded, before each login attempt. Returning `False` refuses the attempt. |
| `admin_modules` | `list[str]` | `[]` | Modules that hold your `ModelAdmin` classes. |
| `read_only_models` | `list[str]` | `[]` | Model keys that can be viewed but not added to, changed or deleted from. |
| `exclude_models` | `list[str]` | `[]` | Model keys left out of the panel. |
| `groups` | `dict[str, list[str]] \| None` | `None` | Groups of the home page and the sidebar, group name to model keys. Configured groups come first, in the order written; a model in no group goes into a group named after the Python module that defines it, and those follow alphabetically. |
| `sensitive_patterns` | `tuple[str, ...]` | `("password", "secret", "token", "hash")` | A field whose name contains one of these (case-insensitive) is sensitive. |
| `session_seconds` | `int` | `28800` | Session lifetime in seconds (8 hours). |
| `secure_cookies` | `bool` | `True` | Marks the panel's cookies `Secure`. |
| `exact_count_threshold` | `int` | `100_000` | Above this estimated row count an unfiltered list shows "about N rows" and previous/next links instead of page numbers. Estimates come from PostgreSQL only. A list with a search or a filter counts at most this many rows; above, it shows "more than N rows" with previous/next links. |
| `max_cascade_rows` | `int` | `1000` | Largest number of related rows a delete may affect. A restore page refuses an action with more than this number plus 1000 changes. |
| `max_export_rows` | `int` | `100_000` | Largest number of rows a CSV export may hold, at most `1_000_000`; a larger export is refused. See [Exporting a list](#exporting-a-list). |
| `startup` | `Callable[[], Awaitable[None]] \| None` | `None` | Awaited by the command line before it works, to start your ORM. The web panel ignores it. |
| `shutdown` | `Callable[[], Awaitable[None]] \| None` | `None` | Awaited by the command line afterwards. The web panel ignores it. |

The configuration is validated when the registry is built (the first request, or `ready()`), and
`allowed_ips` already in `create_admin`. A wrong value stops the application with a `ConfigError` that
lists every problem, one per line, each naming the field, for example
`AdminConfig.secret_key: must be a string of at least 16 characters` or
`AdminConfig.access_flag: models.User has no field 'is_staff'`. The checks cover the model and field
names (the login field must be a string field and the access flag a boolean field), the model lists,
`groups`, `sensitive_patterns`, `secret_key`, the four numbers, `allowed_ips`, `timezone`, `startup` and
`shutdown`.

`timezone` changes how date-times are shown and typed, not how they are stored:

- The value of a date-time field is shown in that zone on list pages, in forms and in history, and so
  is the time of every history entry. A page that shows such values says once which zone they are
  in ("Date-times are in Asia/Tashkent."); a form names the zone next to each date-time field.
- A date-time too close to the ends of the calendar (year 1 or 9999) to be expressed in the zone is
  shown in UTC instead, marked `UTC` on the list page and with its `+00:00` offset in history and
  exports; in a form, that field is labelled `UTC` and what is typed into it is read in UTC.
- A date-time typed into a form is read as a time in that zone and saved as the same instant. A local
  time that occurs twice, when the clocks go back, is read as the first of the two, so the second can
  be kept by an untouched form but not typed in. A local time the clocks skip is refused with an error
  on the field. An untouched form still writes nothing.
- History keeps the values as it stored them, with their offset, and converts them only when it shows
  them, so entries written before a change of `timezone` are shown in the new zone too.
- Date fields and time fields without a date are not converted; time fields stay in UTC. A stored
  date-time without a time zone is shown as it is.
- The name must match a name of the time zone database exactly, capitals included (`"Asia/Tashkent"`,
  not `"asia/tashkent"`). Python's `zoneinfo` reads the system's database; where the system has none
  (Windows, some containers) the panel stops with `AdminConfig.timezone: no time zone database found;
  install the tzdata package`, and installing the `tzdata` package fixes it. `"UTC"` needs no
  database.

## Customising a model

Every model appears in the panel with defaults. To change how one model behaves, write a `ModelAdmin`
subclass, register it with `@register("<app label>.<ModelName>")`, and list its module in
`admin_modules`. The example is for an `Order` model with `number` (unique string), `customer`
(foreign key to `User`), `status` (enum), `total` (decimal) and `paid_at` (nullable date-time). Its
action calls a host service, `order_service.cancel(order_id)`, that opens and commits its own
transaction; see [How the panel writes](#how-the-panel-writes) for what that means for history.

```python
# myproject/admin.py
from devadmin import ModelAdmin, SimpleFilter, action, display, register
from devadmin.adapters.base import Filter
from myproject.services import orders as order_service


class PaidFilter(SimpleFilter):
    title = "Payment"
    parameter = "paid"

    def lookups(self, request):
        return [("yes", "Paid"), ("no", "Not paid")]

    def filters(self, value):
        return [Filter("paid_at", "isnull", value == "no")]


@register("models.Order")
class OrderAdmin(ModelAdmin):
    list_display = ["id", "number", "customer__email", "status", "is_large"]
    search_fields = ["=id", "^number", "customer__email"]
    list_filter = ["status", PaidFilter]
    list_per_page = 100
    fieldsets = [
        (None, {"fields": ["number", "customer", "status", "total"]}),
        ("Payment", {"fields": ["paid_at"], "collapsed": True}),
    ]
    readonly_fields = ["status"]
    actions = ["cancel"]

    @display(label="Large", boolean=True, ordering="total")
    def is_large(self, obj):
        return obj.total >= 1000

    @action(description="Cancel selected orders", confirm=True)
    async def cancel(self, request, objects):
        for order in objects:
            await order_service.cancel(order.id)

    def has_delete_permission(self, request, obj=None):
        return False
```

The panel imports the modules in `admin_modules` when it builds its registry. It applies only the
registrations made in those modules or their submodules, so a class registered elsewhere, or for
another panel, does not leak in. A submodule counts once it is imported, for example by its package's
`__init__.py`. Registering two different classes for the same model is an error.

### Options

| Option | Default | Meaning |
|---|---|---|
| `label` | made from the class name | Singular name of the model, as in "Add order" and `Order "A-1" was changed.`. |
| `label_plural` | made from `label` | Plural name, as on the home page, in the sidebar and on the list page. |
| `list_display` | primary key and up to five scalar fields | Columns. Each entry is a field, a path across foreign keys (`"customer__email"`), or the name of a method on the class that takes the object. Decorate a method with `@display(label=, ordering=, boolean=)`: `ordering` is the path the column sorts by (without it the column is not sortable), `boolean=True` shows a yes/no mark. |
| `list_display_links` | the first column | Columns that link to the object's page. Each must be in `list_display`. |
| `search_fields` | `=` primary key, `^` every unique string field | Fields or paths searched by the search box. Prefix `=` for an exact match (string, text, integer, decimal and UUID fields; case-insensitive for text), `^` for starts-with, none for contains; the last two need a string or text field and ignore case. Each word of the query must match at least one field; a quoted phrase counts as one word. |
| `list_filter` | boolean and enum fields | Field names of the model itself (boolean, enum or foreign-key fields; no paths), or `SimpleFilter` subclasses. `q`, `p` and `o` are reserved parameter names. |
| `ordering` | primary key, descending | Paths, `"-"` prefix for descending. The primary key is always added last, so the order is stable. |
| `list_per_page` | `50` | Rows per page, a positive integer. |
| `list_select_related` | none | Foreign-key paths to join when loading the list. Paths used in `list_display` are joined without it. |
| `fields` | every non-sensitive field | Fields shown in the form, in this order. Cannot be combined with `fieldsets`. |
| `exclude` | none | Fields removed from the form. |
| `fieldsets` | none | `[(title or None, {"fields": [...], "collapsed": True})]`. `collapsed` is optional; a collapsed group opens when one of its fields has an error. |
| `readonly_fields` | none | Form fields shown but not editable. Each must be in the form. |
| `actions` | none | Names of methods decorated with `@action` (or such functions). Bulk "Delete selected" is built in and needs no entry. |
| `transactional` | `False` | Runs an overridden `save_model`, `delete_model` and every action of the class inside one transaction with its history. See [How the panel writes](#how-the-panel-writes). |
| `export` | `True` | `False` hides the "Export CSV" button of the list page and answers the export address with 404. See [Exporting a list](#exporting-a-list). |
| `inlines` | none | `Inline` subclasses whose rows are edited on this model's form. See [Inlines](#inlines). |

Without `label` and `label_plural`, the names come from the class name: `OrderItem` is "Order item" and
"Order items", `Status` is "Status" and "Statuses". Given only `label`, the plural is made from it the
same way; given only `label_plural`, the singular still comes from the class name. Both must be
non-empty strings; surrounding spaces are dropped. A method named `label` or `label_plural` stays a
list column, as in 0.1.0, and does not set a name. In the same way, a method named `export` stays a
list column or an action and does not turn the export off; `export` itself must be `True` or `False`.
A method named `inlines` stays a list column or an action too and declares no inlines.

A `SimpleFilter` subclass sets `title` and `parameter` and implements `lookups(request)`, which returns
`(value, label)` pairs, and `filters(value)`, which returns a list of
`devadmin.adapters.base.Filter(path, op, value)`. `op` is one of `"eq"`, `"iexact"`, `"istartswith"`,
`"icontains"`, `"isnull"`, `"in"`. A value that is not one of the lookups is refused with a 400.

`@action(description=, confirm=False, permission="change", transactional=False)` declares an action.
The method is called as `action(request, objects)`, sync or async, with the selected rows that still
exist. `confirm=True` shows a confirmation page first. `permission` is `"view"`, `"change"` or
`"delete"`; the panel checks the matching `has_*_permission` for every selected row. If the method
returns a Starlette `Response`, the panel returns it; otherwise it redirects to the list with a message.

### Hooks

| Method | Default | Meaning |
|---|---|---|
| `has_view_permission(request, obj=None)` | `True` | `False` hides the model from the sidebar and answers its pages with 404. |
| `has_add_permission(request)` | `True` | `False` removes the add page. |
| `has_change_permission(request, obj=None)` | `True` | `False` with view permission shows the form read-only. |
| `has_delete_permission(request, obj=None)` | `True` | `False` removes the delete page and "Delete selected". |
| `get_queryset_filters(request)` | `[]` | A list of `Filter` applied to the list page and its CSV export, to the autocomplete of foreign keys and many-to-many fields that point at this model and to the rows such a field may be linked to, to the rows an action or "Delete selected" receives, and to the row the change, delete and history pages load by its key. A row outside these filters answers 404 there. |
| `save_model(request, obj, data, is_new)` | the panel saves | Replaces the panel's own save. `data` maps field names to Python values (a foreign key as the target's key). For an update, `obj` is the loaded row and `data` holds only the fields the user changed. For a create, `obj` is `None`, `data` holds the submitted fields, and the method must return the created object. Many-to-many links are never in `data`: the panel writes them itself after the method returns. A save that changes only links calls it as an update with an empty `data` (`is_new` false); see [Many-to-many fields](#many-to-many-fields). So guard side effects that must follow a real change with `if data:`, and do not call `Model.filter(...).update(**data)` with an empty `data`. A save through the parent's form that changes only [inline](#inlines) rows does not call the parent's `save_model`. A revert writes through it like the change form; a restore does not (see [Restoring a deleted object](#restoring-a-deleted-object)). A row created through an [inline](#inlines) gets the foreign key to its parent in `data`. |
| `delete_model(request, obj)` | the panel deletes | Replaces the panel's own delete, called once per object. |

For a model in `read_only_models` the panel replaces the add, change and delete permissions with a
refusal, whatever the class says.

### Defaults

A model with no class gets: the primary key and up to five scalar fields as columns (foreign keys,
many-to-many, JSON, long text and sensitive fields are skipped); search by exact primary key and by the
start of each unique string field; a filter for each boolean and enum field; newest first by primary
key; 50 rows per page; a form with every non-sensitive field. Primary keys of existing rows, generated
keys, automatic timestamps and field types the adapter does not support are read-only in the form. A
many-to-many field declared on the model is an editable field of the form; see
[Many-to-many fields](#many-to-many-fields). The other side of the relation (the accessor that the
target model gets) is not shown.

The search of a model also serves the autocomplete box of every foreign key and many-to-many field that
points at it. A model with no class is therefore found in those boxes only by its key and its unique
string fields; give the target model `search_fields` (for example `["name"]`) to find its rows by name.

A row is named by its model's `__str__`. A model without one is named by the first non-empty value
among its string fields `name`, `title`, `full_name`, `email`, `username`, `code`, `slug`, `label` and
`number`, and by `Class #pk` when it has none of them. History stores the name a row had when the
change was made, so older entries keep the old name.

The home page lists every model once, grouped and sorted by singular name, with links to add and to open
it, next to the ten most recent actions. The other pages carry the same groups in a sidebar with a filter box; `/` moves the
cursor into it.

### Many-to-many fields

A many-to-many field declared on the model (the model that has the `ManyToManyField`) is a field of the
add and change forms, like any other. `fields` and `fieldsets` place it, `exclude` removes it,
`readonly_fields` shows it without letting it be changed, and a model in `read_only_models` (or a user
without change permission) sees it read-only. A field whose name matches `sensitive_patterns` is never
shown or changed.

- The form lists the rows currently linked, each with a checked box: uncheck a box to remove that link.
  Below the list, a search box finds rows of the target model with the same autocomplete as a foreign
  key (the target's `search_fields`, its `get_queryset_filters`, and view permission on it); choosing a
  row adds it to the list, checked. Enter in the box picks the highlighted result and never submits the
  form. Text left in the box without choosing a result is submitted as a key on Save, and the page says
  so next to the box ("Will be added as key 2024 when you save, unless you pick a result."), or, when
  the field has no room left in this form, shows the no-room text in its place; the server
  checks it like any other: the row with exactly that key is added, or, when there is none, the row
  whose key is the text without its surrounding spaces. Without JavaScript the box is a plain text input
  that works the same way, one key per save.
- The form submits the complete list of wanted keys, as a field repeated once per checked row, plus one
  empty entry that marks the field as submitted, and, in a hidden field, the keys of the linked rows the
  page showed. The panel applies only what this user changed relative to what the page showed: a row
  they unchecked is unlinked and a row they added is linked. A link someone else added after the page
  was loaded stays, a link someone else removed meanwhile is not added back, and an untouched form
  writes nothing even when the links changed in between. When the hidden field is missing (a page from
  an older version, or a client of its own), the links the user can currently see count as the ones the
  page showed. After a validation error the page shows a link added meanwhile as checked and counts it
  as shown, so that saving again keeps it unless it is unchecked. The order of the list does not
  matter, a key given twice counts once, and a POST that does not contain the field at all leaves the
  links alone.
- A row may be added only when the user could choose it in the search box: its key must be of the
  target's key type, the row must exist, be inside the target's `get_queryset_filters`, and pass the
  target's `has_view_permission(request, obj)`. Otherwise the whole form is refused with an error on
  the field (`Not a valid choice: #12.`), and nothing is written.
- A linked row the user may not see (outside that scope, refused by `has_view_permission`, or of a
  target model the user may not view or that is not in the panel) is shown by its key only, never by
  its name, and is kept: the user cannot remove it, and a POST that leaves it out keeps it. When the
  target model is not viewable or not in the panel, the field is read-only.
- A field with more than 500 links is shown read-only, with the reason, and adding links beyond 500 is
  refused with an error on the field.
- A form is read with a limit of 1000 fields, so the page keeps every form it shows below that limit:
  the other fields of the form, a margin of 10, and per editable many-to-many field its checkboxes and
  three more inputs count against it, and so do the rows of [inlines](#inlines). A many-to-many field
  that does not fit is shown read-only and says so; removing links from the fields above it, saving
  and reloading the page lets it be edited.
  When a field the page showed as editable can no longer be edited at the time of the save (it lost its
  room, or the user may no longer choose its rows) and the form changes its links, nothing is saved and
  the field gets an error asking to reload the page. What is left is shared equally between the
  editable many-to-many fields, as the number of links each may gain in one save (never more than 500
  minus its links), and the inlines that may add rows. The search box stops adding rows at that number
  and says so, and a save that adds more is refused with an error on the field ("At most 326 links can
  be added to this field in one save."), with the rest of the form kept.
- Links are written in the same transaction as the object's own save and its history entry. On the add
  form they are written after the object is created.
- With an overridden `save_model`, `data` holds only the object's own fields. The panel writes the links
  after the method returns, to the object it returned for a create. With `transactional = True` the
  method, the links and the history entry share one transaction, so a method that raises rolls
  everything back, and a refused link rolls back the method's writes too. Without it, the method runs
  first on its own, as described in [How the panel writes](#how-the-panel-writes): a method that raises
  leaves the links unwritten, and if the database then refuses a link, the object stays saved, the
  links are not written, and the message says so.
- A save that changes only links calls an overridden `save_model` like any update, with the object and
  an empty `data` (`is_new` false); its return value is ignored, as for any update. The links are
  written after it returns, under the same rules as above: with `transactional = True` in one
  transaction with it and the history entry; without it, the method runs first on its own and the links
  and the history entry follow. A method that raises refuses the save: the links are not written,
  nothing is recorded, and the form shows the error. The panel's own save writes no column of the
  object for such a save, so automatic timestamps (`auto_now`) are not touched. An untouched form calls
  nothing.
- List pages and CSV exports are unchanged: a list column cannot be a many-to-many field.

### Inlines

An inline edits the rows of another model that point at this one, on this model's form: the items of
an order on the order's page. Declare an `Inline` subclass and list it in `inlines`:

```python
from devadmin import Inline, ModelAdmin, register


class ItemInline(Inline):
    model = "models.OrderItem"
    fields = ["product", "quantity", "price"]
    extra = 2


@register("models.Order")
class OrderAdmin(ModelAdmin):
    inlines = [ItemInline]
```

| Option | Default | Meaning |
|---|---|---|
| `model` | required | Key of the child model. It must be in the panel. |
| `fk_name` | the child's only foreign key to this model | The foreign key that points at the parent. Required when the child has more than one; refused when it has none. |
| `fields` | the child admin's form fields | Columns of a row, in this order. Each must be a field of the child admin's own form. The default leaves out the foreign key to the parent, many-to-many fields and fields of types the panel cannot edit. |
| `exclude` | none | Fields removed from the row. |
| `readonly_fields` | none | Fields shown but not editable. The child admin's own `readonly_fields` are read-only here too. |
| `extra` | `1` | Blank rows offered for new children, from 0 to `max_num`. |
| `max_num` | `50` | Most rows the inline shows and manages, from 1 to 500. |
| `can_delete` | `True` | `False` removes the delete box of each row. |
| `ordering` | primary key | Paths of the child, `"-"` prefix for descending; the primary key is added last. |
| `label` | the child's plural label | Heading of the section. |

The options are checked when the registry is built, like those of a `ModelAdmin`, with errors such as
`ItemInline.fk_name: models.OrderItem has more than one foreign key to models.Order ('order', 'source_order'); name one`.
A new row must be able to get every required field (not nullable, no default, not generated, not the
foreign key to the parent). When the inline does not let the user set one, the panel logs a warning
when it builds its registry (logger `devadmin`), for example `ItemInline [models.Order]: a new row needs
'product', which the inline does not let the user set; ...`, and starts all the same: adding such a row
then fails with the database's error on the form. There is no warning when the field may be filled
elsewhere: the child admin overrides `save_model` or `has_add_permission`, the model overrides
`save()` or has a `pre_save` handler, or the field is sensitive; nor when the child model or the parent
model is in `read_only_models`.
An inline of the model itself needs a real foreign key from the model to itself (a tree of
categories, for example), and the parent row is never listed among its own children. A child whose
foreign key is one-to-one is an inline of at most one row: `max_num` and `extra` are cut to 1. A
foreign key that is the child's primary key cannot be an inline's key. Inlines cannot be nested, a
row cannot hold a many-to-many field, and the same child cannot be an inline twice through the same
foreign key; two inlines of one child through two foreign keys are fine. `max_num` times the inputs
of a row (its editable fields plus a key, a row marker and a delete box) must fit in the form's 989 inputs.

**The form.** On the change form each inline is a table under the object's own fields: a row per
existing child, rendered by the same form engine as the child's own form, with a delete box and a link
to the child's page, then `extra` blank rows. The add form shows only blank rows. The "Add another"
button (static JavaScript) adds blank rows up to the room the form has; without JavaScript the `extra`
rows still work. The inputs of a row are named `_inline<N>-<row>-<field>`, with `_pk` (the key of an
existing row), `_row` (a hidden marker every row of the form carries) and `_delete` as the row's own
inputs and `_inline<N>-total` as the number of rows, so inlines never collide, even two of the same
child model. A row number below the total for which neither `_row` nor `_pk` was posted is skipped,
so a stale total never creates rows, while a new row whose only inputs are unchecked boxes is still
read. The management inputs are marked `autocomplete="off"` so that a browser does not restore them
after a reload. When the form has no room for more rows, the section says "This form cannot hold more
rows."

**Permissions.** The child model's own admin class decides everything about its rows:

- Without view permission on the child model the inline is not shown at all, and its inputs in a
  POST are ignored.
- Only rows inside the child's `get_queryset_filters` are listed, counted or touched. A row the user
  may neither view nor change (`has_view_permission(request, obj)`, `has_change_permission(request,
  obj)`) is not shown; the section says how many such rows it leaves out, as the child's list would
  show them.
- A row is editable when `has_change_permission(request, obj)` allows it, and has a delete box when
  `can_delete` is on and `has_delete_permission(request, obj)` allows it. Blank rows are offered only
  with `has_add_permission(request)`. A child model in `read_only_models`, or a parent the user may
  only view, shows the rows without inputs.
- Sensitive fields of the child are never shown or written; `readonly_fields` and fields left out of
  the row are never written.
- Saving needs change permission on the parent, as for any form. What a POST sends beyond what the
  page offered is not read: an input of a read-only row or field, a delete box the page did not show,
  a new row without add permission, and the foreign key to the parent, which the panel always sets to
  this object. A key of a row that is not one of this object's listed rows (another parent's row, a
  row outside the scope, a row deleted or moved meanwhile) refuses the whole save with an error at the
  top of the section. A POST for an inline the page showed read-only, with more rows than `max_num`,
  or with the same row twice, is refused the same way.

**Saving.**

- The object, its many-to-many links and the rows of every inline are written in one transaction:
  first the object and its links, then for each inline its deletes, its changed rows and its new rows.
  An error anywhere rolls all of it back; the form comes back with every row as submitted and the error
  on its row and field.
- Only what was changed is written. An existing row whose inputs equal what the page showed writes
  nothing. A blank row is ignored while each of its inputs still equals the value the page rendered
  in it (its default; for a select, the option shown as chosen): a new row is created only when at
  least one of its inputs was changed. A form whose object, links and rows are all untouched writes
  nothing and records nothing.
- Each child is written through the same path as its own form: the panel's create and update, or the
  child admin's `save_model` and `delete_model`. For a new row `data` holds the foreign key to the
  parent as well. Such overridden hooks must be `transactional = True`, because they run inside the
  inline save's transaction; a child admin that overrides `save_model` or `delete_model` without it is
  refused at startup with a `ConfigError`, and so is a parent admin with `inlines` that overrides
  `save_model` without it. Hooks an inline never calls are exempt: those of a child model in
  `read_only_models`, every hook when the parent model is in `read_only_models`, and `delete_model`
  when the inline has `can_delete = False`. A child `save_model` that returns no object refuses the
  save with an error on that row.
- A parent whose field the foreign key refers to is empty (a nullable `to_field`) has no rows in
  that inline: the section says so and offers no inputs, and a new parent saved with that field empty
  is refused when it would get rows.
- The rows are those the panel loaded for this POST; inside the transaction it checks again that each
  changed or deleted row still belongs to this object and is in the scope, and refuses the save
  otherwise. Between the page and the POST the same rule as the form applies: the last write wins for
  the fields of a row the user changed, and a field the user did not change is not written.
- The message after the save says what happened, for example
  `Order "A-1" was changed: 1 order item added and 2 order items changed.` A row whose
  `delete_model` only changed it is reported as "changed by its delete routine", as history records it.

**Deleting a row.** A row's delete box removes that one row and nothing else. When deleting it would
also delete rows by cascade, set references in other rows to empty, or be blocked by rows that point
at it (what the delete page would list), the save is refused with an error on that row that links to
the child's own delete page, where these rows are shown. The links the database removes with the row
(its many-to-many links and those pointing at it) are recorded in its delete entry, as the delete page
records them, so a restore can put them back. A child admin's transactional `delete_model` is observed
as on the delete page: a row that is gone is recorded as a delete, a row it changed (a soft delete) as
an update.

**History.** One save is one action, of kind `create` (add form) or `update` (change form), with one
change per object: the object's own change, if any, and a create, update or delete for each row. Each
change is an ordinary change of that child, so it appears on the child's history page and in Recent
actions, where a viewer who may not view the child model sees its rows by model key and key only. The
action's `meta` holds `"inline": {"model": <parent model key>, "pk": <parent key as text>}`.

When the object itself did not change, the action also holds one change of the object with the
operation `update`, no changed fields and an empty snapshot. It is how the object's own history finds
the action without searching every action's `meta`; it says nothing about the object's values:

- The object's history page lists every inline save of it in time order with its own entries, under
  the same pagination: the object's own change, if any, and then "Changes to related rows in the same
  save", one line per row created, changed or deleted, as Recent actions shows them (a row of a model
  the viewer may not view by model key and key only, a line linking to that row's history). An action
  that changed the object and its rows appears once, with both. These lines have no "Revert" or
  "Restore" link; those stay on each row's own history page.
- The change without fields is never shown as a change: not on the object's history page, not on
  Recent actions (where it is not counted either), and not on a restore page, which does not count it
  among the action's other changes. It has no "Revert" link, and its revert address answers 404.

- An update of a row has its "Revert" link on the child's history page, and the object's update on
  its own: each object has exactly one change in the action, so a revert writes only that object's
  fields, under the rules of [Reverting a change](#reverting-a-change).
- A row deleted through an inline can be restored from the child's history page or Recent actions.
  Every row an inline save deletes was chosen by the user and deletes nothing else, so a restore
  treats them all as chosen: the other rows deleted by the same save appear under "Deleted by the same
  action, independently of it", never pre-checked, and nothing counts as "Removed with it". The updates
  of an inline save are the user's edits, never references the delete cleared, so a restore never puts
  them back; the page counts them as changes a restore does not touch. This applies to the whole
  action, so rows that a parent's transactional `save_model` deleted in the same save are treated as
  chosen too: a restore then only offers less, never more.

**Bounds.**

- A parent with more children than `max_num` shows the first `max_num` read-only with a note and a
  link to the child's list, filtered by this object when the child admin's `list_filter` has the
  foreign key.
- Inlines share the form's 1000-field limit with the object's fields and many-to-many fields (see
  [Many-to-many fields](#many-to-many-fields)). After the object's fields and the many-to-many fields,
  each inline in order needs one input for its row count, per editable row its editable fields, its
  key, its row marker and its delete box, and per blank row its editable fields and its row marker. An inline that does not fit is shown read-only and says
  so. What is left is shared between the many-to-many fields and the inlines that may add rows, so a
  form the panel rendered, filled up to every room it offers, is always read. The "Add another" button
  stops at that room.

### Validation

Every option is checked when the registry is built. A wrong option name, an unknown field, a sensitive
field in a list, a column that cannot be sorted or a method with the wrong signature stops the
application with a `ConfigError` naming the class and the option, for example
`OrderAdmin.list_display: 'totl' is not a field, a path or a method of OrderAdmin` or
`OrderAdmin.list_filters: not a supported option (did you mean 'list_filter'?); prefix helper constants with an underscore`.
Class attributes that are not options must start with an underscore.

## How the panel writes

Read this before you let the panel touch production data.

- An untouched Save writes nothing and records nothing. Only fields the user actually changed are
  written, and only the many-to-many links that were added or removed.
- The panel's own create and update, and the history entry for it, commit in one transaction, or
  neither does. A form with [inlines](#inlines) writes the object, its links and the rows of every
  inline in that one transaction.
- For an ordinary model the adapter writes only the changed columns. A model with its own `save()`
  method or a `pre_save` handler is saved whole, because such code may change other columns; for those
  models a concurrent change to another column of the same row can be overwritten, as with any full ORM
  save. For ordinary models `post_save` handlers receive the list of written fields instead of `None`.
  One write is the exception: when a restore puts back a reference that a delete cleared, it runs a
  direct conditional update of that one column, which runs no `save()` and no `pre_save` or
  `post_save` handler; see [Restoring a deleted object](#restoring-a-deleted-object).
- The last write wins between a form's GET and its POST. A field the user did not touch is not written.
  But if another user changed a field after this form was loaded, and this user saves the form with that
  field still showing the old value, the old value is written back. Django's admin behaves the same way.
  History shows it.
- The database's own rejections (unique, foreign key, not-null, field validators) are shown as an error
  on the form. Any other error is a 500 page with the traceback in the log (logger `devadmin`).
- An overridden `save_model` or `delete_model`, and an action, run outside any transaction the panel
  opens. Host services open their own transactions and send side effects (queue messages, emails) after
  their commit; wrapping them would turn their commit into a savepoint and fire those side effects
  before the real commit. The panel snapshots the rows before the call, reloads them after it, and
  records the difference it observed in a separate step. So a crash between the two loses that one
  history entry, and a call that fails part-way can leave partial effects.
- When an overridden `save_model` or an action raises, the panel shows the error and records nothing,
  so the partial effects of the failed call are not in history; a failed action's message says that
  some changes may have been applied. An overridden `delete_model` without `transactional` is observed
  even when it fails; see [With an overridden `delete_model`](#with-an-overridden-delete_model).
- Set `transactional = True` on the class, or `transactional=True` on an action, when the code does
  plain ORM writes only. It then runs inside one transaction with its history, like the panel's own
  writes.
- For a create, an overridden `save_model` must return the created object. If it returns `None`, the
  row is saved but no history is recorded, and the panel says so.
- History for an action covers the selected rows only: a row that changed is recorded as an update, a
  row that disappeared as a delete. Rows of other models the action changed are not recorded, and
  neither are many-to-many links, whether the action changed them or removed them with a row.
- A decimal value that needs more digits than Python's decimal context precision (28 by default,
  counting the field's decimal places) is refused on create and update with `<Field> is out of range`,
  before anything is written. A decimal error raised by your own `save()` or `pre_save` code is not
  converted and surfaces as itself.

## How the panel deletes

- Delete is available on every model by default and is a real delete. For "deactivate" instead,
  override `delete_model` or add an action. `read_only_models` and `has_delete_permission` turn delete
  off.
- Deleting is two steps. The confirmation page lists the rows the database will delete by cascade, the
  rows whose reference will be set to empty, and the rows that block the delete, grouped by model, the
  first 100 per model with a count of the rest.
- The page shows the display text of those related rows even for models the user may not view
  (without a link), because the database removes them regardless and the page must say what will
  happen. Form pages, by contrast, show only the stored key of a foreign-key target the user may not
  view.
- Many-to-many links are counted on the page only for relations whose link rows the database removes
  by cascade. Deleting an object that still has a many-to-many link declared with `on_delete=RESTRICT`
  (or `NO_ACTION`) is refused by the database, and the panel shows the refusal. Link rows of a relation
  declared with `db_constraint=False` stay in their table and are neither counted nor recorded.
- The links the database removes with a deleted object are recorded in that object's delete entry, for
  the selected objects and for every row removed by cascade alike, so that a restore can put them back;
  see [What an entry contains](#what-an-entry-contains). That covers both sides: the links of the
  object's own many-to-many fields, and the links that point at it from a field declared on another
  model (deleting a tag records which books were linked to it). Up to 500 links are recorded per object
  and field, beyond that only their number, and at most 20 000 linked rows per delete.
- On confirmation, inside one transaction, the related rows are collected again, every affected row is
  snapshotted, the object is deleted, and the object, every cascaded row and every unlinked row are
  recorded under one history action. The action's `meta` lists the objects the user chose, as
  `"selected": {"model": <model key>, "pks": [<keys as text>]}`, so that a restore can tell them from
  the rows removed by cascade.
- A delete that would affect more than `max_cascade_rows` (default 1000) related rows is refused with
  the totals per model. A cleanup of that size belongs in a script.
- A delete is refused when blocking rows exist, when it would cascade into a read-only model, and when
  it would cascade into a model the user may not delete from. A model in `exclude_models` never stops a
  cascade: its rows are deleted and recorded like any other.
- There is no row lock. Rows another transaction creates between the check and the delete are removed
  by the database's cascade without a history record.
- "Delete selected" on the list page uses the same flow for the whole selection.
- The delete box of an [inline](#inlines) row deletes only that row: when the delete page would list
  related rows for it, the save is refused and points to that page.

### With an overridden `delete_model`

- Blocking rows are shown but do not stop the call, since your routine may deal with them. The other
  refusals above still apply.
- Before calling your routine the panel collects: the selected objects, their cascade closure, the rows
  a plain delete would unlink, up to 100 rows that would block a plain delete, and the many-to-many
  links of all these rows that a plain delete would remove. After the routine returns it reads those
  rows again and records what it finds, under one action: a row that is gone is a delete, with the
  links collected before the call, and a row that changed is an update (a soft delete, for example),
  without links. This holds with and without `transactional`.
- Anything the routine touches outside that set is not recorded: other tables, children of blocking
  rows, blocking rows beyond the first 100. A routine that does more should write its own history with
  [`devadmin.history.action`](#recording-history-from-your-own-code).
- The message comes from what was observed. A soft delete reads `<Model> "<object>" was changed by its
  delete routine.`, not "was deleted"; a routine that changed nothing says so.
- When a routine without `transactional` raises part-way, the panel reads the collected rows again all
  the same and records what was already done under an action with the summary
  `delete (failed part-way)`. The error page says how many objects and related rows were affected
  before the error. With `transactional = True` a failure rolls everything back and nothing is
  recorded.

## Exporting a list

Every list page has an "Export CSV" button next to the search box. It downloads, as one CSV file, the
rows the list shows across all of its pages. The address is
`<mount>/m/<model key>/export.csv?<the list's parameters>`.

- The rows are those of the list the button was pressed on: the same search, filters and ordering, and
  the same `get_queryset_filters` row scope. The page number `p` is ignored, whatever its value.
- There is one column per `list_display` entry, in order, and the header row holds the column labels
  of the list page. Method columns are computed for each row, as on the list: a method column is
  called once per exported row, so an async method that queries the database runs one query per row.
  A method that raises gives `(error)` and is logged.
- The values are the list's values as plain text, without the list's cut at 80 characters: `true` or
  `false` for booleans, an empty cell for an empty value, the label for an enum, the target row's name
  for a foreign key, ISO 8601 with the offset for a date-time (converted to `timezone`, or to UTC when
  the value cannot be expressed in that zone; a stored date-time without a time zone is written as it
  is), and the stored digits for a decimal.
- A cell gets a leading `'`, so that a spreadsheet does not run it as a formula, when its text starts
  with a tab or a carriage return, or when its first character after any leading whitespace (spaces,
  tabs, line breaks, no-break and other Unicode spaces) is `=`, `+`, `-` or `@`, including their
  full-width and other compatibility forms such as `＝`. A cell that holds a number (an integer, decimal
  or float value written as plain digits, such as `-5.00`) is left as it is, so negative numbers stay
  numbers. The header row follows the same rule.
- The file is UTF-8 with a byte order mark, so that Excel reads Cyrillic and other non-Latin text
  correctly, and its lines end with `\r\n`. It is named `<plural label>-<YYYYMMDD-HHMMSS>.csv`, with
  the time in `timezone`. Only ASCII letters and digits of the label are kept; a label without any
  falls back to the model's class name.
- The export first reads the primary keys of the matching rows, in the list's order, in one query that
  selects only the key column. It then loads the rows in batches of 900 by key, through the same row
  scope, puts each batch in the order of the keys and streams it to the browser, so the rows are never
  all held in memory. The file is a snapshot of those keys: a row created after the keys were read is
  not in it, a row deleted meanwhile is left out, a row changed meanwhile is written with its new
  values in its original place, and no row is ever written twice.
- An export of more than `max_export_rows` keys (100 000 by default, at most 1 000 000) is refused,
  never cut: the panel returns to the list with a message that names the limit and asks to narrow the
  search or the filters. The key query reads at most `max_export_rows + 1` keys, and the table is never
  counted.
- The export opens on the same rule as the list: a signed-in panel user with view permission on the
  model, from an allowed address. A model the user may not view, or one in `exclude_models`, answers
  404. `export = False` on the `ModelAdmin` hides the button and answers the address with 404.
- A request whose `Sec-Fetch-Site` header is present and is neither `same-origin` nor `none` is
  refused with 403 and nothing is recorded, so a page on another site or a sibling subdomain cannot
  start an export with the user's cookie. A request without the header (an older browser, a script)
  is not refused for that reason.
- Sensitive fields cannot be named as columns, so their values are never written into an export,
  although the rows are loaded whole, as for the list. Method columns and the names of related rows
  are your own code (`__str__`, the methods of the admin class) and are exported exactly as the list
  shows them; whatever they return ends up in the file.
- Every export is recorded in history when it starts, before the first byte is sent, as an action of
  kind `export` with no object changes and an empty summary. `meta` holds `model`, `state` (`started`),
  `rows` (the number of keys read) and `query`, the list parameters as `[name, value]` pairs as given,
  each name and value cut to 500 characters and at most 50 pairs. Recent actions builds the text from
  `meta` for each viewer: a user who may view the model reads, for example, `Export of 3 rows of Orders
  started (q=A-1&status=paid)`; a user who may not, or for whom the model is excluded or gone, reads
  only `Export of models.Order started`, without the row count or the parameters, the same way change
  lines of such a model show only its key.
- If reading fails part-way, the error is logged (logger `devadmin`) and the download is broken off
  rather than finished, so the browser reports it as failed; the error text is never written into the
  file. A second `export` action is then recorded with `state` `failed` and `sent`, the number of rows
  already sent, shown as `Export of Orders failed after 2000 of 3000 rows (...)`; if that record
  cannot be written, the failure to write it is logged as well. A browser that goes away before the
  end (a cancelled download) records nothing more and is not logged as a failure.

## History

### What is recorded

- Every create, update and delete made through the panel, and every action that changed a selected
  row.
- Every login and failed login, as an entry with no object changes (shown under "Recent actions").
- Every CSV export, as an entry with no object changes; see [Exporting a list](#exporting-a-list).
- Every `devadmin grant` and `devadmin revoke` that changed the access flag.
- Changes your own code records with `devadmin.history.action` (below).

Changes made anywhere else are not recorded: devadmin uses no ORM signals.

### What an entry contains

An entry is one action with one change per affected object.

- The action: time, actor (id and a text snapshot; there is no foreign key to the user table, actor
  `system` when there is none), kind (`create`, `update`, `delete`, `action`, `custom`, `login`,
  `login_failed`, `export`), summary, source (`panel` or `code`), client address and a JSON `meta`.
- Each change: model key, primary key as text, the object's text representation, the operation
  (`create`, `update` or `delete`), the changed fields with their old and new values, a snapshot of the
  full row (after a create or update, before a delete), and the label and type of every field at the
  time of writing. The one exception is the change without fields that an [inline](#inlines) save
  records for its object when only the rows changed.

Values are stored in a JSON form that describes itself: decimals and dates as strings, enums as value
and label, foreign keys as the target's key and text, so they still read correctly after the target is
deleted.

Many-to-many links are stored in the same JSON columns; the tables are unchanged.

- A create or an update made through the panel's forms, a revert and a restore record a change of
  links as a change of that field, typed `m2m` in the field labels: `{"old": [...], "new": [...]}`, the
  whole set before and after, each linked row as `{"pk": <key>, "repr": <its name then>}`, ordered by
  key. A create records the field only when it has links. Names are captured the way foreign-key names
  are, when the change is made, and cut to 100 characters. Links changed by your own code, by an action or inside
  `history.action` are not recorded.
- A delete entry stores, in its snapshot under the field's name, the rows each of the object's
  many-to-many fields linked to, in the same form (an empty list when there were none). Above 500 links
  in one field it stores only `{"count": <number>}`.
- One delete stores at most 20 000 linked rows in all, both sides together, objects in the order the
  delete handles them (the selected objects first, then the rows removed by cascade). The links of an
  object that would go past that are not stored at all, and the delete action's `meta` lists such
  objects as `"links_unrecorded": [[<model key>, <key as text>], ...]`. All rows deleted by one
  [inline](#inlines) save share this limit, as one delete.
- A value nested more than 100 levels deep (a JSON field, typically) is not stored. The entry stores
  `{"too_deep": 100, "digest": <SHA-256 of the value>}` instead, marks the field `too_deep` in its field
  labels, and history pages show it as "(nested too deep to record)". Two such values still compare by
  their digest, so a change is recorded, without its values. A revert or restore cannot write such a
  value back: a revert leaves the field out, and a restore leaves it empty or at its default (refused
  when the field is required). A form refuses JSON nested more than 100 levels deep with
  "JSON nested more than 100 levels deep cannot be saved.".
- A JSON value holding `NaN`, `Infinity` or `-Infinity` (which host code can store, and which a value
  such as `1e400` becomes) is not stored either: JSON cannot carry these numbers exactly. The entry
  stores `{"non_finite": true, "digest": ...}`, marks the field `non_finite`, and the pages show
  "(holds NaN or Infinity; not recorded)". A revert leaves the field out and a restore leaves it empty
  or at its default, as for a value nested too deep.
- The digest describes the structure and the type of every value, so different values never share
  one; a sub-object used twice counts at each place, and a value that contains itself does not loop.
- A history row whose JSON cannot be read (malformed or empty text, a number with more digits than
  Python reads) is still listed, marked "This entry could not be read.", without its values and without
  "Revert" or "Restore" links; its revert and restore addresses answer 404. The rest of the page is
  shown as usual, and `purge-history` deletes such rows like any other. A page judges only the rows it
  reads: Recent actions and the home page read the first changes of each action (see
  [History pages](#history-pages)), an object's history page and the revert page read that object's
  changes, and the restore page reads the whole action.
- A delete entry also stores the links that pointed at the object from fields of other models, in its
  `changes` (which a delete entry otherwise leaves empty), as `"linked_from": [{"model": <model key>,
  "field": <field name>, "rows": [{"pk": ..., "repr": ...}]}]`, one item per such field, with
  `"count"` instead of `"rows"` above 500 links.
- History pages show a change of links as what was removed and what was added, not as two lists, and
  the links of a delete entry as a list, with the links from other models as "Linked from Books (Tags)"
  rows. The name of a linked row is shown only to a user who may view its model and, when that model's
  admin class overrides `has_view_permission` or `get_queryset_filters`, only for rows that exist, are
  inside its scope and pass `has_view_permission(request, obj)`. Others see the key only (`#12`), and a
  model they may not view is named by its model key.
- Entries written by 0.1 and 0.2 have no link data and are shown as before.

History is rendered from the stored rows only and never loaded back into model classes, so it stays
readable after schema changes. A field that no longer exists is shown with its stored label and marked
"(removed)".

Sensitive fields are masked: a change records only that the field changed, with no values, and
snapshots hold no value for them. A sensitive many-to-many field is never changed by the panel, a delete
stores it masked, without keys, and links to a deleted row from another model's sensitive field are not
stored. `exclude` is a form-layout option, not access control: fields it
removes from the form still appear in history. Use `sensitive_patterns` to hide a value everywhere.

### History pages

- Each object's change page links to its history, newest first, at
  `<mount>/m/<model key>/<primary key>/history`. The page opens on the same rule as the change page:
  change or view permission on the object.
- The history of a deleted object stays reachable at that address, with the line
  "This object no longer exists.".
- If the row exists but cannot be loaded (for example, its stored enum value is no longer in the
  enum), the page shows the stored history with the line "This object could not be loaded.".
- If the model's admin class overrides `has_view_permission` or `get_queryset_filters`, the history
  of a deleted row and of a row that cannot be loaded answers 404 instead, because the per-object
  rule cannot be evaluated. A row outside `get_queryset_filters` also answers 404.
- An update entry has a "Revert" link and a delete entry a "Restore" link when the user may use them;
  see [Reverting a change](#reverting-a-change) and
  [Restoring a deleted object](#restoring-a-deleted-object).
- `<mount>/history` ("Recent actions") lists recent actions across all models and is open to every
  panel user. Action summaries written by host code and other users' display names are visible there
  to all of them. It decides by model-level view permission only, so the display text of a row hidden
  by an object-level rule or by `get_queryset_filters` can appear there; its link then answers 404.
- Recent actions lists 50 actions per page with the first 20 changes of each, the home page the
  first 3, followed by "and N more" with the true number. They read at most one change more per action
  than they show (plus the change without fields of an inline save), and count the rest without
  reading it, so an action with thousands of changes costs as little as a small one. An object's
  history page reads the inline saves it lists the same way, in one query for the page. Pages that
  start beyond row 1 000 000 answer 400, and the last page that can be opened has no "Older" link.

### Reverting a change

An update entry on an object's history page has a "Revert" link while the object exists and the user
may change it, by the same rule as the change form: `has_change_permission` for the object, a model
that is not read-only, and a row inside `get_queryset_filters`. The address is
`<mount>/m/<model key>/<primary key>/history/<action id>/revert`. It answers 404 whenever the history
page shows no link: for an action with no update of that object, or with more than one change of it,
for another object's action, and for a user without that permission (403 on POST).

- The confirmation page lists the fields the entry changed, each with its current value and the value
  the revert would write, the old value stored in the entry. A field is left out, with the reason on
  the page, when it already has that value; when it is sensitive, because its values are never
  stored; when the change form does not write it for this admin (`readonly_fields`, fields left out
  of the form by `fields`, `fieldsets` or `exclude`, the primary key, automatic timestamps, generated
  values, unsupported types); and when the model no longer has it. If no field is left, the page says
  so and has no button.
- The stored values are untrusted, so each one passes the form's checks for its field (type, length,
  choices, valid text, decimal places and range). They are not typed input, though: they are written
  exactly as stored, without the form's conveniences. Spaces are not trimmed, an empty string stays
  an empty string, and line endings are kept.
- A date-time is written as the instant that was stored, in UTC, whatever `timezone` is. Whether a
  field already has its old value is decided by comparing values, for date-times by comparing
  instants, never by local clock text, so the hour that occurs twice when the clocks go back makes
  no difference.
- The page also checks that the old target of each foreign key still exists and that no other row
  holds an old unique value. If any field fails, nothing is written and the page shows the error on
  that field.
- Confirming writes the remaining fields through the same path as the change form: in one
  transaction with its history entry, or through an overridden `save_model` under the rules of
  [How the panel writes](#how-the-panel-writes).
- The revert is recorded as an ordinary update whose `meta` holds
  `"revert": {"action": <id>, "model": <model key>, "pk": <key as text>, "at": <time of that action>}`.
  History pages show its kind as `revert`, with the line "Reverts the change of action #12 of
  2026-12-01 14:02.".
- An object changed again after the entry can still be reverted for the entry's fields. Only those
  fields are written, and the page shows their current values next to the values to write, so you
  see what would be overwritten.
- Any update entry can be reverted this way, including one recorded by an action, by a delete routine,
  or by a restore that put a reference back.
- A change of many-to-many links is reverted by putting the field back to its old set: links the change
  added are removed and links it removed are added again, through the same checks as the form. A row of
  the old set that no longer exists, or that the user could not choose in the form, is skipped and
  listed on the page; it never blocks the revert. Links to rows the user may not see are kept, as in the
  form, and the page says how many are kept. The field is left out, with the reason, when the form does not let the user edit it, when it
  has more than 500 links, and when the user may not view its target model. The links are written with
  the other fields, in the same transaction as the history entry.

### Restoring a deleted object

A delete entry has a "Restore" link on the deleted object's history page, and in a "Restore:" line
under the entry on Recent actions. The link is shown only while no row with that key exists, for a
user with view and add permission on a model that is not read-only and whose admin class does not
override `save_model` (see below). The address is
`<mount>/m/<model key>/<primary key>/history/<action id>/restore`, and it answers 404 whenever no
link is shown (403 on POST for a user without add permission). When the only reason is that a row with
that key exists again, the 404 page says so and links to the row, and a POST (a second click, a stale
tab) redirects to the row with a message that it already exists. The history of a deleted row answers
404 for an admin class that overrides `has_view_permission` or `get_queryset_filters` (see
[History pages](#history-pages)), so such objects cannot be restored from the panel.

The restore page reads every change of the delete action, so it refuses, with status 400 and a message,
an action with more than `max_cascade_rows` + 1000 changes: "That action changed N rows, more than the
M a restore can handle here, so it cannot be restored from the panel." A delete made through the panel
never records that many (at most 1000 selected objects plus `max_cascade_rows` related rows); such
actions come from your own code, and their rows are restored with a script.

- The confirmation page shows the values the restore will write, from the snapshot the delete stored,
  with the original primary key. Values are restored as they were stored, under the same checks and
  the same exactness as a revert. This includes the values of fields the add form does not let you
  set (`readonly_fields`, fields left out of the form, creation timestamps), because a restore
  recreates the row as it was. The page marks those fields.
- A restore never takes a value from the request. Values that were never stored do not come back: a
  sensitive field, a field the stored row does not have (added since the delete) and a field of an
  unsupported type get their default, or stay empty when nullable, and the page says which. If such a
  field is required and has no default, the restore of that row is refused, naming the field.
- A row of the user model (`user_model`) whose stored access flag (`access_flag`) is true gets that
  flag back only when the flag is a field the add form of that model lets the user set. Otherwise
  the row is restored with the flag false, and the page says so. A restore can therefore never grant
  panel access that the add form could not.
- A field that updates itself on every save (`auto_now`) gets the time of the restore.
- The same action usually deleted other rows and cleared references to them. The page shows them in
  two groups, each with its own checkbox:
  - "Removed with it" covers the rows whose deletion followed from this object's: rows whose stored
    foreign key points at it, and rows pointing at those, and so on. Objects the user selected in the
    same "Delete selected" never count as removed with each other, even when one points at another;
    the delete records which objects were selected (see
    [How the panel deletes](#how-the-panel-deletes)). Delete entries written before that record
    existed cannot tell, and the history does not record `on_delete` either, so for them a selected
    row that points at this object counts as removed with it. The group also covers the references
    to any of these rows that the delete cleared. Its box, "Also restore the N rows removed with it
    and put back the M references to them that were cleared", is checked by default, unless
    restoring those rows is refused while restoring this object alone would work. M counts only the
    references that will actually be put back, and the "put back" part is left out when there are
    none.
  - "Deleted by the same action, independently of it" covers the other rows of that action. These
    are the other objects of a "Delete selected", the rows removed with them, and, when this object
    was itself removed by cascade, the parent whose delete removed it. It also covers the references
    to them that were cleared. Its box is never checked by default, so a restore never brings back
    an object the user deleted on purpose unless asked to.
  - The "Yes, restore" button is offered only when the choice the page starts with can work.
  - When the default choice cannot work because a row this object points at was deleted by the same
    action, the page says so and names that row: "Restore author A first", linked to that row's
    restore page when the user may restore it. It names no row that itself points back at this object, directly or through other rows of the action, since that
    row cannot be restored first either.
  - If the default choice cannot work but restoring everything of that action would, the page offers a separate
    button, "Restore it together with the N other rows of that action". It restores this object, the
    rows removed with it, and the other rows listed under "Deleted by the same action, independently
    of it", which is the only way out of rows that point at each other in a circle. It is always an
    explicit click, never a pre-checked box. When nothing can work, there is no button.
  - A delete made through an [inline](#inlines) counts every row that save deleted as chosen by the
    user, and its updates as edits rather than cleared references.
  - "No other rows were changed by that action." appears only when the action changed nothing else.
    Changes of that action that a restore does not undo, such as updates that are not cleared
    references, are counted on the page instead.
  - After a refused restore the page keeps the boxes as they were submitted.
  - Unchecked boxes leave those rows and references alone. Everything chosen is restored in one
    transaction.
- Cleared references never block a restore: only problems of the rows to be created again do. A
  cleared reference is put back when all of these hold:
  - its row still exists;
  - its field still holds what the delete left there (normally nothing);
  - its old value was stored;
  - the user may change that row: its model is in the panel and viewable, it is not read-only, its
    admin class does not override `save_model`, the row is inside `get_queryset_filters`, and
    `has_change_permission` allows that row.

  Every other cleared reference stays cleared. The page lists it under "Cleared references that
  will not be put back", with the reason per line (rows of models the user may not view are named by
  model key and key only), and the message after the restore says how many references were put back
  and how many were left cleared. The write is conditional inside the transaction, so a reference
  that someone sets between the page and the write is left as it is, and the message counts it too.
  A reference is set back even when that model's form does not let the user edit the field
  (`readonly_fields`, `exclude`), as the delete cleared it without the form; the page says so on that
  line. A reference is put back with a direct conditional update of that one
  column (`... WHERE <field> IS NULL`). It does not load the row into a model or call its `save()`,
  and no `pre_save` or `post_save` handler runs, the same as when the database cleared it.
- Restored rows are inserted through the model like the add form's rows, so a model's own `save()`
  and its `pre_save` and `post_save` handlers do run for them: rows of such a model are saved one by
  one. Rows of a model without them are inserted in batches, one statement per model and dependency
  level, so a restore costs a number of queries that grows with the models and fields involved, not
  with the rows. A reference that closes a circle (see below) is set right after the inserts with an
  ordinary save of that row, which runs them too.
- Rows are inserted parents first. A row that refers to itself is inserted as it was. Rows that refer
  to each other in a circle are inserted with one of those references empty, and the reference is set
  right after, in the same transaction; that reference must be nullable, otherwise the restore is
  refused. The order follows the stored action, so it is the same every time.
- The restore is refused, and nothing is written, when a related row's key exists again; another row
  holds a unique value; a foreign key's target does not exist and is not restored in the same
  operation; a field of the stored row no longer exists on the model; a stored value no longer passes
  the form's checks; a required value was never stored; the model of a related row is not in the
  panel, may not be added to by this user, scopes its rows per user, or overrides `save_model`. The
  page lists every reason, for each of the two groups. A database error during the writes rolls everything back.
- Rows of models the user may not view, or that are not in the panel, are listed by model key and
  primary key only, as on Recent actions. Their problems name fields by their bare name and do not
  show stored values.
- The panel writes the rows itself, through the adapter, with their primary key and the values the
  form never writes. It does not call an overridden `save_model`: the hook's contract gives it the
  submitted fields of a new row, not a key it must keep, and a hook that ignored the key would create
  a different row and break every reference to the old one. A model whose class overrides
  `save_model` is therefore not restored from the panel.
- On PostgreSQL, when the highest key restored into a model is at or beyond the next value of the key's
  sequence (a serial or identity column), the sequence is moved past it in a single `setval` statement
  that never moves it backwards, so that the next insert does not collide. This happens once per model
  and restore. The check needs `USAGE` on the sequence, which
  an application role normally has. Moving the sequence needs `SELECT` and `UPDATE` on it. If the
  database refuses either step, the restore is refused and nothing is written. The message gives the
  database's own reason, and names the missing privilege as the likely cause when the database reports
  insufficient privilege. A key below the sequence, the normal case, leaves it as it is.
- Each restored row is recorded as a create and each reference put back as an update, under one action
  of kind `create` whose `meta` holds `"restore"` with the same fields as a revert, naming the delete
  action. History pages show its kind as `restore`. The object's history then shows its whole life:
  created, changed, deleted, restored. A restored object can be deleted and restored again.
- A restore puts back the many-to-many links recorded in the delete entry (see
  [What an entry contains](#what-an-entry-contains)), for the object and for every row restored with
  it, after all rows are inserted and in the same transaction:
  - A restored row's own links come back to each linked row that exists, or is restored in the same
    operation, and that the user could choose in the form. The field must be editable for the user in
    the form of that model (not in `readonly_fields`, not left out of the form, not sensitive).
  - Links that pointed at a restored row from another model's field come back for each row of that
    model that exists (or is restored in the same operation), lies inside its `get_queryset_filters`,
    may be changed by the user (`has_change_permission`) and stays within 500 links in that field,
    when that model is in the panel, is viewable, does not override `save_model` and lets the user edit
    that field in its form. Each such row is recorded as an update of that field under the restore
    action.
  - Every link that is not put back is listed on the page under "Links that will not be put back", by
    key, with the reason. It never blocks the restore. The message after the restore says how many
    links were put back.
  - The value table shows each field's recorded links. For a delete entry without link data (written by
    0.1 or 0.2) it says "Links were not recorded for this entry, so they are not restored."; and when
    any row the page lists (this object, the rows removed with it or the other rows of the action)
    belongs to a model with many-to-many fields, or is linked to by one, the page also says "Links were
    not recorded for this entry, so any many-to-many links of the rows to restore are not put back."; links
    recorded only as a number, and the links of an object listed in `links_unrecorded`, are not
    restored either, and the page says so.
  - A row that links to a restored row from another model is never taken past 500 links in that field;
    the links planned in the same restore count too, and the ones over the bound are listed as left
    out.

### Recording history from your own code

`devadmin.history.action(...)` lets service code write to the same history:

```python
from tortoise.transactions import in_transaction

from devadmin import history
from myproject.models import Order, Status


async def cancel_order(order_id: int, actor=None) -> None:
    async with in_transaction():
        order = await Order.get(id=order_id)
        async with history.action(actor=actor, summary="Cancelled by support") as act:
            before = history.snapshot(order)
            order.status = Status.cancelled
            await order.save()
            await act.record_update(order, before=before)
```

- `history.action(actor=, summary=, kind="custom", source="code", ip=None, meta=None)`. `actor` is a
  user object or `None` for `system`. `kind` and `source` take the values listed above.
- Inside the block, `await act.record_update(obj, before=snapshot)` records an update; take the
  snapshot with `history.snapshot(obj)` before changing the object. `await act.record_create(obj)`
  records a new row. An update that changed nothing records nothing.
- `act.set_meta(name, value)` adds an entry to the action's `meta`, written with the action when the
  block ends. Its entries win over the same names in `meta=`. A nested block's `meta=` is dropped
  (the outer action's is kept), but its `set_meta` entries go to the outer action, a later one
  replacing an earlier one of the same name. When the action records no change, nothing is written,
  `meta` included. `set_meta` refuses the names the panel itself gives meaning to (`inline`,
  `selected`, `links_unrecorded`, `revert`, `restore`) with a `ValueError`. `meta=` does not check
  them, but the panel reads these names only from actions whose source is `panel`, so an action
  recorded with `source="code"` (the default) never changes what a restore or a history page does.
- The block writes its entry when it ends. It joins the transaction your code has open, so the data and
  the history commit or roll back together. With no transaction open, your writes and the history entry
  commit separately.
- Nested blocks merge into the outer action. An inner block that raises, where the exception is then
  caught, drops its records while its data writes may still commit. Run such inner work inside
  `config.adapter.atomic()` so that its writes roll back with it.
- `devadmin.history` works in a process that has called `create_admin`; otherwise it raises
  `RuntimeError("devadmin is not configured")`. If a process creates more than one panel, it is bound
  to the first, and code that records for another panel uses `admin.state.devadmin.history`.
- A service that records its own history and is called from a panel action or an overridden
  `save_model` produces two entries for the same change: its own, and the panel's.

### Retention and tables

Nothing is purged automatically. `devadmin purge-history` is the only thing that deletes history; see
[Command line](#command-line).

The tables are `devadmin_action` (one row per action) and `devadmin_change` (one row per affected
object).

## Access and security

### Who can log in

- Login uses your own user table: `user_model`, `login_field`, `password_field`, your
  `verify_password(plain, hashed)`, and one boolean column, `access_flag` (`is_superuser` by default).
  If the model has an `is_active` field, it must be true as well.
- The login is matched exactly first; if no row matches, a single case-insensitive match is accepted.
- Never let your API write the access flag. Grant it only with `devadmin grant` or from inside the
  panel, where the change is recorded in history.
- The panel has its own signed session cookie, scoped to the mount path, `HttpOnly`, `SameSite=Strict`
  and `Secure` unless `secure_cookies=False`. It lasts `session_seconds` (8 hours by default) from login
  and is not extended by activity. Your API's tokens never open the panel.
- The user row and the access flag are checked again on every request, so revoking the flag ends access
  at once.
- The session holds a short fingerprint of the user's stored password hash, checked on every request.
  A password change ends every existing session; logout clears the cookie on this browser only;
  revoking the access flag ends access at once. A user without a stored password hash cannot hold a
  session. There is no other server-side session revocation.

### Password checks and login floods

- A synchronous `verify_password` runs in a worker thread, so it must be thread-safe and must not touch
  the ORM. Use `async def` for a verifier that needs the event loop. Login attempts queue in the default
  thread pool. An exception in `verify_password` counts as a wrong password.
- `login_rate_limiter` is the protection against login floods: an async callable that receives the
  request and the typed login, stripped of surrounding whitespace and case-folded (so `" ROOT@B.UZ"`
  arrives as `"root@b.uz"`), and returns `False` to refuse (the page answers 429). Without one, failed
  logins are unbounded and each one writes a history row. Consider a rate limiter on the login route of
  the mount (`<mount>/login`) as well.

### Network and requests

- `allowed_ips` limits the panel to addresses or networks. Behind a proxy, give `client_ip`, a function
  that returns the real client address of a request; only your project knows how many proxies sit in
  front of it. The same address is stored with each history entry.
- One guard handles every request to the panel: the IP allowlist, authentication, a CSRF token on
  every request other than GET, HEAD and OPTIONS, and security headers (`Cache-Control: no-store`,
  `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, and the
  Content-Security-Policy
  `default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'`). WebSocket
  connections to the panel are refused.
- The panel's pages load only its own static files (a stylesheet and scripts; no inline script or
  style). Their addresses carry `?v=` with a fingerprint of their content, and each page names that
  fingerprint in a `devadmin-assets` meta tag. When a link inside the panel loads a page whose
  fingerprint differs from the one the tab started with, after an upgrade for example, the tab reloads
  that page in full instead of mixing old scripts with new markup. Tabs opened on 0.2, which has no
  fingerprint, must be reloaded by hand once.
- Unknown query parameters, unknown sort columns and undeclared filters are answered with 400.
- Text that cannot be encoded as UTF-8 (a lone surrogate, which host code can store in a JSON value on
  SQLite) is shown with U+FFFD in its place, in forms and on every other page. Saving a form whose JSON
  box still shows the replaced text writes nothing for that field.

### Sensitive fields and permissions

- A field whose name contains one of `sensitive_patterns` (`password`, `secret`, `token`, `hash` by
  default), many-to-many fields included, is hidden from lists and forms and masked in history. It cannot be named in `list_display`,
  `search_fields`, `list_filter`, `fields`, `fieldsets` or `readonly_fields`. Passwords therefore cannot
  be set from the panel, not even by a restore, which leaves them empty or at their default. A model's own primary key is still shown and searchable when its name matches.
- A user who passes login can do everything by default. `read_only_models`, `exclude_models` and the
  `has_*_permission` methods narrow that.
- `get_queryset_filters` scopes the rows the panel reaches: the list page and its CSV export,
  foreign-key and many-to-many autocomplete and the rows a many-to-many field may be linked to, bulk
  actions, and the change, delete and history pages, which answer 404 for a row outside it, the
  same as for a missing row. An edit may move a row out of the scope. The history of a deleted row is
  hidden (404) for an admin class that defines `get_queryset_filters`. It is still a row scope, not a
  permission system: to refuse a row by rule, use the `has_*_permission` methods, which receive the
  object.
- Every panel user can read Recent actions; see [History pages](#history-pages).

## Command line

Access to the panel is one boolean column on your user table (`access_flag`, default `is_superuser`).
Never make that column writable through your own API: grant it with this command, or from inside the
panel.

```bash
devadmin grant <login> --config myproject.admin_panel:config
devadmin grant <login> --ignore-case --config myproject.admin_panel:config
devadmin revoke <login> --config myproject.admin_panel:config
devadmin purge-history --older-than 365d --config myproject.admin_panel:config
```

`python -m devadmin ...` works the same way.

`--config` is required on every command. It is `module:attribute`, imported with the current directory
on `sys.path` (run it from your project root). The attribute is either an `AdminConfig` or a callable
with no arguments (sync or async) that returns one.

The command does not start your ORM. Give the config a `startup` and a `shutdown` coroutine, as in the
[Quick start](#quick-start); the command awaits `startup()` before its work and `shutdown()` afterwards,
even when the work fails. Without a `startup` that initialises Tortoise, `grant` fails with
`error: AdminConfig.user_model: unknown model 'models.User'` and similar lines, because no model is
known yet.

**grant** needs the login exactly as stored. If the only match differs in case, nothing is changed and
the command fails with `did you mean <stored login>?`; re-run with that exact value, or pass
`--ignore-case` to accept that single case-insensitive match (the result line then ends with
`(matched case-insensitively)`). **revoke** accepts an exact match or, if there is none, a single
case-insensitive match without a flag, since it only takes access away. When several users match, both
commands refuse and change nothing.

Both set the access flag and record the change in the history (actor `system`, summary `grant via CLI`
or `revoke via CLI`) in one transaction. Running them twice is harmless: a user who already has the
requested value is left untouched. `grant` warns when the account is inactive or has no password,
because it cannot log in to the panel until that is fixed. `revoke` never deletes anything.

**purge-history** deletes whole actions, with their changes, older than the given age, in batches.
`--older-than` takes a whole number of days written as `<N>d`. A value under 30 days also needs
`--yes`. Schedule it from your host (cron, a scheduled task), for example once a day:

```bash
devadmin purge-history --older-than 365d --config myproject.admin_panel:config
```

| Exit code | Meaning |
|---|---|
| `0` | Success. |
| `1` | The command failed: unknown, ambiguous or only case-insensitively matching login on `grant`; the config cannot be loaded or is invalid; startup, shutdown or the database failed. The message says which. |
| `2` | Bad command-line usage. |
| `130` | Interrupted (Ctrl-C). Check the result in the panel or re-run the command: it is safe to repeat. |

Errors are one line on stderr starting with `error: `, warnings start with `warning: `. Add
`--traceback` to see the full traceback of an unexpected error.

## Large tables

The panel adds no index to your tables; give large tables the indexes its queries use. On PostgreSQL,
Tortoise creates no index for a foreign key unless the field says `db_index=True`.

- Inlines: index every inline's foreign key, ideally together with the inline's `ordering`, for
  example `class Meta: indexes = (("order_id", "position"),)`. Without it, opening the parent's form
  scans the child table. The panel logs one warning per inline at startup (logger `devadmin`) when the
  model declares no index that starts with that column (`db_index=True`, `unique=True`, or a
  `Meta.indexes` or `Meta.unique_together` entry); it reads the model, not the database, so an index
  created only in a migration is not seen.
- Filters: index every foreign key in `list_filter`. A many-to-many link table gets a unique index that
  starts with the owner's column; add one on the other column (for example `tag_id`), which deletes,
  restores and the links shown for the target side look rows up by.
- Sorting: a list is ordered by the sorted column and then by the primary key; a column users sort a
  large list by needs a btree index (on PostgreSQL, `(column, id)` serves both).
- Search: every word becomes one condition per search field, joined by `OR`. PostgreSQL uses indexes
  for such a condition only when every field of `search_fields` has one; a single field without an index
  makes every search scan the table. The conditions the panel generates are:
  - `=field` on the primary key or a number: `"id" = $1`, served by the primary key or a btree index;
  - `=field` on text: `UPPER(CAST("code" AS VARCHAR)) = UPPER($1)`;
  - `^field`: `UPPER(CAST("isbn" AS VARCHAR)) LIKE UPPER('978-0001%')`;
  - plain `field`: `UPPER(CAST("title" AS VARCHAR)) LIKE UPPER('%word%')`.

  Index the exact expression with a trigram index, for `^`, plain and text `=` fields alike:
  `CREATE EXTENSION pg_trgm;` then
  `CREATE INDEX ON book USING gin (UPPER(CAST(title AS VARCHAR)) gin_trgm_ops);` and the same for
  `isbn`. A btree index with `text_pattern_ops` serves `^` only while PostgreSQL plans for the typed
  word; the panel sends the word as a parameter, and after a few runs PostgreSQL may switch to a
  generic plan that cannot use it, which turns the whole search back into a table scan. Measured on a
  table of a million rows with `search_fields = ["=id", "^isbn", "title"]`: a search for a key went
  from 527 ms to 5 ms, a word found nowhere from 595 ms to 3 ms, and an ISBN prefix from 483 ms to
  70 ms. A path through a relation (`author__name`) needs the index on the related table.
- Counts: an unfiltered list on PostgreSQL shows the planner's estimate above `exact_count_threshold`
  rows. A list with a search or a filter counts at most `exact_count_threshold` + 1 matching rows and
  above that shows "more than N rows" with previous/next links; the count stops early, but a search no
  index serves still scans until it has found that many rows or reached the end.
- Deep pages: OFFSET pagination reads every row before the page, so lists open pages up to row 10 000
  (page × rows per page) and answer 400 beyond that, asking to narrow the search or the filters. Recent
  actions and history pages, which have no search, open pages up to row 1 000 000 over their indexes.
- History: the history tables come with the indexes the pages use; Recent actions and the home page
  read a bounded number of changes per action, and a restore writes its rows in batches. Purge old
  history with `devadmin purge-history` to keep the tables small.

## Limitations

- The interface is in English only.
- Rows cannot be edited on the list page.
- Inlines cannot be nested, an inline row cannot hold a many-to-many field or a field of a type the
  form cannot edit, rows cannot be reordered, and an inline manages at most 500 rows (`max_num`). A
  row that was deleted or moved after the page was loaded refuses the whole save, even when the user
  did not touch it, because the page sends every row it showed.
- A child model whose admin class overrides `save_model` or `delete_model` without
  `transactional = True` cannot be an inline (unless the hook can never run there), and neither can a
  parent with such a `save_model` have inlines.
- `max_num` is checked against the rows the panel loaded for the POST, without a lock: two saves at
  the same moment can together take an inline past `max_num`.
- Revert and restore can only write what history stored: values of sensitive fields, the links of
  delete entries written before 0.3 and links beyond 500 per object and field do not come back, and a
  model whose class overrides `save_model` cannot be restored from the panel.
- The reverse side of a many-to-many relation is not shown in the target model's form, a many-to-many
  field with more than 500 links is read-only, and links changed by actions or by your own code are not
  recorded. A delete routine's soft delete is recorded without links.
- There is no CSV import.
- Tortoise ORM is the only adapter. The adapter interface is internal and may change.
- History tables and your models must share one database connection.
- A row whose primary key is exactly `.` or `..` cannot be opened: browsers normalise such URL
  segments away.
- A foreign key to a model whose own primary key is a one-to-one relation is shown as unsupported,
  because Tortoise 0.25 creates no column for it.
- `list_per_page` has no upper bound, but an action takes at most about 1000 selected rows at once (the
  form parser's field limit), and there is no "select all rows across pages".
- History shows the values of fields hidden from the form with `exclude` (see [History](#history)).
- The history pages do not show the client address, and there is no page for a single action.
- Lists open no page that starts beyond row 10 000, Recent actions and history pages none beyond row
  1 000 000; narrow a list's search or filters to reach later rows. There is no keyset ("load more")
  pagination.
- A list with a search or a filter shows an exact row count only up to `exact_count_threshold`.
- A restore page refuses an action with more than `max_cascade_rows` + 1000 changes.
- An object's history page finds the actions that touched the object through the change table and
  orders them by action; on very long histories that lookup reads every change of the object.
- On SQLite, Tortoise returns decimals without trailing zeros, so forms and history show `19.5` for a
  stored `19.50`, and history can show exponent form such as `1E+1` for `10.00`. On PostgreSQL,
  Tortoise passes the database's decimal through unchanged, with its stored scale.
- Time fields without a date are shown and typed in UTC; `timezone` applies to date-times only.
- Nothing deletes history except `purge-history`.

## Development

Install the development environment (Poetry creates `.venv` inside the project) and run the tests on
an in-memory SQLite database:

```bash
poetry install
.venv/bin/python -m pytest -q
```

To run them on PostgreSQL, point `DEVADMIN_TEST_DB_URL` at an empty database used only for tests. The
fixtures create and drop their tables in it, and tests marked `postgres`, which are skipped otherwise,
run as well:

```bash
DEVADMIN_TEST_DB_URL="postgres://<user>@localhost:5432/devadmin_test" .venv/bin/python -m pytest -q
```

`tests/app/server.py` is a demo host with seeded data. It creates a fresh SQLite file in the system
temporary directory at every start and removes it on exit:

```bash
.venv/bin/python -m uvicorn tests.app.server:app --reload
```

Open `http://127.0.0.1:8000/dev-admin/` and log in as `root@b.uz` with password `pw`. `user@b.uz` with
the same password has no access. An author's page edits that author's books inline ("Prolific Author"
has more than `max_num` of them), and a book's page lists its reviews read-only, since reviews are a
read-only model there.
