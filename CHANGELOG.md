# Changelog

## Unreleased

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
  relative to what the page showed. History pages show what was added and removed.
- A delete records the links the database removes with each deleted object, on both sides of the
  relation. A restore puts them back where both ends exist and the user may edit them; a revert puts a
  many-to-many field back to its old set. Links that cannot be put back are listed, never blocking.
  One delete records at most 20 000 linked rows; objects beyond that are listed in the action's `meta`
  as `links_unrecorded`.
- The many-to-many autocomplete, the rows a form may link to and the link names on history pages apply
  the target's row scope and its `has_view_permission(request, obj)`.

Changed

- An overridden `save_model` never receives many-to-many links in `data`; the panel writes them after it
  returns. A save that changes only links does not call `save_model` at all, so side effects run there
  do not happen for it.
- An adapter must provide `link_fields`, `count_links`, `read_links`, `add_links` and `remove_links`.
  This concerns only adapters written outside this package.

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
