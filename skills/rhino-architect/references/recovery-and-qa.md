# Recovery & QA

## Routine QA (before calling anything "done")

1. `detect_clashes` - empty scope checks every solid. `overlap` = real interpenetration (fix), `touch` = surfaces meet (usually fine: slab on wall). Scope with `layer` on big models.
2. `validate_objects` - invalid Breps poison later booleans; fix or rebuild them now.
3. `report_areas(by="level")` vs brief.
4. `find_unassigned_geometry` (full profile, or via `batch`) - orphans mean layer discipline slipped; assign or delete.
5. `capture_review_set` / `capture_viewport` - final visual pass. Auto-thumbnails default off; `RHINO_AUTO_THUMBNAIL=1` opts into MCP image previews.

## Checkpoints

`save_checkpoint(name)` before: booleans on complex geometry, restore operations, mass deletes, any script that mutates >20 objects (scripts auto-checkpoint by default - leave that on). `restore_checkpoint` REPLACES the whole model - checkpoint current state first if it has any value. Named checkpoints persist across Rhino sessions; auto-checkpoints keep the 10 newest. Prefer checkpoints over stacked `undo` for anything more than one step back.

Every restore, large delete (default 25+ objects), and non-empty `all` delete requires confirmation. Without elicitation, `needs_confirmation` / `CONFIRMATION_REQUIRED` means ask the user unless they already requested exactly that operation and scope, then re-call with `confirm=true`. This cannot bypass elicitation. Never retry `USER_DECLINED`; resolve `CONFIRMATION_FAILED` before proceeding. Do not bypass these gates with scripts or `batch`.

## Timeouts & cancellation

A tool timing out does NOT mean it failed - the command may still be running in Rhino. Inspect `get_operation_result(request_id=...)` / `list_operations` before retrying. Transport replay protects the same `request_id`; a fresh tool call can duplicate work. If the user wants it stopped: `cancel_operation` - it halts at the next cooperative cancellation check. Check atomic-batch rollback diagnostics.

Failed batches report `BATCH_FAILED` / `BATCH_ROLLED_BACK`. Read the failing `results[i]` and its `error.fix`; child messages are preserved. Check `rolled_back` / `rollback_error` and the scene before retrying: non-atomic changes may remain and rollback can fail.

## After a Rhino crash

1. Reopen Rhino, run `AIBridge`, `ping`.
2. `get_recovery_log` (full profile, or `batch(commands=[{type:"get_recovery_log", params:{limit:50}}], atomic=false)`) - the write-ahead log shows mutating commands with begin/end status. Anything with `begin` but no `end` was in flight when Rhino died. Failed-command end records include `error_code` and a single-line `message` capped at 300 characters; old logs still load.
3. `query_scene(scope="summary")` + `get_level_summary` to see actual state; compare with the WAL tail.
4. Re-issue only what's missing. Then `save_checkpoint("post_recovery")`.

## Connection errors

`RHINO_NOT_CONNECTED`: connection failures use this code for `ping`, captures, batches and Python 3 execution. `ping` returns `RHINO_PING_TIMEOUT` if its probe exceeds 10 seconds; unexpected errors can return `COMMAND_FAILED`. Reopen Rhino / run `AIBridge` (or `AIBridgeStop` then `AIBridge`), then inspect the scene before retrying a mutation that may have started. Do not loop retries.
`MODE_BLOCKED`: the plugin is in Safe/Standard mode - `execute_script`/`execute_python3`/`run_command` need Developer mode; destructive ops need Standard+. Tell the user which mode to pick when starting AIBridge, don't try to work around it.

## Boolean failures

Boolean returned empty/None: (1) `validate_objects` both operands; (2) coplanar faces are the usual cause - move one operand 1mm or oversize the cutter; (3) tolerance: model absolute tolerance should be 0.01mm-1mm for buildings; (4) worst case, rebuild the operand from its section (`get_section_profile`, full profile or via `batch`, then extrude fresh).

## Scene sync after user edits

The user works in Rhino between your turns. Store a tracker `version` from `get_tracker_version` (full profile or via `batch`). Compare `scene_version` from your last response with `ping`; if changed, call `get_scene_diff(from_version=<stored tracker version>)` for added/deleted/modified objects, then retain its `to_version`. Tracker versions are separate from `scene_version`. If `log_truncated` is true (with a warning), fall back to `query_scene(scope="summary")` and refresh the tracker version.
