"""Public error-code registry shared by tool results and rhino://errors.

Keys are wire codes from both the Python server and C# plugin.
"""

ERROR_CODES = {
    "AIBRIDGE_SHUTTING_DOWN": {
        "meaning": "AIBridge stopped before the queued command could start.",
        "fix": "Wait for Rhino to finish closing, then reopen Rhino, load AIBridge, and reconnect.",
    },
    "AMBIGUOUS_CAMERA": {
        "meaning": "The camera request supplied both bounding-box framing and explicit camera coordinates without choosing a mode.",
        "fix": "Pass fit='bbox' or fit='camera', or supply only one framing mode.",
    },
    "ASSET_NOT_FOUND": {
        "meaning": "AmbientCG returned no material asset for the requested asset id.",
        "fix": "Call search_materials and pass an asset_id from its results to download_material.",
    },
    "ASSERTION_FAILED": {
        "meaning": "One or more geometry assertions did not match their requested targets.",
        "fix": "Inspect the failed assertions and offender ids, correct the generator inputs, and run assert_geometry again.",
    },
    "AUTH_FAILED": {
        "meaning": "The connection supplied an authentication token that AIBridge did not accept.",
        "fix": "Reconnect using the current token from the AIBridge auth-token file.",
    },
    "AUTH_REQUIRED": {
        "meaning": "AIBridge refused the connection because authentication was missing or unsuccessful.",
        "fix": "Read the current AIBridge auth token and authenticate before sending commands; restart AIBridge if the token is stale.",
    },
    "BATCH_FAILED": {
        "meaning": "One or more batch sub-commands failed; earlier changes may remain.",
        "fix": "Inspect failed_index and the corresponding results entry, correct its inputs, and check for partial changes before retrying.",
    },
    "BATCH_ROLLED_BACK": {
        "meaning": "A batch sub-command failed and the batch reported its rollback outcome.",
        "fix": "Inspect failed_index, results, and rollback diagnostics; check the scene if rollback failed, then correct the failed sub-command before retrying.",
    },
    "CAPTURE_FAILED": {
        "meaning": "The requested viewport or PDF page image could not be rendered.",
        "fix": "For a viewport, reduce image dimensions or use a lighter display mode; for a PDF, check its path, page number, and rendering dependencies.",
    },
    "CHECKPOINT_NOT_FOUND": {
        "meaning": "The named checkpoint was absent from the registry or its snapshot file was missing.",
        "fix": "Call list_checkpoints and choose an existing checkpoint name, or create one with save_checkpoint.",
    },
    "COMMAND_BLOCKED_BY_SAFE_MODE": {
        "meaning": "The MCP server refused a code-execution tool because RHINO_SAFE_MODE is enabled.",
        "fix": "Unset RHINO_SAFE_MODE or set it to 0, restart the MCP server, and retry the requested tool.",
    },
    "COMMAND_CANCELLED_BEFORE_START": {
        "meaning": "The queued command timed out before execution began on the Rhino UI thread.",
        "fix": "Wait until Rhino is responsive, then resend the command if it is still wanted; the cancelled attempt made no changes.",
    },
    "COMMAND_FAILED": {
        "meaning": "The command failed without a more specific error classification.",
        "fix": "Read the message and diagnostics, correct the reported inputs or geometry, and retry only after checking for partial changes.",
    },
    "COMMAND_TIMEOUT": {
        "meaning": "The command did not finish within the request timeout and may already be executing.",
        "fix": "Inspect may_still_be_running and poll get_operation_result with request_id before resending a mutation.",
    },
    "CONFIRMATION_FAILED": {
        "meaning": "The client advertised confirmation support but could not obtain a usable user response.",
        "fix": "Retry with a client whose confirmation prompt works and obtain the user response before proceeding.",
    },
    "CONFIRMATION_REQUIRED": {
        "meaning": "The operation is waiting for confirmation of its reported impact.",
        "fix": "Review the reported impact and supply confirm=true only after the user authorizes the operation.",
    },
    "DIMENSION_MISMATCH": {
        "meaning": "One or more measured dimensions differed from their targets by more than the allowed tolerance.",
        "fix": "Read each deviation, correct the generator dimensions or placement, and run assert_dimensions again.",
    },
    "DISPLAY_MODE_NOT_FOUND": {
        "meaning": "The requested display mode could not be resolved in Rhino.",
        "fix": "Call list_display_modes and use an existing mode name or id, or create it with create_display_mode.",
    },
    "DUPLICATE_IN_FLIGHT": {
        "meaning": "A request with the same request_id is still executing after the join window expired.",
        "fix": "Poll get_operation_result with the same request_id instead of starting another mutation.",
    },
    "EMPTY_SCENE": {
        "meaning": "The document contained no geometry with a valid scene bounding box.",
        "fix": "Create or import geometry, then retry the scene operation.",
    },
    "EMPTY_SELECTION": {
        "meaning": "No objects with a valid bounding box remained after selector resolution and exclusions.",
        "fix": "Use query_scene to choose frameable objects and revise object_ids or the exclusion filters.",
    },
    "EXPORT_FAILED": {
        "meaning": "Rhino did not write the requested export file.",
        "fix": "Check the reported path, directory permissions, and format or extension, then retry exporting the intended objects.",
    },
    "FILE_NOT_FOUND": {
        "meaning": "The requested input file could not be found at the supplied path.",
        "fix": "Supply an existing file path accessible to the process reading it: the MCP server for PDFs or Rhino for DWG/DXF imports.",
    },
    "GROUP_NOT_FOUND": {
        "meaning": "The requested Rhino group could not be resolved by name or index.",
        "fix": "Call get_groups and pass an existing group name or group_index.",
    },
    "INCOMPLETE_BBOX": {
        "meaning": "Bounding-box framing was requested with only one corner supplied.",
        "fix": "Supply both box_min and box_max, or switch to location and target.",
    },
    "INVALID_ARGUMENTS": {
        "meaning": "Semantic validation found one or more invalid tool arguments before execution.",
        "fix": "Correct every parameter listed in error.problems and resend the complete call once.",
    },
    "INVALID_GEOMETRY": {
        "meaning": "The supplied geometry or requested construction could not produce the required valid result.",
        "fix": "Inspect the geometry diagnostics, repair the indicated shape or operands, and retry the construction.",
    },
    "INVALID_INPUT": {
        "meaning": "A command-specific input requirement was not satisfied.",
        "fix": "Correct the requirement named in the message, such as a nonempty targets or assertions list or an x, y, or z section axis.",
    },
    "INVALID_MODULE_NAME": {
        "meaning": "The requested module name was not a Python identifier without a file extension.",
        "fix": "Use an initial letter or underscore followed by letters, digits, or underscores, and omit .py.",
    },
    "INVALID_NAME": {
        "meaning": "The requested file or checkpoint name could not be sanitized into a usable name.",
        "fix": "Supply a nonempty file or checkpoint name containing valid filename characters.",
    },
    "INVALID_PATH": {
        "meaning": "The requested filesystem path was malformed or its parent directory did not exist.",
        "fix": "Provide a valid path including a filename and create its parent directory before retrying.",
    },
    "INVALID_REQUEST": {
        "meaning": "A request parameter had an invalid type, shape, or required value.",
        "fix": "Read the message and tool schema, correct the reported parameter, and resend; selectors accept a string or a string list.",
    },
    "KEY_NOT_FOUND": {
        "meaning": "The requested session-state key had no stored value.",
        "fix": "Call get_state without a key to list existing keys, or create the value with set_state.",
    },
    "LAYER_NOT_FOUND": {
        "meaning": "The requested layer could not be resolved in the current document.",
        "fix": "Use a suggested full layer path or call list_layers and choose an existing Parent::Child path.",
    },
    "MATERIAL_NOT_FOUND": {
        "meaning": "The requested material could not be resolved from the supplied layer, name, or index.",
        "fix": "Call list_materials and pass an existing material_name or material_index as supported by the tool, or choose a layer with an assigned material.",
    },
    "MISSING_DEPENDENCY": {
        "meaning": "A required Python package could not be imported by the MCP server.",
        "fix": "Install the package named in the message in the Python environment running the MCP server, then retry.",
    },
    "MODE_BLOCKED": {
        "meaning": "The current AIBridge mode does not allow the requested command.",
        "fix": "Switch AIBridge to Developer mode for code execution, or to Standard or Developer mode for a destructive command.",
    },
    "MODULE_EXISTS": {
        "meaning": "A saved module with the requested name already existed and overwrite was disabled.",
        "fix": "Choose another module name or pass overwrite=true to write_module after deciding to replace it.",
    },
    "MODULE_NOT_FOUND": {
        "meaning": "The requested saved Python module file did not exist.",
        "fix": "Call list_modules and choose an existing name, or save the module first with write_module.",
    },
    "NOTHING_TO_EXPORT": {
        "meaning": "No visible objects were available for the export.",
        "fix": "Make the intended objects visible or supply existing object ids, then export again.",
    },
    "NOT_A_BREP": {
        "meaning": "The resolved object did not provide the Brep geometry required by this operation.",
        "fix": "Use query_scene to choose a Brep or polysurface id, or convert the intended geometry before retrying.",
    },
    "NOT_A_CURVE": {
        "meaning": "The resolved object did not provide the curve geometry required by this operation.",
        "fix": "Use query_scene to choose a curve id, or create or extract a curve before retrying.",
    },
    "NOT_SUPPORTED": {
        "meaning": "The connected plugin does not support the requested protocol operation.",
        "fix": "Update the AIBridge plugin to a version supporting the operation; cancellation requires protocol 5 or newer.",
    },
    "NO_INTERSECTION": {
        "meaning": "The requested section plane did not intersect the supplied Brep.",
        "fix": "Read diagnostics.z_min and diagnostics.z_max and choose a z_height that crosses the object.",
    },
    "OBJECT_NOT_FOUND": {
        "meaning": "One or more requested scene objects could not be resolved in the current document.",
        "fix": "Inspect missing_ids and found_count, refresh ids with query_scene, and replace the missing object ids before retrying.",
    },
    "PY3_EXECUTION_FAILED": {
        "meaning": "The in-process CPython runner raised before it could return a script result.",
        "fix": "Read diagnostics.command_window and the exception message, inspect the scene for partial work, and correct the runner or script issue before retrying.",
    },
    "PY3_INPROC_UNAVAILABLE": {
        "meaning": "The connected plugin did not advertise the in-process CPython runner.",
        "fix": "Update the AIBridge plugin, or call execute_python3 with engine=\"rhinocode\" on Rhino 8.11 or newer.",
    },
    "PY3_NO_RESULT": {
        "meaning": "The in-process Script Editor runner returned without producing its CPython result file.",
        "fix": "Inspect diagnostics.command_window, diagnostics.run_error, and the scene for partial work; only then explicitly choose engine=\"rhinocode\" if needed, without automatically rerunning the script.",
    },
    "PY3_SCRIPT_ERROR": {
        "meaning": "The CPython script raised an exception or exited with an unsuccessful status inside Rhino.",
        "fix": "Read traceback, stdout, stderr, and exit_code, correct the script, and inspect partial geometry before rerunning execute_python3.",
    },
    "PY3_TIMEOUT": {
        "meaning": "The RhinoCode script did not produce a result file before the execution deadline.",
        "fix": "Inspect result_path and the scene because the script may still be running; wait for completion before retrying, then split future work or raise timeout_seconds up to 300.",
    },
    "RESERVED_MODULE_NAME": {
        "meaning": "The requested saved module name would shadow a reserved module or the rab helpers.",
        "fix": "Choose a module name outside the reserved names reported by write_module.",
    },
    "RESTORE_FAILED": {
        "meaning": "The checkpoint snapshot could not be read or imported successfully.",
        "fix": "Inspect the checkpoint and path diagnostics and the current document, then choose an intact snapshot from list_checkpoints.",
    },
    "RHINOCODE_FAILED": {
        "meaning": "The RhinoCode CLI failed to hand the script to the Rhino script server.",
        "fix": "Read stdout and stderr, check that rhinocode list shows the intended Rhino instance, and pass rhino_id if needed.",
    },
    "RHINOCODE_NOT_FOUND": {
        "meaning": "The server could not locate the RhinoCode command-line executable.",
        "fix": "Install or update Rhino 8.11 or newer and add its System directory to PATH, or use execute_python3 with engine=\"inprocess\" if the plugin advertises it.",
    },
    "RHINOCODE_UNSUPPORTED_RHINO_VERSION": {
        "meaning": "The selected RhinoCode execution path requires a newer Rhino version than the connected instance reports.",
        "fix": "Update Rhino to 8.11 or newer, use execute_script, or select engine=\"inprocess\" if the connected plugin advertises that runner.",
    },
    "RHINO_NOT_CONNECTED": {
        "meaning": "The MCP server lost or could not establish its connection to AIBridge.",
        "fix": "Open Rhino and run AIBridge. If a change may have started before the connection dropped, check the scene or get_operation_result before retrying.",
    },
    "RHINO_NOT_RUNNING": {
        "meaning": "The command required an active Rhino document but none was available.",
        "fix": "Open or create a document in Rhino and ensure AIBridge is loaded before retrying.",
    },
    "RHINO_PING_TIMEOUT": {
        "meaning": "AIBridge did not answer the server health check within its timeout.",
        "fix": "Check that Rhino is responsive and AIBridge is running, then retry ping.",
    },
    "SCRIPT_ERROR": {
        "meaning": "The IronPython script raised an exception during execution.",
        "fix": "Read the script exception and diagnostics, correct the IronPython 2 code, and use rab.help() to verify helper names before retrying.",
    },
    "SCRIPT_SERVER_FAILED": {
        "meaning": "The RhinoCode script server could not be started in the connected Rhino instance.",
        "fix": "Inspect start_result or the exception message, use Rhino 8.11 or newer, and start the RhinoCode script server before retrying the CLI path.",
    },
    "SYNTAX_ERROR": {
        "meaning": "The module source failed the server-side Python syntax check before it was saved.",
        "fix": "Fix the reported line and syntax, then resend write_module; code imported by execute_script must also support IronPython 2.",
    },
    "UNKNOWN_COMMAND": {
        "meaning": "The requested bridge command or Rhino command name was not recognized.",
        "fix": "Choose a name from alternatives, call list_commands for bridge commands, or call get_rhino_commands for run_command names.",
    },
    "USER_DECLINED": {
        "meaning": "The user declined or cancelled the requested operation at confirmation.",
        "fix": "Leave the operation unperformed and proceed only if the user requests it again.",
    },
    "VIEWPORT_EMPTY": {
        "meaning": "There was no active Rhino viewport for the requested display operation.",
        "fix": "Activate a Rhino viewport, then retry the display operation.",
    },
    "WRITE_FAILED": {
        "meaning": "The server could not write the requested Python module file.",
        "fix": "Check the reported filesystem error, fix permissions or free space in the AIBridge module directory, and resend write_module.",
    },
}
