"""Spot capacity on the VM backends (lean-catchment part 6), against the launchers' fakes: the request each
cloud is sent, and how each tells a preempted machine from a Duck that died. The Driver's side (running the
Runs again without spending a retry) is tests/test_preemption.py. Not run against a real cloud."""

from __future__ import annotations

import pytest

from duckstring.catchment.launcher import DispatchingLauncher, SubprocessLauncher
from duckstring.catchment.pool_launcher import Ec2PoolMachine, PoolLauncher, VmPoolMachine
from duckstring.catchment.vm_boot import spot_requested
from tests.test_azurevm_launcher import _created
from tests.test_azurevm_launcher import _launcher as _azure
from tests.test_ec2_launcher import FakeEc2
from tests.test_ec2_launcher import _launcher as _ec2
from tests.test_gcp_launchers import _gce, _Resp, _Session

pytestmark = pytest.mark.timeout(10)


def test_spot_is_asked_for_by_the_deploy_config_over_the_default():
    assert spot_requested({"spot": "true"}, None)
    assert not spot_requested({"spot": "false"}, "true")
    assert spot_requested({}, "1") and spot_requested({"spot": ""}, "yes")
    assert not spot_requested(None, None) and not spot_requested({}, "")


# ─── EC2 ─────────────────────────────────────────────────────────────────────────


class _SpotEc2(FakeEc2):
    def __init__(self):
        super().__init__()
        self.reason = {}

    def describe_instances(self, InstanceIds):
        out = super().describe_instances(InstanceIds)
        for inst in out["Reservations"][0]["Instances"]:
            if inst["InstanceId"] in self.reason:
                inst["StateReason"] = {"Code": self.reason[inst["InstanceId"]]}
        return out


def test_an_ec2_spot_duck_is_a_one_time_spot_request(tmp_path):
    client = _SpotEc2()
    la = _ec2(tmp_path, client)
    la.ensure("sales@1", "1.0.0", "p", duck={"pool": {"deploy_config": {"spot": "true"}}})
    la.ensure("reports@1", "1.0.0", "p", duck={"pool": {}})
    (_, spot), (_, plain) = client.launched
    assert spot["InstanceMarketOptions"] == {"MarketType": "spot", "SpotOptions": {
        "SpotInstanceType": "one-time", "InstanceInterruptionBehavior": "terminate"}}
    assert "InstanceMarketOptions" not in plain
    assert la.spot_for({"pool": {"deploy_config": {"spot": "true"}}}) and not la.spot_for({"pool": {}})


def test_an_ec2_spot_interruption_reads_as_preempted(tmp_path):
    client = _SpotEc2()
    la = _ec2(tmp_path, client)
    la.ensure("sales@1", "1.0.0", "p", duck={"pool": {"deploy_config": {"spot": "true"}}})
    assert not la.preempted("sales@1")
    client.state["i-1"] = "terminated"
    client.reason["i-1"] = "Client.InstanceInitiatedShutdown"  # the Duck exited: not a preemption
    assert not la.preempted("sales@1")
    client.reason["i-1"] = "Server.SpotInstanceTermination"
    assert la.preempted("sales@1")
    assert not la.preempted("nobody@1")


def test_an_ec2_spot_pool_machine(tmp_path):
    client = _SpotEc2()
    la = _ec2(tmp_path, client)
    m = Ec2PoolMachine("heavy", {"deploy_config": {"spot": "true"}}, la)
    m.start()
    [(_, kw)] = client.launched
    assert kw["InstanceMarketOptions"]["MarketType"] == "spot"
    pl = PoolLauncher("heavy", m, None)
    assert pl.spot and not pl.preempted("sales@1")
    client.reason["i-1"] = "Server.SpotInstanceTermination"
    assert pl.preempted("sales@1")


# ─── Compute Engine ──────────────────────────────────────────────────────────────


class _OpsSession(_Session):
    def __init__(self):
        super().__init__()
        self.preempted: list[str] = []

    def request(self, method, url, timeout=None, params=None, json=None):
        if url.endswith("/operations") and method == "GET":
            self.calls.append((method, url, params, json))
            assert params["filter"] == 'operationType="compute.instances.preempted"'
            return _Resp(200, {"items": [
                {"operationType": "compute.instances.preempted",
                 "targetLink": f"https://compute.googleapis.com/compute/v1/projects/proj/zones/z/instances/{n}"}
                for n in self.preempted]})
        return super().request(method, url, timeout=timeout, params=params, json=json)


def test_a_compute_engine_spot_duck_stops_when_taken_back():
    s = _OpsSession()
    la = _gce(s)
    la.ensure("sales@1", "1.0.0", "p", duck={"deploy_config": {"spot": "true"}})
    la.ensure("reports@1", "1.0.0", "p", duck={})
    spot, plain = [c[3] for c in s.calls if c[0] == "POST" and c[1].endswith("/instances")]
    assert spot["scheduling"] == {"provisioningModel": "SPOT", "instanceTerminationAction": "STOP",
                                  "automaticRestart": False, "onHostMaintenance": "TERMINATE"}
    assert "scheduling" not in plain
    assert not la.preempted("sales@1")
    s.preempted.append(la._vms["reports@1"][2] + "0")  # a name sharing the prefix is another VM
    assert not la.preempted("reports@1")
    s.preempted.append(la._vms["sales@1"][2])
    assert la.preempted("sales@1")


def test_a_compute_engine_spot_pool_machine():
    s = _OpsSession()
    la = _gce(s)
    m = VmPoolMachine("heavy", {"deploy_config": {"spot": "true"}}, la)
    m.start()
    [body] = [c[3] for c in s.calls if c[0] == "POST" and c[1].endswith("/instances")]
    assert body["scheduling"]["provisioningModel"] == "SPOT"
    assert not m.preempted()
    s.preempted.append(m._vm[-1])
    assert m.preempted()


# ─── Azure VMs ───────────────────────────────────────────────────────────────────


def test_an_azure_spot_duck_is_deallocated_when_evicted():
    la, vms = _azure()
    la.ensure("sales@1", "1.0.0", "p", duck={"deploy_config": {"spot": "true"}})
    la.ensure("reports@1", "1.0.0", "p", duck={})
    (_, _, spot_name, spot), (_, _, plain_name, plain) = _created(vms)
    assert spot["properties"]["priority"] == "Spot" and spot["properties"]["evictionPolicy"] == "Deallocate"
    assert spot["properties"]["billingProfile"] == {"maxPrice": -1}
    assert "priority" not in plain["properties"]
    vms.state[spot_name] = "PowerState/stopped"  # the Duck exited and powered off: not an eviction
    assert not la.preempted("sales@1")
    vms.state[spot_name] = "PowerState/deallocated"
    assert la.preempted("sales@1")
    vms.state[plain_name] = "PowerState/deallocated"  # on-demand: never read as preempted
    assert not la.preempted("reports@1")


def test_an_azure_spot_pool_machine():
    la, vms = _azure()
    m = VmPoolMachine("heavy", {"deploy_config": {"spot": "true"}}, la)
    m.start()
    [(_, _, name, body)] = _created(vms)
    assert body["properties"]["priority"] == "Spot" and not m.preempted()
    vms.state[name] = "PowerState/deallocated"
    assert m.preempted()


# ─── the dispatching launcher ────────────────────────────────────────────────────


def test_the_dispatching_launcher_asks_the_owning_backend(tmp_path):
    client = _SpotEc2()
    remote = _ec2(tmp_path, client)
    d = DispatchingLauncher(SubprocessLauncher(tmp_path, "http://cat:7474"), {"ec2": remote}, default_provider="ec2")
    duck = {"remote": True, "duck_target": "dedicated", "deploy_config": {"spot": "true"}}
    assert d.spot(duck) and not d.spot({"remote": True, "duck_target": "dedicated"}) and not d.spot(None)
    d.ensure("sales@1", "1.0.0", "p", duck=duck)
    assert not d.preempted("sales@1") and not d.preempted("nobody@1")
    client.reason["i-1"] = "Server.SpotInstanceTermination"
    assert d.preempted("sales@1")


def test_a_pool_machine_found_gone_still_reads_as_preempted_and_is_deleted():
    """The liveness sweep finds the machine gone (which forgets it) before it asks whether it was preempted."""
    la, vms = _azure()
    m = VmPoolMachine("heavy", {"deploy_config": {"spot": "true"}}, la)
    m.start()
    [(_, _, name, _)] = _created(vms)
    pl = PoolLauncher("heavy", m, None)
    vms.state[name] = "PowerState/deallocated"
    m._probed_at = 0
    assert not m.check() and pl.preempted("sales@1")
    assert ("delete", "net-rg", name) in vms.calls  # a deallocated VM still bills its disk

    s = _OpsSession()
    gce = _gce(s)
    m = VmPoolMachine("heavy", {"deploy_config": {"spot": "true"}}, gce)
    m.start()
    name = m._vm[-1]
    s.instances[name]["status"] = "TERMINATED"
    s.preempted.append(name)
    m._probed_at = 0
    assert not m.check() and m.preempted() and name not in s.instances


def test_an_ec2_pool_machine_found_gone_still_reads_as_preempted(tmp_path):
    client = _SpotEc2()
    m = Ec2PoolMachine("heavy", {"deploy_config": {"spot": "true"}}, _ec2(tmp_path, client))
    m.start()
    client.state["i-1"] = "terminated"
    client.reason["i-1"] = "Server.SpotInstanceTermination"
    m._probed_at = 0
    assert not m.check() and m.preempted()
    m.start()
    assert not m.preempted()  # a fresh machine
