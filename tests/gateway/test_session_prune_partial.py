"""``session.prune`` retires in-memory state for the batches that committed before a failure.

``prune_sessions`` commits in batches; when batch N fails, batches 1..N-1 are already deleted in
the store, so the gateway must still drop their routes, live sessions and cached agents.
"""
import asyncio
from types import SimpleNamespace

import pytest

from gateway import session_mutations, session_prune
from hermes_state_prune_batches import SessionPruneBatchError


class _Db:
    def __init__(self, fail):
        self.fail = fail

    def prune_sessions(self, *, deleted_ids, **_filters):
        deleted_ids.extend(["gone-1", "gone-2"])  # committed batches announce as they go
        if self.fail:
            raise SessionPruneBatchError(2, 5, RuntimeError("disk full"))
        return 2


@pytest.mark.parametrize("fail", [False, True])
def test_committed_batches_are_retired_even_when_a_later_batch_fails(monkeypatch, fail):
    retired = []
    async def retire(authority, ids):
        retired.append(list(ids))
    monkeypatch.setattr(session_mutations, "retire_live_sessions_off_loop", retire)
    authority = SimpleNamespace(db=_Db(fail))

    if fail:
        with pytest.raises(SessionPruneBatchError, match="deleting 2 of 5"):
            asyncio.run(session_prune._apply(authority, {"source": "x"}, None))
    else:
        assert asyncio.run(session_prune._apply(authority, {"source": "x"}, None)) == {"deleted": 2}

    assert retired == [["gone-1", "gone-2"]]
