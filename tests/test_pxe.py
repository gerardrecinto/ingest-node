import pytest

from ingestlab import pxe
from ingestlab.__main__ import main

SUBNET = "10.20.0.0/24"
HEADER = "hostname,mac,ip,bmc,state\n"


def write(tmp_path, body):
    p = tmp_path / "nodes.csv"
    p.write_text(HEADER + body)
    return p


GOOD = "a01,52:54:00:AA:00:01,10.20.0.11,10.20.1.11,install\na02,52:54:00:aa:00:02,10.20.0.12,10.20.1.12,local\n"


def test_render_only_sends_install_nodes_to_the_installer(tmp_path):
    nodes = pxe.load_nodes(write(tmp_path, GOOD), SUBNET)
    files = pxe.render(nodes, SUBNET, "10.20.0.2", tmp_path / "out")

    assert files == ["boot.ipxe", "dnsmasq.conf", "ks/a01.cfg", "ks/a02.cfg"]
    boot = (tmp_path / "out" / "boot.ipxe").read_text()
    assert ":node-52-54-00-aa-00-01" in boot
    assert "aa-00-02" not in boot
    assert "goto node-${net0/mac:hexhyp} || goto local" in boot


def test_dnsmasq_gives_static_leases_only(tmp_path):
    nodes = pxe.load_nodes(write(tmp_path, GOOD), SUBNET)
    conf = pxe.dnsmasq_conf(nodes, SUBNET, "10.20.0.2", "/srv/tftp")

    assert "dhcp-range=10.20.0.0,static,255.255.255.0" in conf
    assert "dhcp-host=52:54:00:aa:00:01,10.20.0.11,a01,infinite" in conf
    assert "http://10.20.0.2/boot.ipxe" in conf


def test_kickstart_has_static_address_and_mirrored_disks(tmp_path):
    node = pxe.load_nodes(write(tmp_path, GOOD), SUBNET)[0]
    ks = pxe.kickstart(node, SUBNET, "10.20.0.2", ("nvme0n1", "nvme1n1"), "ssh-ed25519 AAA ops")

    assert "--ip=10.20.0.11 --netmask=255.255.255.0 --gateway=10.20.0.1 --hostname=a01" in ks
    assert "--ondisk=nvme0n1" in ks and "--ondisk=nvme1n1" in ks
    assert "rootpw --lock" in ks
    assert "/done/a01" in ks


@pytest.mark.parametrize(
    "row, message",
    [
        ("a01,52:54:00:aa:00:zz,10.20.0.11,10.20.1.11,install\n", "bad mac"),
        ("a01,52:54:00:aa:00:01,10.99.0.11,10.20.1.11,install\n", "outside 10.20.0.0/24"),
        ("a01,52:54:00:aa:00:01,10.20.0.11,10.20.1.11,wipe\n", "state must be"),
        ("A_01,52:54:00:aa:00:01,10.20.0.11,10.20.1.11,install\n", "bad hostname"),
    ],
)
def test_bad_rows_are_rejected(tmp_path, row, message):
    with pytest.raises(pxe.NodeListError, match=message):
        pxe.load_nodes(write(tmp_path, row), SUBNET)


def test_duplicates_are_rejected(tmp_path):
    body = GOOD + "a03,52:54:00:aa:00:01,10.20.0.11,10.20.1.13,install\n"
    with pytest.raises(pxe.NodeListError) as e:
        pxe.load_nodes(write(tmp_path, body), SUBNET)
    assert "duplicate mac" in str(e.value) and "duplicate ip" in str(e.value)


def test_kick_refuses_a_node_that_is_not_waiting_for_install(tmp_path, monkeypatch):
    monkeypatch.setenv("IPMI_PASSWORD", "x")
    local = pxe.load_nodes(write(tmp_path, GOOD), SUBNET)[1]
    with pytest.raises(pxe.NodeListError, match="state local"):
        pxe.kick(local, "admin", run=lambda *a, **k: pytest.fail("ran ipmitool"))


def test_kick_needs_the_password_in_the_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("IPMI_PASSWORD", raising=False)
    node = pxe.load_nodes(write(tmp_path, GOOD), SUBNET)[0]
    with pytest.raises(pxe.NodeListError, match="IPMI_PASSWORD"):
        pxe.kick(node, "admin", run=lambda *a, **k: pytest.fail("ran ipmitool"))


def test_kick_sets_pxe_once_then_power_cycles(tmp_path, monkeypatch):
    monkeypatch.setenv("IPMI_PASSWORD", "x")
    node = pxe.load_nodes(write(tmp_path, GOOD), SUBNET)[0]
    calls = []
    pxe.kick(node, "admin", run=lambda cmd, check: calls.append(cmd))

    assert calls[0][calls[0].index("chassis") :] == ["chassis", "bootdev", "pxe", "options=efiboot"]
    assert calls[1][calls[1].index("chassis") :] == ["chassis", "power", "cycle"]
    assert all("-E" in c and "x" not in c[c.index("-U") + 2 :] for c in calls)


def test_cli_kick_prints_without_yes(tmp_path, capsys):
    path = write(tmp_path, GOOD)
    rc = main(["pxe", "kick", str(path), "a01", "--subnet", SUBNET, "--bmc-user", "admin"])

    assert rc == 0
    assert "dry run" in capsys.readouterr().out


def test_cli_render_exits_nonzero_on_a_bad_list(tmp_path, capsys):
    path = write(tmp_path, "a01,nope,10.20.0.11,10.20.1.11,install\n")
    rc = main(["pxe", "render", str(path), "--subnet", SUBNET, "--server", "10.20.0.2", "--out", str(tmp_path / "o")])

    assert rc == 1
    assert "bad mac" in capsys.readouterr().err
