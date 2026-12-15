# Python 异常处理策略登记（2026-12-14）

本表按当前源码而非早期方案的计数登记。统计 Git 工作树中的生产 Python 文件（含内置拓展，不含 tests、template、.github）；只计 AST 中处理体为单个 pass 或 continue 的 except。文件内行号为本次定位快照，后续以函数与捕获类型为准。

以下是保留这些分支的原因，不是全仓异常已可观测的声明。尤其要区分错误上抛前的清理、重复等待和候选回退：记录每次空队列或解码探测失败会淹没实际异常。

本轮另行处理的分支不再计入空处理体：工具发送计数、诊断写入、外部库存、运行迭代器关闭、Cron 聚合落盘及恢复、会话收尾、消息回执和异常回调等改为记录操作及异常类型；删除回滚失败向调用者报告暂存目录；进程停止请求被拒绝返回失败。日志不得包含令牌、工具参数或原始错误正文。

## 配置回退 / 使用既有默认值，不改变已保存配置（5）

| 位置 | 函数 | 捕获类型 | 分支 |
| --- | --- | --- | --- |
| agents/_runtime/schema.py:361 | _read_agent_timeout | (OSError, UnicodeError, yaml.YAMLError, TypeError, ValueError, AttributeError) | pass |
| cli.py:98 | discover_user | ModuleNotFoundError | pass |
| run/infra/log_store.py:97 | _configured_retention | (TypeError, ValueError) | pass |
| start_web.py:506 | _run_main | (ValueError, OSError) | pass |
| update/agents.py:22 | _agent_version | (OSError, ValueError, UpdateError) | continue |

## 候选回退 / 只尝试下一种解析、编码或资源；不把失败的候选作为结果（22）

| 位置 | 函数 | 捕获类型 | 分支 |
| --- | --- | --- | --- |
| agents/history_summary/executor.py:124 | _recover_text_result | AgentOutputError | continue |
| expand/global/kemo_bridge/upstream.py:146 | ensure_authenticated | (httpx.HTTPError, ValueError) | pass |
| expand/global/kemo_gateway_status/gateway_status.py:840 | _font | OSError | continue |
| plugins/file/text_editing.py:81 | read_with_encoding_bytes | (LookupError, UnicodeError) | pass |
| plugins/file/text_editing.py:84 | read_with_encoding_bytes | (LookupError, UnicodeError) | continue |
| plugins/file/text_editing.py:116 | append_encoding | UnicodeDecodeError | continue |
| plugins/network/tool.py:108 | _decode | (LookupError, UnicodeDecodeError) | continue |
| plugins/network/tool.py:118 | _body | json.JSONDecodeError | pass |
| plugins/shell/tool.py:309 | _decode_output | UnicodeDecodeError | pass |
| provider/chat_http.py:14 | _response_content_type | (AttributeError, TypeError, ValueError) | pass |
| provider/chat_http.py:22 | _response_content_type | (AttributeError, TypeError, ValueError) | pass |
| provider/chat_http.py:30 | _response_content_type | (AttributeError, TypeError, ValueError) | pass |
| provider/protocol/diagnostics.py:223 | _has_embedded_json | (TypeError, ValueError, json.JSONDecodeError) | continue |
| run/agents/continuation.py:92 | private_data | (ValueError, RecursionError) | pass |
| run/agents/contracts.py:425 | validate_json_schema | AgentInputError | continue |
| run/agents/contracts.py:567 | _parse_json_object | json.JSONDecodeError | pass |
| run/infra/fulltext.py:57 | _dictionary_path | UnicodeEncodeError | continue |
| run/scheduler/cron_store.py:633 | _load | CronValidationError | pass |
| store/runtime/network.py:159 | open_socket | OSError | continue |
| update/_utils.py:114 | _redact_command_arg | ValueError | pass |
| web/services/workspace_jobs.py:41 | _decode_log | (LookupError, UnicodeDecodeError) | continue |
| start_web.py:149 | _fetch_remote | (OSError, ValueError, http.client.HTTPException) | continue |

## 显式失败 / 由外层统一返回领域错误、非零状态或重新提示（7）

| 位置 | 函数 | 捕获类型 | 分支 |
| --- | --- | --- | --- |
| cli.py:129 | discover_user | (ValueError, EOFError, KeyboardInterrupt) | pass |
| restart.py:184 | _entrypoint | Exception | pass |
| run/agents/budgets.py:171 | requested_timeout | (TypeError, ValueError, OverflowError) | pass |
| store/runtime/contracts.py:64 | object_from | (ValueError, RecursionError) | pass |
| store/runtime/contracts.py:199 | check_date | (ValueError, OverflowError) | pass |
| web/services/background_media.py:137 | validate_background | (OSError, ValueError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning) | pass |
| user_create.py:348 | _pick_user | ValueError | pass |

## 未找到 / 不存在的路径或已消失的进程不作为有效对象（14）

| 位置 | 函数 | 捕获类型 | 分支 |
| --- | --- | --- | --- |
| deploy/core/common.py:91 | no_links | FileNotFoundError | continue |
| expand/global/kemo_bridge/start_expand.py:143 | _clear_activation | FileNotFoundError | pass |
| run/agents/task_ledger.py:198 | _connection | FileNotFoundError | continue |
| run/conversation/todo.py:162 | _proofs | FileNotFoundError | continue |
| run/infra/process_execution.py:331 | _terminate_shell_group | ProcessLookupError | pass |
| run/tools/background_notifications.py:115 | records | (FileNotFoundError, KeyError) | continue |
| run/tools/background_notifications.py:206 | request_stop | FileNotFoundError | continue |
| run/tools/background_notifications.py:276 | acknowledge | KeyError | pass |
| store/runtime/state.py:61 | guarded | FileNotFoundError | continue |
| update/file_plan.py:24 | regular_path | FileNotFoundError | continue |
| update/runtime_file_probe.py:28 | find_writer | (psutil.NoSuchProcess, psutil.ZombieProcess) | continue |
| update/runtime_safety.py:95 | require_stopped_runtime | (psutil.NoSuchProcess, psutil.ZombieProcess) | continue |
| web/services/_paths.py:132 | _search_directory | FileNotFoundError | continue |
| web/services/workspace_jobs.py:109 | list_jobs | NotFoundError | continue |

## 隔离条目 / 不可读、越界、失效或格式错误的条目不得进入本次结果或写操作（25）

| 位置 | 函数 | 捕获类型 | 分支 |
| --- | --- | --- | --- |
| expand/global/kemo_bridge/admin_console.py:21 | snapshot | BridgeError | continue |
| plugins/file/browse_operations.py:373 | _run_search | (OSError, ValueError) | continue |
| run/agents/external.py:222 | discover_external_agents | (ExternalAgentError, OSError, ValueError, RuntimeError) | continue |
| run/cards/assembly.py:67 | protocol_items | (ValidationError, TypeError, ValueError) | continue |
| run/extensions/expand_runtime.py:329 | _resource_descriptors | (OSError, ValueError) | continue |
| run/extensions/media_input_metadata.py:42 | public_media_assets | (OSError, ValueError) | pass |
| run/memory/evidence.py:51 | trusted_dates | (ValueError, TypeError) | continue |
| run/memory/sqlite_candidates.py:547 | mark_used | api.MemoryError | continue |
| run/scheduler/cron_store.py:594 | cleanup_legacy_system_tasks | (OSError, ValueError) | continue |
| run/tasks/service.py:63 | _safe_markdown_files | (OSError, ValueError) | continue |
| run/tools/background_job_files.py:189 | _iter_job_records | OSError | continue |
| run/tools/background_job_files.py:195 | _iter_job_records | (KeyError, OSError, RuntimeError, ValueError) | continue |
| run/tools/background_job_files.py:243 | _cleanup_background_jobs | ValueError | continue |
| run/tools/background_job_files.py:265 | _cleanup_background_jobs | ValueError | continue |
| run/tools/background_jobs.py:84 | _stale_active_job_ids | ValueError | continue |
| run/tools/background_jobs.py:98 | _reconcile_stale_jobs | (KeyError, OSError, RuntimeError, ValueError) | continue |
| run/tools/background_jobs.py:717 | public_background_job | (OSError, ValueError) | continue |
| web/services/_paths.py:102 | visit | OSError | continue |
| web/services/_paths.py:163 | _scan_direct_children | OSError | continue |
| web/services/_paths.py:312 | visit | OSError | continue |
| web/services/artifact_resolver.py:129 | resolve | InvalidRequestError | continue |
| web/services/artifact_resolver.py:184 | resolve | OSError | continue |
| web/services/sounds.py:57 | _completion_sound_path | OSError | continue |
| web/services/sounds.py:265 | _failure_sound_path | OSError | continue |
| web/services/workspace_agents.py:68 | task | Exception | continue |

## 可选投影 / 主记录优先，缺失的描述、统计或快照不影响主结果（16）

| 位置 | 函数 | 捕获类型 | 分支 |
| --- | --- | --- | --- |
| expand/global/kemo_bridge/conversation_routes.py:80 | health | Exception | pass |
| expand/global/kemo_bridge/data_update.py:306 | update | Exception | pass |
| expand/global/kemo_bridge/data_update.py:330 | update | Exception | pass |
| expand/global/kemo_bridge/data_update.py:344 | update | Exception | pass |
| expand/global/kemo_bridge/data_update.py:364 | update | Exception | pass |
| expand/global/kemo_gateway_status/gateway_status.py:989 | update_snapshot | Exception | pass |
| expand/global/kemo_graph/data_update.py:15 | update | Exception | pass |
| plugins/skill_creater/tool.py:153 | _run_list | OSError | pass |
| run/config/prompt_sources.py:417 | perception_inventory | OSError | pass |
| run/conversation/provider_exchange.py:168 | exchange | (TypeError, ValueError) | pass |
| run/extensions/expand_runtime.py:649 | invoke_expand | Exception | pass |
| run/infra/runtime_diagnostics.py:106 | record_terminal_output | Exception | pass |
| run/infra/runtime_diagnostics.py:226 | record_runtime_event | Exception | pass |
| run/scheduler/cron_store.py:69 | _task_signature | OSError | continue |
| run/tools/background_job_files.py:116 | _storage_bytes | OSError | continue |
| store/runtime/bindings.py:289 | migrate | StoreError | pass |

## 原子更新 / 比对旧值失败仍执行正式写入，写入异常不能由此忽略（6）

| 位置 | 函数 | 捕获类型 | 分支 |
| --- | --- | --- | --- |
| expand/global/kemo_bridge/data_update.py:60 | _atomic_text | (OSError, UnicodeError) | pass |
| expand/global/kemo_gateway_status/gateway_status.py:64 | _atomic_text | (OSError, UnicodeError) | pass |
| expand/global/kemo_gateway_status/gateway_status.py:101 | _atomic_bytes | OSError | pass |
| expand/global/kemo_graph/registry.py:96 | atomic_text | (OSError, UnicodeError) | pass |
| run/extensions/module_runtime.py:353 | _atomic_json | (OSError, UnicodeError) | pass |
| run/modules/manifest.py:248 | write_manifest | (OSError, UnicodeError) | pass |

## 权限元数据 / 仅尽力设置文件模式，不据此宣称 ACL 已生效（9）

| 位置 | 函数 | 捕获类型 | 分支 |
| --- | --- | --- | --- |
| expand/global/kemo_bridge/app.py:56 | load_config | OSError | pass |
| expand/global/kemo_bridge/auth.py:65 | set_password | OSError | pass |
| expand/global/kemo_bridge/bridge_events.py:146 | _write_connection_state | OSError | pass |
| expand/global/kemo_bridge/credential_registry.py:70 | refresh_registry | OSError | pass |
| expand/global/kemo_bridge/device_commands.py:330 | _write | OSError | pass |
| expand/global/kemo_bridge/initialize_config.py:25 | _atomic_json | OSError | pass |
| expand/global/kemo_gateway_status/gateway_status.py:76 | _atomic_text | OSError | pass |
| expand/global/kemo_gateway_status/gateway_status.py:82 | _atomic_text | OSError | pass |
| run/tools/background_job_files.py:148 | _atomic_json | OSError | pass |

## 调度等待 / 当前轮为空、期限未到或缓存失效；保留外层取消与超时（12）

| 位置 | 函数 | 捕获类型 | 分支 |
| --- | --- | --- | --- |
| expand/global/kemo_bridge/app.py:118 | _prune_peer_audit | asyncio.TimeoutError | pass |
| expand/global/kemo_bridge/bridge_events.py:183 | publish | asyncio.QueueEmpty | pass |
| expand/global/kemo_bridge/bridge_events.py:226 | publish_to_device | asyncio.QueueEmpty | pass |
| run/extensions/module_runtime.py:488 | run_protocol_process | subprocess.TimeoutExpired | pass |
| run/infra/read_cache.py:215 | cached_read_text | _SourceChanged | continue |
| run/tools/__init__.py:671 | _execute_tool_impl | FutureTimeout | continue |
| run/tools/__init__.py:689 | _execute_tool_impl | FutureTimeout | continue |
| run/tools/background_worker.py:308 | run | subprocess.TimeoutExpired | continue |
| run/tools/independent_shell.py:109 | start_independent_shell | Empty | continue |
| store/runtime/queue.py:330 | _serve | ModuleRuntimeTimeout | continue |
| web/services/chat_stream.py:195 | put | queue.Full | continue |
| web/services/event_stream.py:40 | __next__ | queue.Empty | continue |

## 终态竞争 / 已取消、已断开或已由另一方结算，不重复执行（6）

| 位置 | 函数 | 捕获类型 | 分支 |
| --- | --- | --- | --- |
| expand/global/kemo_bridge/app.py:630 | websocket_endpoint | (WebSocketDisconnect, RuntimeError) | pass |
| expand/global/kemo_bridge/bridge_events.py:49 | stop | asyncio.CancelledError | pass |
| expand/global/kemo_bridge/conversation_routes.py:267 | cancel_run | KeyError | pass |
| run/tools/user_decisions.py:199 | refresh | DecisionClosedError | pass |
| start_web.py:525 | _run_main | KeyboardInterrupt | pass |
| update/wizard.py:137 | start_choice | (Cancelled, KeyboardInterrupt) | pass |

## 停止和回收 / 继续原有清理、状态核对或报错路径；不将信号当作退出证明（21）

| 位置 | 函数 | 捕获类型 | 分支 |
| --- | --- | --- | --- |
| expand/global/kemo_bridge/app.py:639 | websocket_endpoint | UpstreamError | pass |
| expand/global/kemo_bridge/start_expand.py:105 | _lifecycle_lock | OSError | pass |
| expand/global/kemo_bridge/start_expand.py:507 | start | (OSError, ProcessLookupError) | pass |
| provider/adapters/gateway.py:452 | _cancel_response_best_effort | Exception | pass |
| provider/adapters/gateway.py:592 | stream | Exception | pass |
| provider/adapters/reliability.py:179 | watch | Exception | pass |
| run/extensions/module_runtime.py:315 | module_execution_lock | OSError | pass |
| run/extensions/module_runtime.py:464 | run_protocol_process | (BrokenPipeError, OSError) | pass |
| run/extensions/module_runtime.py:474 | run_protocol_process | subprocess.TimeoutExpired | pass |
| run/extensions/module_runtime.py:482 | run_protocol_process | subprocess.TimeoutExpired | pass |
| run/infra/process_execution.py:187 | _isolated_worker | BaseException | pass |
| run/infra/process_execution.py:297 | terminate | (OSError, subprocess.SubprocessError) | pass |
| run/infra/process_execution.py:302 | terminate | (OSError, ProcessLookupError) | pass |
| run/infra/process_execution.py:347 | close | ValueError | pass |
| run/infra/process_utils.py:124 | terminate_process_tree | OSError | pass |
| run/infra/process_utils.py:128 | terminate_process_tree | subprocess.TimeoutExpired | pass |
| run/tools/background_worker.py:323 | run | OSError | pass |
| update/lock.py:50 | _release_os_lock | OSError | pass |
| update/lock.py:58 | _release_os_lock | OSError | pass |
| web/services/file_media_support.py:75 | _play_windows_sound | OSError | pass |
| web/services/file_media_support.py:85 | close_later | OSError | pass |

## 附属文件清理 / 保留主错误或原结果；失败时可能留有暂存文件（13）

| 位置 | 函数 | 捕获类型 | 分支 |
| --- | --- | --- | --- |
| plugins/shell/process_runtime.py:390 | start_background | OSError | pass |
| run/scheduler/cron_store.py:165 | _atomic_write | OSError | pass |
| run/tools/background_job_files.py:103 | _remove_job_artifacts | OSError | continue |
| run/tools/background_job_files.py:154 | _atomic_json | OSError | pass |
| run/tools/background_worker.py:107 | _load_request | OSError | pass |
| update/_utils.py:331 | write_bytes_atomic | OSError | pass |
| update/_utils.py:519 | _walk_delete | OSError | pass |
| web/services/files.py:702 | _prune_empty_directories | OSError | continue |
| web/services/files.py:758 | save_avatar | OSError | pass |
| web/services/sounds.py:172 | save_completion_sound | OSError | pass |
| web/services/sounds.py:180 | save_completion_sound | OSError | pass |
| web/services/sounds.py:387 | save_failure_sound | OSError | pass |
| web/services/sounds.py:395 | save_failure_sound | OSError | pass |

## 可选 I/O / 允许健康探测、输出镜像或诊断文件不可用，不据此判定任务成功（5）

| 位置 | 函数 | 捕获类型 | 分支 |
| --- | --- | --- | --- |
| expand/global/kemo_bridge/start_expand.py:164 | _health | (OSError, UnicodeError, json.JSONDecodeError, urllib.error.URLError) | pass |
| run/infra/process_execution.py:91 | _ensure_worker_stdio | OSError | continue |
| run/tools/background_worker.py:85 | _capture_stream | (OSError, ValueError) | pass |
| run/tools/background_worker.py:91 | _capture_stream | (OSError, ValueError) | pass |
| run/tools/background_worker.py:97 | _capture_stream | (OSError, ValueError) | pass |
