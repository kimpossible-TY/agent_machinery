# Offline verification evidence

Run: 2026-11-15T05:33:16.273794+00:00

Platform: macOS-27.0.1-arm64-arm-64bit-Mach-O; Python 3.15.2

Command: `python3 -I -B tests/test_runner.py`

Exit code: 0

35 tests; includes an eight-process CLI claim race (one winner, seven duplicate rejections).

All writable test fixtures were under this project’s `.test-work/` and were removed. No production `state/` was created. Logical tick timeout was tested; external process timeout was not.

```text
test_aggregation_verification_and_unique_reports_required (__main__.RunnerTests.test_aggregation_verification_and_unique_reports_required) ... ok
test_atomic_publication_exposes_only_complete_json (__main__.RunnerTests.test_atomic_publication_exposes_only_complete_json) ... ok
test_both_fixture_hashes_are_pinned_before_claim (__main__.RunnerTests.test_both_fixture_hashes_are_pinned_before_claim) ... ok
test_claim_identity_mismatch_hides_result (__main__.RunnerTests.test_claim_identity_mismatch_hides_result) ... ok
test_claim_only_is_incomplete_and_never_retried (__main__.RunnerTests.test_claim_only_is_incomplete_and_never_retried) ... ok
test_cli_only_allows_fixed_id_and_operations (__main__.RunnerTests.test_cli_only_allows_fixed_id_and_operations) ... ok
test_cli_rejects_commands_paths_projects_and_env (__main__.RunnerTests.test_cli_rejects_commands_paths_projects_and_env) ... ok
test_cli_run_result_and_duplicate_exit_codes (__main__.RunnerTests.test_cli_run_result_and_duplicate_exit_codes) ... ok
test_concurrent_process_claim_has_exactly_one_winner (__main__.RunnerTests.test_concurrent_process_claim_has_exactly_one_winner) ... ok
test_crash_after_link_with_temp_alias_is_rejected (__main__.RunnerTests.test_crash_after_link_with_temp_alias_is_rejected) ... ok
test_environment_cannot_select_project_or_scenario (__main__.RunnerTests.test_environment_cannot_select_project_or_scenario) ... ok
test_every_identity_field_and_result_shape_checked (__main__.RunnerTests.test_every_identity_field_and_result_shape_checked) ... ok
test_failure_records_terminal_and_preserves_claim (__main__.RunnerTests.test_failure_records_terminal_and_preserves_claim) ... ok
test_fixture_hashes_checked_again_when_reading (__main__.RunnerTests.test_fixture_hashes_checked_again_when_reading) ... ok
test_fsync_failure_before_publication_leaves_no_terminal (__main__.RunnerTests.test_fsync_failure_before_publication_leaves_no_terminal) ... ok
test_group_writable_fixture_rejected (__main__.RunnerTests.test_group_writable_fixture_rejected) ... ok
test_hardlinked_fixture_rejected (__main__.RunnerTests.test_hardlinked_fixture_rejected) ... ok
test_incomplete_mock_is_failed (__main__.RunnerTests.test_incomplete_mock_is_failed) ... ok
test_interruption_during_execution_leaves_incomplete (__main__.RunnerTests.test_interruption_during_execution_leaves_incomplete) ... ok
test_missing_fixture_is_not_success (__main__.RunnerTests.test_missing_fixture_is_not_success) ... ok
test_no_findings_requires_all_reports (__main__.RunnerTests.test_no_findings_requires_all_reports) ... ok
test_oversize_and_special_file_rejected (__main__.RunnerTests.test_oversize_and_special_file_rejected) ... ok
test_partial_or_duplicate_key_json_never_displayed (__main__.RunnerTests.test_partial_or_duplicate_key_json_never_displayed) ... ok
test_publication_never_overwrites_existing_result (__main__.RunnerTests.test_publication_never_overwrites_existing_result) ... ok
test_read_only_status_before_run (__main__.RunnerTests.test_read_only_status_before_run) ... ok
test_result_publication_failure_is_not_reported_as_success (__main__.RunnerTests.test_result_publication_failure_is_not_reported_as_success) ... ok
test_result_state_count_and_verdict_invariants (__main__.RunnerTests.test_result_state_count_and_verdict_invariants) ... ok
test_static_examples_match_pinned_runtime_contract (__main__.RunnerTests.test_static_examples_match_pinned_runtime_contract) ... ok
test_success_round_trip_and_deterministic_output (__main__.RunnerTests.test_success_round_trip_and_deterministic_output) ... ok
test_symlinked_fixture_rejected (__main__.RunnerTests.test_symlinked_fixture_rejected) ... ok
test_symlinked_result_rejected (__main__.RunnerTests.test_symlinked_result_rejected) ... ok
test_symlinked_state_directory_rejected (__main__.RunnerTests.test_symlinked_state_directory_rejected) ... ok
test_timeout_records_terminal_without_real_wait (__main__.RunnerTests.test_timeout_records_terminal_without_real_wait) ... ok
test_unexpected_mock_exception_records_failed (__main__.RunnerTests.test_unexpected_mock_exception_records_failed) ... ok
test_unknown_request_has_no_side_effects (__main__.RunnerTests.test_unknown_request_has_no_side_effects) ... ok

----------------------------------------------------------------------
Ran 35 tests in 1.184s

OK
```
