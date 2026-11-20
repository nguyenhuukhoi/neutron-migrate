# Unit test report — neutron-migrate 2.0.0 (dhcp-move + net-sync)

- Ngày: 2026-11-20 · Nhánh `feature/v2-agent-resync` · Người chạy: Opus 5.5 (coder)
- Môi trường: Windows Server 2025, Python 3.14.6 + openstacksdk 4.24.0 (venv `.venv` trong repo); chạy lại trên Python 3.10 + openstacksdk 4.13.0 (bản mới nhất cài được cho 3.10): cùng kết quả 114 passed.
- Không chạm cloud thật: mọi test dùng `tests/fake_cloud.py` (FakeCloud nguồn OVS + đích OVN); test rc dùng bash thật (Git Bash).
- Phạm vi: toàn bộ test liệt kê trong DESIGN-V2 §13.2 và DESIGN-NETSYNC §12 (tên giữ nguyên) + vài test bổ sung (đánh dấu *).

## Lệnh nguyên văn

```
.venv\Scripts\python.exe -m pytest -v -p no:cacheprovider tests
```

Kết quả: **114 passed, 3 warnings in 13.40s** (warning là `RemovedInSDK60Warning` của openstacksdk về influxdb, không liên quan).

## Từng case

| # | File | Test | Kết quả |
|---|---|---|---|
| 1 | `tests/test_cli_ops.py` | `test_exit_codes` | PASSED |
| 2 | `tests/test_cli_ops.py` | `test_neutron_ops_calls_match_sdk_signatures` * | PASSED |
| 3 | `tests/test_cli_ops.py` | `test_agent_add_remove_raise_on_http_error` * | PASSED |
| 4 | `tests/test_cli_ops.py` | `test_fake_cloud_matches_neutron_ops_interface` * | PASSED |
| 5 | `tests/test_cli_ops.py` | `test_redact_and_issue_table` * | PASSED |
| 6 | `tests/test_dhcpmove_apply.py` | `test_apply_order_update_remove_add_verify` | PASSED |
| 7 | `tests/test_dhcpmove_apply.py` | `test_apply_writes_ip_updated_before_update_call` | PASSED |
| 8 | `tests/test_dhcpmove_apply.py` | `test_apply_uses_if_revision` | PASSED |
| 9 | `tests/test_dhcpmove_apply.py` | `test_apply_never_two_agents_same_network_concurrently` | PASSED |
| 10 | `tests/test_dhcpmove_apply.py` | `test_pause_between_ports` | PASSED |
| 11 | `tests/test_dhcpmove_apply.py` | `test_add_409_same_agent_treated_as_success` | PASSED |
| 12 | `tests/test_dhcpmove_apply.py` | `test_third_agent_adopts_reserved_port_fails_before_add` | PASSED |
| 13 | `tests/test_dhcpmove_apply.py` | `test_verify_requires_device_id_host_status_fixed_ips_hosting_no_reserved` | PASSED |
| 14 | `tests/test_dhcpmove_apply.py` | `test_verify_timeout_marks_error_exit_4` | PASSED |
| 15 | `tests/test_dhcpmove_apply.py` | `test_verify_cmd_template_and_failure` | PASSED |
| 16 | `tests/test_dhcpmove_apply.py` | `test_gap_seconds_recorded` | PASSED |
| 17 | `tests/test_dhcpmove_apply.py` | `test_conflict_409_replans_once_then_fails` | PASSED |
| 18 | `tests/test_dhcpmove_apply.py` | `test_failed_block_fields` | PASSED |
| 19 | `tests/test_dhcpmove_plan.py` | `test_dry_run_plans_last_ips` * | PASSED |
| 20 | `tests/test_dhcpmove_plan.py` | `test_second_run_plans_nothing` | PASSED |
| 21 | `tests/test_dhcpmove_plan.py` | `test_ipv6_subnet_skipped_with_warning_not_error` | PASSED |
| 22 | `tests/test_dhcpmove_plan.py` | `test_project_403_falls_back_to_ids` | PASSED |
| 23 | `tests/test_dhcpmove_plan.py` | `test_network_name_resolved_after_project_filter` | PASSED |
| 24 | `tests/test_dhcpmove_plan.py` | `test_ports_queried_per_network` | PASSED |
| 25 | `tests/test_dhcpmove_plan.py` | `test_preflight_refuses_stale_reserved_port` | PASSED |
| 26 | `tests/test_dhcpmove_plan.py` | `test_preflight_refuses_dead_or_admin_down_agent` | PASSED |
| 27 | `tests/test_dhcpmove_plan.py` | `test_preflight_refuses_orphan_dhcp_port` | PASSED |
| 28 | `tests/test_dhcpmove_plan.py` | `test_preflight_refuses_network_admin_down` | PASSED |
| 29 | `tests/test_dhcpmove_plan.py` | `test_preflight_refuses_routed_network` | PASSED |
| 30 | `tests/test_dhcpmove_plan.py` | `test_preflight_warns_single_agent_and_flat_vlan` | PASSED |
| 31 | `tests/test_dhcpmove_plan.py` | `test_expected_device_id_uses_short_hostname` | PASSED |
| 32 | `tests/test_dhcpmove_plan.py` | `test_plan_table_two_ips_same_subnet_two_rows` | PASSED |
| 33 | `tests/test_dhcpmove_plan.py` | `test_plan_table_full_uuid_no_truncation` | PASSED |
| 34 | `tests/test_dhcpmove_plan.py` | `test_preflight_table_ips_as_list` | PASSED |
| 35 | `tests/test_dhcpmove_plan.py` | `test_skip_line_printed_for_noop` | PASSED |
| 36 | `tests/test_dhcpmove_plan.py` | `test_all_output_single_stream_order` | PASSED |
| 37 | `tests/test_dhcpmove_plan.py` | `test_impact_warning_isolated_subnet_and_dns` | PASSED |
| 38 | `tests/test_dhcpmove_resume_rollback.py` | `test_resume_same_selection_continues_from_each_step[update_fixed_ips-True-ip_updated-P1]` | PASSED |
| 39 | `tests/test_dhcpmove_resume_rollback.py` | `test_resume_same_selection_continues_from_each_step[remove_agent-True-ip_updated-P2]` | PASSED |
| 40 | `tests/test_dhcpmove_resume_rollback.py` | `test_resume_same_selection_continues_from_each_step[add_agent-True-removed-P3]` | PASSED |
| 41 | `tests/test_dhcpmove_resume_rollback.py` | `test_resume_same_selection_continues_from_each_step[add_agent-False-removed-P4]` | PASSED |
| 42 | `tests/test_dhcpmove_resume_rollback.py` | `test_resume_refuses_other_selection_same_network` | PASSED |
| 43 | `tests/test_dhcpmove_resume_rollback.py` | `test_resume_detects_adoption_by_other_agent` | PASSED |
| 44 | `tests/test_dhcpmove_resume_rollback.py` | `test_lock_prevents_concurrent_run` | PASSED |
| 45 | `tests/test_dhcpmove_resume_rollback.py` | `test_resume_selection_includes_cloud_identity` | PASSED |
| 46 | `tests/test_dhcpmove_resume_rollback.py` | `test_rollback_reverse_order_and_cycles_agent` | PASSED |
| 47 | `tests/test_dhcpmove_resume_rollback.py` | `test_rollback_preview_uses_live_current_ip` | PASSED |
| 48 | `tests/test_dhcpmove_resume_rollback.py` | `test_rollback_reads_journal_before_connect` | PASSED |
| 49 | `tests/test_dhcpmove_resume_rollback.py` | `test_rollback_rejects_schema_1_exit_2` | PASSED |
| 50 | `tests/test_dhcpmove_resume_rollback.py` | `test_journal_tmp_created_0600` | PASSED |
| 51 | `tests/test_dhcpmove_resume_rollback.py` | `test_journal_dir_used_for_rollback_relative_path` | PASSED |
| 52 | `tests/test_dhcpmove_resume_rollback.py` | `test_journal_never_contains_password` | PASSED |
| 53 | `tests/test_ipplan.py` | `test_last_usable_v4_24_is_254` | PASSED |
| 54 | `tests/test_ipplan.py` | `test_last_usable_v4_31_is_last` | PASSED |
| 55 | `tests/test_ipplan.py` | `test_last_usable_v4_32_none` | PASSED |
| 56 | `tests/test_ipplan.py` | `test_pick_skips_vm_port_and_explains` | PASSED |
| 57 | `tests/test_ipplan.py` | `test_pick_skips_aap_ip_and_cidr_range` | PASSED |
| 58 | `tests/test_ipplan.py` | `test_pick_skips_gateway` | PASSED |
| 59 | `tests/test_ipplan.py` | `test_pick_skips_exclude_range` | PASSED |
| 60 | `tests/test_ipplan.py` | `test_pick_reserves_for_other_dhcp_port_in_plan` | PASSED |
| 61 | `tests/test_ipplan.py` | `test_pick_idempotent_self_ip` | PASSED |
| 62 | `tests/test_ipplan.py` | `test_walkdown_runs_not_addresses` | PASSED |
| 63 | `tests/test_netsync.py` | `test_match_skip_when_vlan_and_cidrs_equal` | PASSED |
| 64 | `tests/test_netsync.py` | `test_match_error_vlan_same_cidr_differs` | PASSED |
| 65 | `tests/test_netsync.py` | `test_match_error_cidr_same_vlan_differs` | PASSED |
| 66 | `tests/test_netsync.py` | `test_match_flat_key` | PASSED |
| 67 | `tests/test_netsync.py` | `test_match_refuses_geneve_vxlan_multisegment` | PASSED |
| 68 | `tests/test_netsync.py` | `test_match_reports_existing_metadata_ip_and_pool_warns` | PASSED |
| 69 | `tests/test_netsync.py` | `test_project_map_name_default` | PASSED |
| 70 | `tests/test_netsync.py` | `test_project_map_file_overrides` | PASSED |
| 71 | `tests/test_netsync.py` | `test_project_map_missing_errors_with_hint` | PASSED |
| 72 | `tests/test_netsync.py` | `test_project_map_ambiguous_domain` | PASSED |
| 73 | `tests/test_netsync.py` | `test_attrs_network_copied_fields_incl_mtu` | PASSED |
| 74 | `tests/test_netsync.py` | `test_attrs_mtu_rejected_is_clear_error_nothing_created` | PASSED |
| 75 | `tests/test_netsync.py` | `test_attrs_mtu_heuristic_warn` | PASSED |
| 76 | `tests/test_netsync.py` | `test_attrs_qos_warn_skip` | PASSED |
| 77 | `tests/test_netsync.py` | `test_attrs_subnet_copied_fields_gateway_null_sent` | PASSED |
| 78 | `tests/test_netsync.py` | `test_subnet_pool_is_single_metadata_ip_even_when_dhcp_disabled` | PASSED |
| 79 | `tests/test_netsync.py` | `test_ipv6_subnet_skipped_v6_only_network_skipped` | PASSED |
| 80 | `tests/test_netsync.py` | `test_metadata_ip_default_is_network_plus_4` | PASSED |
| 81 | `tests/test_netsync.py` | `test_metadata_ip_walks_up_over_source_dhcp_port_and_explains` | PASSED |
| 82 | `tests/test_netsync.py` | `test_metadata_ip_skips_source_aap_dest_port_gateway_exclude` | PASSED |
| 83 | `tests/test_netsync.py` | `test_metadata_ip_run_skip_uses_bisect` | PASSED |
| 84 | `tests/test_netsync.py` | `test_metadata_ip_none_errors` | PASSED |
| 85 | `tests/test_netsync.py` | `test_metadata_skip_first_param` | PASSED |
| 86 | `tests/test_netsync.py` | `test_create_subnet_single_pool_yields_metadata_ip` | PASSED |
| 87 | `tests/test_netsync.py` | `test_verify_fails_when_metadata_ip_differs` | PASSED |
| 88 | `tests/test_netsync.py` | `test_verify_pool_only_when_no_distributed_port` | PASSED |
| 89 | `tests/test_netsync.py` | `test_dest_cannot_autoallocate_after_metadata` | PASSED |
| 90 | `tests/test_netsync.py` | `test_preflight_step1_not_done_warns_only` | PASSED |
| 91 | `tests/test_netsync.py` | `test_preflight_same_cloud_refused` | PASSED |
| 92 | `tests/test_netsync.py` | `test_dst_rc_required` | PASSED |
| 93 | `tests/test_netsync.py` | `test_preflight_quota_warn` | PASSED |
| 94 | `tests/test_netsync.py` | `test_apply_writes_network_creating_before_call` | PASSED |
| 95 | `tests/test_netsync.py` | `test_resume_adopts_network_by_tag` | PASSED |
| 96 | `tests/test_netsync.py` | `test_resume_adopts_by_name_when_no_tag_and_empty` | PASSED |
| 97 | `tests/test_netsync.py` | `test_resume_adopts_subnet_by_cidr_checks_pool` | PASSED |
| 98 | `tests/test_netsync.py` | `test_resume_errors_when_dest_resource_deleted` | PASSED |
| 99 | `tests/test_netsync.py` | `test_tags_via_create_or_set_tags_fallback` | PASSED |
| 100 | `tests/test_netsync.py` | `test_rollback_refuses_when_vm_port_present` | PASSED |
| 101 | `tests/test_netsync.py` | `test_rollback_deletes_subnets_then_network_only_tool_created` | PASSED |
| 102 | `tests/test_netsync.py` | `test_rollback_skips_preexisting` | PASSED |
| 103 | `tests/test_netsync.py` | `test_plan_table_columns_full_uuid` | PASSED |
| 104 | `tests/test_netsync.py` | `test_failed_block_lists_created_dest_ids` | PASSED |
| 105 | `tests/test_netsync.py` | `test_journal_never_contains_passwords_two_clouds` | PASSED |
| 106 | `tests/test_netsync.py` | `test_netsync_uses_dhcpmove_moved_ports` * | PASSED |
| 107 | `tests/test_rc.py` | `test_rc_load_kolla_openrc` | PASSED |
| 108 | `tests/test_rc.py` | `test_rc_filters_non_os_vars` | PASSED |
| 109 | `tests/test_rc.py` | `test_rc_prompting_file_without_tty_exits_2` | PASSED |
| 110 | `tests/test_rc.py` | `test_rc_prompting_file_with_tty_uses_getpass` | PASSED |
| 111 | `tests/test_rc.py` | `test_rc_missing_required_var_exits_2` | PASSED |
| 112 | `tests/test_rc.py` | `test_rc_env_fallback_when_no_flag` | PASSED |
| 113 | `tests/test_rc.py` | `test_rc_repr_redacts_password` | PASSED |
| 114 | `tests/test_rc.py` | `test_connect_called_with_explicit_auth_no_yaml_no_env` | PASSED |

\* test bổ sung ngoài danh sách thiết kế.

## Sai khác / cách hiểu so với thiết kế (để Fable review)

| # | Điểm | Đã làm | Lý do |
|---|---|---|---|
| V1 | SDK `add_dhcp_agent_to_network` / `remove_dhcp_agent_from_network` | Wrapper tự gọi `conn.network.post/delete` cùng URL + `exceptions.raise_from_response` | SDK 4.24 `agent.py:add_agent_to_network/remove_agent_from_network` gọi `session.post/delete` với `raise_exc=False` (`proxy.py:210-216`) → 409/404 bị nuốt im lặng; test `test_agent_add_remove_raise_on_http_error` chứng minh |
| V2 | Ext đích | Dùng `extensions()` (1 lần) thay vì `find_extension` từng alias | cùng dữ liệu, ít gọi |
| V3 | Không có `--project`/`--network` | exit 2 | thiết kế không nói; chạy cả cloud là nguy hiểm |
| V4 | `allowed_address_pairs` CIDR > 256 (vd `0.0.0.0/0`) | cắt theo subnet thành 1 range → có thể làm cả subnet "không đặt được" → ERROR `no assignable address` | cách đọc an toàn của "range (a,b)" + "chỉ pair v4 trong CIDR subnet" |
| V5 | Step `error` | Không ghi step `error`; giữ step cuối + `apply.error` (đúng §3.2 "giữ step cuối"); thêm step `applied_api_only` cho `--verify-cmd` fail (§4.2) | |
| V6 | P1 `rev == revision_before` | dùng revision của lần re-get ngay trước PUT (status DOWN/ACTIVE cũng tăng revision); 412 xử lý như 409 → replan 1 lần | CAS If-Match vẫn bảo vệ |
| V7 | "không I/O giữa update và remove" | kiểm fixed_ips bằng response của PUT; `revision_after` ghi cùng step `removed` sau khi remove xong; `removed/added/applied` chỉ ghi SAU khi gọi thành công | crash không bao giờ làm rerun tưởng đã cycle agent |
| V8 | Rollback dhcp-move | thêm preflight: IP cũ đã bị port khác dùng → ERROR exit 3; journal khác cloud (auth_url) → exit 3 | an toàn |
| V9 | net-sync tag | đích thiếu `standard-attr-tag` → ERROR; thiếu `tag-creation` → INFO + `set_tags` | marker là điều kiện rollback/resume |
| V10 | net-sync tính X | loại chính port `network:distributed` của network đích khỏi occupied | nếu không, rerun/match thấy X bị chiếm bởi chính metadata port |
| V11 | net-sync CIDR trùng | chỉ tính network đích trên `--dst-physnet` (flat/vlan); overlay cùng CIDR bỏ qua | §4 "trên physnet1" |
| V12 | net-sync rollback | dry-run gặp từ chối → exit 3; `-y` từ chối → exit 5 (journal `rollback_incomplete`); rollback chỉ dùng `--dst-rc` | |
| V13 | Journal net-sync | lưu thêm `network_attrs`, `subnets[].attrs/tags`; selection có thêm `dst_physnet`, cred project 2 cloud | resume không phụ thuộc đọc lại nguồn |
| V14 | Lock | lock đang giữ → exit 2; lock của PID chết tự gỡ (chỉ POSIX) | |
| V15 | Ctrl-C khi apply | in khối FAILED + exit 4 (journal `apply_incomplete`) thay vì traceback | rerun đúng lệnh là tiếp |
| V16 | rc hỏi mật khẩu | `OS_PASSWORD` user đã export được dùng khi rc để trống | khớp gợi ý "export OS_PASSWORD" |
| V17 | Thứ tự port trong 1 network | theo host agent rồi port id | thiết kế không quy định |
