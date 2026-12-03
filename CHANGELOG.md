# Changelog

## 0.3.0

Upgrading from 0.2

- Many-to-many fields declared on a model are now editable in forms by anyone who may change the
  object. List them in `readonly_fields` or `exclude` to keep the 0.2 behaviour.
- An overridden `save_model` is called for a save that changes only links, with an empty `data`.
- Reload open browser tabs once after upgrading from 0.2. From 0.3 on the panel reloads a tab whose
  static files are stale by itself.
- Adapters written outside the package need the new methods `link_fields`, `count_links`, `read_links`,
  `add_links` and `remove_links`.
- Do not serve a database written by 0.3 with 0.2 again: nothing crashes, but 0.2 shows link changes as
  raw JSON, shows the change without fields that an inline save records for its object as an empty
  change, and cannot restore some 0.3 deletes.
- List pages that start beyond row 10 000 (page × rows per page) answer 400 asking to narrow the
  search or the filters; 0.2 allowed up to row 1 000 000, so deep list page URLs saved from 0.2 fail.
  Recent actions and history pages keep the 0.2 limit.
- A list with a search, a filter or a row scope from `get_queryset_filters` shows "more than N rows" with previous/next links once more than
  `exact_count_threshold` rows match, instead of an exact count and page numbers.
- A restore page refuses an action with more than `max_cascade_rows` + 1000 changes.
- An inline whose child foreign key has no declared index logs a warning at startup.
- Adapters written outside the package also need `count_up_to`, `restore_many`, `set_many_if`,
  `add_links_many` and `fk_reprs_many`; their history store needs `actions`, `change_count`, the
  `per_action` argument of `recent` and the `only` argument of `action`.

Added

- Many-to-many fields declared on a model are editable in the add and change forms: the linked rows are
  listed with checkboxes, and rows are added through the same autocomplete as a foreign key. Without
  JavaScript, the key of a row can be typed in. `fields`, `fieldsets`, `exclude` and `readonly_fields`
  apply to them. Links to rows the user may not see are shown by key and kept. A field with more than
  500 links is read-only.
- Link changes are written in the same transaction as the object and recorded in its history entry as
  the field's old and new sets, with the names of the linked rows. The exception is a model whose
  overridden `save_model` is not `transactional`: that method commits on its own first, and the links
  and the history entry follow in a second transaction. A form applies only what its user changed
  relative to what the page showed, and refuses the save with a field error when a link field it
  changes can no longer be edited. History pages show what was added and removed.
- A delete records the links the database removes with each deleted object, on both sides of the
  relation. A restore puts them back where both ends exist and the user may edit them; a revert puts a
  many-to-many field back to its old set. Links that cannot be put back are listed, never blocking.
  One delete records at most 20 000 linked rows; objects beyond that are listed in the action's `meta`
  as `links_unrecorded`.
- The many-to-many autocomplete, the rows a form may link to and the link names on history pages apply
  the target's row scope and its `has_view_permission(request, obj)`.
- Inlines: `ModelAdmin.inlines` lists `Inline` subclasses (exported from `devadmin`) whose rows are
  edited on the parent's add and change forms, in a table per inline with `extra` blank rows and an
  "Add another" button. Options: `model`, `fk_name`, `fields`, `exclude`, `readonly_fields`, `extra`,
  `max_num`, `can_delete`, `ordering`, `label`, all checked at startup. The child model's admin class
  decides what may be viewed, added, changed and deleted, row by row, and its row scope applies.
- An inline save writes the object, its links and every row in one transaction and records one action
  with a change per object; each row's change is on the child's own history, where updates can be
  reverted and deletes restored. A row is deleted only when that removes nothing else; otherwise the
  save is refused with a link to the row's delete page. The action's `meta` holds
  `"inline": {"model": ..., "pk": ...}`.

Changed

- Recent actions and the home page read at most one change per action more than they show (20 and 3
  lines), plus the change without fields of an inline save, and count the rest in the same query, so
  an action with tens of thousands of changes no longer makes them slow and memory-hungry. "and N more"
  still gives the true number, and Restore links stay exact. An object's history page reads the inline
  saves it lists the same way, in one query, and the revert page reads only the changes of its object.
  A history row that cannot be read marks an entry only on the pages that read that row.
- The restore page refuses, with a message, an action with more than `max_cascade_rows` + 1000 changes
  instead of reading all of them; no delete made through the panel records that many.
- A restore inserts the rows of models without their own `save()`, `pre_save` or `post_save` handler in
  batches, moves a key sequence once per model, writes links, puts back cleared references and reads
  rows, links and names for its history in batches: its queries grow with the models and fields
  involved, not with the rows. What it records is unchanged.
- A list with a search, a filter or a row scope counts at most `exact_count_threshold` + 1 rows and
  above that shows "more than N rows" with previous/next links, like the estimate of an unfiltered
  list. The count ignores the model's default ordering.
- Lists open pages up to row 10 000 and answer 400 beyond, asking to narrow the search or the filters;
  page links stop at the last page that can be opened. Recent actions and history pages open pages up
  to row 1 000 000, as in 0.2, and their "Older" link stops at the last one.
- An inline whose child foreign key has no declared index (`db_index`, `unique`, `Meta.indexes`,
  `Meta.unique_together`) logs a warning at startup (logger `devadmin`). The README has a new section,
  "Large tables", on the indexes large tables need, including for search fields.
- An overridden `save_model` never receives many-to-many links in `data`; the panel writes them after it
  returns. A save that changes only links calls it with an empty `data`, so a method that refuses the
  save refuses link edits too.
- A JSON value nested more than 100 levels deep is refused in forms, and history stores a marker with a
  digest instead of such a value; a row holding one can be edited and deleted.
- An inline that cannot give a new row every required field logs a warning at startup (logger
  `devadmin`), unless the field can be filled elsewhere.
- A JSON value holding NaN or Infinity is recorded in history as a marker with a digest, never written
  back as text by a revert or restore.
- A JSON value that changes only in type (`1` to `true`, `0` to `false`, `1.0` to `1`) is recorded in
  history as a change; 0.2 saved it without a history entry. The same keys in another order are not a
  change.
- Startup refuses a history store without `actions`, `change_count`, `recent(..., per_action)` and
  `action(..., only)`, naming each missing method.
- A history row whose JSON cannot be read is listed as "This entry could not be read." instead of
  breaking Recent actions, the home page and history pages (this also affected 0.2).
- Text with lone surrogates (stored by host code in JSON on SQLite) no longer breaks the pages that
  show it (this also affected 0.2).
- An option `label`, `label_plural`, `export` or `inlines` set to a class instead of a function is
  checked like a value, so `inlines = ItemInline` is refused with the usual error.
- A method named `inlines` stays a list column or an action.
- The source distribution includes `CHANGELOG.md` and the tests (with the demo host).
- An adapter must provide `link_fields`, `count_links`, `read_links`, `add_links` and `remove_links`.
  This concerns only adapters written outside this package.
- The room a form leaves for adding many-to-many links is shared with the inlines that may add rows.
- A child admin class that overrides `save_model` or `delete_model` without `transactional = True`
  cannot be an inline, and a parent admin class with `inlines` cannot override `save_model` without it;
  both stop the application with a `ConfigError`. Hooks an inline never calls are exempt (read-only
  models, `delete_model` with `can_delete = False`). An inline's `fields` must be on the child admin's
  own form.
- `history.action` collectors have `set_meta(name, value)`, merged into the action's `meta` when it is
  written; the panel's own meta names are refused.
- An inline save that does not change the object itself records a change of the object without
  fields, so the object's history page lists the save with lines for its rows. Such a change is never
  shown as a change and cannot be reverted.
- A restore from an inline save treats every row the save deleted as chosen by the user, and never
  puts back the save's updates as cleared references.

No migration is needed: the history tables are unchanged. Entries written by 0.1 and 0.2 have no link
data; they are shown as before, and a restore from them says that links were not recorded.

## 0.2.0

Added

- `ModelAdmin.label` and `label_plural` name a model in the panel.
- `AdminConfig.timezone`: date-times are shown and typed in that zone. Stored values and history stay
  in UTC.
- CSV export of a list, with its search, filters and ordering, across all pages. `ModelAdmin.export`
  turns it off for a model and `AdminConfig.max_export_rows` caps it. Every export is recorded under
  Recent actions.
- Revert a change from an object's history.
- Restore a deleted object from history, with the rows removed with it and the references that were
  cleared.
- The panel's delete records which objects were selected, so a restore can tell them from rows that
  were removed with them.

Changed

- A row without `__str__` is never named by a sensitive field.
- Models inside a group are sorted by their displayed singular name.
- An adapter must provide `query_keys`, `restore` and `set_if`. This concerns only adapters written
  outside this package.

No migration is needed: the history tables are unchanged.

## 0.1.0

First release.
