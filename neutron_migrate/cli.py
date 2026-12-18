"""``neutron-migrate`` entry point: subcommands ``dhcp-move`` and ``net-sync``."""

from __future__ import annotations

import argparse
import sys
import traceback

from neutron_migrate import __version__, display
from neutron_migrate.errors import EXIT_UNEXPECTED, EXIT_USAGE, ToolError
from neutron_migrate.runtime import Runtime


def _positive(value: str) -> float:
    try:
        v = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {value}") from None
    if v < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0: {value}")
    return v


def _nonneg_int(value: str) -> int:
    try:
        v = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an integer: {value}") from None
    if v < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0: {value}")
    return v


def _mode(p: argparse.ArgumentParser) -> None:
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true", help="preview only, change nothing")
    g.add_argument("-y", "--yes", dest="yes", action="store_true", help="apply (or roll back) for real")


def _dhcp_move_options(p) -> None:
    """DHCP relocation timing options, shared by dhcp-move and net-sync (net-sync relocates first)."""
    p.add_argument("--pause", type=_positive, default=5.0, metavar="SECONDS", help="pause between ports")
    p.add_argument("--agent-timeout", type=_positive, default=120.0, metavar="SECONDS",
                   help="max wait for the agent to re-adopt the port after add (P4)")
    p.add_argument("--down-timeout", type=_positive, default=15.0, metavar="SECONDS",
                   help="max wait for the port to go DOWN after remove (P2); on timeout WARN and continue")
    p.add_argument("--heartbeat-max-age", type=_positive, default=75.0, metavar="SECONDS",
                   help="preflight: max age of a DHCP agent heartbeat")
    p.add_argument("--verify-cmd", metavar="TEMPLATE",
                   help="data-plane check run after API verify; placeholders {host} {network_id} {port_id} "
                        "{ip} {ips}")
    p.add_argument("--verify-timeout", type=_positive, default=30.0, metavar="SECONDS")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="neutron-migrate", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    d = sub.add_parser("dhcp-move", help="move DHCP-agent port IPv4 addresses to the top of each subnet "
                                         "(source cloud, ML2/OVS + neutron-dhcp-agent)")
    _mode(d)
    d.add_argument("--include-ipv6", action="store_true", help="also relocate stateful DHCPv6 addresses; preserve auto-addressed IPv6")
    d.add_argument("--src-rc", metavar="FILE", help="rc file of the cloud (default: OS_* from environment)")
    d.add_argument("--project", action="append", metavar="NAME|ID", default=[], help="select networks of project")
    d.add_argument("--network", action="append", metavar="NAME|ID", default=[], help="select network")
    d.add_argument("--exclude", action="append", metavar="IP|CIDR|A-B", default=[],
                   help="never use these addresses (repeatable)")
    d.add_argument("--journal-dir", default="./journals", metavar="DIR")
    _dhcp_move_options(d)
    d.add_argument("--rollback", metavar="JOURNAL", help="roll back the transaction of this journal")

    n = sub.add_parser("net-sync", help="relocate source DHCP ports, then create the source VLAN networks/subnets on the dest ML2/OVN cloud")
    _mode(n)
    n.add_argument("--include-ipv6", action="store_true", help="also sync IPv6 subnets and modes, with empty IPv6 allocation pools")
    n.add_argument("--src-rc", metavar="FILE", help="rc file of the source cloud (default: OS_* from environment)")
    n.add_argument("--dst-rc", metavar="FILE", required=True, help="rc file of the destination cloud")
    n.add_argument("--project", action="append", metavar="NAME|ID", default=[])
    n.add_argument("--network", action="append", metavar="NAME|ID", default=[])
    n.add_argument("--project-map", metavar="FILE.yaml", help="YAML mapping 'source project: dest project'")
    n.add_argument("--auto-quota", action="store_true",
                   help="raise dest network/subnet/port quotas when needed; keep increases on success")
    n.add_argument("--dst-physnet", default="physnet1", metavar="NAME")
    n.add_argument("--metadata-skip-first", type=_nonneg_int, default=3, metavar="N",
                   help="metadata IP search starts at network + 1 + N")
    n.add_argument("--exclude", action="append", metavar="IP|CIDR|A-B", default=[])
    n.add_argument("--journal-dir", default="./journals", metavar="DIR")
    _dhcp_move_options(n)
    n.add_argument("--rollback", metavar="JOURNAL")
    return parser


def main(argv: list[str] | None = None, rt: Runtime | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    rt = rt or Runtime()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse: 2 on error, 0 on --help/--version
        return int(exc.code or 0)
    try:
        if args.command == "dhcp-move":
            from neutron_migrate.dhcpmove import command
        else:
            from neutron_migrate.netsync import command
        return command.run(args, rt, argv)
    except ToolError as exc:
        display.out(f"ERROR: {display.redact(exc)}")
        return exc.exit_code
    except KeyboardInterrupt:
        display.out("ERROR: interrupted")
        return EXIT_UNEXPECTED
    except Exception:  # noqa: BLE001 - exit 1 with a redacted traceback on stderr
        sys.stderr.write(display.redact(traceback.format_exc()))
        sys.stderr.flush()
        return EXIT_UNEXPECTED


__all__ = ["main", "build_parser", "EXIT_USAGE"]
