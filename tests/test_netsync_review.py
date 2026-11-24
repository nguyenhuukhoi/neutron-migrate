"""net-sync tests added after the code review of 2026-11-20 (F3, F5, F11 + missing cases)."""

from openstack import exceptions
from test_netsync import crash, created_calls, dst_networks, src_net

from neutron_migrate.journal import iso, parse_iso
from neutron_migrate.netsync.match import marker


def test_rollback_partial_delete_marks_incomplete(h, capsys):
    src_net(h)
    src_net(h, name="v101", cidr="10.101.0.0/24", segid=101)
    assert h.sync("--network", "vlan100-net", "--network", "v101", "-y") == 0
    path = h.journals("net-sync")[0]
    orig = h.dst.delete_network
    state = {"n": 0}

    def flaky(network_id):
        state["n"] += 1
        if state["n"] == 2:
            raise exceptions.HttpException(message="500 Internal Server Error")
        return orig(network_id)

    h.dst.delete_network = flaky
    capsys.readouterr()
    assert h.sync("--rollback", path, "-y") == 5
    assert "FAILED at rollback network 2/2" in capsys.readouterr().out
    assert h.journal("net-sync")["status"] == "rollback_incomplete"
    assert len(dst_networks(h)) == 1
    h.dst.delete_network = orig
    assert h.sync("--rollback", path, "-y") == 0  # rerun continues
    assert not dst_networks(h) and h.journal("net-sync")["status"] == "rolled_back"


def test_rollback_refusal_after_partial_delete_is_incomplete(h, capsys):
    src_net(h)
    src_net(h, name="v101", cidr="10.101.0.0/24", segid=101)
    assert h.sync("--network", "vlan100-net", "--network", "v101", "-y") == 0
    path = h.journals("net-sync")[0]
    orig = h.dst.delete_network

    def vm_appears(network_id):
        orig(network_id)
        other = dst_networks(h)[0]
        h.dst.add_port(other, [], owner="compute:nova")  # a VM lands on the other network meanwhile

    h.dst.delete_network = vm_appears
    assert h.sync("--rollback", path, "-y") == 5
    assert "network in use: 1 ports (compute:nova)" in capsys.readouterr().out
    assert h.journal("net-sync")["status"] == "rollback_incomplete"


def _crash_untagged(h):
    net, _ = src_net(h)
    crash(h.dst, "set_tags", after=False)
    assert h.sync("--network", "vlan100-net", "-y") == 4
    return net, dst_networks(h)[0]


def test_resume_adopt_by_name_tolerates_clock_skew(h, capsys):
    net, d = _crash_untagged(h)
    created = parse_iso(h.journal("net-sync")["created_at"])
    h.dst.networks_[d.id].created_at = iso(created - 100)  # dest clock 100 s behind
    capsys.readouterr()
    assert h.sync("--network", "vlan100-net", "-y") == 0
    assert "WARN adopting untagged dest network" in capsys.readouterr().out
    assert len(dst_networks(h)) == 1 and marker(net.id) in h.dst.networks_[d.id].tags


def test_resume_adopt_by_name_refused_prints_tag_hint(h, capsys):
    net, d = _crash_untagged(h)
    created = parse_iso(h.journal("net-sync")["created_at"])
    h.dst.networks_[d.id].created_at = iso(created - 300)
    capsys.readouterr()
    assert h.sync("--network", "vlan100-net", "-y") == 3
    out = capsys.readouterr().out
    assert f"openstack network set --tag netsync:src={net.id} {d.id} and rerun; otherwise delete it" in out
    h.dst.networks_[d.id].tags = [marker(net.id)]  # operator follows the hint
    assert h.sync("--network", "vlan100-net", "-y") == 0
    assert len(dst_networks(h)) == 1


def test_host_route_nexthop_on_source_service_port_warns(h, capsys):
    net, sub = src_net(h)
    router = h.src.add_port(net, [(sub, "10.100.0.1")], name="r1-if", owner="network:router_interface")
    h.src.subnets_[sub.id].host_routes = [{"destination": "10.9.0.0/16", "nexthop": "10.100.0.254"},
                                         {"destination": "10.8.0.0/16", "nexthop": "10.100.0.1"},
                                         {"destination": "10.7.0.0/16", "nexthop": "10.100.0.99"}]
    assert h.sync("--network", "vlan100-net", "--dry-run") == 0
    out = capsys.readouterr().out
    dhcp = next(p for p in h.src.ports_.values() if p.device_owner == "network:dhcp"
                and p.fixed_ips[0]["ip_address"] == "10.100.0.254")
    assert f"host_route 10.9.0.0/16 via 10.100.0.254: nexthop is SOURCE port {dhcp.id} (network:dhcp)" in out
    assert f"host_route 10.8.0.0/16 via 10.100.0.1: nexthop is SOURCE port r1-if ({router.id})" in out
    assert "10.7.0.0/16 via" not in out


def test_missing_provider_or_tag_extension_errors(h, capsys):
    src_net(h)
    h.dst.ext.discard("provider")
    assert h.sync("--network", "vlan100-net", "--dry-run") == 3
    assert "dest lacks the 'provider' extension" in capsys.readouterr().out
    h.dst.ext.add("provider")
    h.dst.ext.discard("standard-attr-tag")
    assert h.sync("--network", "vlan100-net", "--dry-run") == 3
    assert "dest lacks tag support (standard-attr-tag)" in capsys.readouterr().out
    h.dst.ext.add("standard-attr-tag")
    h.dst.ext.discard("tag-creation")
    assert h.sync("--network", "vlan100-net", "--dry-run") == 0  # tags are always PUT after create
    assert "tag-creation" not in capsys.readouterr().out


def test_vlan_transparent_requires_dest_extension(h, capsys):
    src_net(h, vlan_transparent=True)
    h.dst.ext.discard("vlan-transparent")
    assert h.sync("--network", "vlan100-net", "--dry-run") == 3
    assert "vlan_transparent but dest lacks 'vlan-transparent'" in capsys.readouterr().out


def test_routed_subnet_refused(h, capsys):
    net, sub = src_net(h)
    h.src.subnets_[sub.id].segment_id = "seg-9"
    assert h.sync("--network", "vlan100-net", "--dry-run") == 3
    assert "routed subnet (segment_id seg-9) not supported" in capsys.readouterr().out


def test_dns_domain_warn_when_dest_lacks_extension(h, capsys):
    src_net(h, dns_domain="corp.example.")
    h.dst.ext.discard("dns-domain-ports")
    assert h.sync("--network", "vlan100-net", "-y") == 0
    assert "dns_domain corp.example. not copied: dest lacks dns-domain-ports" in capsys.readouterr().out
    assert "dns_domain" not in created_calls(h, "create_network")[0][1]


def test_mtu_mismatch_after_create_fails_verify(h, capsys):
    src_net(h)
    orig = h.dst.create_network

    def lower_mtu(attrs):
        n = orig(attrs)
        h.dst.networks_[n.id].mtu = 1450  # dest silently applied a smaller mtu
        return n

    h.dst.create_network = lower_mtu
    assert h.sync("--network", "vlan100-net", "-y") == 4
    assert "dest mtu 1450 != source mtu 1500" in capsys.readouterr().out
    assert h.journal("net-sync")["networks"][0]["apply"]["step"] == "subnets_created"


def test_create_network_409_vlan_in_use_then_rerun(h, capsys):
    src_net(h)
    orig = h.dst.create_network
    state = {"armed": True}

    def race(attrs):
        if state["armed"]:
            state["armed"] = False
            h.dst.add_network("someone-else", segid=100)  # VLAN taken between preflight and create
        return orig(attrs)

    h.dst.create_network = race
    assert h.sync("--network", "vlan100-net", "-y") == 4
    out = capsys.readouterr().out
    assert "ConflictException" in out and "VlanIdInUse" in out
    assert h.journal("net-sync")["networks"][0]["apply"]["step"] == "network_creating"
    # rerun: the foreign network is not adopted (no tag, other name) -> ERROR with the hint
    assert h.sync("--network", "vlan100-net", "-y") == 3
    assert "otherwise delete it" in capsys.readouterr().out
    foreign = dst_networks(h)[0]
    h.dst.delete_network(foreign.id)
    assert h.sync("--network", "vlan100-net", "-y") == 0
    d = dst_networks(h)[0]
    assert d.name == "vlan100-net" and h.journal("net-sync")["status"] == "applied"


def test_ovn_gateway_chassis_counts_as_ovn(h, capsys):
    """Lab bug: a kolla OVN all-in-one reports only 'OVN Controller Gateway agent' + 'OVN Metadata agent'."""
    from fake_cloud import FakeCloud

    src_net(h)
    h.dst = FakeCloud(h.clock, ovn=True)
    h.dst.new_agent("aio", agent_type="OVN Controller Gateway agent")
    h.dst.new_agent("aio", agent_type="OVN Metadata agent")
    assert h.sync("--network", "vlan100-net", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "no network:distributed port expected" not in out and "OVN Metadata agent" not in out
    # controller present but no metadata agent -> metadata-specific WARN
    h.dst = FakeCloud(h.clock, ovn=True)
    h.dst.new_agent("aio", agent_type="OVN Controller Gateway agent")
    assert h.sync("--network", "vlan100-net", "--dry-run") == 0
    assert "no alive 'OVN Metadata agent' / 'OVN Neutron agent'" in capsys.readouterr().out
    # 'OVN Neutron agent' (metadata extension) is accepted as the metadata agent
    h.dst.new_agent("aio", agent_type="OVN Neutron agent")
    assert h.sync("--network", "vlan100-net", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "no alive 'OVN" not in out
    # a dead gateway controller does not count
    h.dst = FakeCloud(h.clock, ovn=True)
    h.dst.new_agent("aio", agent_type="OVN Controller Gateway agent", alive=False)
    h.dst.new_agent("aio", agent_type="OVN Metadata agent")
    assert h.sync("--network", "vlan100-net", "--dry-run") == 0
    assert "no alive 'OVN Controller agent' / 'OVN Controller Gateway agent'" in capsys.readouterr().out


def test_rollback_of_untagged_just_created_network_refused_with_hint(h, capsys):
    """Crash between the bare POST and set_tags, then rollback instead of rerun: the untagged network is
    not deleted blindly; the operator gets the tag/delete hint (exit 3, journal unchanged)."""
    net, d = _crash_untagged(h)
    path = h.journals("net-sync")[0]
    capsys.readouterr()
    assert h.sync("--rollback", path, "-y") == 3
    out = capsys.readouterr().out
    assert f"untagged dest network {d.id} (vlan100-net) may have been created by the interrupted run" in out
    assert f"openstack network set --tag netsync:src={net.id} {d.id}" in out
    assert d.id in h.dst.networks_ and h.journal("net-sync")["status"] == "apply_incomplete"


def test_rollback_network_creating_deletes_only_its_own_tagged_network(h, capsys):
    net, _ = src_net(h)
    crash(h.dst, "set_tags")  # created + tagged, journal still network_creating
    assert h.sync("--network", "vlan100-net", "-y") == 4
    path = h.journals("net-sync")[0]
    d = dst_networks(h)[0]
    # the same tag on a network created long after this journal is not ours
    h.dst.networks_[d.id].created_at = iso(parse_iso(h.journal("net-sync")["created_at"]) + 3600)
    assert h.sync("--rollback", path, "-y") == 0
    assert d.id in h.dst.networks_
    # created inside the window -> deleted
    h.dst.networks_[d.id].created_at = h.journal("net-sync")["created_at"]
    j = __import__("json").load(open(path, encoding="utf-8"))
    j["status"] = "apply_incomplete"
    j["networks"][0]["rollback"] = {"step": None}
    open(path, "w", encoding="utf-8").write(__import__("json").dumps(j))
    assert h.sync("--rollback", path, "-y") == 0
    assert d.id not in h.dst.networks_


def test_hidden_provider_attributes_mean_member_source_creds(h, capsys):
    """Lab OBS-NS5: member --src-rc sees provider:* as null instead of a 403."""
    net, _ = src_net(h)
    n = h.src.networks_[net.id]
    n.network_type = n.physical_network = n.segmentation_id = None
    assert h.sync("--network", "vlan100-net", "--dry-run") == 3
    out = capsys.readouterr().out
    assert "admin credentials required on the source cloud (provider attributes hidden by policy)" in out
    assert "source network type None" not in out


def test_subnet_without_dns_nameservers_warns_in_dry_run(h, capsys):
    """Lab OBS-NS7: dest OVN would hand out 127.0.0.53 when the source subnet has no dns_nameservers."""
    net, sub = src_net(h)
    assert h.sync("--network", "vlan100-net", "--dry-run") == 0
    out = capsys.readouterr().out
    assert ("source subnet sub-vlan100-net has no dns_nameservers: on the source VMs use the DHCP port IPs as DNS "
            "(dnsmasq), on the dest OVN will hand out its default (ml2 [ovn] dns_servers or the neutron-server host "
            "resolv.conf, e.g. 127.0.0.53). Set dns_nameservers on the source subnet before syncing, or configure "
            "[ovn] dns_servers on the dest.") in out
    h.src.subnets_[sub.id].dns_nameservers = ["8.8.8.8"]
    assert h.sync("--network", "vlan100-net", "--dry-run") == 0
    assert "has no dns_nameservers" not in capsys.readouterr().out
