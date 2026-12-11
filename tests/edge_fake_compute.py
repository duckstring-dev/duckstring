"""A fake Edge compute for the offline tests (``--compute edge_fake_compute:FakeCompute``): it records every state
the Catchment syncs, and can be told to refuse."""

SYNCS: list[dict] = []
REFUSE: list[str] = []


class FakeCompute:
    def __init__(self, edge: dict):
        self.edge = edge

    def sync(self, state: dict) -> None:
        if REFUSE:
            raise RuntimeError(REFUSE[0])
        SYNCS.append({"token": self.edge["token"], **state})
