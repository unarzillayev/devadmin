from dataclasses import dataclass, field


@dataclass(frozen=True)
class Pending:
    needs: dict[str, int]
    nullable: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class InsertPlan:
    order: list[int]
    deferred: dict[int, list[str]]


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
    return InsertPlan(order, deferred)


def _open(row: Pending, index: int, done: set[int]) -> list[str]:
    return [name for name, target in row.needs.items() if target != index and target not in done]
