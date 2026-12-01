import argparse
import json
import sys

from . import bench, fw, pxe


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ingestlab")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fw", help="prove the push-only firewall in network namespaces (root)")
    f.add_argument("--json")
    b = sub.add_parser("bench", help="run fio on a directory and gate against a baseline")
    b.add_argument("directory")
    b.add_argument("--out")
    b.add_argument("--baseline")
    b.add_argument("--rate-iops", type=int, help="cap IOPS to simulate a slow disk")
    b.add_argument("--buffered", action="store_true", help="no O_DIRECT (for tmpfs or overlay)")
    b.add_argument("--bw-drop", type=float, default=0.20)
    b.add_argument("--p99-rise", type=float, default=0.50)
    x = sub.add_parser("pxe", help="render PXE and install files from a node list, or kick a node through its BMC")
    xs = x.add_subparsers(dest="pxe_cmd", required=True)
    r = xs.add_parser("render")
    r.add_argument("nodes")
    r.add_argument("--subnet", required=True)
    r.add_argument("--server", required=True, help="address of the host serving TFTP and HTTP")
    r.add_argument("--out", default="build/pxe")
    r.add_argument("--disks", default="sda,sdb")
    k = xs.add_parser("kick")
    k.add_argument("nodes")
    k.add_argument("hostname")
    k.add_argument("--subnet", required=True)
    k.add_argument("--bmc-user", required=True)
    k.add_argument("--yes", action="store_true", help="run the commands, default only prints them")
    a = ap.parse_args(argv)
    if a.cmd == "pxe":
        try:
            nodes = pxe.load_nodes(a.nodes, a.subnet)
            if a.pxe_cmd == "render":
                for name in pxe.render(nodes, a.subnet, a.server, a.out, disks=tuple(a.disks.split(","))):
                    print("wrote", name)
                return 0
            node = next((n for n in nodes if n.hostname == a.hostname), None)
            if node is None:
                raise pxe.NodeListError(f"no node named {a.hostname}")
            if not a.yes:
                for cmd in pxe.kick_commands(node, a.bmc_user):
                    print(" ".join(cmd))
                print("dry run, add --yes to run")
                return 0
            pxe.kick(node, a.bmc_user)
            return 0
        except (pxe.NodeListError, OSError) as e:
            print(e, file=sys.stderr)
            return 1
    if a.cmd == "fw":
        res = fw.run()
        for r in res["rows"]:
            print(f"{'ok  ' if r['ok'] else 'FAIL'} {r['from']:>6} -> {r['to']:<16} {r['result']}")
        print("payload checksum ok:", res["payload_checksum_ok"], "| counters:", res["counters"])
        if a.json:
            json.dump(res, open(a.json, "w"), indent=1)
        return 0 if all(r["ok"] for r in res["rows"]) and res["payload_checksum_ok"] else 1
    run = bench.bench_all(a.directory, direct=not a.buffered, rate_iops=a.rate_iops)
    print(json.dumps(run, indent=1))
    if a.out:
        json.dump(run, open(a.out, "w"), indent=1)
    if a.baseline:
        fails = bench.gate(json.load(open(a.baseline)), run, a.bw_drop, a.p99_rise)
        for x in fails:
            print("FAIL", x)
        return 1 if fails else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
