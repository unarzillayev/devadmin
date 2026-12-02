# Changelog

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
