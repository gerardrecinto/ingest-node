"""Render PXE and install files from a node list, and kick a node through its BMC.

Only nodes whose state is `install` are sent to the installer. Every other
node, and every MAC not in the list, falls through to its local disk, so a
reboot can never wipe a machine that is already in service.
"""

import csv
import ipaddress
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")
HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
STATES = ("install", "local")


class NodeListError(ValueError):
    pass


@dataclass(frozen=True)
class Node:
    hostname: str
    mac: str
    ip: str
    bmc: str
    state: str


def load_nodes(path, subnet):
    net = ipaddress.ip_network(subnet)
    nodes, errors = [], []
    with open(path, newline="") as fh:
        for n, row in enumerate(csv.DictReader(fh), start=2):
            try:
                node = Node(
                    hostname=row["hostname"].strip(),
                    mac=row["mac"].strip().lower(),
                    ip=row["ip"].strip(),
                    bmc=row["bmc"].strip(),
                    state=row["state"].strip(),
                )
            except (KeyError, AttributeError):
                errors.append(f"line {n}: needs hostname,mac,ip,bmc,state")
                continue
            if not HOST_RE.match(node.hostname):
                errors.append(f"line {n}: bad hostname {node.hostname!r}")
            if not MAC_RE.match(node.mac):
                errors.append(f"line {n}: bad mac {node.mac!r}")
            if node.state not in STATES:
                errors.append(f"line {n}: state must be one of {', '.join(STATES)}")
            try:
                if ipaddress.ip_address(node.ip) not in net:
                    errors.append(f"line {n}: {node.ip} is outside {subnet}")
                ipaddress.ip_address(node.bmc)
            except ValueError:
                errors.append(f"line {n}: bad ip or bmc address")
            nodes.append(node)
    for field in ("hostname", "mac", "ip", "bmc"):
        seen = set()
        for node in nodes:
            value = getattr(node, field)
            if value in seen:
                errors.append(f"duplicate {field} {value}")
            seen.add(value)
    if errors:
        raise NodeListError("\n".join(errors))
    return nodes


def dnsmasq_conf(nodes, subnet, server, tftp_root):
    net = ipaddress.ip_network(subnet)
    lines = [
        "# Written by ingestlab pxe render. Static leases only: unknown MACs get no address.",
        "port=0",
        f"dhcp-range={net.network_address},static,{net.netmask}",
        f"dhcp-option=option:router,{next(net.hosts())}",
        "enable-tftp",
        f"tftp-root={tftp_root}",
        "dhcp-match=set:ipxe,175",
        "dhcp-boot=tag:!ipxe,ipxe.efi",
        f"dhcp-boot=tag:ipxe,http://{server}/boot.ipxe",
    ]
    lines += [f"dhcp-host={n.mac},{n.ip},{n.hostname},infinite" for n in nodes]
    return "\n".join(lines) + "\n"


def boot_ipxe(nodes, server):
    out = [
        "#!ipxe",
        "# One label per node waiting for an install. Any other MAC fails the goto and boots its local disk.",
        "goto node-${net0/mac:hexhyp} || goto local",
        "",
    ]
    for n in nodes:
        if n.state == "install":
            out += [
                f":node-{n.mac.replace(':', '-')}",
                f"kernel http://{server}/os/vmlinuz inst.ks=http://{server}/ks/{n.hostname}.cfg ip=dhcp",
                f"initrd http://{server}/os/initrd.img",
                "boot",
                "",
            ]
    out += [":local", "echo no install pending for ${net0/mac}, booting local disk", "exit", ""]
    return "\n".join(out)


def kickstart(node, subnet, server, disks, ssh_key):
    net = ipaddress.ip_network(subnet)
    gateway = next(net.hosts())
    d0, d1 = disks
    network = (
        f"network --bootproto=static --device=link --ip={node.ip} --netmask={net.netmask} "
        f"--gateway={gateway} --hostname={node.hostname}"
    )
    return f"""text
lang en_US.UTF-8
keyboard us
timezone UTC --utc
{network}
rootpw --lock
sshkey --username=root "{ssh_key}"
firewall --enabled --ssh
selinux --enforcing
zerombr
clearpart --all --initlabel --drives={d0},{d1}
part raid.01 --size=1024 --ondisk={d0}
part raid.02 --size=1024 --ondisk={d1}
part raid.11 --size=1 --grow --ondisk={d0}
part raid.12 --size=1 --grow --ondisk={d1}
raid /boot --level=1 --device=md0 --fstype=xfs raid.01 raid.02
raid / --level=1 --device=md1 --fstype=xfs raid.11 raid.12
reboot

%packages
@core
openssh-server
%end

%post --erroronfail
# Tell the PXE host this node is done. Then set its state to local in the node list and render again.
curl -fsS -X POST http://{server}/done/{node.hostname}
%end
"""


def render(
    nodes,
    subnet,
    server,
    out,
    disks=("sda", "sdb"),
    ssh_key="ssh-ed25519 REPLACE_WITH_PUBLIC_KEY ops",
    tftp_root="/srv/tftp",
):
    out = Path(out)
    (out / "ks").mkdir(parents=True, exist_ok=True)
    (out / "dnsmasq.conf").write_text(dnsmasq_conf(nodes, subnet, server, tftp_root))
    (out / "boot.ipxe").write_text(boot_ipxe(nodes, server))
    for n in nodes:
        (out / "ks" / f"{n.hostname}.cfg").write_text(kickstart(n, subnet, server, disks, ssh_key))
    return sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())


def kick_commands(node, user):
    base = ["ipmitool", "-I", "lanplus", "-H", node.bmc, "-U", user, "-E"]
    return [base + ["chassis", "bootdev", "pxe", "options=efiboot"], base + ["chassis", "power", "cycle"]]


def kick(node, user, run=subprocess.run):
    """Boot the node once from the network. The BMC password is read from IPMI_PASSWORD by ipmitool -E."""
    if node.state != "install":
        raise NodeListError(f"{node.hostname} is in state {node.state}, set it to install first")
    if "IPMI_PASSWORD" not in os.environ:
        raise NodeListError("set IPMI_PASSWORD, it is passed to ipmitool with -E and never put on the command line")
    for cmd in kick_commands(node, user):
        run(cmd, check=True)
