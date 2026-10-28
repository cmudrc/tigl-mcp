"""The native TiGL route (2026-10-28): the same scripts the Docker runner
uses, run with this interpreter's own tigl3/tixi3 bindings when they are
installed, so a Windows laptop without Docker gets real geometry.

The runner's mechanics are exercised with a script that needs no TiGL; the
kernel itself is not faked anywhere. Whether the real bindings answer is
checked by hand (see PROJECT_JOURNAL.md, 28 October 2026).
"""

from __future__ import annotations

import json

import pytest

from tigl_mcp import cpacs_adapter

STEP = b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"


def test_native_runner_substitutes_the_work_folder_and_collects_outputs(
    monkeypatch,
):
    monkeypatch.setattr(cpacs_adapter, "_NATIVE_TIGL", True)
    script = (
        "import json, pathlib\n"
        "xml = pathlib.Path('/work/input.xml').read_text()\n"
        "json.dump({'seen': xml, 'where': '/work/'},"
        " open('/work/geometry.json', 'w'))\n"
    )
    out = cpacs_adapter._run_tigl_script_natively(
        "<cpacs/>", script, ("geometry.json", "missing.step")
    )
    assert out is not None and set(out) == {"geometry.json"}
    data = json.loads(out["geometry.json"])
    assert data["seen"] == "<cpacs/>"
    assert data["where"].endswith("/") and "/work/" not in data["where"]


def test_native_runner_is_off_without_the_bindings(monkeypatch):
    monkeypatch.setattr(cpacs_adapter, "_NATIVE_TIGL", False)
    run = cpacs_adapter._run_tigl_script_natively
    assert run("<cpacs/>", "open('/work/x', 'w')", ("x",)) is None


def test_native_runner_reports_a_script_that_wrote_nothing(monkeypatch):
    monkeypatch.setattr(cpacs_adapter, "_NATIVE_TIGL", True)
    run = cpacs_adapter._run_tigl_script_natively
    assert run("<cpacs/>", "raise SystemExit(3)", ("x",)) is None


def test_dispatcher_prefers_native_then_docker(monkeypatch):
    calls = []

    def native(*_a, **_k):
        calls.append("native")
        return {"x": b"1"}

    def docker(*_a, **_k):
        calls.append("docker")
        return {"x": b"2"}

    monkeypatch.setattr(cpacs_adapter, "_run_tigl_script_natively", native)
    monkeypatch.setattr(cpacs_adapter, "_run_tigl_script_in_docker", docker)
    run = cpacs_adapter._run_tigl_script
    assert run("<cpacs/>", "s", ("x",)) == ({"x": b"1"}, "native")
    assert calls == ["native"]
    monkeypatch.setattr(
        cpacs_adapter, "_run_tigl_script_natively", lambda *a, **k: None
    )
    assert run("<cpacs/>", "s", ("x",)) == ({"x": b"2"}, "docker")
    monkeypatch.setattr(
        cpacs_adapter, "_run_tigl_script_in_docker", lambda *a, **k: None
    )
    assert run("<cpacs/>", "s", ("x",)) is None


def test_results_are_labelled_native_when_the_bindings_ran(
    sample_cpacs_xml, monkeypatch, tmp_path
):
    report = {
        "tigl_version": "3.5.0",
        "included": ["wing W1"],
        "failed": [],
        "fused_surface_area_m2": 700.0,
    }
    geometry = {
        "tigl_version": "3.5.0",
        "wings": [{"uid": "W1", "span_m": 33.93, "symmetry": 2}],
        "fuselages": [],
        "errors": [],
    }

    def native(cpacs_xml, script, out_names, **_k):
        if out_names == ("output.step", "output.json"):
            return {"output.step": STEP, "output.json": json.dumps(report).encode()}
        if out_names == ("geometry.json",):
            return {"geometry.json": json.dumps(geometry).encode()}
        return None

    monkeypatch.setattr(cpacs_adapter, "_run_tigl_script_natively", native)
    monkeypatch.setattr(
        cpacs_adapter,
        "_run_tigl_script_in_docker",
        lambda *a, **k: pytest.fail("Docker must not be tried"),
    )
    real_build = cpacs_adapter.build_handles

    def build(cpacs_xml, uid):
        import inspect

        if inspect.stack()[1].function == "export_step":
            raise RuntimeError("no in-process handle")
        return real_build(cpacs_xml, uid)

    monkeypatch.setattr(cpacs_adapter, "build_handles", build)
    _, results = cpacs_adapter.run_adapter(sample_cpacs_xml, output_dir=str(tmp_path))
    assert results["step_source"] == "native_tigl_closed_solids"
    # the fused-body report is read for the native label too
    assert results["fused_surface_area_m2"] == 700.0
    assert results["geometry_source"] == "tigl 3.5.0 native"
    assert cpacs_adapter._try_export_cad(sample_cpacs_xml, "step") == (STEP, "native")
