import inspect
import logging
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from devadmin.adapters.base import (
    FieldInfo,
    FieldType,
    Filter,
    M2MLinks,
    ModelInfo,
    Query,
    RelatedRow,
    RelatedRows,
)
from devadmin.core.binding import ActionSpec, BoundAdmin
from devadmin.core.links import MAX_LINKS
from devadmin.core.listing import BadRequest, build_query, parse_list_params, scoped_rows
from devadmin.core.options import ModelAdmin
from devadmin.history.diff import build_change
from devadmin.history.encoding import safe_text
from devadmin.web.deps import (
    Ctx,
    client_address,
    ctx_of,
    get_admin,
    get_object,
    parse_key,
    render,
    set_flash,
    short_repr,
    url,
)
from devadmin.web.links import DeletedLinks, LinkBudget, deleted_links
from devadmin.web.views_list import DELETE_SELECTED, ActionChoice, available_actions, list_response, permitted

logger = logging.getLogger("devadmin")

SHOWN_PER_MODEL = 100
MAX_SELECTED = 1000
MAX_KEY_LENGTH = 512
MAX_LIST_QUERY = 2000
MAX_LIST_FIELDS = 50
BLOCKING_CAP = 100
SOME_CHANGES_APPLIED = " Some changes may have been applied."
UNLINKED_NOTE = "reference will be set to empty"
PARTIAL_SUMMARY = "delete (failed part-way)"


@dataclass
class DeleteOutcome:
    deleted: int
    blocked: RelatedRows | None
    too_many: dict[str, int] | None
    refused: str | None = None
    message: str = ""
    links: list[M2MLinks] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.blocked is None and self.too_many is None and self.refused is None


class _Refused(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class _ActionFailed(Exception):
    pass


class _Models:
    def __init__(self, ctx: Ctx) -> None:
        self.ctx = ctx
        self._infos: dict[str, ModelInfo] | None = None
        self._fields: dict[str, list[FieldInfo]] = {}

    def info(self, key: str) -> ModelInfo:
        if self._infos is None:
            self._infos = {info.key: info for info in self.ctx.adapter.list_models()}
        return self._infos[key]

    def fields(self, key: str) -> list[FieldInfo]:
        if key not in self._fields:
            self._fields[key] = self.ctx.adapter.describe(self.info(key).model)
        return self._fields[key]

    def pk(self, key: str) -> FieldInfo:
        return next(field for field in self.fields(key) if field.pk)

    def admin(self, key: str) -> BoundAdmin | None:
        try:
            return self.ctx.site.get(key)
        except KeyError:
            return None

    def plural(self, key: str) -> str:
        admin = self.admin(key)
        return admin.label_plural if admin is not None else self.info(key).name

    def label(self, key: str) -> str:
        admin = self.admin(key)
        return admin.label_plural if admin is not None else key

    def with_links(self) -> set[str]:
        keys = set()
        for info in self.ctx.adapter.list_models():
            for described in self.fields(info.key):
                if described.type is FieldType.M2M and described.relation is not None:
                    keys.update((info.key, described.relation.target))
        return keys

    def differs(self, key: str, before: dict, after: dict) -> bool:
        sensitive = set(self.ctx.history.sensitive_for(key))
        change = build_change("update", self.info(key), "", "", before, after, self.fields(key), sensitive, {}, {})
        return change is not None

    async def fetch(self, key: str, pks: list[Any]) -> dict[Any, Any]:
        if not pks:
            return {}
        adapter = self.ctx.adapter
        query = Query(filters=[Filter(self.pk(key).name, "in", list(pks))], search=[], ordering=[], joins=[])
        rows = await adapter.query(self.info(key).model, query, 0, len(pks))
        return {adapter.pk_of(row): row for row in rows}


class _KnownReprs:
    def __init__(self, models: _Models, rows: list[tuple[str, dict, str]]) -> None:
        self.models = models
        self.rows = rows
        self._index: dict[tuple[str, str], dict[Any, str]] = {}

    def of(self, key: str, raw: dict) -> dict[str, str]:
        reprs = {}
        for field in self.models.fields(key):
            if field.type is not FieldType.FK or field.relation is None:
                continue
            value = raw.get(field.column)
            if value is None:
                continue
            text = self._lookup(field.relation.target, field.relation.target_pk).get(value)
            if text is not None:
                reprs[field.name] = text
        return reprs

    def _lookup(self, target: str, target_pk: str) -> dict[Any, str]:
        index = self._index.get((target, target_pk))
        if index is None:
            column = next((field.column for field in self.models.fields(target) if field.name == target_pk), None)
            index = {raw[column]: text for key, raw, text in self.rows if key == target and column in raw}
            self._index[(target, target_pk)] = index
        return index


@dataclass
class _Before:
    obj: Any
    pk: Any
    snapshot: dict
    repr: str
    fk_reprs: dict[str, str]


def _custom_delete(admin: BoundAdmin) -> bool:
    return type(admin.options).delete_model is not ModelAdmin.delete_model


def _plural_rows(count: int) -> str:
    return "1 related row" if count == 1 else f"{count} related rows"


def _subject(admin: BoundAdmin, befores: list[_Before]) -> str:
    if len(befores) == 1:
        return f'{admin.label} "{short_repr(befores[0].repr)}"'
    return f"{len(befores)} {admin.label_plural.lower()}"


def _deleted_message(admin: BoundAdmin, befores: list[_Before], related: int) -> str:
    verb = "was" if len(befores) == 1 else "were"
    tail = f", and {_plural_rows(related)}" if related else ""
    return f"{_subject(admin, befores)} {verb} deleted{tail}."


def _observed_message(admin: BoundAdmin, befores: list[_Before], gone: int, changed: int, related: int) -> str:
    total = len(befores)
    subject = _subject(admin, befores)
    if not gone and not changed:
        if related:
            pronoun = "it" if total == 1 else "them"
            touched = _related_rows_touched(related)
            return f"{subject}: the delete routine left {pronoun} in place, but {touched} changed or removed."
        return f"{subject}: the delete routine changed nothing."
    tail = f"; {_related_rows_touched(related)} changed or removed" if related else ""
    if gone == total:
        return f"{_deleted_message(admin, befores, 0)[:-1]}{tail}."
    if total == 1:
        head = f"{subject} was changed by its delete routine"
    else:
        counts = [(gone, "deleted"), (changed, "changed"), (total - gone - changed, "left unchanged")]
        clauses = [f"{count} {'was' if count == 1 else 'were'} {state}" for count, state in counts if count]
        listed = clauses[0] if len(clauses) == 1 else ", ".join(clauses[:-1]) + " and " + clauses[-1]
        head = f"Of the {total} selected {admin.label_plural.lower()}, {listed} by the delete routine"
    return f"{head}{tail}."


def _totals(rows: list[RelatedRow]) -> dict[str, int]:
    totals: dict[str, int] = {}
    for row in rows:
        totals[row.model_key] = totals.get(row.model_key, 0) + 1
    return totals


def _refusal(models: _Models, admin: BoundAdmin, related: RelatedRows, request: Request) -> DeleteOutcome | None:
    if not _custom_delete(admin) and related.blocking:
        return DeleteOutcome(0, related, None)
    if related.truncated:
        return DeleteOutcome(0, None, _totals(related.cascaded + related.nulled))
    for key in dict.fromkeys(row.model_key for row in related.cascaded):
        target = models.admin(key)
        if target is not None and not permitted(target, "delete", request):
            message = f"Deleting this would also delete {models.plural(key)}, which you are not allowed to delete."
            return DeleteOutcome(0, None, None, message)
    return None


@dataclass
class DeletePlan:
    related: RelatedRows
    refusal: DeleteOutcome | None
    links: list[M2MLinks]


async def plan_delete(ctx: Ctx, admin: BoundAdmin, objs: list[Any], request: Request) -> DeletePlan:
    return await _Deletion(ctx, admin, request).plan(objs)


def _related_rows_touched(count: int) -> str:
    return "1 related row was" if count == 1 else f"{count} related rows were"


def _already(gone: int, changed: int, related: int) -> str:
    def objects(count: int) -> str:
        return "1 object was" if count == 1 else f"{count} objects were"

    pieces = []
    if gone:
        pieces.append(f"{objects(gone)} already deleted")
    if changed:
        pieces.append(f"{objects(changed)} changed")
    if related:
        if not pieces:
            pieces.append(f"{objects(0)} deleted")
        pieces.append(f"{_related_rows_touched(related)} changed or removed")
    return f". {' and '.join(pieces)} before the error." if pieces else ""


class _Deletion:
    def __init__(self, ctx: Ctx, admin: BoundAdmin, request: Request) -> None:
        self.ctx = ctx
        self.admin = admin
        self.request = request
        self.models = _Models(ctx)
        self.adapter = ctx.adapter
        self.captured = DeletedLinks()
        self.budget: LinkBudget | None = None

    async def capture_links(self, befores: list["_Before"], rows: list[RelatedRow]) -> None:
        keys: dict[str, list[Any]] = {self.admin.info.key: [before.pk for before in befores]}
        for row in rows:
            keys.setdefault(row.model_key, []).append(row.pk)
        rows = {key: list(dict.fromkeys(pks)) for key, pks in keys.items()}
        self.captured = await deleted_links(self.ctx, rows, self.budget)

    async def record_delete(self, act: Any, info: ModelInfo, pk: Any, repr: str, raw: dict, fk_reprs: dict) -> None:
        await act.record_delete(
            info, pk, repr, raw, fk_reprs, links=self.captured.of(info.key, pk), linked_from=self.captured.to(info.key, pk)
        )

    async def plan(self, objs: list[Any], links_for_confirmation: bool = True) -> DeletePlan:
        related = await self.adapter.collect_related(objs, limit=self.ctx.config.max_cascade_rows)
        refusal = _refusal(self.models, self.admin, related, self.request)
        wanted = links_for_confirmation or refusal is not None
        links = await self.links(objs, related) if wanted and not related.truncated else []
        if refusal is not None:
            refusal.links = links
        return DeletePlan(related, refusal, links)

    async def links(self, objs: list[Any], related: RelatedRows) -> list[M2MLinks]:
        linked = self.models.with_links()
        wanted: dict[str, list[Any]] = {}
        for row in related.cascaded:
            if row.model_key in linked:
                wanted.setdefault(row.model_key, []).append(row.pk)
        cascaded = [obj for key, pks in wanted.items() for obj in (await self.models.fetch(key, pks)).values()]
        return await self.adapter.m2m_links([*objs, *cascaded])

    def check(self, objs: list[Any]) -> None:
        for obj in objs:
            if not permitted(self.admin, "delete", self.request, obj):
                raise HTTPException(403)

    async def befores(self, objs: list[Any]) -> list[_Before]:
        adapter, history = self.adapter, self.ctx.history
        return [
            _Before(obj, adapter.pk_of(obj), history.snapshot(obj), adapter.repr_of(obj), await adapter.fk_reprs(obj))
            for obj in objs
        ]

    def action(self, befores: list[_Before], summary: str = "") -> Any:
        ctx = self.ctx
        meta: dict[str, Any] = {
            "selected": {"model": self.admin.info.key, "pks": [safe_text(before.pk) for before in befores]}
        }
        if self.captured.unrecorded:
            meta["links_unrecorded"] = [[key, pk] for key, pk in self.captured.unrecorded]
        return ctx.history.action(
            actor=ctx.actor,
            summary=summary,
            kind="delete",
            source="panel",
            ip=client_address(self.request),
            meta=meta,
        )

    def known(self, befores: list[_Before], related: RelatedRows) -> _KnownReprs:
        rows = [(self.admin.info.key, before.snapshot, before.repr) for before in befores]
        rows += [(row.model_key, row.raw, row.repr) for row in related.cascaded + related.blocking]
        return _KnownReprs(self.models, rows)

    async def reload(self, objs: list[Any]) -> list[Any]:
        pks = [self.adapter.pk_of(obj) for obj in objs]
        rows = await scoped_rows(self.admin, self.adapter, pks, self.request)
        found = {self.adapter.pk_of(row): row for row in rows}
        fresh = [found[pk] for pk in pks if pk in found]
        if not fresh:
            raise HTTPException(404)
        return fresh

    async def default(self, objs: list[Any]) -> DeleteOutcome:
        objs = await self.reload(objs)
        self.check(objs)
        plan = await self.plan(objs, links_for_confirmation=False)
        if plan.refusal is not None:
            return plan.refusal
        related = plan.related
        if _custom_delete(self.admin):
            return await self.observed_call(objs, related, in_transaction=True)
        befores = await self.befores(objs)
        await self.capture_links(befores, related.cascaded)
        for before in befores:
            await self.remove(before.obj, len(befores))
        known = self.known(befores, related)
        async with self.action(befores) as act:
            for before in befores:
                await self.record_delete(act, self.admin.info, before.pk, before.repr, before.snapshot, before.fk_reprs)
            for row in related.cascaded:
                info = self.models.info(row.model_key)
                await self.record_delete(act, info, row.pk, row.repr, row.raw, known.of(row.model_key, row.raw))
            unlinked = await self.observe(act, related.nulled, known)
        message = _deleted_message(self.admin, befores, len(related.cascaded) + unlinked)
        return DeleteOutcome(len(befores), None, None, message=message)

    async def remove(self, obj: Any, count: int) -> None:
        adapter = self.adapter
        try:
            await adapter.delete(obj)
        except adapter.write_errors as exc:
            message = adapter.rejection_message(exc)
            logger.warning("the database refused to delete %s: %s", self.admin.info.key, message)
            target = "this object" if count == 1 else "the selected objects"
            raise _Refused(f"The database refused to delete {target}: {message}") from None

    async def observe(self, act: Any, rows: list[RelatedRow], known: _KnownReprs) -> int:
        grouped: dict[str, list[RelatedRow]] = {}
        for row in rows:
            grouped.setdefault(row.model_key, []).append(row)
        recorded = 0
        for key, group in grouped.items():
            current = await self.models.fetch(key, [row.pk for row in group])
            for row in group:
                now = current.get(row.pk)
                if now is None:
                    await self.record_delete(act, self.models.info(key), row.pk, row.repr, row.raw, known.of(key, row.raw))
                    recorded += 1
                elif self.models.differs(key, row.raw, self.adapter.to_dict(now)):
                    await act.record_update(now, before=row.raw, fk_reprs_before=known.of(key, row.raw))
                    recorded += 1
        return recorded

    async def through_service(self, objs: list[Any]) -> DeleteOutcome:
        self.check(objs)
        plan = await self.plan(objs, links_for_confirmation=False)
        if plan.refusal is not None:
            return plan.refusal
        return await self.observed_call(objs, plan.related, in_transaction=False)

    async def observed_call(self, objs: list[Any], related: RelatedRows, in_transaction: bool) -> DeleteOutcome:
        befores = await self.befores(objs)
        await self.capture_links(befores, related.cascaded + related.nulled + related.blocking)
        for before in befores:
            try:
                await self.admin.options.delete_model(self.request, before.obj)
            except HTTPException:
                if not in_transaction:
                    await self.record_partial(befores, related)
                raise
            except Exception as exc:
                logger.error("delete_model of %s raised", self.admin.info.key, exc_info=exc)
                failure = f"Deleting failed: {self.adapter.rejection_message(exc)}"
                if in_transaction:
                    raise _Refused(failure) from None
                return DeleteOutcome(0, None, None, failure + await self.record_partial(befores, related))
        if in_transaction:
            return await self.record_observed(befores, related)
        try:
            return await self.record_observed(befores, related)
        except Exception:
            logger.exception("the history entry for a deleted %s could not be written", self.admin.info.key)
            subject = _subject(self.admin, befores)
            message = f"{subject}: the delete routine ran, but its history entry could not be written."
            return DeleteOutcome(len(befores), None, None, message=message)

    async def record_partial(self, befores: list[_Before], related: RelatedRows) -> str:
        try:
            gone, changed, related_count = await self.observe_objects(befores, related, PARTIAL_SUMMARY)
        except Exception:
            logger.exception("the history entry for a partly deleted %s could not be written", self.admin.info.key)
            return ". Changes made before the error could not be recorded in the history."
        return _already(gone, changed, related_count)

    async def record_observed(self, befores: list[_Before], related: RelatedRows) -> DeleteOutcome:
        gone, changed, related_count = await self.observe_objects(befores, related, "")
        message = _observed_message(self.admin, befores, gone, changed, related_count)
        return DeleteOutcome(gone + changed, None, None, message=message)

    async def observe_objects(
        self, befores: list[_Before], related: RelatedRows, summary: str
    ) -> tuple[int, int, int]:
        key = self.admin.info.key
        known = self.known(befores, related)
        current = await self.models.fetch(key, [before.pk for before in befores])
        changed = 0
        gone = 0
        async with self.action(befores, summary) as act:
            for before in befores:
                now = current.get(before.pk)
                if now is None:
                    await self.record_delete(act, self.admin.info, before.pk, before.repr, before.snapshot, before.fk_reprs)
                    gone += 1
                elif self.models.differs(key, before.snapshot, self.adapter.to_dict(now)):
                    await act.record_update(now, before=before.snapshot)
                    changed += 1
            selected = {before.pk for before in befores}
            blocking = [row for row in related.blocking if row.model_key != key or row.pk not in selected]
            related_count = await self.observe(act, related.cascaded + related.nulled + blocking, known)
        return gone, changed, related_count


class Entangled(Exception):
    pass


class DeleteRefused(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


async def delete_alone(
    ctx: Ctx, admin: BoundAdmin, obj: Any, request: Request, budget: LinkBudget | None = None
) -> str:
    deletion = _Deletion(ctx, admin, request)
    deletion.budget = budget
    related = await ctx.adapter.collect_related([obj], limit=ctx.config.max_cascade_rows)
    if related.cascaded or related.nulled or related.blocking or related.truncated:
        raise Entangled()
    try:
        if _custom_delete(admin):
            key, pk, snapshot = admin.info.key, ctx.adapter.pk_of(obj), ctx.history.snapshot(obj)
            await deletion.observed_call([obj], related, in_transaction=True)
            now = (await deletion.models.fetch(key, [pk])).get(pk)
            if now is None:
                return "deleted"
            return "changed" if deletion.models.differs(key, snapshot, ctx.adapter.to_dict(now)) else "unchanged"
        befores = await deletion.befores([obj])
        await deletion.capture_links(befores, [])
        await deletion.remove(obj, 1)
        async with deletion.action(befores) as act:
            before = befores[0]
            await deletion.record_delete(act, admin.info, before.pk, before.repr, before.snapshot, before.fk_reprs)
    except _Refused as refused:
        raise DeleteRefused(refused.message) from None
    return "deleted"


async def delete_objects(ctx: Ctx, admin: BoundAdmin, objs: list[Any], request: Request) -> DeleteOutcome:
    deletion = _Deletion(ctx, admin, request)
    try:
        if _custom_delete(admin) and not admin.options.transactional:
            return await deletion.through_service(objs)
        async with ctx.adapter.atomic():
            return await deletion.default(objs)
    except _Refused as refused:
        return DeleteOutcome(0, None, None, refused.message)


@dataclass(frozen=True)
class RowView:
    text: str
    link: str | None
    note: str


@dataclass(frozen=True)
class GroupView:
    label: str
    total: int
    rows: list[RowView]
    more: int


def _row_link(request: Request, models: _Models, key: str, pk: Any) -> str | None:
    target = models.admin(key)
    if target is None or not target.options.has_view_permission(request):
        return None
    return url(request, "m", key, pk, "")


def _groups(request: Request, models: _Models, rows: list[RelatedRow], nulled: bool = False) -> list[GroupView]:
    grouped: dict[str, list[RelatedRow]] = {}
    for row in rows:
        grouped.setdefault(row.model_key, []).append(row)
    views = []
    for key, members in grouped.items():
        shown = [
            RowView(
                short_repr(row.repr),
                _row_link(request, models, key, row.pk),
                UNLINKED_NOTE if nulled else "",
            )
            for row in members[:SHOWN_PER_MODEL]
        ]
        views.append(GroupView(models.plural(key), len(members), shown, len(members) - len(shown)))
    return views


def _link_lines(models: _Models, links: list[M2MLinks]) -> list[str]:
    return [
        f"{link.count} link{'' if link.count == 1 else 's'} between {models.label(link.model_key)}"
        f" and {models.label(link.other_model_key)} will be removed"
        for link in links
    ]


def _selection_group(request: Request, ctx: Ctx, admin: BoundAdmin, key: str, objs: list[Any]) -> GroupView:
    adapter = ctx.adapter
    rows = [
        RowView(short_repr(adapter.repr_of(obj)), url(request, "m", key, adapter.pk_of(obj), ""), "")
        for obj in objs[:SHOWN_PER_MODEL]
    ]
    return GroupView(admin.label_plural, len(objs), rows, len(objs) - len(rows))


@dataclass
class _Target:
    request: Request
    admin: BoundAdmin
    key: str
    objs: list[Any]
    selection: bool
    list_params: dict[str, str]

    @property
    def ctx(self) -> Ctx:
        return ctx_of(self.request)

    def list_url(self) -> str:
        return url(self.request, "m", self.key, "", **self.list_params)

    def subject(self) -> str:
        admin = self.admin
        if not self.selection:
            return f'the {admin.label.lower()} "{short_repr(self.ctx.adapter.repr_of(self.objs[0]))}"'
        if len(self.objs) == 1:
            return f"the selected {admin.label.lower()}"
        return f"the {len(self.objs)} selected {admin.label_plural.lower()}"

    def hidden(self, action: str) -> list[tuple[str, str]]:
        adapter = self.ctx.adapter
        fields = [("action", action)]
        fields += [("selected", str(adapter.pk_of(obj))) for obj in self.objs]
        fields += [("confirmed", "1"), ("list_query", urlencode(self.list_params))]
        return fields

    def delete_page(
        self, related: RelatedRows | None, outcome: DeleteOutcome | None, status_code: int, links: list[M2MLinks]
    ) -> Response:
        request, admin, ctx = self.request, self.admin, self.ctx
        models = _Models(ctx)
        if outcome is None:
            state = "confirm"
        elif outcome.blocked is not None:
            state = "blocked"
        elif outcome.too_many is not None:
            state = "too_many"
        else:
            state = "refused"
        blocking = outcome.blocked.blocking if outcome is not None and outcome.blocked is not None else []
        if related is not None and state == "confirm":
            blocking = related.blocking
        if self.selection:
            action = url(request, "m", self.key, "action")
            hidden = self.hidden(DELETE_SELECTED)
            cancel = self.list_url()
            obj_link = None
        else:
            pk = ctx.adapter.pk_of(self.objs[0])
            action = url(request, "m", self.key, pk, "delete")
            hidden = []
            cancel = url(request, "m", self.key, pk, "")
            obj_link = cancel
        subject = self.subject()
        totals = [(models.plural(key), count) for key, count in (outcome.too_many or {}).items()] if outcome else []
        count = len(self.objs)
        heading = f"Delete {admin.label.lower()}" if count == 1 else f"Delete {count} {admin.label_plural.lower()}"
        return render(
            request,
            "delete.html",
            status_code,
            admin=admin,
            key=self.key,
            state=state,
            heading=heading,
            subject=subject,
            subject_start=subject[:1].upper() + subject[1:],
            plural_subject=count > 1,
            object_link=obj_link,
            object_repr=short_repr(ctx.adapter.repr_of(self.objs[0])),
            selection=_selection_group(request, ctx, admin, self.key, self.objs) if self.selection else None,
            cascaded=_groups(request, models, related.cascaded) if related is not None and state == "confirm" else [],
            nulled=_groups(request, models, related.nulled, nulled=True)
            if related is not None and state == "confirm"
            else [],
            blocking=_groups(request, models, blocking),
            blocking_total=len(blocking),
            blocking_at_least=len(blocking) >= BLOCKING_CAP,
            custom_delete=_custom_delete(admin),
            links=_link_lines(models, links),
            link_limit=MAX_LINKS,
            totals=totals,
            limit=ctx.config.max_cascade_rows,
            refusal=outcome.refused if outcome is not None else "",
            action=action,
            hidden=hidden,
            cancel=cancel,
        )

    def action_confirm_page(self, choice: ActionChoice) -> Response:
        request = self.request
        return render(
            request,
            "action_confirm.html",
            admin=self.admin,
            key=self.key,
            description=choice.description,
            subject=self.subject(),
            selection=_selection_group(request, self.ctx, self.admin, self.key, self.objs),
            action=url(request, "m", self.key, "action"),
            hidden=self.hidden(choice.name),
            cancel=self.list_url(),
        )

    def redirect(self, message: str) -> Response:
        response = RedirectResponse(self.list_url(), status_code=303)
        set_flash(response, self.request, message)
        return response


async def delete_page(request: Request, key: str, raw_pk: str) -> Response:
    ctx = ctx_of(request)
    admin = get_admin(request, key)
    obj = await get_object(request, admin, raw_pk)
    if not permitted(admin, "delete", request, obj):
        raise HTTPException(404 if request.method == "GET" else 403)
    target = _Target(request, admin, key, [obj], selection=False, list_params={})
    if request.method == "GET":
        plan = await plan_delete(ctx, admin, [obj], request)
        return target.delete_page(plan.related, plan.refusal, 200, plan.links)
    outcome = await delete_objects(ctx, admin, [obj], request)
    if outcome.ok:
        return target.redirect(outcome.message)
    return target.delete_page(None, outcome, 400, outcome.links)


def _list_params(admin: BoundAdmin, value: Any, request: Request) -> dict[str, str]:
    if not isinstance(value, str) or not value or len(value) > MAX_LIST_QUERY:
        return {}
    try:
        pairs = parse_qsl(value, max_num_fields=MAX_LIST_FIELDS)
    except ValueError:
        return {}
    params: dict[str, str] = {}
    for name, item in pairs:
        if name in params:
            return {}
        params[name] = item
    try:
        build_query(admin, parse_list_params(admin, params), request)
    except BadRequest:
        return {}
    return params


async def _selected(ctx: Ctx, admin: BoundAdmin, pks: list[Any], request: Request) -> list[Any]:
    rows = await scoped_rows(admin, ctx.adapter, pks, request)
    order = {pk: index for index, pk in enumerate(pks)}
    return sorted(rows, key=lambda row: order.get(ctx.adapter.pk_of(row), len(order)))


def _selected_keys(request: Request, admin: BoundAdmin, values: list[Any]) -> list[Any] | str:
    if not values:
        return "Select at least one row."
    if len(values) > MAX_SELECTED:
        return f"Select at most {MAX_SELECTED} rows."
    pks = []
    for value in values:
        if not isinstance(value, str) or len(value) > MAX_KEY_LENGTH:
            return "A selected row key is not valid."
        try:
            pks.append(parse_key(request, admin, value))
        except ValueError:
            return "A selected row key is not valid."
    return list(dict.fromkeys(pks))


async def action_page(request: Request, key: str) -> Response:
    ctx = ctx_of(request)
    admin = get_admin(request, key)
    form = ctx.form
    list_params = _list_params(admin, form.get("list_query"), request)
    choices = available_actions(request, admin)
    name = form.get("action")
    if not isinstance(name, str) or name not in choices:
        return await list_response(request, admin, key, list_params, 400, "Choose one of the listed actions.")
    choice = choices[name]
    pks = _selected_keys(request, admin, form.getlist("selected"))
    if isinstance(pks, str):
        return await list_response(request, admin, key, list_params, 400, pks)
    objs = await _selected(ctx, admin, pks, request)
    target = _Target(request, admin, key, objs, selection=True, list_params=list_params)
    if not objs:
        return target.redirect("None of the selected rows exist any more.")
    for obj in objs:
        if not permitted(admin, choice.permission, request, obj):
            raise HTTPException(403)
    confirmed = form.get("confirmed") == "1"
    if choice.spec is None:
        if not confirmed:
            plan = await plan_delete(ctx, admin, objs, request)
            return target.delete_page(plan.related, plan.refusal, 200, plan.links)
        outcome = await delete_objects(ctx, admin, objs, request)
        if outcome.ok:
            return target.redirect(outcome.message)
        return target.delete_page(None, outcome, 400, outcome.links)
    if choice.confirm and not confirmed:
        return target.action_confirm_page(choice)
    return await _run_action(target, choice.spec)


async def _call(spec: ActionSpec, request: Request, objs: list[Any]) -> Any:
    try:
        result = spec.handler(request, list(objs))
        if inspect.isawaitable(result):
            result = await result
    except HTTPException:
        raise
    except Exception as exc:
        raise _ActionFailed() from exc
    return result


async def _record_action(target: _Target, spec: ActionSpec, befores: list[_Before]) -> int:
    ctx, admin, key = target.ctx, target.admin, target.admin.info.key
    models = _Models(ctx)
    current = await models.fetch(key, [before.pk for before in befores])
    changed = 0
    async with ctx.history.action(
        actor=ctx.actor, summary=spec.description, kind="action", source="panel", ip=client_address(target.request)
    ) as act:
        for before in befores:
            now = current.get(before.pk)
            if now is None:
                await act.record_delete(admin.info, before.pk, before.repr, before.snapshot)
                changed += 1
            elif models.differs(key, before.snapshot, ctx.adapter.to_dict(now)):
                await act.record_update(now, before=before.snapshot)
                changed += 1
    return changed


def _changed_message(description: str, changed: int) -> str:
    if changed == 0:
        return f"{description}: nothing changed."
    return f"{description}: {'1 row' if changed == 1 else f'{changed} rows'} changed."


async def _run_action(target: _Target, spec: ActionSpec) -> Response:
    ctx = target.ctx
    adapter = ctx.adapter
    befores = [
        _Before(obj, adapter.pk_of(obj), ctx.history.snapshot(obj), adapter.repr_of(obj), {}) for obj in target.objs
    ]
    try:
        if spec.transactional:
            async with adapter.atomic():
                result = await _call(spec, target.request, target.objs)
                message = _changed_message(spec.description, await _record_action(target, spec, befores))
        else:
            result = await _call(spec, target.request, target.objs)
            try:
                message = _changed_message(spec.description, await _record_action(target, spec, befores))
            except Exception:
                logger.exception("the history entry for action %s of %s could not be written", spec.name, target.key)
                message = f"{spec.description}: done, but its history entry could not be written."
    except _ActionFailed as failed:
        cause = failed.__cause__
        logger.error("action %s of %s raised", spec.name, target.key, exc_info=cause)
        message = f'Action "{spec.description}" failed: {adapter.rejection_message(cause)}'
        if not spec.transactional:
            message += SOME_CHANGES_APPLIED
        return await list_response(target.request, target.admin, target.key, target.list_params, 200, message)
    if isinstance(result, Response):
        return result
    return target.redirect(message)
