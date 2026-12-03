from dataclasses import dataclass, field


@dataclass(frozen=True)
class Pending:
    needs: dict[str, int]
    nullable: frozenset[str] = field(default_factory=frozenset)
    group: str = ""


@dataclass(frozen=True)
class InsertPlan:
    order: list[int]
    deferred: dict[int, list[str]]
    batches: list[list[int]] = field(default_factory=list)


def insert_order(rows: list[Pending]) -> InsertPlan | None:
    done: set[int] = set()
    order: list[int] = []
    deferred: dict[int, list[str]] = {}
    pending = list(range(len(rows)))
    while pending:
        chosen = next((index for index in pending if not _open(rows[index], index, done)), None)
        if chosen is None:
            for index in pending:
                names = _open(rows[index], index, done)
                if all(name in rows[index].nullable for name in names):
                    chosen = index
                    deferred[index] = names
                    break
        if chosen is None:
            return None
        order.append(chosen)
        done.add(chosen)
        pending.remove(chosen)
    return InsertPlan(order, deferred, _batches(rows, order, deferred))


def _open(row: Pending, index: int, done: set[int]) -> list[str]:
    return [name for name, target in row.needs.items() if target != index and target not in done]


def _batches(rows: list[Pending], order: list[int], deferred: dict[int, list[str]]) -> list[list[int]]:
    level: dict[int, int] = {}
    batches: dict[tuple[int, str], list[int]] = {}
    for index in order:
        row = rows[index]
        skipped = set(deferred.get(index, []))
        needed = [
            level[target] + (rows[target].group != row.group)
            for name, target in row.needs.items()
            if target != index and name not in skipped
        ]
        level[index] = max(needed, default=0)
        batches.setdefault((level[index], row.group), []).append(index)
    return [batches[key] for key in sorted(batches, key=lambda key: key[0])]
