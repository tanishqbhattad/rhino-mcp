# Tests for evals/distill_session.py - the session distiller.
#
# All of these run against synthetic WAL content. The distiller's value is that it
# reads logs real sessions already leave behind, so the parsing has to survive what
# those logs actually contain: truncated params, crash-truncated final lines, and
# operations that began but never ended.

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

EVALS = Path(__file__).resolve().parent.parent.parent / "evals"
sys.path.insert(0, str(EVALS))

distill = pytest.importorskip("distill_session")


def _wal(tmp_path: Path, records: list[dict], name: str = "wal_test.jsonl") -> Path:
    p = tmp_path / name
    p.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return p


def _op(rid: str, typ: str, t0: str, t1: str | None, status: str = "ok",
        params: str = "", version: int = 1) -> list[dict]:
    begin = {"ts": t0, "phase": "begin", "request_id": rid, "type": typ,
             "scene_version": version, "params": params}
    if t1 is None:
        return [begin]
    return [begin, {"ts": t1, "phase": "end", "request_id": rid, "type": typ,
                    "scene_version": version, "status": status}]


def test_pairs_begin_and_end_into_one_operation_with_duration(tmp_path):
    recs = _op("a", "execute_script",
               "2026-09-22T10:00:00.000000Z", "2026-09-22T10:00:02.500000Z")
    ops = distill.pair_operations(distill.load_wal(_wal(tmp_path, recs)))
    assert len(ops) == 1
    assert ops[0]["type"] == "execute_script"
    assert ops[0]["ms"] == pytest.approx(2500.0, abs=1.0)
    assert ops[0]["finished"] is True


def test_new_wal_failure_details_reach_taxonomy_alongside_legacy_records(tmp_path):
    records = []
    for i, fields in enumerate([
        {"error_code": "OBJECT_NOT_FOUND", "message": "Object wall not found"},
        {"error_code": "OBJECT_NOT_FOUND", "message": "Object roof not found"},
        {"error_code": "INVALID_ARGUMENTS", "message": "Invalid target"},
        {"message": "Invalid target"},
        {},  # Old logs only have status; they still load and form their own group.
    ]):
        pair = _op(str(i), "modify_object", f"2026-11-23T10:00:{i * 2:02}Z",
                   f"2026-11-23T10:00:{i * 2 + 1:02}Z", status="error")
        pair[-1].update(fields)
        records.extend(pair)
    ops = distill.pair_operations(distill.load_wal(_wal(tmp_path, records)))
    assert ops[0]["error_code"] == "OBJECT_NOT_FOUND"
    assert ops[0]["message"] == "Object wall not found"
    assert ops[-1]["error_code"] is None and ops[-1]["message"] is None
    failures = distill.report_data(ops)["taxonomy"]["failed_call"]
    assert [f["op_indices"] for f in failures] == [[0, 1], [2], [3], [4]]
    assert [f["error"] for f in failures[:3]] == [
        "OBJECT_NOT_FOUND", "INVALID_ARGUMENTS", "Invalid target",
    ]


def test_plugin_wal_end_record_carries_only_error_details_with_capped_single_line_message():
    plugin = EVALS.parent / "plugin"
    dispatch = (plugin / "AIBridgeServer.cs").read_text(encoding="utf-8-sig")
    end = dispatch[dispatch.index('WriteAheadLog.Append("end"'):].split(";", 1)[0]
    assert 'r?["status"]?.ToString()' in end
    assert 'r?["error_code"]?.ToString()' in end
    assert 'r?["message"]?.ToString()' in end
    source = (plugin / "OperationRegistry.cs").read_text(encoding="utf-8-sig")
    append = source[source.index("public static void Append("):source.index("public static JArray GetRecent(")]
    assert 'if (phase == "end" && status == "error")' in append
    assert 'entry["error_code"] = errorCode ?? "COMMAND_FAILED"' in append
    assert 'string.Join(" ", (message ?? "").Split(' in append
    assert "'\\r', '\\n', '\\u0085', '\\u2028', '\\u2029'" in append
    assert 'entry["message"] = singleLine.Length > 300 ? singleLine.Substring(0, 300) : singleLine' in append
    for name in ("AIBridgeServer.cs", "OperationRegistry.cs"):
        assert b"\n" not in (plugin / name).read_bytes().replace(b"\r\n", b"")


def test_operation_that_began_but_never_ended_is_kept_and_flagged(tmp_path):
    """A crash mid-command is the case the WAL exists for - it must not vanish."""
    recs = _op("a", "execute_script", "2026-09-22T10:00:00Z", "2026-09-22T10:00:01Z")
    recs += _op("b", "boolean_operation", "2026-09-22T10:00:02Z", None)
    ops = distill.pair_operations(distill.load_wal(_wal(tmp_path, recs)))
    assert len(ops) == 2
    unfinished = [o for o in ops if not o["finished"]]
    assert len(unfinished) == 1
    assert unfinished[0]["type"] == "boolean_operation"
    assert unfinished[0]["status"] == "UNFINISHED"
    assert distill.summarize(ops)["unfinished"] == unfinished


def test_truncated_final_line_is_skipped_not_fatal(tmp_path):
    """A crash can leave half a JSON record. Refusing the file would be perverse."""
    p = tmp_path / "wal_trunc.jsonl"
    good = _op("a", "create_object", "2026-09-22T10:00:00Z", "2026-09-22T10:00:01Z")
    text = "\n".join(json.dumps(r) for r in good) + "\n"
    text += '{"ts":"2026-09-22T10:00:02Z","phase":"begin","req'   # cut mid-write
    p.write_text(text, encoding="utf-8")

    ops = distill.pair_operations(distill.load_wal(p))
    assert len(ops) == 1
    assert ops[0]["type"] == "create_object"


def test_failures_and_retries_are_surfaced(tmp_path):
    """Repeat of a just-failed command type is the signature of a skill gap."""
    recs = _op("a", "execute_script", "2026-09-22T10:00:00Z",
               "2026-09-22T10:00:01Z", status="error")
    recs += _op("b", "execute_script", "2026-09-22T10:00:02Z", "2026-09-22T10:00:03Z")
    s = distill.summarize(distill.pair_operations(distill.load_wal(_wal(tmp_path, recs))))
    assert len(s["failures"]) == 1
    assert s["retries"]["execute_script"] == 1


def test_reads_are_not_counted_as_mutations(tmp_path):
    recs = _op("a", "query_scene", "2026-09-22T10:00:00Z", "2026-09-22T10:00:01Z")
    recs += _op("b", "create_object", "2026-09-22T10:00:02Z", "2026-09-22T10:00:03Z")
    s = distill.summarize(distill.pair_operations(distill.load_wal(_wal(tmp_path, recs))))
    assert s["operations"] == 2
    assert s["mutations"] == 1


def test_rab_helpers_are_mined_from_untruncated_params(tmp_path):
    params = json.dumps({"code": "rab.wall(a, b)\nrab.slab(pts)\nrab.wall(c, d)"})
    recs = _op("a", "execute_script", "2026-09-22T10:00:00Z",
               "2026-09-22T10:00:01Z", params=params)
    s = distill.summarize(distill.pair_operations(distill.load_wal(_wal(tmp_path, recs))))
    assert s["rab_calls"]["wall"] == 2
    assert s["rab_calls"]["slab"] == 1
    assert s["params_truncated"] == 0


def test_truncated_params_are_reported_rather_than_silently_empty(tmp_path):
    """The plugin truncates journaled params, so rab mining often CANNOT work.

    An empty 'rab helpers' section would read as 'this session used none', which is
    false. summarize must expose the truncation so the report can say so.
    """
    recs = _op("a", "execute_script", "2026-09-22T10:00:00Z", "2026-09-22T10:00:01Z",
               params='{"code":"import sys as _rabsys, os as _rabos\\n_rabdir = ...')
    s = distill.summarize(distill.pair_operations(distill.load_wal(_wal(tmp_path, recs))))
    assert s["rab_calls"] == {}
    assert s["params_truncated"] == 1
    assert s["params_total"] == 1


def test_scene_version_progression_is_tracked(tmp_path):
    recs = _op("a", "create_object", "2026-09-22T10:00:00Z", "2026-09-22T10:00:01Z",
               version=5)
    recs += _op("b", "create_object", "2026-09-22T10:00:02Z", "2026-09-22T10:00:03Z",
                version=91)
    s = distill.summarize(distill.pair_operations(distill.load_wal(_wal(tmp_path, recs))))
    assert s["scene_version_from"] == 5
    assert s["scene_version_to"] == 91


def test_report_renders_without_raising(tmp_path, capsys):
    recs = _op("a", "execute_script", "2026-09-22T10:00:00Z", "2026-09-22T10:00:04Z")
    recs += _op("b", "set_camera", "2026-09-22T10:00:05Z", "2026-09-22T10:00:05.100000Z")
    path = _wal(tmp_path, recs)
    distill.print_report(path, distill.pair_operations(distill.load_wal(path)))
    out = capsys.readouterr().out
    assert "command mix" in out
    assert "execute_script" in out
    assert "failures  : none" in out


def test_empty_wal_yields_no_operations(tmp_path):
    p = tmp_path / "wal_empty.jsonl"
    p.write_text("", encoding="utf-8")
    assert distill.pair_operations(distill.load_wal(p)) == []


# ── draft tolerances ─────────────────────────────────────────────────────


@pytest.mark.parametrize("scale", [3000.0, 3.0, 0.3])
def test_tolerance_is_one_percent_in_any_unit_system(scale):
    """An absolute floor like 1.0 assumes millimetres: in a metres document it
    allowed a whole metre of error on a 3 m wall (33%), catching nothing."""
    assert distill._tolerance(scale) == pytest.approx(scale * 0.01, abs=1e-3)


def test_tolerance_never_collapses_to_zero():
    assert distill._tolerance(0.0) > 0


def test_draft_asserts_elevation_not_just_extent():
    """Measured live: with height alone, a roof dropped from z=8000 to the ground
    kept its height and passed every drafted assertion. top_z must be drafted too."""
    import inspect
    src = inspect.getsource(distill.build_assertions)
    assert '"top_z"' in src and '"height"' in src


# Taxonomy tests use paired operations, not real session logs or a Rhino process.
def _tax_op(command="modify_object", params=None, status="ok", **fields):
    return {"request_id": "synthetic", "type": command,
            "ts": "2026-11-11T10:00:00Z", "ms": 1.0, "status": status,
            "scene_version": 1, "params": params if isinstance(params, str) else json.dumps(params or {}),
            "finished": True, **fields}


def test_failed_calls_group_by_command_and_code_or_first_message_line():
    ops = [
        _tax_op(status="error", error_code="BAD_ID", message="one"),
        _tax_op(status="error", error_code="BAD_ID", message="two"),
        _tax_op("delete_objects", status="error", error_code="BAD_ID"),
        _tax_op(status="error", message="invalid target\nfirst detail"),
        _tax_op(status="error", message="invalid target\nsecond detail"),
        _tax_op(status="error"),
    ]
    findings = distill.detect_failed_calls(ops)
    assert [f["op_indices"] for f in findings] == [[0, 1], [2], [3, 4], [5]]
    assert [f["count"] for f in findings] == [2, 1, 2, 1]
    assert findings[0]["error"] == "BAD_ID"
    assert findings[2]["error"] == "invalid target"
    assert "no code/message" in findings[3]["explanation"]
    assert all("\n" not in f["explanation"] for f in findings)


def test_failed_calls_exclude_success_unknown_and_unfinished():
    ops = [_tax_op(status=s) for s in ("ok", "?", "UNFINISHED")]
    ops.append(_tax_op(status="error", finished=False))
    assert distill.detect_failed_calls(ops) == []


def test_retry_nearly_same_params_at_window_boundary_counts_whole_chain_once():
    params = {"name": "Facade", "color": [120, 120, 120]}
    ops = [_tax_op("create_layer", params, "error"), _tax_op("ping"), _tax_op("ping"),
           _tax_op("create_layer", {**params, "color": [121, 120, 120]}, "error"),
           _tax_op("create_layer", {"color": [121, 120, 120], "name": "Facade"})]
    findings = distill.detect_retries(ops)
    assert len(findings) == 1
    assert findings[0]["op_indices"] == [0, 3, 4]
    assert findings[0]["attempts"] == 3
    assert findings[0]["succeeded"] is True


def test_retry_four_ops_later_is_outside_window():
    failed = _tax_op("create_layer", {"name": "Facade"}, "error")
    assert distill.detect_retries([failed, *[_tax_op("ping") for _ in range(3)],
                                  {**failed, "status": "ok"}]) == []


@pytest.mark.parametrize("params", [
    {"name": "Facade", "locked": True},  # added key is not a nearly-identical retry
    {"name": "A completely different building layer"},
])
def test_retry_requires_same_keys_and_small_text_edit(params):
    assert distill.detect_retries([
        _tax_op("create_layer", {"name": "Facade"}, "error"),
        _tax_op("create_layer", params),
    ]) == []


@pytest.mark.parametrize("final_status", ["error", "UNFINISHED"])
def test_retry_reports_attempts_without_claiming_success(final_status):
    findings = distill.detect_retries([
        _tax_op("create_layer", {"name": "Facade"}, "error"),
        _tax_op("create_layer", {"name": "Facade"}, final_status,
                finished=final_status != "UNFINISHED"),
    ])
    assert len(findings) == 1
    assert findings[0]["attempts"] == 2
    assert findings[0]["succeeded"] is False


@pytest.mark.parametrize("command", [
    "execute_script", "run_python", "execute_python3", "run_python3", "run_command",
])
def test_workaround_detects_structured_overlap_once_per_tool_and_op(command):
    key = "command" if command == "run_command" else "code"
    findings = distill.detect_workarounds([
        _tax_op(command, {key: "rs.AddBox(pts)\nrs.AddBox(other)\nrs.DeleteObject(old)"}),
    ])
    assert {f["structured_command"] for f in findings} == {"create_object", "delete_objects"}
    assert len(findings) == 2
    assert all(f["op_indices"] == [0] and f["command"] == command for f in findings)


def test_workaround_ignores_uncovered_code_metadata_and_longer_identifiers():
    ops = [
        _tax_op("execute_script", {"code": "rs.AddBoxCustom(pts)\nprint('hello')"}),
        _tax_op("execute_script", {"code": "pass", "notes": "rs.DeleteObject(old)"}),
        _tax_op("modify_object", {"name": "rs.DeleteObject(old)"}),
        _tax_op("run_command", {"command": "_-ExportSomething _Enter"}),
    ]
    assert distill.detect_workarounds(ops) == []


@pytest.mark.parametrize("params", [
    '{"code":"pass\\nrs.AddLayer(\\"Facade\\")\\nrs.MoveObject(obj, delta) ...',
    json.dumps(json.dumps({"code": 'rs.AddLayer("Facade")\nrs.MoveObject(obj, delta)'})),
])
def test_workaround_survives_truncated_and_doubly_escaped_params(params):
    findings = distill.detect_workarounds([_tax_op("run_python3", params=params)])
    assert {f["structured_command"] for f in findings} == {"create_layer", "transform_objects"}


@pytest.mark.parametrize("macro", ["_-Export file.stl _Enter", "-Export file.stl _Enter"])
def test_workaround_detects_export_macro(macro):
    findings = distill.detect_workarounds([_tax_op("run_command", {"command": macro})])
    assert findings[0]["structured_command"] == "export_objects"


@pytest.mark.parametrize("before,after,parameter", [
    ({"object_ids": ["wall"]}, {"object_ids": ["wall"], "copy": True}, "copy"),
    ({"object_id": "wall", "visible": True},
     {"object_id": "wall", "visible": False}, "visible"),
    ({"name": "Wall", "params": {"height": 3}},
     {"name": "Wall", "params": {"height": 4}}, "params.height"),
    ({"layer_name": "Wall"}, {"layer_name": "Wall", "roughness": 0.5}, "roughness"),
])
def test_wrong_default_reports_one_added_or_changed_parameter_on_same_target(before, after, parameter):
    findings = distill.detect_wrong_defaults([
        _tax_op(params=before), _tax_op("ping"), _tax_op("ping"), _tax_op(params=after),
    ])
    assert len(findings) == 1
    assert findings[0]["op_indices"] == [0, 3]
    assert findings[0]["parameter"] == parameter


@pytest.mark.parametrize("before,after", [
    ({"object_ids": ["wall"]}, {"object_ids": ["roof"], "copy": True}),
    ({"name": "Wall"}, {"name": "Roof", "copy": True}),
    ({"layer": "Wall"}, {"layer": "Roof", "copy": True}),
    ({"object_id": "wall", "layer": "Shell"},
     {"object_id": "roof", "layer": "Shell", "copy": True}),
    ({"name": "Wall"}, {"name": "Wall", "visible": True, "locked": False}),
    ({"name": "Wall", "visible": True}, {"name": "Wall"}),
    ({"copy": False}, {"copy": True}),  # no known target
    ({"name": "Wall"}, {"name": "Wall"}),
])
def test_wrong_default_rejects_different_targets_multiple_edits_removals_or_no_change(before, after):
    assert distill.detect_wrong_defaults([_tax_op(params=before), _tax_op(params=after)]) == []


def test_wrong_default_four_ops_later_is_outside_window():
    ops = [_tax_op(params={"id": "wall"}), *[_tax_op("ping") for _ in range(3)],
           _tax_op(params={"id": "wall", "copy": True})]
    assert distill.detect_wrong_defaults(ops) == []


def test_wrong_default_ignores_reordering_the_same_object_ids():
    before = {"object_ids": ["wall", "roof"]}
    reordered = {"object_ids": ["roof", "wall"]}
    assert distill.detect_wrong_defaults([_tax_op(params=before), _tax_op(params=reordered)]) == []
    findings = distill.detect_wrong_defaults([
        _tax_op(params=before), _tax_op(params={**reordered, "copy": True}),
    ])
    assert findings[0]["parameter"] == "copy"


def test_wrong_default_compares_nearest_call_on_target_and_ranks_parameters():
    ops = [_tax_op(params={"id": "wall"}),
           _tax_op(params={"id": "wall", "copy": True}),
           _tax_op(params={"id": "wall", "copy": False}),
           _tax_op(params={"id": "wall", "copy": False, "visible": False})]
    findings = distill.detect_wrong_defaults(ops)
    assert [f["op_indices"] for f in findings] == [[0, 1], [1, 2], [2, 3]]
    fixes = distill.build_fix_list({"wrong_default": findings})
    assert fixes == [{"category": "wrong_default", "command": "modify_object", "count": 3,
                      "fix_type": "default", "parameters": {"copy": 2, "visible": 1}}]


def test_call_storm_reports_maximal_run_of_ids_and_nested_numbers():
    ops = [_tax_op("ping")]
    ops += [_tax_op("transform_objects", {"object_ids": [f"wall-{i}"],
                   "translation": [i * 10, 0, 0], "copy": False}) for i in range(7)]
    ops.append(_tax_op("ping"))
    findings = distill.detect_call_storms(ops)
    assert len(findings) == 1
    assert findings[0]["op_indices"] == list(range(1, 8))
    assert findings[0]["run_length"] == 7
    assert findings[0]["command"] == "transform_objects"


def test_call_storm_four_calls_are_not_enough():
    assert distill.detect_call_storms([
        _tax_op(params={"id": str(i)}) for i in range(4)
    ]) == []


@pytest.mark.parametrize("breaker", [
    _tax_op("create_object", {"id": "other"}),
    _tax_op(params={"id": "other", "name": "different literal"}),
    _tax_op(params={"id": "other", "copy": True}),
])
def test_call_storm_requires_consecutive_same_command_and_shape(breaker):
    run = [_tax_op(params={"id": str(i), "copy": False}) for i in range(6)]
    run[3] = breaker
    assert distill.detect_call_storms(run) == []


def test_call_storm_includes_repeated_identical_calls_but_excludes_batch_itself():
    findings = distill.detect_call_storms([_tax_op(params={"id": "wall"})] * 5)
    assert findings[0]["run_length"] == 5
    assert distill.detect_call_storms([
        _tax_op("batch", {"commands": [{"type": "modify_object", "params": {"id": str(i)}}]})
        for i in range(5)
    ]) == []


def test_structural_detectors_abstain_on_truncated_params():
    ops = [_tax_op(params='{"id":"wall","translation":[0,...', status="error") for _ in range(5)]
    assert distill.detect_retries(ops) == []
    assert distill.detect_wrong_defaults(ops) == []
    assert distill.detect_call_storms(ops) == []


def _taxonomy_wal_records():
    calls = [
        ("create_layer", {"name": "Wall"}, "error"),
        ("create_layer", {"name": "Wall"}, "ok"),
        ("execute_script", {"code": "rs.DeleteObject(old)"}, "ok"),
        ("modify_object", {"id": "wall"}, "ok"),
        ("modify_object", {"id": "wall", "visible": False}, "ok"),
    ]
    calls += [("transform_objects", {"object_ids": [f"wall-{i}"], "translation": [i, 0, 0]}, "ok")
              for i in range(5)]
    records = []
    for i, (command, params, status) in enumerate(calls):
        pair = _op(str(i), command, f"2026-11-11T10:00:{i * 2:02}Z",
                   f"2026-11-11T10:00:{i * 2 + 1:02}Z", status, json.dumps(params))
        if status == "error":
            pair[-1].update(error_code="BAD_COLOR", message="invalid color\nuse RGB")
        records.extend(pair)
    return records


def test_report_json_cli_on_synthetic_wal_without_plugin_directory(tmp_path, monkeypatch):
    import subprocess

    path = _wal(tmp_path, _taxonomy_wal_records())
    monkeypatch.setenv("APPDATA", str(tmp_path / "no-plugin-directory"))
    result = subprocess.run([sys.executable, str(EVALS / "distill_session.py"), "report",
                             str(path), "--json"], capture_output=True, text=True,
                            cwd=tmp_path, timeout=15)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)  # also rejects extra text or multiple JSON objects
    assert data["operations"] == 10
    assert data["by_type"]["transform_objects"] == 5
    assert data["failures"][0]["error_code"] == "BAD_COLOR"
    assert data["failures"][0]["message"] == "invalid color\nuse RGB"
    assert data["total_ms"] == 10000
    assert {category: len(findings) for category, findings in data["taxonomy"].items()} == {
        "failed_call": 1, "retry": 1, "workaround": 1, "wrong_default": 1, "call_storm": 1,
    }
    assert data["taxonomy"]["retry"][0]["attempts"] == 2
    assert data["taxonomy"]["wrong_default"][0]["parameter"] == "visible"
    assert {row["fix_type"] for row in data["fix_list"]} == {"tool", "default", "error message", "skill"}


def test_report_appends_taxonomy_and_limits_examples(tmp_path, capsys):
    path = _wal(tmp_path, _taxonomy_wal_records())
    distill.print_report(path, distill.pair_operations(distill.load_wal(path)))
    out = capsys.readouterr().out
    assert out.index("command mix") < out.index("failures (") < out.index("Where the model fought the tool")
    assert "op 0,1  create_layer: retry succeeded after 2 attempts" in out
    assert "op 5,6,7,8,9  transform_objects: 5 consecutive calls" in out

    taxonomy = distill.classify_taxonomy([
        _tax_op("run_command", {"command": "_-Export file.stl _Enter"}) for _ in range(7)
    ])
    distill.print_taxonomy(taxonomy, distill.build_fix_list(taxonomy))
    out = capsys.readouterr().out
    assert "workaround: 7" in out
    assert out.count("is covered by export_objects") == 5


def test_fix_list_counts_grouped_failures_and_sorts_frequency_then_pair():
    ops = [_tax_op("create_layer", status="error", error_code="BAD_COLOR"),
           _tax_op("create_layer", status="error", error_code="BAD_COLOR"),
           _tax_op("create_layer", status="error", message="another error")]
    fixes = distill.build_fix_list(distill.classify_taxonomy(ops))
    assert [(f["category"], f["count"]) for f in fixes] == [("failed_call", 3), ("retry", 1)]
    # Every category has frequency one here, so alphabetical pair order breaks ties.
    taxonomy = distill.classify_taxonomy(distill.pair_operations(_taxonomy_wal_records()))
    fixes = distill.build_fix_list(taxonomy)
    assert [f["category"] for f in fixes] == sorted(taxonomy)


def test_taxonomy_does_not_mutate_paired_operations():
    ops = distill.pair_operations(_taxonomy_wal_records())
    before = json.dumps(ops)
    distill.report_data(ops)
    assert json.dumps(ops) == before
