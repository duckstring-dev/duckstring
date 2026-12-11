"""Sleep readiness (plans/sleep-readiness.md): whether a Catchment could stop now, why not, and when it next acts."""

from __future__ import annotations

import io
import zipfile
from datetime import datetime, timedelta, timezone

_TOML = '[pond]\nname = "sales"\nversion = "1.0.0"\n'
_PY = "from duckstring import ripple\n\n@ripple\ndef revenue(pond):\n    pass\n"


def _deploy(client) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("pond.toml", _TOML)
        zf.writestr("src/pond.py", _PY)
    r = client.post("/api/deploy", files={"pond": ("pond.zip", buf.getvalue(), "application/zip")},
                    data={"name": "sales", "version": "1.0.0", "type": "pond"})
    assert r.status_code == 200, r.text


def _sleep(client) -> dict:
    r = client.get("/api/catchment/sleep")
    assert r.status_code == 200, r.text
    return r.json()


def _ran(driver, at: datetime) -> None:
    with driver.lock:
        ps = driver.state.pond_states["sales@1"]
        ps.start_f = ps.end_f = ps.changed_f = at


def test_an_idle_catchment_can_sleep_until_nothing(catchment_client):
    out = _sleep(catchment_client)
    assert out["can_sleep"] is True and out["busy"] == [] and out["wake_at"] is None
    _deploy(catchment_client)
    assert _sleep(catchment_client)["can_sleep"] is True


def test_a_scheduled_refresh_is_when_it_wakes(catchment_client):
    _deploy(catchment_client)
    start = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(microsecond=0)
    r = catchment_client.post("/api/ponds/sales/refreshes", json={"every_seconds": 86400, "start": start.isoformat()})
    assert r.status_code == 200, r.text
    out = _sleep(catchment_client)
    assert out["can_sleep"] is True
    assert datetime.fromisoformat(out["wake_at"]) == start
    assert out["wakes"][0]["reason"] == "refresh" and out["wakes"][0]["pond"] == "sales@1"


def test_a_continuous_refresh_never_sleeps(catchment_client):
    _deploy(catchment_client)
    _ran(catchment_client.app.state.driver, datetime.now(timezone.utc))
    assert catchment_client.post("/api/ponds/sales/refreshes", json={"continuous": True}).status_code == 200
    out = _sleep(catchment_client)
    assert out["can_sleep"] is False and "continuous" in {b["reason"] for b in out["busy"]}


def test_a_run_in_flight_keeps_it_up(catchment_client):
    _deploy(catchment_client)
    driver = catchment_client.app.state.driver
    now = datetime.now(timezone.utc)
    with driver.lock:
        ps = driver.state.pond_states["sales@1"]
        ps.end_f, ps.start_f = now - timedelta(minutes=1), now
    out = _sleep(catchment_client)
    assert out["can_sleep"] is False
    assert {"reason": "run", "detail": "Runs are in flight", "ponds": ["sales@1"]} in out["busy"]


def test_freshness_alerts_and_their_deliveries(catchment_client):
    _deploy(catchment_client)
    driver = catchment_client.app.state.driver
    ran = datetime.now(timezone.utc) - timedelta(minutes=10)
    _ran(driver, ran)
    r = catchment_client.post("/api/alerts", json={"name": "ops", "destination": "${env:DUCKSTRING_TEST_NO_HOOK}",
                                                    "scope": "sales", "events": "freshness", "stale_ms": 3_600_000})
    assert r.status_code == 200, r.text
    out = _sleep(catchment_client)
    assert out["can_sleep"] is True
    assert datetime.fromisoformat(out["wake_at"]) == ran + timedelta(hours=1)
    assert out["wakes"][0]["reason"] == "freshness_alert"
    with driver.lock:  # an alert waiting to go out
        driver._emit_alert("freshness", scope_pond="sales", scope_major=1, severity="warning", title="t",
                           message="m", f=ran.isoformat())
    out = _sleep(catchment_client)
    assert out["can_sleep"] is False and out["busy"][0]["reason"] == "alerts"


def test_the_route_needs_read_access(tmp_path):
    from fastapi.testclient import TestClient

    from duckstring.catchment.app import create_app

    with TestClient(create_app(tmp_path, api_key="k")) as client:
        assert client.get("/api/catchment/sleep").status_code == 401
        assert client.get("/api/catchment/sleep", headers={"Authorization": "Bearer k"}).status_code == 200


def test_an_app_instance_saving_its_state_keeps_it_up(catchment_client):
    """An instance stopping is still writing its state to the data root (lean-catchment part 4)."""
    from duckstring.catchment.sleep import readiness

    driver = catchment_client.app.state.driver

    class _Supervisor:
        saving_now = True

        def saving(self, key):
            return self.saving_now

        def activity(self, key, idle):
            return None

    sup = _Supervisor()
    driver.meta["dash@1"] = {"is_app": True, "app": {}}
    try:
        out = readiness(driver, sup)
        assert not out["can_sleep"] and out["busy"][0]["detail"].startswith("an App instance is stopping")
        sup.saving_now = False
        assert readiness(driver, sup)["can_sleep"]
    finally:
        driver.meta.pop("dash@1")
