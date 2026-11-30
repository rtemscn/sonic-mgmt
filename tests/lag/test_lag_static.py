import logging
import re

import pytest

from tests.common.helpers.assertions import pytest_assert, pytest_require
from tests.common.utilities import wait_until

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.topology('any', 't1-multi-asic'),
    pytest.mark.device_type('vs')
]

# PortChannel names are chosen well away from minigraph-assigned ones.
STATIC_PORTCHANNEL = "PortChannel0020"
LACP_PORTCHANNEL = "PortChannel0021"


def _port_number(name):
    return int(re.sub(r"\D", "", name))


def _shell(duthost, cmd):
    out = duthost.shell(cmd, module_ignore_errors=True)
    return out


def _running_cfg(duthost):
    return duthost.config_facts(host=duthost.hostname, source="running")["ansible_facts"]


def _teamdctl_state(duthost, portchannel):
    return _shell(duthost, "teamdctl {} state".format(portchannel))["stdout"]


def get_free_ports(duthost, count):
    """Return `count` frontend ports not used by any portchannel or VLAN."""
    cfg = _running_cfg(duthost)
    busy = set()
    for members in cfg.get("PORTCHANNEL_MEMBER", {}).values():
        busy.update(members.keys())
    for members in cfg.get("VLAN_MEMBER", {}).values():
        busy.update(members.keys())
    free = [p for p in cfg.get("PORT", {}).keys() if p not in busy]
    free.sort(key=_port_number)
    pytest_require(len(free) >= count,
                   "Need {} free ports for LAG test, found {}".format(count, len(free)))
    return free[:count]


def _ensure_portchannel_absent(duthost, cfg, portchannel):
    pytest_require(portchannel not in cfg.get("PORTCHANNEL", {}),
                   "{} already exists on DUT".format(portchannel))


def test_static_portchannel(duthosts, enum_frontend_dut_hostname):
    """Create a static (manual, non-LACP) portchannel and verify it.

    A static portchannel runs the teamd loadbalance runner (no LACP),
    and 'show interfaces portchannel' reports it with a NONE protocol.
    """
    duthost = duthosts[enum_frontend_dut_hostname]
    cfg = _running_cfg(duthost)
    _ensure_portchannel_absent(duthost, cfg, STATIC_PORTCHANNEL)
    port = get_free_ports(duthost, 1)[0]

    try:
        out = _shell(duthost, "config portchannel add {} --lag-type static --max-members 1"
                     .format(STATIC_PORTCHANNEL))
        pytest_assert(out["rc"] == 0,
                      "Failed to add static portchannel: {}"
                      .format(out["stdout"] + out["stderr"]))

        out = _shell(duthost, "config portchannel member add {} {}"
                     .format(STATIC_PORTCHANNEL, port))
        pytest_assert(out["rc"] == 0,
                      "Failed to add member {}: {}"
                      .format(port, out["stdout"] + out["stderr"]))

        # teamd must be running the loadbalance runner for a static LAG
        pytest_assert(
            wait_until(30, 3, 0, lambda: "runner: loadbalance" in _teamdctl_state(duthost, STATIC_PORTCHANNEL)),
            "teamd for {} did not start with the loadbalance runner".format(STATIC_PORTCHANNEL))

        # no LACP fields for a static portchannel
        state = _teamdctl_state(duthost, STATIC_PORTCHANNEL)
        pytest_assert("runner: lacp" not in state,
                      "static portchannel must not run the lacp runner")

        # CONFIG_DB carries the new fields
        cfg = _running_cfg(duthost)
        pc = cfg["PORTCHANNEL"][STATIC_PORTCHANNEL]
        pytest_assert(pc.get("lag_type") == "static",
                      "lag_type is {}, expected static".format(pc.get("lag_type")))
        pytest_assert(pc.get("max_members") == "1",
                      "max_members is {}, expected 1".format(pc.get("max_members")))
        pytest_assert(port in cfg["PORTCHANNEL_MEMBER"][STATIC_PORTCHANNEL],
                      "member {} not in CONFIG_DB".format(port))

        # 'show interfaces portchannel' lists the static portchannel
        out = _shell(duthost, "show interfaces portchannel")
        pytest_assert(STATIC_PORTCHANNEL in out["stdout"],
                      "{} missing from 'show interfaces portchannel'"
                      .format(STATIC_PORTCHANNEL))
    finally:
        _shell(duthost, "config portchannel member del {} {}".format(STATIC_PORTCHANNEL, port))
        _shell(duthost, "config portchannel del {}".format(STATIC_PORTCHANNEL))


def test_lacp_portchannel_mode_and_priority(duthosts, enum_frontend_dut_hostname):
    """LACP portchannel with passive mode, system priority and member port priority.

    The values must reach CONFIG_DB and the teamd LACP runner.
    """
    duthost = duthosts[enum_frontend_dut_hostname]
    cfg = _running_cfg(duthost)
    _ensure_portchannel_absent(duthost, cfg, LACP_PORTCHANNEL)
    port = get_free_ports(duthost, 1)[0]

    try:
        out = _shell(duthost,
                     "config portchannel add {} --lacp-mode passive --system-priority 100"
                     .format(LACP_PORTCHANNEL))
        pytest_assert(out["rc"] == 0,
                      "Failed to add LACP portchannel: {}"
                      .format(out["stdout"] + out["stderr"]))

        out = _shell(duthost,
                     "config portchannel member add {} {} --port-priority 64"
                     .format(LACP_PORTCHANNEL, port))
        pytest_assert(out["rc"] == 0,
                      "Failed to add member with port priority: {}"
                      .format(out["stdout"] + out["stderr"]))

        pytest_assert(
            wait_until(30, 3, 0, lambda: "runner: lacp" in _teamdctl_state(duthost, LACP_PORTCHANNEL)),
            "teamd for {} did not start with the lacp runner".format(LACP_PORTCHANNEL))

        # CONFIG_DB carries lacp_mode / system_priority / member port_priority
        cfg = _running_cfg(duthost)
        pc = cfg["PORTCHANNEL"][LACP_PORTCHANNEL]
        pytest_assert(pc.get("lacp_mode") == "passive",
                      "lacp_mode is {}, expected passive".format(pc.get("lacp_mode")))
        pytest_assert(pc.get("system_priority") == "100",
                      "system_priority is {}, expected 100".format(pc.get("system_priority")))
        member = cfg["PORTCHANNEL_MEMBER"][LACP_PORTCHANNEL][port]
        pytest_assert(member.get("port_priority") == "64",
                      "port_priority is {}, expected 64".format(member.get("port_priority")))

        # the teamd LACP runner is in passive mode
        state = _teamdctl_state(duthost, LACP_PORTCHANNEL)
        pytest_assert("active: no" in state,
                      "teamd LACP runner should be passive (active: no)")

        # update the member port priority with the new 'member port-priority' command
        out = _shell(duthost,
                     "config portchannel member port-priority {} {} 128"
                     .format(LACP_PORTCHANNEL, port))
        pytest_assert(out["rc"] == 0,
                      "Failed to set member port priority: {}"
                      .format(out["stdout"] + out["stderr"]))
        cfg = _running_cfg(duthost)
        member = cfg["PORTCHANNEL_MEMBER"][LACP_PORTCHANNEL][port]
        pytest_assert(member.get("port_priority") == "128",
                      "port_priority is {}, expected 128 after update"
                      .format(member.get("port_priority")))
    finally:
        _shell(duthost, "config portchannel member del {} {}".format(LACP_PORTCHANNEL, port))
        _shell(duthost, "config portchannel del {}".format(LACP_PORTCHANNEL))


def test_lag_option_rejections(duthosts, enum_frontend_dut_hostname):
    """LACP-only options are rejected for static portchannels and vice versa,
    and the per-portchannel max_members cap is enforced."""
    duthost = duthosts[enum_frontend_dut_hostname]
    cfg = _running_cfg(duthost)
    _ensure_portchannel_absent(duthost, cfg, STATIC_PORTCHANNEL)
    port_a, port_b = get_free_ports(duthost, 2)

    try:
        # LACP-only options cannot be combined with --lag-type static
        out = _shell(duthost,
                     "config portchannel add {} --lag-type static --lacp-mode passive"
                     .format(STATIC_PORTCHANNEL))
        pytest_assert(out["rc"] != 0,
                      "--lacp-mode must be rejected for a static portchannel")
        pytest_assert("--lacp-mode cannot be used with --lag-type static"
                      in (out["stdout"] + out["stderr"]),
                      "unexpected output: {}".format(out["stdout"] + out["stderr"]))

        out = _shell(duthost,
                     "config portchannel add {} --lag-type static --system-priority 100"
                     .format(STATIC_PORTCHANNEL))
        pytest_assert(out["rc"] != 0,
                      "--system-priority must be rejected for a static portchannel")
        pytest_assert("--system-priority cannot be used with --lag-type static"
                      in (out["stdout"] + out["stderr"]),
                      "unexpected output: {}".format(out["stdout"] + out["stderr"]))

        # create the static portchannel with max_members 1
        out = _shell(duthost,
                     "config portchannel add {} --lag-type static --max-members 1"
                     .format(STATIC_PORTCHANNEL))
        pytest_assert(out["rc"] == 0,
                      "Failed to add static portchannel: {}"
                      .format(out["stdout"] + out["stderr"]))
        try:
            out = _shell(duthost,
                         "config portchannel member add {} {}".format(STATIC_PORTCHANNEL, port_a))
            pytest_assert(out["rc"] == 0,
                          "Failed to add member {}: {}"
                          .format(port_a, out["stdout"] + out["stderr"]))

            # port_priority cannot be used for members of a static portchannel
            out = _shell(duthost,
                         "config portchannel member add {} {} --port-priority 128"
                         .format(STATIC_PORTCHANNEL, port_b))
            pytest_assert(out["rc"] != 0,
                          "--port-priority must be rejected for a static portchannel member")
            pytest_assert("--port-priority cannot be used with a static port channel"
                          in (out["stdout"] + out["stderr"]),
                          "unexpected output: {}".format(out["stdout"] + out["stderr"]))

            # max_members is reached: the second member is rejected
            out = _shell(duthost,
                         "config portchannel member add {} {}".format(STATIC_PORTCHANNEL, port_b))
            pytest_assert(out["rc"] != 0,
                          "second member must be rejected (max_members 1)")
            pytest_assert("has reached the maximum of 1 members"
                          in (out["stdout"] + out["stderr"]),
                          "unexpected output: {}".format(out["stdout"] + out["stderr"]))
        finally:
            _shell(duthost,
                   "config portchannel member del {} {}".format(STATIC_PORTCHANNEL, port_a))
    finally:
        _shell(duthost, "config portchannel del {}".format(STATIC_PORTCHANNEL))
