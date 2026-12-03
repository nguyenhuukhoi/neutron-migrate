# Unit test report — neutron-migrate 2.0.0 (dhcp-move + net-sync)

## Cập nhật 2026-12-03 — quota và IPv6 opt-in

Chạy `.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider`: **199 passed,
3 SDK deprecation warnings, 28.66 s**. Bao gồm quota blocking và `tests/test_ipv6.py`:
dual-stack/IPv6-only, mode detection, AAP/exclude theo family, apply/rerun/rollback,
resume giữ cờ, journal IPv4 cũ, IPv6 bootstrap pool và port DHCP chưa có IPv6.
FakeCloud đã sửa để mô phỏng POST pool rỗng sinh pool mặc định và PUT kích cấp IP metadata,
theo kết quả [lab thật](LAB-TEST-IPV6-20261203.md). Phần dưới là báo cáo lịch sử.

- Ngày: 2026-11-20 (lần 1–2), 2026-11-25 (lần 3–4) · Nhánh `feature/v2-agent-resync` · Người chạy: Opus 5.5 (coder)
- Lần 3–4: sau code review của Fable (1B, 2A, F2–F16), bug lab `OVN Controller Gateway agent` và các bug lab ngày 2026-11-20 (BUG-NS1, BUG-DM1, BUG-DM3, COSM-1, COSM-2, OBS-NS3) và lần chạy lại 2026-11-25 (OBS-DM-6, OBS-NS5, OBS-NS6, OBS-NS7); xem LAB-TEST-*-20261120.md.
- Môi trường: Windows Server 2025, Python 3.14.6 + openstacksdk 4.24.0 (venv `.venv` trong repo).
- Không chạm cloud thật: mọi test dùng `tests/fake_cloud.py` (FakeCloud nguồn OVS + đích OVN); test rc dùng bash thật (Git Bash).
- Tên test giữ đúng bảng traceability của DESIGN-V2 §13.2 / DESIGN-NETSYNC §12; test thêm có đánh dấu `*` (bổ sung lần 1) hoặc `R` (thêm sau review / lab).

## Lệnh nguyên văn

```
.venv\Scripts\python.exe -m pytest -v -p no:cacheprovider tests
```

Kết quả: **160 passed, 3 warnings in 17.96s** (warning là `RemovedInSDK60Warning` của openstacksdk về influxdb, không liên quan).

## Mục review → test

| Mục | Test | Kết quả |
|---|---|---|
| 1B AAP phủ trọn subnet → ERROR | `test_aap_covering_whole_subnet_is_error_issue` | PASSED |
| 1B AAP phủ trọn subnet → ERROR | `test_aap_covering_subnet_is_preflight_error` | PASSED |
| 1B AAP phủ trọn subnet → ERROR | `test_aap_covering_subnet_is_error_source_and_dest` | PASSED |
| 2A/F4 resume khi selection phủ journal; F8 bỏ --no-resume | `test_resume_when_selection_covers_journal_and_info_for_new_networks` | PASSED |
| 2A/F4 resume khi selection phủ journal; F8 bỏ --no-resume | `test_resume_refuses_selection_not_covering_journal` | PASSED |
| 2A/F4 resume khi selection phủ journal; F8 bỏ --no-resume | `test_resume_refuses_other_selection_same_network` | PASSED |
| 2A/F4 resume khi selection phủ journal; F8 bỏ --no-resume | `test_resume_netsync_when_selection_covers_journal` | PASSED |
| F2 --down-timeout | `test_p2_down_timeout_warns_and_adds` | PASSED |
| F3 rollback net-sync bị từ chối → exit 3 | `test_rollback_refuses_when_vm_port_present` | PASSED |
| F3 rollback net-sync bị từ chối → exit 3 | `test_rollback_partial_delete_marks_incomplete` | PASSED |
| F3 rollback net-sync bị từ chối → exit 3 | `test_rollback_refusal_after_partial_delete_is_incomplete` | PASSED |
| F5 adopt-by-name lệch 120 s + gợi ý | `test_resume_adopt_by_name_tolerates_clock_skew` | PASSED |
| F5 adopt-by-name lệch 120 s + gợi ý | `test_resume_adopt_by_name_refused_prints_tag_hint` | PASSED |
| F6 luôn in PLAN | `test_plan_table_printed_when_nothing_changes` | PASSED |
| F7 Ctrl-C trong --pause | `test_ctrl_c_in_pause_is_failed_exit_4` | PASSED |
| F9 rollback PUT chưa gửi | `test_rollback_unsent_put_restored_without_cycle` | PASSED |
| F10 gợi ý tay sau 409-on-add | `test_verify_timeout_after_409_add_suggests_manual_cycle` | PASSED |
| F11 host_route nexthop | `test_host_route_nexthop_on_source_service_port_warns` | PASSED |
| F12 trùng short hostname | `test_preflight_refuses_agents_sharing_short_hostname` | PASSED |
| F13 --heartbeat-max-age | `test_heartbeat_max_age_option` | PASSED |
| F14 stderr bash trong lỗi rc | `test_rc_bash_error_includes_redacted_stderr` | PASSED |
| F15 journal thiếu key → exit 2 | `test_journal_load_missing_keys_exit_2` | PASSED |
| F16 retry GET 5xx/kết nối | `test_read_calls_retry_transient_errors_writes_do_not` | PASSED |
| Lab: OVN Controller Gateway agent | `test_ovn_gateway_chassis_counts_as_ovn` | PASSED |
| Lab BUG-NS1 tags trong POST bị 400 | `test_tags_via_create_or_set_tags_fallback` | PASSED |
| Lab BUG-NS1 tags trong POST bị 400 | `test_post_with_tags_rejected_by_dest_like_kolla_2026_1` | PASSED |
| Lab BUG-NS1 tags trong POST bị 400 | `test_resume_after_crash_between_subnet_create_and_set_tags` | PASSED |
| Lab BUG-NS1 tags trong POST bị 400 | `test_resume_adopts_by_name_when_no_tag_and_empty` | PASSED |
| Lab BUG-NS1 tags trong POST bị 400 | `test_rollback_of_untagged_just_created_network_refused_with_hint` | PASSED |
| Lab BUG-DM1 403 trước apply → exit 3 | `test_member_credentials_403_on_hosting_api_is_preflight_error` | PASSED |
| Lab BUG-DM1 403 trước apply → exit 3 | `test_netsync_403_in_preflight_is_error` | PASSED |
| Lab BUG-DM3 getpass EOF → exit 2 | `test_rc_prompting_file_tty_eof_exits_2` | PASSED |
| Lab BUG-DM3 getpass EOF → exit 2 | `test_rc_prompt_eof_through_cli_exit_2` | PASSED |
| Lab COSM-1 tên lớp lặp | `test_err_text_has_class_name_once` | PASSED |
| Lab COSM-2 gap khi resume | `test_resume_gap_not_measured_from_old_removed_at` | PASSED |
| Lab OBS-NS3 MTU bị từ chối → exit 3 | `test_attrs_mtu_rejected_is_clear_error_nothing_created` | PASSED |
| Lab OBS-NS3 MTU bị từ chối → exit 3 | `test_mtu_rejected_after_other_network_created_is_apply_incomplete` | PASSED |
| Lab OBS-NS3 MTU bị từ chối → exit 3 | `test_rollback_network_creating_deletes_only_its_own_tagged_network` | PASSED |
| Lab rerun OBS-DM-6/OBS-NS6 agent list rỗng = không admin | `test_member_credentials_empty_agent_list_is_admin_error` | PASSED |
| Lab rerun OBS-DM-6/OBS-NS6 agent list rỗng = không admin | `test_netsync_member_dest_no_bogus_ovn_warn` | PASSED |
| Lab rerun OBS-NS5 provider ẩn | `test_hidden_provider_attributes_mean_member_source_creds` | PASSED |
| Lab rerun OBS-NS7 subnet không dns_nameservers | `test_subnet_without_dns_nameservers_warns_in_dry_run` | PASSED |
| Case thiếu (reviewer) | `test_rollback_from_apply_incomplete_at_removed_and_added` | PASSED |
| Case thiếu (reviewer) | `test_missing_provider_or_tag_extension_errors` | PASSED |
| Case thiếu (reviewer) | `test_vlan_transparent_requires_dest_extension` | PASSED |
| Case thiếu (reviewer) | `test_routed_subnet_refused` | PASSED |
| Case thiếu (reviewer) | `test_dns_domain_warn_when_dest_lacks_extension` | PASSED |
| Case thiếu (reviewer) | `test_mtu_mismatch_after_create_fails_verify` | PASSED |
| Case thiếu (reviewer) | `test_create_network_409_vlan_in_use_then_rerun` | PASSED |
| Case thiếu (reviewer) | `test_port_with_ips_on_two_v4_subnets` | PASSED |
| Case thiếu (reviewer) | `test_exclude_option_changes_plan` | PASSED |

## Từng case

| # | File | Test | Kết quả |
|---|---|---|---|
| 1 | `tests/test_cli_ops.py` | `test_exit_codes` | PASSED |
| 2 | `tests/test_cli_ops.py` | `test_neutron_ops_calls_match_sdk_signatures` * | PASSED |
| 3 | `tests/test_cli_ops.py` | `test_agent_add_remove_raise_on_http_error` * | PASSED |
| 4 | `tests/test_cli_ops.py` | `test_fake_cloud_matches_neutron_ops_interface` * | PASSED |
| 5 | `tests/test_cli_ops.py` | `test_redact_and_issue_table` * | PASSED |
| 6 | `tests/test_cli_ops.py` | `test_read_calls_retry_transient_errors_writes_do_not` R | PASSED |
| 7 | `tests/test_cli_ops.py` | `test_member_credentials_403_on_hosting_api_is_preflight_error` R | PASSED |
| 8 | `tests/test_cli_ops.py` | `test_netsync_403_in_preflight_is_error` R | PASSED |
| 9 | `tests/test_cli_ops.py` | `test_member_credentials_empty_agent_list_is_admin_error` R | PASSED |
| 10 | `tests/test_cli_ops.py` | `test_netsync_member_dest_no_bogus_ovn_warn` R | PASSED |
| 11 | `tests/test_dhcpmove_apply.py` | `test_apply_order_update_remove_add_verify` | PASSED |
| 12 | `tests/test_dhcpmove_apply.py` | `test_apply_writes_ip_updated_before_update_call` | PASSED |
| 13 | `tests/test_dhcpmove_apply.py` | `test_apply_uses_if_revision` | PASSED |
| 14 | `tests/test_dhcpmove_apply.py` | `test_apply_never_two_agents_same_network_concurrently` | PASSED |
| 15 | `tests/test_dhcpmove_apply.py` | `test_pause_between_ports` | PASSED |
| 16 | `tests/test_dhcpmove_apply.py` | `test_add_409_same_agent_treated_as_success` | PASSED |
| 17 | `tests/test_dhcpmove_apply.py` | `test_third_agent_adopts_reserved_port_fails_before_add` | PASSED |
| 18 | `tests/test_dhcpmove_apply.py` | `test_verify_requires_device_id_host_status_fixed_ips_hosting_no_reserved` | PASSED |
| 19 | `tests/test_dhcpmove_apply.py` | `test_verify_timeout_marks_error_exit_4` | PASSED |
| 20 | `tests/test_dhcpmove_apply.py` | `test_verify_cmd_template_and_failure` | PASSED |
| 21 | `tests/test_dhcpmove_apply.py` | `test_gap_seconds_recorded` | PASSED |
| 22 | `tests/test_dhcpmove_apply.py` | `test_conflict_409_replans_once_then_fails` | PASSED |
| 23 | `tests/test_dhcpmove_apply.py` | `test_failed_block_fields` | PASSED |
| 24 | `tests/test_dhcpmove_plan.py` | `test_dry_run_plans_last_ips` * | PASSED |
| 25 | `tests/test_dhcpmove_plan.py` | `test_second_run_plans_nothing` | PASSED |
| 26 | `tests/test_dhcpmove_plan.py` | `test_ipv6_subnet_skipped_with_warning_not_error` | PASSED |
| 27 | `tests/test_dhcpmove_plan.py` | `test_project_403_falls_back_to_ids` | PASSED |
| 28 | `tests/test_dhcpmove_plan.py` | `test_network_name_resolved_after_project_filter` | PASSED |
| 29 | `tests/test_dhcpmove_plan.py` | `test_ports_queried_per_network` | PASSED |
| 30 | `tests/test_dhcpmove_plan.py` | `test_preflight_refuses_stale_reserved_port` | PASSED |
| 31 | `tests/test_dhcpmove_plan.py` | `test_preflight_refuses_dead_or_admin_down_agent` | PASSED |
| 32 | `tests/test_dhcpmove_plan.py` | `test_preflight_refuses_orphan_dhcp_port` | PASSED |
| 33 | `tests/test_dhcpmove_plan.py` | `test_preflight_refuses_network_admin_down` | PASSED |
| 34 | `tests/test_dhcpmove_plan.py` | `test_preflight_refuses_routed_network` | PASSED |
| 35 | `tests/test_dhcpmove_plan.py` | `test_preflight_warns_single_agent_and_flat_vlan` | PASSED |
| 36 | `tests/test_dhcpmove_plan.py` | `test_expected_device_id_uses_short_hostname` | PASSED |
| 37 | `tests/test_dhcpmove_plan.py` | `test_plan_table_two_ips_same_subnet_two_rows` | PASSED |
| 38 | `tests/test_dhcpmove_plan.py` | `test_plan_table_full_uuid_no_truncation` | PASSED |
| 39 | `tests/test_dhcpmove_plan.py` | `test_preflight_table_ips_as_list` | PASSED |
| 40 | `tests/test_dhcpmove_plan.py` | `test_skip_line_printed_for_noop` | PASSED |
| 41 | `tests/test_dhcpmove_plan.py` | `test_all_output_single_stream_order` | PASSED |
| 42 | `tests/test_dhcpmove_plan.py` | `test_impact_warning_isolated_subnet_and_dns` | PASSED |
| 43 | `tests/test_dhcpmove_plan.py` | `test_aap_covering_subnet_is_preflight_error` R | PASSED |
| 44 | `tests/test_dhcpmove_resume_rollback.py` | `test_resume_same_selection_continues_from_each_step[update_fixed_ips-True-ip_updated-P1]` | PASSED |
| 45 | `tests/test_dhcpmove_resume_rollback.py` | `test_resume_same_selection_continues_from_each_step[remove_agent-True-ip_updated-P2]` | PASSED |
| 46 | `tests/test_dhcpmove_resume_rollback.py` | `test_resume_same_selection_continues_from_each_step[add_agent-True-removed-P3]` | PASSED |
| 47 | `tests/test_dhcpmove_resume_rollback.py` | `test_resume_same_selection_continues_from_each_step[add_agent-False-removed-P4]` | PASSED |
| 48 | `tests/test_dhcpmove_resume_rollback.py` | `test_resume_refuses_other_selection_same_network` | PASSED |
| 49 | `tests/test_dhcpmove_resume_rollback.py` | `test_resume_detects_adoption_by_other_agent` | PASSED |
| 50 | `tests/test_dhcpmove_resume_rollback.py` | `test_lock_prevents_concurrent_run` | PASSED |
| 51 | `tests/test_dhcpmove_resume_rollback.py` | `test_resume_selection_includes_cloud_identity` | PASSED |
| 52 | `tests/test_dhcpmove_resume_rollback.py` | `test_rollback_reverse_order_and_cycles_agent` | PASSED |
| 53 | `tests/test_dhcpmove_resume_rollback.py` | `test_rollback_preview_uses_live_current_ip` | PASSED |
| 54 | `tests/test_dhcpmove_resume_rollback.py` | `test_rollback_reads_journal_before_connect` | PASSED |
| 55 | `tests/test_dhcpmove_resume_rollback.py` | `test_rollback_rejects_schema_1_exit_2` | PASSED |
| 56 | `tests/test_dhcpmove_resume_rollback.py` | `test_journal_tmp_created_0600` | PASSED |
| 57 | `tests/test_dhcpmove_resume_rollback.py` | `test_journal_dir_used_for_rollback_relative_path` | PASSED |
| 58 | `tests/test_dhcpmove_resume_rollback.py` | `test_journal_never_contains_password` | PASSED |
| 59 | `tests/test_dhcpmove_resume_rollback.py` | `test_resume_when_selection_covers_journal_and_info_for_new_networks` R | PASSED |
| 60 | `tests/test_dhcpmove_resume_rollback.py` | `test_resume_refuses_selection_not_covering_journal` R | PASSED |
| 61 | `tests/test_dhcpmove_resume_rollback.py` | `test_journal_load_missing_keys_exit_2` R | PASSED |
| 62 | `tests/test_dhcpmove_review.py` | `test_p2_down_timeout_warns_and_adds` R | PASSED |
| 63 | `tests/test_dhcpmove_review.py` | `test_ctrl_c_in_pause_is_failed_exit_4` R | PASSED |
| 64 | `tests/test_dhcpmove_review.py` | `test_rollback_from_apply_incomplete_at_removed_and_added` R | PASSED |
| 65 | `tests/test_dhcpmove_review.py` | `test_rollback_unsent_put_restored_without_cycle` R | PASSED |
| 66 | `tests/test_dhcpmove_review.py` | `test_verify_timeout_after_409_add_suggests_manual_cycle` R | PASSED |
| 67 | `tests/test_dhcpmove_review.py` | `test_preflight_refuses_agents_sharing_short_hostname` R | PASSED |
| 68 | `tests/test_dhcpmove_review.py` | `test_heartbeat_max_age_option` R | PASSED |
| 69 | `tests/test_dhcpmove_review.py` | `test_plan_table_printed_when_nothing_changes` R | PASSED |
| 70 | `tests/test_dhcpmove_review.py` | `test_port_with_ips_on_two_v4_subnets` R | PASSED |
| 71 | `tests/test_dhcpmove_review.py` | `test_exclude_option_changes_plan` R | PASSED |
| 72 | `tests/test_dhcpmove_review.py` | `test_err_text_has_class_name_once` R | PASSED |
| 73 | `tests/test_dhcpmove_review.py` | `test_resume_gap_not_measured_from_old_removed_at` R | PASSED |
| 74 | `tests/test_ipplan.py` | `test_last_usable_v4_24_is_254` | PASSED |
| 75 | `tests/test_ipplan.py` | `test_last_usable_v4_31_is_last` | PASSED |
| 76 | `tests/test_ipplan.py` | `test_last_usable_v4_32_none` | PASSED |
| 77 | `tests/test_ipplan.py` | `test_pick_skips_vm_port_and_explains` | PASSED |
| 78 | `tests/test_ipplan.py` | `test_pick_skips_aap_ip_and_cidr_range` | PASSED |
| 79 | `tests/test_ipplan.py` | `test_pick_skips_gateway` | PASSED |
| 80 | `tests/test_ipplan.py` | `test_pick_skips_exclude_range` | PASSED |
| 81 | `tests/test_ipplan.py` | `test_pick_reserves_for_other_dhcp_port_in_plan` | PASSED |
| 82 | `tests/test_ipplan.py` | `test_pick_idempotent_self_ip` | PASSED |
| 83 | `tests/test_ipplan.py` | `test_walkdown_runs_not_addresses` | PASSED |
| 84 | `tests/test_ipplan.py` | `test_aap_covering_whole_subnet_is_error_issue` R | PASSED |
| 85 | `tests/test_netsync.py` | `test_match_skip_when_vlan_and_cidrs_equal` | PASSED |
| 86 | `tests/test_netsync.py` | `test_match_error_vlan_same_cidr_differs` | PASSED |
| 87 | `tests/test_netsync.py` | `test_match_error_cidr_same_vlan_differs` | PASSED |
| 88 | `tests/test_netsync.py` | `test_match_flat_key` | PASSED |
| 89 | `tests/test_netsync.py` | `test_match_refuses_geneve_vxlan_multisegment` | PASSED |
| 90 | `tests/test_netsync.py` | `test_match_reports_existing_metadata_ip_and_pool_warns` | PASSED |
| 91 | `tests/test_netsync.py` | `test_project_map_name_default` | PASSED |
| 92 | `tests/test_netsync.py` | `test_project_map_file_overrides` | PASSED |
| 93 | `tests/test_netsync.py` | `test_project_map_missing_errors_with_hint` | PASSED |
| 94 | `tests/test_netsync.py` | `test_project_map_ambiguous_domain` | PASSED |
| 95 | `tests/test_netsync.py` | `test_attrs_network_copied_fields_incl_mtu` | PASSED |
| 96 | `tests/test_netsync.py` | `test_attrs_mtu_rejected_is_clear_error_nothing_created` | PASSED |
| 97 | `tests/test_netsync.py` | `test_mtu_rejected_after_other_network_created_is_apply_incomplete` R | PASSED |
| 98 | `tests/test_netsync.py` | `test_attrs_mtu_heuristic_warn` | PASSED |
| 99 | `tests/test_netsync.py` | `test_attrs_qos_warn_skip` | PASSED |
| 100 | `tests/test_netsync.py` | `test_attrs_subnet_copied_fields_gateway_null_sent` | PASSED |
| 101 | `tests/test_netsync.py` | `test_subnet_pool_is_single_metadata_ip_even_when_dhcp_disabled` | PASSED |
| 102 | `tests/test_netsync.py` | `test_ipv6_subnet_skipped_v6_only_network_skipped` | PASSED |
| 103 | `tests/test_netsync.py` | `test_metadata_ip_default_is_network_plus_4` | PASSED |
| 104 | `tests/test_netsync.py` | `test_metadata_ip_walks_up_over_source_dhcp_port_and_explains` | PASSED |
| 105 | `tests/test_netsync.py` | `test_metadata_ip_skips_source_aap_dest_port_gateway_exclude` | PASSED |
| 106 | `tests/test_netsync.py` | `test_metadata_ip_run_skip_uses_bisect` | PASSED |
| 107 | `tests/test_netsync.py` | `test_metadata_ip_none_errors` | PASSED |
| 108 | `tests/test_netsync.py` | `test_metadata_skip_first_param` | PASSED |
| 109 | `tests/test_netsync.py` | `test_create_subnet_single_pool_yields_metadata_ip` | PASSED |
| 110 | `tests/test_netsync.py` | `test_verify_fails_when_metadata_ip_differs` | PASSED |
| 111 | `tests/test_netsync.py` | `test_verify_pool_only_when_no_distributed_port` | PASSED |
| 112 | `tests/test_netsync.py` | `test_dest_cannot_autoallocate_after_metadata` | PASSED |
| 113 | `tests/test_netsync.py` | `test_preflight_step1_not_done_warns_only` | PASSED |
| 114 | `tests/test_netsync.py` | `test_preflight_same_cloud_refused` | PASSED |
| 115 | `tests/test_netsync.py` | `test_dst_rc_required` | PASSED |
| 116 | `tests/test_netsync.py` | `test_preflight_quota_warn` | PASSED |
| 117 | `tests/test_netsync.py` | `test_apply_writes_network_creating_before_call` | PASSED |
| 118 | `tests/test_netsync.py` | `test_resume_adopts_network_by_tag` | PASSED |
| 119 | `tests/test_netsync.py` | `test_resume_adopts_by_name_when_no_tag_and_empty` | PASSED |
| 120 | `tests/test_netsync.py` | `test_resume_adopts_subnet_by_cidr_checks_pool` | PASSED |
| 121 | `tests/test_netsync.py` | `test_resume_errors_when_dest_resource_deleted` | PASSED |
| 122 | `tests/test_netsync.py` | `test_tags_via_create_or_set_tags_fallback` | PASSED |
| 123 | `tests/test_netsync.py` | `test_post_with_tags_rejected_by_dest_like_kolla_2026_1` R | PASSED |
| 124 | `tests/test_netsync.py` | `test_resume_after_crash_between_subnet_create_and_set_tags` R | PASSED |
| 125 | `tests/test_netsync.py` | `test_rollback_refuses_when_vm_port_present` | PASSED |
| 126 | `tests/test_netsync.py` | `test_rollback_deletes_subnets_then_network_only_tool_created` | PASSED |
| 127 | `tests/test_netsync.py` | `test_rollback_skips_preexisting` | PASSED |
| 128 | `tests/test_netsync.py` | `test_plan_table_columns_full_uuid` | PASSED |
| 129 | `tests/test_netsync.py` | `test_failed_block_lists_created_dest_ids` | PASSED |
| 130 | `tests/test_netsync.py` | `test_journal_never_contains_passwords_two_clouds` | PASSED |
| 131 | `tests/test_netsync.py` | `test_netsync_uses_dhcpmove_moved_ports` * | PASSED |
| 132 | `tests/test_netsync.py` | `test_aap_covering_subnet_is_error_source_and_dest` R | PASSED |
| 133 | `tests/test_netsync.py` | `test_resume_netsync_when_selection_covers_journal` R | PASSED |
| 134 | `tests/test_netsync_review.py` | `test_rollback_partial_delete_marks_incomplete` R | PASSED |
| 135 | `tests/test_netsync_review.py` | `test_rollback_refusal_after_partial_delete_is_incomplete` R | PASSED |
| 136 | `tests/test_netsync_review.py` | `test_resume_adopt_by_name_tolerates_clock_skew` R | PASSED |
| 137 | `tests/test_netsync_review.py` | `test_resume_adopt_by_name_refused_prints_tag_hint` R | PASSED |
| 138 | `tests/test_netsync_review.py` | `test_host_route_nexthop_on_source_service_port_warns` R | PASSED |
| 139 | `tests/test_netsync_review.py` | `test_missing_provider_or_tag_extension_errors` R | PASSED |
| 140 | `tests/test_netsync_review.py` | `test_vlan_transparent_requires_dest_extension` R | PASSED |
| 141 | `tests/test_netsync_review.py` | `test_routed_subnet_refused` R | PASSED |
| 142 | `tests/test_netsync_review.py` | `test_dns_domain_warn_when_dest_lacks_extension` R | PASSED |
| 143 | `tests/test_netsync_review.py` | `test_mtu_mismatch_after_create_fails_verify` R | PASSED |
| 144 | `tests/test_netsync_review.py` | `test_create_network_409_vlan_in_use_then_rerun` R | PASSED |
| 145 | `tests/test_netsync_review.py` | `test_ovn_gateway_chassis_counts_as_ovn` R | PASSED |
| 146 | `tests/test_netsync_review.py` | `test_rollback_of_untagged_just_created_network_refused_with_hint` R | PASSED |
| 147 | `tests/test_netsync_review.py` | `test_rollback_network_creating_deletes_only_its_own_tagged_network` R | PASSED |
| 148 | `tests/test_netsync_review.py` | `test_hidden_provider_attributes_mean_member_source_creds` R | PASSED |
| 149 | `tests/test_netsync_review.py` | `test_subnet_without_dns_nameservers_warns_in_dry_run` R | PASSED |
| 150 | `tests/test_rc.py` | `test_rc_load_kolla_openrc` | PASSED |
| 151 | `tests/test_rc.py` | `test_rc_filters_non_os_vars` | PASSED |
| 152 | `tests/test_rc.py` | `test_rc_prompting_file_without_tty_exits_2` | PASSED |
| 153 | `tests/test_rc.py` | `test_rc_prompting_file_with_tty_uses_getpass` | PASSED |
| 154 | `tests/test_rc.py` | `test_rc_missing_required_var_exits_2` | PASSED |
| 155 | `tests/test_rc.py` | `test_rc_env_fallback_when_no_flag` | PASSED |
| 156 | `tests/test_rc.py` | `test_rc_repr_redacts_password` | PASSED |
| 157 | `tests/test_rc.py` | `test_connect_called_with_explicit_auth_no_yaml_no_env` | PASSED |
| 158 | `tests/test_rc.py` | `test_rc_bash_error_includes_redacted_stderr` R | PASSED |
| 159 | `tests/test_rc.py` | `test_rc_prompting_file_tty_eof_exits_2` R | PASSED |
| 160 | `tests/test_rc.py` | `test_rc_prompt_eof_through_cli_exit_2` R | PASSED |

`*` bổ sung lần 1 ngoài danh sách thiết kế · `R` thêm sau code review / lab test.

## Sai khác / cách hiểu so với thiết kế (để Fable review)

| # | Điểm | Đã làm | Lý do |
|---|---|---|---|
| V1 | SDK `add_dhcp_agent_to_network` / `remove_dhcp_agent_from_network` | Wrapper tự gọi `conn.network.post/delete` cùng URL + `exceptions.raise_from_response` | SDK 4.24 `agent.py:add_agent_to_network/remove_agent_from_network` gọi `session.post/delete` với `raise_exc=False` (`proxy.py:210-216`) → 409/404 bị nuốt im lặng; test `test_agent_add_remove_raise_on_http_error` chứng minh |
| V2 | Ext đích | Dùng `extensions()` (1 lần) thay vì `find_extension` từng alias | cùng dữ liệu, ít gọi |
| V3 | Không có `--project`/`--network` | exit 2 | thiết kế không nói; chạy cả cloud là nguy hiểm |
| V4 | `allowed_address_pairs` CIDR > 256 | **Sau review (1B):** CIDR chứa trọn subnet (vd `0.0.0.0/0`) → preflight ERROR nêu port/AAP; CIDR nhỏ hơn subnet → range bị chiếm | user chốt 1B |
| V5 | Step `error` | Không ghi step `error`; giữ step cuối + `apply.error` (đúng §3.2 "giữ step cuối"); thêm step `applied_api_only` cho `--verify-cmd` fail (§4.2) | |
| V6 | P1 `rev == revision_before` | dùng revision của lần re-get ngay trước PUT (status DOWN/ACTIVE cũng tăng revision); 412 xử lý như 409 → replan 1 lần | CAS If-Match vẫn bảo vệ |
| V7 | "không I/O giữa update và remove" | kiểm fixed_ips bằng response của PUT; `revision_after` ghi cùng step `removed` sau khi remove xong; `removed/added/applied` chỉ ghi SAU khi gọi thành công | crash không bao giờ làm rerun tưởng đã cycle agent |
| V8 | Rollback dhcp-move | thêm preflight: IP cũ đã bị port khác dùng → ERROR exit 3; journal khác cloud (auth_url) → exit 3 | an toàn |
| V9 | net-sync tag | đích thiếu `standard-attr-tag` → ERROR; thiếu `tag-creation` → INFO + `set_tags` | marker là điều kiện rollback/resume |
| V10 | net-sync tính X | loại chính port `network:distributed` của network đích khỏi occupied | nếu không, rerun/match thấy X bị chiếm bởi chính metadata port |
| V11 | net-sync CIDR trùng | chỉ tính network đích trên `--dst-physnet` (flat/vlan); overlay cùng CIDR bỏ qua | §4 "trên physnet1" |
| V12 | net-sync rollback | **Sau review (F3):** từ chối → exit 3, status journal không đổi; exit 5 `rollback_incomplete` chỉ khi đã xóa một phần; rollback chỉ dùng `--dst-rc` | |
| V13 | Journal net-sync | lưu thêm `network_attrs`, `subnets[].attrs/tags`; selection có thêm `dst_physnet`, cred project 2 cloud; **sau review (2A)** resume đòi cùng `--metadata-skip-first`, `--dst-physnet`, sha256 project-map ngoài cloud + `--exclude` | đổi các tham số đó là đổi thứ sẽ tạo |
| V14 | Lock | lock đang giữ → exit 2; lock của PID chết tự gỡ (chỉ POSIX) | |
| V15 | Ctrl-C khi apply | in khối FAILED + exit 4 (journal `apply_incomplete`) thay vì traceback | rerun đúng lệnh là tiếp |
| V16 | rc hỏi mật khẩu | `OS_PASSWORD` user đã export được dùng khi rc để trống | khớp gợi ý "export OS_PASSWORD" |
| V17 | Thứ tự port trong 1 network | theo host agent rồi port id | thiết kế không quy định |
| V18 | Retry đọc (F16) | 3 lần thử lại (backoff 1, 2, 4 s) cho GET/list khi 5xx hoặc lỗi kết nối; ghi không thử lại | |
| V19 | P2 OVN (bug lab) | đích là OVN nếu có `OVN Controller agent` hoặc `OVN Controller Gateway agent` sống; WARN riêng khi thiếu `OVN Metadata agent`/`OVN Neutron agent` | kolla AIO chỉ báo Gateway agent |
| V20 | Tags (lab BUG-NS1) | không bao giờ gửi `tags` trong POST, luôn `set_tags` sau create (bỏ nhánh `tag-creation`); rollback gặp network chưa tag do lần chạy dở tạo → từ chối + gợi ý | Neutron 28.0.3 khai báo `tag-creation` nhưng trả 400 |
| V21 | Create đầu tiên bị từ chối (lab OBS-NS3) | exit 3 + journal `aborted` thay vì exit 4 `apply_incomplete` khi journal chưa tạo gì | thiết kế S12 nói "ERROR rõ ràng, không tạo gì" |
| V22 | 403 (lab BUG-DM1) | mọi `ForbiddenException` lọt tới tầng lệnh → ERROR exit 3; 403 trong lúc apply vẫn do engine xử lý (FAILED, exit 4/5) | |
| V23 | Nhận diện không-admin (lab rerun OBS-DM-6/NS5/NS6) | ngoài 403: `GET /agents` rỗng (dhcp-move: không DHCP agent; net-sync: không agent nào) và network nguồn có `provider:*` toàn null đều coi là thiếu quyền admin → ERROR exit 3. Không kiểm role trong token (tránh báo sai với role admin tùy biến) | |
