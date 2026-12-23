# dispatch — use cases and how each one is covered

Scope: `dispatch` is both a **service** (control plane + agents) and an importable **library**
(`Manager`, `scheduler`, `runner`, `Store`). This document is the contract: every row is either
covered by a named test or explicitly out of scope. When a use case is added, add it here first.

Verification for the whole table: `python3 -m pytest` → **full suite passed, 100 % coverage**;
the `pyproject.toml` gate is 95%, and the current suite remains at 100%.

## Actors

| Actor | Entry point |
|---|---|
| coding agent / LLM harness | MCP stdio tools `submit / status / cancel / retry / hosts` |
| human operator | `dispatch` CLI (`run`, `jobs`, `logs`, `hosts`, …), dashboard `:8129` |
| CI / script | `dispatch run` exit code + HTTP `/v1/*` |
| worker host | `dispatch-agent` (systemd unit or docker container) |
| another program | import `dispatch.server.Manager`, `dispatch.scheduler`, `dispatch.runner` |

## 1. Submit & placement

| # | Use case | Served by | Covered by |
|---|---|---|---|
| U1 | Submit a Linux job (Python/Rust/Node/Gradle) with image + argv | `POST /v1/jobs`, `runner.run_job` | `test_submit_requires_fields`, `test_run_remote_job_syncs_then_waits`, E2E runs |
| U2 | Same job submitted twice → instant cached result (log replayed) | result cache keyed by tree/cmd/image/needs | `test_result_cache_hit_and_failed_not_cached`, `test_run_cache_hit_returns_cached_result` |
| U3 | A failed job is never served from cache | cache requires `exit_code == 0` | `test_result_cache_hit_and_failed_not_cached`, `test_find_cache_ignores_failed_jobs` |
| U4 | Same tree/cmd/image but different `needs` must not share a result | `needs` in cache key | `test_decide_uses_host_workspace_root`, cache-key unit tests |
| U5 | macOS work (`xcodebuild`, simulator): with a live `darwin`-labelled native host it routes remotely; with no eligible host it runs on the requester | scheduler label routing; native agent backend; local runner via `sh -c` | `test_decide_routes_darwin_to_labeled_host`, `test_darwin_job_runs_locally`, `test_run_local_job_reports_result`, `test_local_job_uses_shell_for_parity` |
| U6 | A pinned or `where: remote` job waits for a busy worker's slot, then runs when one appears | queued state + `_assign_queued` on heartbeat | `test_queued_job_leasable_when_host_appears`, `test_queued_same_repo_waits_for_busy_host` |
| U7 | Labels gate remote placement (e.g. a Darwin-labelled host must not take Linux work); auto jobs fall back local when no compatible worker can take them | `scheduler.host_eligible` + local fallback | `test_queued_job_skipped_for_incompatible_host`, `test_host_eligible_*` |
| U8 | Two remote/pinned jobs of the same repo must not share a host's caches concurrently; an auto job with no free host runs locally instead | repo-exclusive host selection (`scheduler.repo_busy`) + local fallback | `test_same_repo_jobs_serialise_per_host`, `test_ready_job_waits_when_repo_busy_and_slot_free`, `test_queued_same_repo_waits_for_busy_host`, `test_repo_busy_and_pick_host_skips_busy_repo` |
| U9 | Least-loaded host wins, ties broken deterministically | `pick_host` sort | `test_pick_host_prefers_least_loaded_then_name` |
| U10 | Draining a host stops new placements but lets running jobs finish | `host.status=draining` | `test_drained_host_takes_no_work`, `test_host_drain_undrain_and_unknown` |
| U46 | Pin a job to one worker (`dispatch run --host worker-c`, MCP `host`); a live busy/draining worker queues the job; a stale/missing pin falls through to a live worker or local | `requested_host` job column; `scheduler.host_eligible` host filter; `_assign_queued` honours it | `test_requested_host_restricts_placement`, `test_requested_host_places_on_that_worker_and_queues_otherwise`, `test_decide_live_pinned_busy_host_queues`, `test_decide_draining_requested_host_still_queues`, `test_run_passes_host_constraint_and_syncs_to_placed_host`, `test_old_jobs_table_gets_requested_host_migration` |
| U48 | Auto placement always has a home: live compatible worker → remote; otherwise (all down, busy/full, repo-busy, draining or label-incompatible) → local on the requesting device. Stale/missing pinned hosts fall through the same way; `where: remote` queues. | `scheduler.host_active` + `scheduler.decide` fallback; `state=local` handled by the shared runner | `test_decide_falls_back_local_when_no_live_hosts`, `test_decide_remote_queues_when_no_live_hosts`, `test_decide_stale_requested_host_reroutes_to_live_host`, `test_decide_stale_requested_host_without_live_falls_back_local`, `test_decide_fresh_draining_host_falls_back_local`, `test_decide_busy_live_host_falls_back_local`, `test_submit_falls_back_to_local_without_live_workers`, `test_submit_remote_without_live_workers_queues`, `test_submit_pinned_host_outage_reroutes_then_falls_back_local` |
| U56 | A `--backend native` Mac worker executes shell commands without Docker: streams logs, enforces timeout/cancel by process group, uploads artifacts, cleans workspaces and symlinks caches into `cache_root`; image/CPU/memory limits are not enforced | `dispatch.agent` native backend, `native_cmd`, `_native_runner` | `test_native_cmd_symlinks_caches_and_replaces_files_and_dirs`, `test_native_agent_execute_streams_artifacts_and_cleans`, `test_native_runner_success_timeout_and_consumer_exception`, `test_native_agent_force_workspace_inside_root_and_flushes_logs`, `test_native_agent_artifact_failure_is_logged` |
| U64 | Build plans and submissions accept validated job `env` and Docker `services`; leases carry them, retries preserve them, explain output is redacted, and custom local runners cannot silently drop env | profile normalization/redaction, `Manager.submit`/`_lease`, runner/CLI/MCP forwarding | `test_env_validation_and_inline_toml`, `test_service_validation_and_normalized_plan`, `test_redact_plan_preserves_original_and_redacts_service_env`, `test_env_services_validation`, `test_env_services_lease_public_and_retry`, `test_run_cli_env_flag_and_validation`, `test_tools_call_routes_to_api`, `test_custom_local_runner_rejects_env_instead_of_dropping_it`, `test_legacy_custom_runner_rejects_env_clearly`, `test_legacy_custom_runner_rejects_missing_cancel_event` |

## 2. Execution lifecycle

| # | Use case | Served by | Covered by |
|---|---|---|---|
| U11 | Worker leases work without inbound ports (pull model) | heartbeat long-poll returns a lease | `test_remote_job_needs_sync_then_lease` |
| U12 | A long build is not requeued while it runs | agent renews lease on every heartbeat | `test_heartbeat_renews_running_lease`, `test_expiry_update_live_lease_is_none` |
| U13 | Worker dies mid-job → one requeue, then infra failure | lease expiry (`scheduler.expiry_update`) | `test_reap_requeues_then_fails`, `test_expiry_update_requeues_once_then_fails` |
| U14 | Streamed logs are captured while the job runs | agent chunks → `POST /v1/attempts/{id}/log` | `test_execute_streams_chunks_and_reports_finish`, `test_log_and_finish_lifecycle` |
| U15 | Huge output cannot blow up the database | 1 MB cap with truncation marker | `test_log_is_capped`, `test_server.py: _capped` tests |
| U16 | Job timeout kills the container and reports 124 | agent timer + `docker kill` | `test_docker_runner_timeout_kills`, `test_execute_timeout_reports_124` |
| U17 | Cancelling a running job stops the container and retry waits for the worker's stop acknowledgement | cancel list in heartbeat → agent kills; `cancel_ack` lifecycle | `test_cancel_is_propagated_on_heartbeat`, `test_heartbeat_kills_cancelled_jobs`, `test_cancel_retry_waits_for_worker_ack`, `test_retry_cancelled_requires_ack_for_stale_or_missing_worker`, `test_kill_releases_running_only_after_execute_thread_exits`, `test_failed_cleanup_is_retried_by_housekeep`, `test_housekeep_does_not_release_blocked_execute`, `test_housekeep_cleanup_retry_excludes_new_start`, `test_main_container_cleanup_failure_retains_running_until_success`, `test_ack_cancel_route_allows_operator_recovery_after_crash`, `test_ack_cancel_command` |
| U18 | Cancelling a queued/not-yet-running job just removes it | state guard | `test_cancel_retry_and_unknown` |
| U19 | Retry a finished job (after fixing the cause) | `/retry` resets state | `test_cancel_retry_and_unknown`, `test_tools_call_routes_to_api` (retry), CLI test, `test_retry_race_does_not_clobber_changed_job`, `test_retry_race_preserves_new_attempt_artifacts` |
| U20 | Jobs started but never picked up are failed, not stuck | `scheduler.stale_update` (queued/pending_sync/ready TTL) | `test_stale_pre_execution_jobs_are_failed`, `test_stale_update_only_fails_old_pre_execution_jobs` |
| U43 | A finished job's workspace is removed immediately — before the terminal finish report (success, failure, timeout); persistent caches stay and removal cannot escape `workspace_root` | `execute` → `remove_workspace` before `/finish` (+ finally fallback); `workspace_ttl` sweep is the crash fallback | `test_execute_streams_chunks_and_reports_finish`, `test_execute_reports_runner_exception`, `test_execute_removes_workspace_before_reporting_finish`, `test_execute_timeout_reports_124`, `test_remove_workspace_is_confined_to_root` |
| U65 | Docker sidecars use hardened per-job networks and DNS aliases, literal argv readiness probes, execute-wide deadlines, and cleanup on success, failure, timeout, or cancellation; native workers reject them clearly | `service_cmd`, `Agent._start_services`/`_wait_ready`, cleanup and cancellation paths | `test_docker_cmd_env_network_and_service_command`, `test_readiness_argv_is_literal_for_lists_and_shell_for_strings`, `test_services_start_ready_job_and_cleanup`, `test_service_startup_failure_cleans_up_without_job`, `test_service_readiness_timeout_is_bounded_and_cleaned`, `test_network_setup_execute_deadline_reports_124_and_cleans_up`, `test_readiness_execute_deadline_reports_124_and_cleans_up`, `test_cancel_during_readiness_prevents_job_and_cleans_up`, `test_native_services_rejected_and_env_forwarded`, `test_failed_cleanup_is_retried_by_housekeep`, `test_no_sidecar_slow_setup_passes_remaining_timeout`, `test_zero_remaining_timeout_never_invokes_runner`, `test_runner_return_after_deadline_reports_124`, `test_native_prestart_cancellation_skips_runner`, `test_docker_runner_zero_timeout_expires`, `test_docker_spawn_cancellation_kills_instead_of_returning_zero`, `test_native_spawn_cancellation_kills_instead_of_returning_zero`, `test_runner_cancellation_during_stream_or_wait` |

## 3. Hosts

| # | Use case | Served by | Covered by |
|---|---|---|---|
| U21 | Add a host and hand out its token once | `POST /v1/hosts`, `dispatch host-add`, dashboard form | `test_add_host_validation_duplicate_and_public_view` |
| U22 | List hosts without leaking tokens | `GET /v1/hosts`, `public_host` | `test_add_host_validation_duplicate_and_public_view`, `test_workspace_root_comes_from_the_host` |
| U23 | Rotate a host token (lost/leaked token) | `POST /v1/hosts/{name}/rotate` | `test_host_rotation_invalidates_the_old_token` |
| U24 | Remove a host; its pending jobs go back to the queue | `DELETE /v1/hosts/{name}` | `test_host_removal_requeues_its_jobs_and_refuses_running_work`, `test_remove_host_refuses_running_jobs` |
| U25 | Host advertises its own workspace root and container uid | heartbeat capability fields | `test_workspace_root_comes_from_the_host`, `test_heartbeat_advertises_workspace_root` |
| U26 | Root workers and non-root workers both work | `uid` honoured (incl. 0), agent chowns when root | `test_docker_cmd_chowns_for_root_agent`, `test_host_workspace_root_and_migration` |
| U44 | Idle workers stay clean without manual cron: stale workspaces and orphan managed containers are swept while active jobs are shielded; caches prune LRU only when idle; dangling images prune at most hourly | `Agent.housekeep` → `sweep_workspaces(keep=…)`, `sweep_containers`, `prune_caches`, `prune_dangling_images` | `test_housekeep_sweeps_idle_workspaces_and_prunes_only_when_idle`, `test_sweep_workspaces_respects_keep`, `test_sweep_containers_removes_orphans_and_keeps_active`, `test_docker_ps_managed_and_prune_dangling` |
| U66 | Env/services differences cannot share cached results, and active sidecar containers/networks are retained while true orphans are swept | cache key includes canonical env/services JSON; container/network sweeps | `test_find_cache_isolates_env_and_services`, `test_manager_cache_key_includes_env_and_services`, `test_docker_network_helpers_and_sweeps`, `test_agent_housekeep_sweeps_networks_and_cleanup_is_best_effort` |

## 4. Results & observability

| # | Use case | Served by | Covered by |
|---|---|---|---|
| U27 | Read a job's full log after the fact | `GET /v1/jobs/{id}.logs`, `dispatch logs` | `test_log_and_finish_lifecycle`, E2E |
| U28 | See queue depth / per-state counts | `/v1/status`, dashboard chips | `test_status_and_metrics` |
| U29 | Scrape Prometheus metrics | `/v1/metrics` (text) | `test_status_and_metrics`, `test_http_json_returns_text_for_non_json` |
| U30 | Watch jobs live and steer them from a browser | dashboard: logs, cancel, retry, drain/undrain, add-host | `test_health_dashboard_and_unknown_path` (+ JS syntax check in repo) |
| U31 | Jobs don't accumulate forever | terminal jobs purged after 7 days | `test_reap_purges_old_terminal_jobs` |
| U32 | List all jobs | `/v1/jobs`, `dispatch jobs` | `test_job_listing_and_lookup`, `test_main_host_admin_and_monitoring` |
| U47 | See each job's pipeline progress and elapsed time; sort jobs by time added or elapsed time | dashboard progress bars + added/elapsed columns + sortable headers; `GET /v1/jobs?sort=created\|elapsed&order=asc\|desc`; `elapsed` public field | `test_dashboard_progress_elapsed_and_sort_controls`, `test_jobs_sorting_and_elapsed` |

## 5. Security & isolation

| # | Use case | Served by | Covered by |
|---|---|---|---|
| U33 | Client endpoints require the bearer token; dashboard open, data gated | `_client_ok` | `test_client_auth_enforced`, `test_auth_branches` |
| U34 | Worker endpoints require the per-host token and the right host | `_host_ok` + name match | `test_heartbeat_requires_valid_host_token`, `test_log_and_finish_lifecycle` |
| U35 | Oversized request bodies are refused | `max_body_bytes` → 413 | `test_request_body_limit` |
| U36 | A lease cannot escape the worker's workspace root or mount `..` paths | path guards on ready + `safe_rel_path` + agent override | `test_ready_with_workspace_and_unknown_job`, `test_safe_rel_path_rejects_traversal`, `test_execute_forces_windows_inside_agent_root` |
| U37 | Secrets and machine files never reach a worker | sync excludes (`keystore`, `*.jks`, `local.properties`) | `test_sync_*`, `test_host_workspace_root_and_migration`, `test_sync_tree_*` |
| U38 | Job containers get no docker socket and no capabilities | agent builds `--cap-drop ALL --user <uid> --security-opt` | `test_docker_cmd_is_hardened_and_mounts_caches` |
| U45 | Job containers are disposable and attributable: `--init`, managed/job labels, kill + force-remove on timeout, cancel or a broken log pipe; a failed force-remove never masks the failure | `docker_cmd`, `docker_kill`, `_docker_runner.stop`, `sweep_containers` | `test_docker_cmd_is_hardened_and_mounts_caches`, `test_container_name_and_kill`, `test_docker_runner_timeout_kills`, `test_docker_runner_stops_container_when_consumer_raises`, `test_docker_runner_kill_fallback_error_is_swallowed` |
| U49 | Manage host settings (SSH target, labels, slots, uid, workspace) from dashboard/API; sync uses the host's SSH target | `PATCH /v1/hosts/{name}`, dashboard Host settings, `jobs.ssh_host`, runner `sync_tree` target | `test_host_settings_ssh_target_and_update`, `test_host_update_validation_and_unknown`, `test_host_update_store_error_is_reported`, `test_submit_includes_host_ssh_target`, `test_queued_job_leasable_when_host_appears`, `test_run_uses_host_ssh_target_for_sync`, `test_host_settings_update` |
| U50 | Return selected workspace files as a tar.gz artifact, parse JUnit XML into a pass/fail summary, and download/clean it with the job | job `artifacts` globs → worker `collect_artifacts` → `/v1/attempts/{id}/artifact` → hub artifact store + `parse_bundle`; `GET /v1/jobs/{id}/artifact`, dashboard tests/artifact controls | `test_collect_artifacts_patterns_dirs_and_empty`, `test_collect_artifacts_validation_and_limits`, `test_junit_summary_counts_and_failures`, `test_parse_bundle_files_junit_merge_and_invalid`, `test_parse_bundle_skips_directories_and_survives_unreadable_members`, `test_execute_collects_artifacts_before_finish`, `test_execute_artifact_failures_are_logged`, `test_artifact_upload_download_summary_and_cleanup`, `test_artifact_errors_and_missing_files` |
| U51 | Measure wait/run phases, cache hits and artifact bytes | job `synced_at`/`started_at`/`finished_at`, public `timings`, `/v1/metrics` sums | `test_timing_metrics_and_lease_resources`, `test_submit_validation_and_idempotency`, `test_status_and_metrics` |
| U52 | Deduplicate submits by idempotency key; apply per-job CPU/memory limits; bound local fallback with a timeout | unique `jobs.idempotency_key` + `find_idempotent`, `cpus`/`memory_mb` → Docker `--cpus`/`--memory`, local subprocess timeout | `test_submit_validation_and_idempotency`, `test_docker_cmd_resource_limits`, `test_run_passes_new_job_options`, `test_run_local_job_timeout_reports_124` |
| U53 | Local fallback is bounded by cross-process slots, reports busy/timeout as exit 124, and can upload its own artifacts | `DISPATCH_LOCAL_SLOTS` file locks in `runner._acquire_local_slot`; local `tar.gz` upload via `POST /v1/jobs/{id}/local-artifact` | `test_local_slots_cap_concurrency`, `test_run_local_busy_reports_124`, `test_run_local_job_uploads_artifacts`, `test_run_local_job_artifact_failure_is_logged`, `test_local_artifact_upload_and_validation` |
| U54 | A worker that dies mid-job is rerouted to another live worker (client re-syncs) or, for auto jobs with no replacement, run locally; a second loss fails the job | `Manager._requeue_lost_worker`; `wait_job` stops on `pending_sync`/`local`; runner follow loop re-syncs/executes | `test_inflight_worker_failover`, `test_inflight_failover_remote_no_replacement_and_local`, `test_run_follows_requeued_job_to_new_worker`, `test_wait_job_stops_on_requeue_or_local`, `test_reap_requeues_then_fails` |
| U55 | Queue/cache safety: queued work syncs once a worker appears; cache is repo-scoped and artifacts bypass it; tree identity includes staged/untracked content; bad inputs and reaper races are rejected safely | `assign_queued` → `pending_sync`; `find_cache(repo=…)`; `tree_id` hashes staged diff + untracked bytes; `_body`/field validators; `update_job_cas` | `test_queued_assignment_uses_host_root_and_slot_load`, `test_cache_is_repo_scoped_and_artifacts_bypass_cache`, `test_tree_id_includes_staged_and_untracked_content`, `test_submit_validation_matrix`, `test_reap_cas_and_failover_artifact_cleanup` |
| U57 | Orphaned local fallback jobs cannot stay "running" forever: the dashboard labels `local` distinctly and the reaper fails a local job whose runner never posts a result after two timeout budgets (slot wait + run) + stale grace | dashboard `STAGES`; `Manager.reap` local branch keyed on `2 * timeout_s` + `stale_after` | `test_dashboard_progress_elapsed_and_sort_controls`, `test_reap_fails_orphaned_local_job_after_timeout_grace` |
| U58 | Operators see a stale worker as stale, not ready, while the stored status remains ready for scheduling checks | `Manager.public_host` effective status from `scheduler.host_fresh`; `/v1/hosts`, dashboard, CLI | `test_stale_host_is_reported_as_stale` |
| U59 | A local fallback job cannot be silently cancelled at the hub; cancellation is rejected with a clear requester-owned message, and the local result still completes the job | `Manager.cancel` rejects `state=local`; dashboard hides cancel for local | `test_cancel_local_job_is_rejected_and_result_recorded`, `test_dashboard_progress_elapsed_and_sort_controls` |
| U60 | An MCP session can discover recent jobs without a remembered job id, filter them, and read logs on demand while `status` returns a compact summary | `dispatch.mcp` `jobs`/`logs` tools, `_job_summary`, `/v1/jobs`, `/v1/jobs/{id}` | `test_jobs_lists_compact_summaries_with_filters`, `test_jobs_rejects_bad_limit`, `test_jobs_rejects_non_string_filters`, `test_jobs_reports_api_errors`, `test_logs_full_tail_and_errors`, `test_logs_rejects_bad_tail`, `test_status_returns_compact_summary_and_error_passthrough` |
| U61 | MCP `validate` and `submit` share an asynchronous default, explicit `wait=true` blocks, and `validate` exposes/flows `idempotency_key`; dead schema fields are removed | `call_tool` wait default, schema `idempotency_key`, removed `submit.repo`; `run_job(blocking=wait)` | `test_validate_defaults_async_and_submit_wait_false`, `test_tools_list_exposes_the_tools` |
| U62 | Dashboard local rows show the requester OS (`local (macOS/Linux/Windows)`) instead of a dash, and the project logo is served as the dashboard favicon | `client_platform` job metadata from runner, `/favicon.svg` route, dashboard `localLabel`/favicon link | `test_client_platform_mapping`, `test_client_platform_public_and_validation`, `test_dashboard_favicon`, `test_dashboard_progress_elapsed_and_sort_controls` |
| U63 | Dashboard hosts show local/remote scope and OS type; job host cells label remote workers with OS (local jobs keep requester OS) | `Manager.public_host` `scope`/`os` derived from SSH target and labels; hosts table + `hostOsLabel` | `test_public_host_scope_and_os`, `test_dashboard_progress_elapsed_and_sort_controls` |

## 6. Library embedding (import, don't deploy)

| # | Use case | Served by | Covered by |
|---|---|---|---|
| U39 | Drive the manager in-process (tests, another frontend) | `Manager(Store(...))` returns `(payload, code, error)` | most `test_server.py` tests call the handler, `test_manager_unknown_entities` calls `Manager` directly |
| U40 | Reuse placement logic standalone | `dispatch.scheduler.*` is pure | `test_scheduler.py` |
| U41 | Reuse submit/sync/wait | `dispatch.runner.run_job` | `test_runner.py` |
| U42 | Persist state across restarts / migrate old DBs | SQLite WAL + `Store._migrate` | `test_host_workspace_root_and_migration`, `test_claim_assign_and_purge`, `test_cancel_ack_migration_marks_hosted_cancelled_unacked` |

## 7. Explicitly out of scope (v1)

| Not supported | Why / what to do instead |
|---|---|
| Remote iOS/Xcode builds | only with a native macOS worker and full Xcode installed there; no host currently registered; Intel arm64 limits documented in docs/macos-native-worker.md |
| Signed Android/iOS artifacts | would need secrets on workers; debug APKs only (keystores excluded) |
| Multi-user tenancy, TLS, RBAC | single-owner deployment; LAN/private network + token only |
| Priority queues / fair-share between users | one FIFO; queue is short in practice |
| Artifact storage beyond a single tar.gz | one artifact bundle per job on hub disk; add content-addressed/object storage for multi-artifact or multi-tenant needs |
| Windows container workers | a Windows host can use the native backend through Git Bash (`sh -c`); there is no Windows-container backend |
| Preemption | jobs are short; cancel instead |

## Adding a use case

1. Add the row here (actor, endpoint, expected behaviour).
2. Write the failing test in `tests/` naming the use case.
3. Implement, keep `pytest` at 100 % and update this table's "Covered by" column.
4. If it needs a new host capability, advertise it on heartbeat (see `workspace_root`) instead of hardcoding paths.
