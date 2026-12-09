from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass


@dataclass
class IndexRun:
    status: str = "running"


RunKey = tuple[str, str, int]
_active: dict[RunKey, IndexRun] = {}
_finished: OrderedDict[RunKey, IndexRun] = OrderedDict()
_FINISHED_LIMIT = 1024


def begin(key: RunKey) -> IndexRun:
    _finished.pop(key, None)
    run = IndexRun()
    _active[key] = run
    return run


def get(key: RunKey) -> IndexRun | None:
    return _active.get(key) or _finished.get(key)


@contextmanager
def track(key: RunKey, run: IndexRun) -> Iterator[IndexRun]:
    try:
        yield run
    finally:
        if run.status == "running":
            run.status = "failed"
        if _active.get(key) is run:
            del _active[key]
            _finished[key] = run
            if len(_finished) > _FINISHED_LIMIT:
                _finished.popitem(last=False)
