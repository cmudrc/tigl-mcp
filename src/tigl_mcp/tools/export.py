"""Export tools for meshes and CAD files."""

from __future__ import annotations

import base64
import hashlib
import os
import sys
import tempfile
import types
from collections.abc import Iterator, Sized
from importlib import import_module
from pathlib import Path
from typing import Any, Literal, NoReturn

from tigl_mcp.cpacs import ComponentDefinition, TiglConfiguration
from tigl_mcp.errors import MCPError, raise_mcp_error
from tigl_mcp.session_manager import SessionManager
from tigl_mcp.tooling import ToolDefinition, ToolParameters
from tigl_mcp.tools.common import format_bounding_box, require_session

MeshFormat = Literal["stl", "vtk", "collada", "su2"]


class ExportMeshParams(ToolParameters):
    """Parameters for export_component_mesh."""

    session_id: str
    component_uid: str
    format: MeshFormat
    meshing_options: dict[str, float] | None = None


class ExportCadParams(ToolParameters):
    """Parameters for export_configuration_cad."""

    session_id: str
    format: Literal["step", "iges"]
    # If set, export only this component as a single solid STEP.
    component_uid: str | None = None
    # Where to write the file. Default: a fresh temporary directory. The
    # returned cad_path is what the CFD server's mesher takes.
    output_path: str | None = None
    # The encoded file content as well. Off by default: a 400 KB string in a
    # tool response is something a model-driven client copies, and truncates.
    include_base64: bool = False


def _count_stl_triangles(mesh_bytes: bytes) -> int | None:
    """Count triangles in an ASCII or binary STL payload."""
    # ASCII STL
    text = mesh_bytes.decode("ascii", errors="ignore")
    ascii_count = text.count("endfacet")
    if ascii_count > 0:
        return ascii_count

    # Binary STL: 80-byte header, 4-byte LE triangle count, 50-byte records.
    if len(mesh_bytes) >= 84:
        binary_count = int.from_bytes(mesh_bytes[80:84], byteorder="little")
        expected_len = 84 + (binary_count * 50)
        if binary_count > 0 and expected_len <= len(mesh_bytes):
            return binary_count

    return None


def _looks_like_stl_payload(mesh_bytes: bytes) -> bool:
    """Heuristic STL validation for exported payloads."""
    if not mesh_bytes:
        return False
    if _count_stl_triangles(mesh_bytes) is not None:
        return True

    text = mesh_bytes.decode("ascii", errors="ignore").strip()
    if text.startswith("solid") and "endsolid" in text:
        return True

    return False


def _coerce_mesh_bytes(  # pragma: no cover
    raw_mesh: object, format_label: str
) -> bytes:
    """Ensure mesh payloads are bytes, raising on unsupported types."""
    if isinstance(raw_mesh, bytes):
        return raw_mesh
    if isinstance(raw_mesh, str):
        return raw_mesh.encode("utf-8")
    raise_mcp_error(
        "MeshExportError",
        f"TiGL returned unsupported {format_label} mesh content of type",
        f" {type(raw_mesh)}",
    )


def _raise_unsupported_format(mesh_format: MeshFormat, component_uid: str) -> NoReturn:
    """Raise a standardized error for unsupported mesh formats."""
    raise_mcp_error(
        "MeshExportError",
        (
            "Mesh export failed: format "
            f"'{mesh_format}' not supported for component {component_uid}."
        ),
    )


def _ensure_export_supported(
    tigl_handle: TiglConfiguration, mesh_format: MeshFormat, component_uid: str
) -> None:
    """Verify requested mesh export format is supported and fail clearly when not."""
    supported_native_formats: set[MeshFormat] = {"stl", "vtk", "collada", "su2"}
    if mesh_format in supported_native_formats:
        return

    _raise_unsupported_format(mesh_format, component_uid)


def _export_su2_via_tigl(
    tigl_handle: TiglConfiguration,
    component: ComponentDefinition,
    cpacs_xml: str = "",
) -> bytes:
    """Export SU2 mesh bytes using TiGL STL export combined with meshio conversion."""
    try:
        meshio_module: Any = import_module("meshio")
        if _has_real_tigl_exports(tigl_handle):
            stl_bytes = _export_stl_bytes_via_tigl3(tigl_handle, component)
        else:
            stl_bytes = _export_mesh_via_docker_or_fail(component, "stl", cpacs_xml)
    except MCPError:
        raise
    except Exception as exc:  # pragma: no cover - defensive path
        raise_mcp_error(
            "MeshExportError",
            f"Failed to export STL mesh for '{component.uid}' via TiGL",
            str(exc),
        )

    if not stl_bytes:
        raise_mcp_error(
            "MeshExportError", f"TiGL returned empty STL mesh for '{component.uid}'"
        )

    try:
        # Windows does not allow meshio to reopen a NamedTemporaryFile while
        # Python still holds it open. Use a private temporary directory so
        # conversion has normal, cross-platform file semantics.
        with tempfile.TemporaryDirectory() as temp_dir:
            stl_path = Path(temp_dir) / "mesh.stl"
            stl_path.write_bytes(stl_bytes)
            mesh = meshio_module.read(stl_path, file_format="stl")

        class _SU2Cell:
            def __init__(self, cell_type: str, data: Sized) -> None:
                self.type = cell_type
                self.data = data

            def __iter__(self) -> Iterator[object]:
                yield self.type
                yield self.data

            def __len__(self) -> int:
                return len(self.data)

        converted_cells = [_SU2Cell(cell.type, cell.data) for cell in mesh.cells]
        mesh_to_write = types.SimpleNamespace(
            points=mesh.points, cells=converted_cells, cell_data=mesh.cell_data
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            su2_path = Path(temp_dir) / "mesh.su2"
            meshio_module.write(su2_path, mesh_to_write, file_format="su2")
            su2_bytes = su2_path.read_bytes()
    except MCPError:
        raise
    except Exception as exc:  # pragma: no cover - defensive path
        raise_mcp_error(
            "MeshExportError",
            f"Failed to export SU2 mesh for '{component.uid}' via meshio",
            str(exc),
        )

    if not su2_bytes or b"NDIME=" not in su2_bytes:
        raise_mcp_error(
            "MeshExportError",
            f"Conversion to SU2 failed or output invalid for '{component.uid}'",
        )

    return su2_bytes


def _has_real_tigl_exports(tigl_handle: object) -> bool:
    """Check whether the handle has real TiGL export methods (vs stub)."""
    export_methods = (
        "exportMeshedWingSTL",
        "exportMeshedGeometrySTL",
        "exportFusedSTEP",
    )
    return any(callable(getattr(tigl_handle, name, None)) for name in export_methods)


def _export_real_stl_bytes(
    tigl_handle: object, component: ComponentDefinition
) -> bytes:  # pragma: no cover
    """Export real STL bytes via TiGL meshed export methods."""
    if os.environ.get("TIGL_MCP_DEBUG_EXPORTS") == "1":
        keys = ("export", "step", "iges", "stp", "stl", "write", "save", "mesh")
        methods = [
            name for name in dir(tigl_handle) if any(k in name.lower() for k in keys)
        ]
        print(
            f"[tigl-mcp][debug] tigl_handle export-ish methods: {methods}",
            file=sys.stderr,
            flush=True,
        )

    errors: list[str] = []

    try:
        stl_bytes = _export_stl_bytes_via_tigl3(tigl_handle, component)
        if _looks_like_stl_payload(stl_bytes):
            return stl_bytes
        errors.append(f"shape->stl not recognized as STL ({len(stl_bytes)} B)")
    except Exception as exc:
        errors.append(f"shape->stl failed: {type(exc).__name__}: {exc}")

    raise_mcp_error(
        "MeshExportError",
        "No working STL export route found.",
        " | ".join(errors[:10]),
    )


def _export_mesh_via_docker_or_fail(
    component: ComponentDefinition,
    mesh_format: str,
    cpacs_xml: str,
) -> bytes:
    """Mesh one component with containerised TiGL, or raise a structured error.

    This replaces a synthetic payload that returned the same single triangle
    for every component and every aircraft.
    """
    from tigl_mcp.cpacs_adapter import _try_export_mesh_via_docker

    mesh_bytes = (
        _try_export_mesh_via_docker(
            cpacs_xml, component.uid, component.type_name, mesh_format
        )
        if cpacs_xml
        else None
    )
    if mesh_bytes is None:
        raise_mcp_error(
            "MeshExportUnavailable",
            f"Cannot mesh '{component.uid}' as {mesh_format.upper()}: no TiGL "
            "kernel is available.",
            "Native TiGL bindings (tigl3/tixi3) are not importable and the "
            "containerised fallback did not produce a mesh. Install TiGL "
            "(https://github.com/DLR-SC/tigl), or start Docker Desktop so the "
            "tigl-mcp:dev image can run. TiGL meshes wings and fuselages by "
            "UID; other component types are not supported.",
        )
    return mesh_bytes


def _export_mesh_bytes(
    tigl_handle: TiglConfiguration,
    component: ComponentDefinition,
    mesh_format: MeshFormat,
    cpacs_xml: str = "",
) -> bytes:
    """Export mesh content for the requested format."""
    if mesh_format == "su2":
        return _export_su2_via_tigl(tigl_handle, component, cpacs_xml)

    if mesh_format == "stl" and _has_real_tigl_exports(tigl_handle):
        return _export_real_stl_bytes(tigl_handle, component)

    return _export_mesh_via_docker_or_fail(component, mesh_format, cpacs_xml)


def _looks_like_handle(mesh_bytes: bytes) -> bool:
    """Detect legacy handle payloads masquerading as mesh bytes."""
    try:
        mesh_text = mesh_bytes.decode("ascii")
    except UnicodeDecodeError:
        return False
    return mesh_text.startswith("mesh:") or mesh_text.startswith("su2-from-stl:")


def _validate_mesh_bytes(
    mesh_bytes: bytes, mesh_format: MeshFormat, component: ComponentDefinition
) -> bytes:
    """Ensure exported mesh payloads are real, non-empty bytes."""
    if mesh_bytes is None or len(mesh_bytes) == 0:
        _raise_unsupported_format(mesh_format, component.uid)

    if _looks_like_handle(mesh_bytes):
        _raise_unsupported_format(mesh_format, component.uid)

    if mesh_format == "su2" and b"NDIME=" not in mesh_bytes:
        raise_mcp_error(
            "MeshExportError",
            f"Conversion to SU2 failed or output invalid for '{component.uid}'",
        )

    return mesh_bytes


def export_component_mesh_tool(session_manager: SessionManager) -> ToolDefinition:
    """Create the export_component_mesh tool."""

    def handler(raw_params: dict[str, object]) -> dict[str, object]:
        try:
            params = ExportMeshParams.model_validate(raw_params)
            _, tigl_handle, config = require_session(session_manager, params.session_id)
            if os.environ.get("TIGL_MCP_DEBUG_EXPORTS") == "1":
                keys = ("export", "step", "iges", "stp", "stl", "write", "save", "mesh")
                methods = [
                    name
                    for name in dir(tigl_handle)
                    if any(k in name.lower() for k in keys)
                ]
                print(
                    f"[tigl-mcp][debug] tigl_handle export-ish methods: {methods}",
                    file=sys.stderr,
                    flush=True,
                )

            component = config.find_component(params.component_uid)
            if component is None:
                raise_mcp_error(
                    "NotFound", f"Component '{params.component_uid}' not found"
                )

            _ensure_export_supported(
                tigl_handle=tigl_handle,
                mesh_format=params.format,
                component_uid=params.component_uid,
            )
            mesh_bytes = _export_mesh_bytes(
                tigl_handle=tigl_handle,
                component=component,
                mesh_format=params.format,
                cpacs_xml=session_manager.get_cpacs_xml(params.session_id) or "",
            )
            validated_mesh = _validate_mesh_bytes(mesh_bytes, params.format, component)
            mesh_base64 = base64.b64encode(validated_mesh).decode("utf-8")

            result: dict[str, object] = {
                "format": params.format,
                "mesh_base64": mesh_base64,
                "bounding_box": format_bounding_box(component.bounding_box),
            }
            tri_count = _count_stl_triangles(validated_mesh)
            if tri_count is not None:
                result["num_triangles"] = tri_count

            return result
        except MCPError as error:
            raise error
        except Exception as exc:  # pragma: no cover - defensive path
            raise_mcp_error(
                "MeshExportError", "Failed to export component mesh", str(exc)
            )

    return ToolDefinition(
        name="export_component_mesh",
        description="Export a component mesh as base64-encoded content.",
        parameters_model=ExportMeshParams,
        handler=handler,
        output_schema={},
    )


def _make_closed_solid_step(  # pragma: no cover
    tigl_handle: object, out_path: Path
) -> bool:
    """Build watertight solids from TiGL loft shells and export STEP."""
    try:
        brep_algo_api = import_module("OCC.Core.BRepAlgoAPI")
        brep_builder_api = import_module("OCC.Core.BRepBuilderAPI")
        shape_fix_api = import_module("OCC.Core.ShapeFix")
        step_control_api = import_module("OCC.Core.STEPControl")
        top_abs_api = import_module("OCC.Core.TopAbs")
        top_exp_api = import_module("OCC.Core.TopExp")
        topo_ds_api = import_module("OCC.Core.TopoDS")
        tigl_configuration_api = import_module("tigl3.configuration")
    except Exception:
        return False

    BRepAlgoAPI_Fuse = brep_algo_api.BRepAlgoAPI_Fuse
    BRepBuilderAPI_MakeSolid = brep_builder_api.BRepBuilderAPI_MakeSolid
    ShapeFix_Shell = shape_fix_api.ShapeFix_Shell
    STEPControl_AsIs = step_control_api.STEPControl_AsIs
    STEPControl_Writer = step_control_api.STEPControl_Writer
    TopAbs_SHELL = top_abs_api.TopAbs_SHELL
    TopExp_Explorer = top_exp_api.TopExp_Explorer
    topods = topo_ds_api.topods
    CCPACSConfigurationManager_get_instance = (
        tigl_configuration_api.CCPACSConfigurationManager_get_instance
    )

    handle_val = getattr(tigl_handle, "_handle", None)
    if handle_val is None:
        return False
    handle_int = getattr(handle_val, "value", handle_val)

    try:
        config_manager = CCPACSConfigurationManager_get_instance()
        config = config_manager.get_configuration(handle_int)
    except Exception:
        return False

    solids: list[Any] = []

    def _shells_to_solids(shape: object) -> None:
        explorer = TopExp_Explorer(shape, TopAbs_SHELL)
        while explorer.More():
            shell = topods.Shell(explorer.Current())
            if not shell.Closed():
                fixer = ShapeFix_Shell(shell)
                fixer.Perform()
                shell = fixer.Shell()
            maker = BRepBuilderAPI_MakeSolid(shell)
            if maker.IsDone():
                solids.append(maker.Solid())
            explorer.Next()

    for index in range(1, config.get_wing_count() + 1):
        wing = config.get_wing(index)
        _shells_to_solids(wing.get_loft().shape())
        try:
            mirrored = wing.get_mirrored_loft()
            if mirrored is not None:
                _shells_to_solids(mirrored.shape())
        except Exception:
            pass

    for index in range(1, config.get_fuselage_count() + 1):
        fuselage = config.get_fuselage(index)
        _shells_to_solids(fuselage.get_loft().shape())
        try:
            mirrored = fuselage.get_mirrored_loft()
            if mirrored is not None:
                _shells_to_solids(mirrored.shape())
        except Exception:
            pass

    if not solids:
        return False

    fused = solids[0]
    for solid in solids[1:]:
        fuser = BRepAlgoAPI_Fuse(fused, solid)
        if fuser.IsDone():
            fused = fuser.Shape()

    writer = STEPControl_Writer()
    writer.Transfer(fused, STEPControl_AsIs)
    status = writer.Write(str(out_path))
    return status == 1 and out_path.exists() and out_path.stat().st_size > 0


def _make_single_component_step(  # pragma: no cover
    tigl_handle: object,
    component: ComponentDefinition,
    out_path: Path,
) -> bool:
    """Export one wing or fuselage as a single solid STEP (for Gmsh box-minus-solid)."""
    try:
        brep_algo_api = import_module("OCC.Core.BRepAlgoAPI")
        brep_builder_api = import_module("OCC.Core.BRepBuilderAPI")
        shape_fix_api = import_module("OCC.Core.ShapeFix")
        step_control_api = import_module("OCC.Core.STEPControl")
        top_abs_api = import_module("OCC.Core.TopAbs")
        top_exp_api = import_module("OCC.Core.TopExp")
        topo_ds_api = import_module("OCC.Core.TopoDS")
        tigl_configuration_api = import_module("tigl3.configuration")
    except Exception:
        return False

    BRepAlgoAPI_Fuse = brep_algo_api.BRepAlgoAPI_Fuse
    BRepBuilderAPI_MakeSolid = brep_builder_api.BRepBuilderAPI_MakeSolid
    ShapeFix_Shell = shape_fix_api.ShapeFix_Shell
    STEPControl_AsIs = step_control_api.STEPControl_AsIs
    STEPControl_Writer = step_control_api.STEPControl_Writer
    TopAbs_SHELL = top_abs_api.TopAbs_SHELL
    TopExp_Explorer = top_exp_api.TopExp_Explorer
    topods = topo_ds_api.topods
    CCPACSConfigurationManager_get_instance = (
        tigl_configuration_api.CCPACSConfigurationManager_get_instance
    )

    handle_val = getattr(tigl_handle, "_handle", None)
    if handle_val is None:
        return False
    handle_int = getattr(handle_val, "value", handle_val)

    try:
        config_manager = CCPACSConfigurationManager_get_instance()
        config = config_manager.get_configuration(handle_int)
    except Exception:
        return False

    solids: list[Any] = []

    def _shells_to_solids(shape: object) -> None:
        explorer = TopExp_Explorer(shape, TopAbs_SHELL)
        while explorer.More():
            shell = topods.Shell(explorer.Current())
            if not shell.Closed():
                fixer = ShapeFix_Shell(shell)
                fixer.Perform()
                shell = fixer.Shell()
            maker = BRepBuilderAPI_MakeSolid(shell)
            if maker.IsDone():
                solids.append(maker.Solid())
            explorer.Next()

    type_lower = (component.type_name or "").lower()
    idx = int(component.index)
    if "wing" in type_lower and 1 <= idx <= config.get_wing_count():
        wing = config.get_wing(idx)
        _shells_to_solids(wing.get_loft().shape())
        try:
            mirrored = wing.get_mirrored_loft()
            if mirrored is not None:
                _shells_to_solids(mirrored.shape())
        except Exception:
            pass
    elif "fuselage" in type_lower and 1 <= idx <= config.get_fuselage_count():
        fuselage = config.get_fuselage(idx)
        _shells_to_solids(fuselage.get_loft().shape())
        try:
            mirrored = fuselage.get_mirrored_loft()
            if mirrored is not None:
                _shells_to_solids(mirrored.shape())
        except Exception:
            pass
    else:
        return False

    if not solids:
        return False

    fused = solids[0]
    for solid in solids[1:]:
        fuser = BRepAlgoAPI_Fuse(fused, solid)
        if fuser.IsDone():
            fused = fuser.Shape()

    writer = STEPControl_Writer()
    writer.Transfer(fused, STEPControl_AsIs)
    status = writer.Write(str(out_path))
    return status == 1 and out_path.exists() and out_path.stat().st_size > 0


def _export_single_component_cad(
    tigl_handle: object,
    component: ComponentDefinition,
    cad_format: str,
) -> bytes:
    """Export one component as a single solid STEP; only STEP is supported."""
    if cad_format != "step":
        raise_mcp_error(
            "CadExportError",
            "Single-component export is only supported for format 'step'.",
        )
    with tempfile.NamedTemporaryFile(suffix=".step", delete=False) as file_obj:
        out_path = Path(file_obj.name)
    try:
        out_path.unlink(missing_ok=True)
        if not _make_single_component_step(tigl_handle, component, out_path):
            raise_mcp_error(
                "CadExportError",
                f"Could not export single solid STEP for component '{component.uid}'.",
            )
        return out_path.read_bytes()
    finally:
        out_path.unlink(missing_ok=True)


def _export_configuration_cad_bytes_via_tigl(
    tigl_handle: object, cad_format: str
) -> bytes:  # pragma: no cover
    """Export full-aircraft CAD bytes using available TiGL methods."""
    suffix = ".step" if cad_format == "step" else ".iges"

    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as file_obj:
        out_path = Path(file_obj.name)

    try:
        out_path.unlink(missing_ok=True)

        if cad_format == "step" and _make_closed_solid_step(tigl_handle, out_path):
            return out_path.read_bytes()

        if cad_format == "step":
            candidates = [
                "exportFusedSTEP",
                "exportSTEP",
                "exportFusedStep",
                "exportStep",
            ]
        else:
            candidates = [
                "exportFusedIGES",
                "exportIGES",
                "exportFusedIges",
                "exportIges",
            ]

        tried: list[str] = []
        errors: list[str] = []

        for name in candidates:
            fn = getattr(tigl_handle, name, None)
            if not callable(fn):
                continue

            tried.append(name)
            try:
                fn(str(out_path))
            except TypeError:
                try:
                    fn(str(out_path), True)
                except Exception as exc:
                    errors.append(f"{name}: {type(exc).__name__}: {exc}")
                    continue
            except Exception as exc:
                errors.append(f"{name}: {type(exc).__name__}: {exc}")
                continue

            if out_path.exists() and out_path.stat().st_size > 0:
                return out_path.read_bytes()

        for name in ["exportConfiguration", "exportconfiguration", "export"]:
            fn = getattr(tigl_handle, name, None)
            if not callable(fn):
                continue

            tried.append(name)
            try:
                fn(str(out_path))
                if out_path.exists() and out_path.stat().st_size > 0:
                    return out_path.read_bytes()
            except Exception as exc:
                errors.append(f"{name}: {type(exc).__name__}: {exc}")

        raise_mcp_error(
            "CadExportError",
            f"TiGL could not export {cad_format.upper()} CAD.",
            {"methods_tried": tried, "errors": errors[:10]},
        )
    finally:
        out_path.unlink(missing_ok=True)


def export_configuration_cad_tool(session_manager: SessionManager) -> ToolDefinition:
    """Create the export_configuration_cad tool."""

    def handler(raw_params: dict[str, object]) -> dict[str, object]:
        try:
            params = ExportCadParams.model_validate(raw_params)
            tixi_handle, tigl_handle, config = require_session(
                session_manager, params.session_id
            )

            cpacs_xml = session_manager.get_cpacs_xml(params.session_id)
            if not cpacs_xml:
                cpacs_xml = getattr(tixi_handle, "xml_content", "") or ""
            cpacs_xml_base64 = base64.b64encode(cpacs_xml.encode("utf-8")).decode(
                "utf-8"
            )

            export_capable = any(
                callable(getattr(tigl_handle, name, None))
                for name in (
                    "exportFusedSTEP",
                    "exportSTEP",
                    "exportConfiguration",
                    "export",
                )
            )

            if params.component_uid and export_capable:
                component = config.find_component(params.component_uid)
                if component is None:
                    raise_mcp_error(
                        "NotFound",
                        f"Component '{params.component_uid}' not found.",
                    )
                cad_bytes = _export_single_component_cad(
                    tigl_handle, component, params.format
                )
                source = "tigl_single_component"
            elif export_capable:
                cad_bytes = _export_configuration_cad_bytes_via_tigl(
                    tigl_handle, params.format
                )
                source = "tigl"
            else:
                # The parser's handle cannot export. Fall through to the TiGL
                # scripts the adapter uses (native bindings, else the container),
                # so this tool and the deterministic pipeline produce identical
                # geometry from identical inputs.
                # Previously this branch returned f"cad:{format}:{cpacs_xml}",
                # which was the raw CPACS text labelled as CAD.
                from tigl_mcp.cpacs_adapter import _try_export_cad

                exported = _try_export_cad(cpacs_xml, params.format)
                if exported is None:
                    raise_mcp_error(
                        "CadExportUnavailable",
                        f"Cannot export {params.format.upper()} CAD: no TiGL "
                        "kernel is available.",
                        "Native TiGL bindings (tigl3/tixi3) are not importable "
                        "and the containerised fallback did not produce a file. "
                        "Install TiGL (https://github.com/DLR-SC/tigl), or start "
                        "Docker Desktop so the tigl-mcp:dev image can run.",
                    )
                cad_bytes, backend = exported
                source = f"{backend}_tigl"

            # Write the file and return its path. Found 2026-10-08: a
            # model-driven client (Kiro) copied 528 of 535,928 base64
            # characters into the mesher; the servers share a machine, so a
            # path is the hand-off.
            if params.output_path:
                cad_path = Path(params.output_path)
                cad_path.parent.mkdir(parents=True, exist_ok=True)
            else:
                suffix = ".step" if params.format == "step" else ".igs"
                cad_path = Path(tempfile.mkdtemp(prefix="tigl_cad_")) / (
                    "aircraft" + suffix
                )
            cad_path.write_bytes(cad_bytes)
            out: dict[str, object] = {
                "format": params.format,
                "cad_path": str(cad_path),
                "cad_bytes": len(cad_bytes),
                "cad_sha256": hashlib.sha256(cad_bytes).hexdigest(),
                "source": source,
                "cpacs_xml_base64": cpacs_xml_base64,
            }
            if params.include_base64:
                out["cad_base64"] = base64.b64encode(cad_bytes).decode("utf-8")
            return out
        except MCPError as error:
            raise error
        except Exception as exc:  # pragma: no cover - defensive path
            raise_mcp_error(
                "CadExportError", "Failed to export configuration", str(exc)
            )

    return ToolDefinition(
        name="export_configuration_cad",
        description=(
            "Export the full configuration CAD (or a single component when "
            "component_uid is set) to a file and return its path as cad_path. "
            "Pass cad_path to su2_generate_mesh_from_step as step_path. Set "
            "include_base64 only if the file content itself is needed."
        ),
        parameters_model=ExportCadParams,
        handler=handler,
        output_schema={},
    )


def _uid_candidates(component: ComponentDefinition) -> list[str]:  # pragma: no cover
    """Return UID variants to try when calling TiGL export methods."""
    uid = component.uid
    candidates = [uid, uid.replace("_", ""), uid.replace("_", "").title()]
    seen: set[str] = set()
    result: list[str] = []
    for candidate in candidates:
        if candidate and candidate not in seen:
            seen.add(candidate)
            result.append(candidate)
    return result


def _export_stl_bytes_via_tigl3(  # pragma: no cover
    tigl: object, component: ComponentDefinition
) -> bytes:
    """Export STL bytes from TiGL meshed export methods using UID/index fallbacks."""
    with tempfile.NamedTemporaryFile(suffix=".stl", delete=False) as file_obj:
        stl_path = Path(file_obj.name)

    errors: list[str] = []

    def _try(method: str, *args: object) -> bytes | None:
        fn = getattr(tigl, method, None)
        if not callable(fn):
            return None
        try:
            stl_path.unlink(missing_ok=True)
            fn(*args)
            if stl_path.exists():
                stl_bytes = stl_path.read_bytes()
                if _looks_like_stl_payload(stl_bytes):
                    return stl_bytes
                errors.append(
                    f"{method}{args} wrote {len(stl_bytes)} bytes (unrecognized STL)"
                )
            else:
                errors.append(f"{method}{args} produced no file")
        except Exception as exc:
            errors.append(f"{method}{args} {type(exc).__name__}: {exc}")
        return None

    try:
        component_type = (component.type_name or "").lower()
        uid_list = _uid_candidates(component)
        index = int(component.index)
        deflection = float(os.environ.get("TIGL_STL_DEFLECTION", "0.001"))

        if "wing" in component_type:
            for uid in uid_list:
                for method, args in [
                    ("exportMeshedWingSTLByUID", (uid, str(stl_path), deflection)),
                    ("exportMeshedWingSTLByUID", (uid, str(stl_path))),
                ]:
                    out = _try(method, *args)
                    if out is not None:
                        return out

            for method, args in [
                ("exportMeshedWingSTL", (index, str(stl_path), deflection)),
                ("exportMeshedWingSTL", (index, str(stl_path))),
            ]:
                out = _try(method, *args)
                if out is not None:
                    return out

        if "fuselage" in component_type:
            for uid in uid_list:
                for method, args in [
                    ("exportMeshedFuselageSTLByUID", (uid, str(stl_path), deflection)),
                    ("exportMeshedFuselageSTLByUID", (uid, str(stl_path))),
                ]:
                    out = _try(method, *args)
                    if out is not None:
                        return out

            for method, args in [
                ("exportMeshedFuselageSTL", (index, str(stl_path), deflection)),
                ("exportMeshedFuselageSTL", (index, str(stl_path))),
            ]:
                out = _try(method, *args)
                if out is not None:
                    return out

        if callable(getattr(tigl, "exportMeshedGeometrySTL", None)):
            errors.append(
                "exportMeshedGeometrySTL exports full configuration; skipped for "
                "component export."
            )

        if not errors:
            errors.append(
                f"No component-specific STL export methods for '{component.uid}' "
                f"({component.type_name})."
            )

        raise_mcp_error(
            "MeshExportError",
            "No working STL export route found.",
            {"errors": errors[:20]},
        )
    finally:
        stl_path.unlink(missing_ok=True)
