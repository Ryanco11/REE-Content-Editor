"""Build a geometry-only Unreal Editor level from a REE Content Editor scene export."""

import argparse
from contextlib import contextmanager
import json
import math
from pathlib import Path
import re

import unreal


# Set these before using File > Execute Python Script in Unreal Editor.
EXPORT_FOLDER = r"D:\Ashley\Project\Assets\RE9_Assets\RE9_Maps\HospitalHall\st30_005-export"
LEVEL_PATH = ""  # Optional. Example: /Game/REEImports/Station/Station
CENTIMETERS_PER_SCENE_UNIT = 100.0

FBX_INTERCHANGE = "Interchange.FeatureFlags.Import.FBX"
INTERCHANGE_SYNC_BROWSER = "Interchange.FeatureFlags.Import.SyncToBrowser"
WORLD_AXES = (2, 0, 1)  # -Z forward, +X right, +Y up
WORLD_SIGNS = (-1, 1, 1)
IMPORTED_BASES = {
    "fbx": ((0, 1, 2), (1, -1, 1)),  # Legacy FBX with scene conversion disabled
    "glb": ((0, 2, 1), (1, 1, 1)),   # Interchange glTF
}


def asset_name(value):
    return re.sub(r"[^A-Za-z0-9_]+", "_", value).strip("_")[:80] or "Scene"


def read_package(folder):
    root = Path(folder).expanduser().resolve(strict=True)
    if root.is_file() and root.name == "scene.json":
        root = root.parent
    manifest = json.loads((root / "scene.json").read_text(encoding="utf-8-sig"))
    if manifest.get("version") != 1:
        raise ValueError("Expected a version 1 REE scene.json.")

    mesh_format = manifest["meshFormat"]
    if mesh_format not in IMPORTED_BASES:
        raise ValueError(f"Unsupported mesh format: {mesh_format}")
    convention = manifest["matrixConvention"]
    expected = {"storage": "row-major", "vectors": "row", "upAxis": "+Y", "forwardAxis": "-Z"}
    if any(convention.get(key) != value for key, value in expected.items()):
        raise ValueError(f"Unsupported scene matrix convention: {convention}")

    mesh_scale = float(manifest["meshVertexScale"])
    if not math.isfinite(mesh_scale) or mesh_scale <= 0:
        raise ValueError("meshVertexScale must be positive and finite.")

    meshes = {}
    for entry in manifest["meshes"]:
        path = (root / entry["path"]).resolve()
        if not path.is_relative_to(root) or path.suffix.lower() != "." + mesh_format:
            raise ValueError(f"Invalid mesh path in scene.json: {entry['path']}")
        if entry["id"] in meshes:
            raise ValueError(f"Duplicate mesh ID: {entry['id']}")
        meshes[entry["id"]] = path
    return root, manifest, meshes, mesh_scale


def to_unreal_rows(world_matrix, mesh_format, centimeters_per_unit):
    """Apply the inverse imported mesh basis, the REE transform, then the UE world basis."""
    if len(world_matrix) != 16 or not all(math.isfinite(n) for n in world_matrix):
        raise ValueError("Expected a finite 4x4 world matrix.")
    if any(abs(world_matrix[i]) > 1e-6 for i in (3, 7, 11)) or abs(world_matrix[15] - 1) > 1e-6:
        raise ValueError("Expected an affine world matrix.")

    local_axes, local_signs = IMPORTED_BASES[mesh_format]
    rows = [
        tuple(world_matrix[4 * source_row + axis] * local_sign * world_sign
              for axis, world_sign in zip(WORLD_AXES, WORLD_SIGNS)) + (0.0,)
        for source_row, local_sign in zip(local_axes, local_signs)
    ]
    rows.append(tuple(world_matrix[12 + axis] * sign * centimeters_per_unit
                      for axis, sign in zip(WORLD_AXES, WORLD_SIGNS)) + (1.0,))
    return rows


def has_shear(rows):
    axes = [row[:3] for row in rows[:3]]
    for i, a in enumerate(axes):
        for b in axes[i + 1:]:
            length_product = math.hypot(*a) * math.hypot(*b)
            if abs(sum(x * y for x, y in zip(a, b))) > length_product * 1e-4:
                return True
    return False


def make_transform(rows):
    matrix = unreal.Matrix(*(unreal.Plane(*row) for row in rows))
    return unreal.MathLibrary.conv_matrix_to_transform(matrix)


def output_paths(root, requested_level):
    if requested_level:
        level = requested_level.rstrip("/")
        if not re.fullmatch(r"/Game/(?:[A-Za-z0-9_]+/)*[A-Za-z0-9_]+", level):
            raise ValueError("Use a level package path such as /Game/REEImports/Station.")
        mesh_folder = level + "_Meshes"
        if unreal.EditorAssetLibrary.does_asset_exist(level) or unreal.EditorAssetLibrary.does_directory_exist(mesh_folder):
            raise ValueError(f"Choose a new level path. {level} or {mesh_folder} already exists.")
        return level, mesh_folder

    name = asset_name(root.name)
    number = 1
    while True:
        suffix = "" if number == 1 else f"_{number}"
        folder = f"/Game/REEImports/{name}{suffix}"
        level = f"{folder}/{name}{suffix}"
        if not unreal.EditorAssetLibrary.does_asset_exist(level) and not unreal.EditorAssetLibrary.does_directory_exist(folder):
            return level, f"{folder}/Meshes"
        number += 1


@contextmanager
def configure_importer(mesh_format, world):
    # Newer UE versions route FBX to Interchange unless its FBX translator is disabled.
    # Keep Interchange from opening or focusing the Content Browser for every GLB.
    flag = FBX_INTERCHANGE if mesh_format == "fbx" else INTERCHANGE_SYNC_BROWSER
    restore = unreal.SystemLibrary.get_console_variable_bool_value(flag)
    try:
        if restore:
            unreal.SystemLibrary.execute_console_command(world, f"{flag} false")
            if unreal.SystemLibrary.get_console_variable_bool_value(flag):
                raise RuntimeError(f"Could not set {flag} for the import.")
        yield
    finally:
        if restore:
            unreal.SystemLibrary.execute_console_command(world, f"{flag} true")


def import_options(mesh_format, geometry_scale):
    if mesh_format == "fbx":
        options = unreal.FbxImportUI()
        options.set_editor_properties({
            "automated_import_should_detect_type": False,
            "mesh_type_to_import": unreal.FBXImportType.FBXIT_STATIC_MESH,
            "import_as_skeletal": False,
            "import_mesh": True,
            "import_animations": False,
            "import_materials": False,
            "import_textures": False,
        })
        options.static_mesh_import_data.set_editor_properties({
            "combine_meshes": True,
            "convert_scene": False,
            "convert_scene_unit": False,
            "transform_vertex_to_absolute": True,
            "import_translation": unreal.Vector(),
            "import_rotation": unreal.Rotator(),
            "import_uniform_scale": geometry_scale,
            "auto_generate_collision": False,
        })
        return options, None

    pipeline = unreal.InterchangeGenericAssetsPipeline()
    pipeline.import_offset_uniform_scale = geometry_scale / 100.0
    pipeline.common_meshes_properties.force_all_mesh_as_type = unreal.InterchangeForceMeshType.IFMT_STATIC_MESH
    pipeline.common_meshes_properties.bake_meshes = True
    pipeline.mesh_pipeline.combine_static_meshes = True
    pipeline.mesh_pipeline.import_static_meshes = True
    pipeline.mesh_pipeline.import_skeletal_meshes = False
    pipeline.material_pipeline.import_materials = False
    pipeline.material_pipeline.texture_pipeline.import_textures = False
    pipeline.animation_pipeline.import_animations = False

    options = unreal.InterchangePipelineStackOverride()
    options.override_pipelines = [unreal.SoftObjectPath(pipeline.get_path_name())]
    return options, pipeline


def import_static_mesh(tools, path, mesh_id, mesh_folder, options):
    if not path.is_file():
        raise FileNotFoundError(path)

    name = f"SM_{mesh_id}_{asset_name(path.stem)}"
    task = unreal.AssetImportTask()
    task.set_editor_properties({
        "filename": str(path),
        "destination_path": f"{mesh_folder}/{name}",
        "destination_name": name,
        "automated": True,
        "replace_existing": False,
        "save": True,
        "options": options,
    })
    tools.import_asset_tasks([task])
    meshes = [obj for obj in task.get_objects() if isinstance(obj, unreal.StaticMesh)]
    if len(meshes) != 1:
        raise RuntimeError(f"Expected one combined Static Mesh, got {len(meshes)}.")
    return meshes[0]


def assemble_level(folder, level_path="", centimeters_per_unit=CENTIMETERS_PER_SCENE_UNIT):
    if not math.isfinite(centimeters_per_unit) or centimeters_per_unit <= 0:
        raise ValueError("Centimeters per scene unit must be positive and finite.")
    root, manifest, mesh_paths, mesh_scale = read_package(folder)
    mesh_format = manifest["meshFormat"]
    instances = []
    skipped = 0
    for obj in manifest["objects"]:
        for index, instance in enumerate(obj["meshInstances"], 1):
            name = obj["name"]
            label = f"{name}_{index}" if len(obj["meshInstances"]) > 1 else name
            mesh_id = instance["meshId"]
            try:
                if mesh_id not in mesh_paths:
                    raise ValueError(f"Unknown mesh ID {mesh_id}.")
                rows = to_unreal_rows(instance["worldMatrix"], mesh_format, centimeters_per_unit)
            except (KeyError, TypeError, ValueError) as error:
                unreal.log_warning(f"{label}: {error}")
                skipped += 1
                continue
            instances.append((label, mesh_id, rows))
    if not instances:
        raise ValueError("scene.json contains no usable mesh instances.")

    if unreal.EditorLoadingAndSavingUtils.get_dirty_map_packages():
        raise RuntimeError("Save the open level before importing. This script will open a new level.")
    level_path, mesh_folder = output_paths(root, level_path)
    level_editor = unreal.get_editor_subsystem(unreal.LevelEditorSubsystem)
    actor_editor = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    world = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem).get_editor_world()
    tools = unreal.AssetToolsHelpers.get_asset_tools()
    # Keep the transient pipeline alive while Interchange resolves its soft object path.
    options, _pipeline = import_options(mesh_format, centimeters_per_unit / mesh_scale)
    imported = {}
    with configure_importer(mesh_format, world):
        for mesh_id in dict.fromkeys(instance[1] for instance in instances):
            path = mesh_paths[mesh_id]
            try:
                imported[mesh_id] = import_static_mesh(tools, path, mesh_id, mesh_folder, options)
            except (OSError, RuntimeError) as error:
                unreal.log_warning(f"Could not import {path}: {error}")
    if not imported:
        raise RuntimeError("No meshes could be imported. See the Unreal Output Log.")

    if not level_editor.new_level(level_path):
        raise RuntimeError(f"Could not create the level {level_path}. Imported meshes are in {mesh_folder}.")
    placed = 0
    sheared = 0
    for label, mesh_id, rows in instances:
        if mesh_id not in imported:
            skipped += 1
            continue
        transform = make_transform(rows)
        actor = actor_editor.spawn_actor_from_class(
            unreal.StaticMeshActor, transform.translation, transform.rotation.rotator()
        )
        if not actor:
            unreal.log_warning(f"Could not spawn {label}.")
            skipped += 1
            continue
        actor.static_mesh_component.set_static_mesh(imported[mesh_id])
        actor.set_actor_scale3d(transform.scale3d)
        actor.set_actor_label(label)
        placed += 1
        sheared += has_shear(rows)

    actor_editor.clear_actor_selection_set()
    if not level_editor.save_current_level():
        raise RuntimeError(f"Could not save {level_path}. The level is still open in the editor.")
    if sheared:
        unreal.log_warning(f"{sheared} placements contained shear. Unreal approximated them as actor transforms.")
    for warning in manifest.get("warnings", []):
        unreal.log_warning(f"REE export: {warning}")
    unreal.log(f"Saved {level_path}. Placed {placed} actors from {len(imported)} static meshes. Skipped {skipped}.")
    return level_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export_folder", nargs="?", default=EXPORT_FOLDER)
    parser.add_argument("--level", default=LEVEL_PATH)
    parser.add_argument("--cm-per-unit", type=float, default=CENTIMETERS_PER_SCENE_UNIT)
    args = parser.parse_args()
    if not args.export_folder:
        parser.error("Set EXPORT_FOLDER in the script or supply the folder containing scene.json.")
    assemble_level(args.export_folder, args.level, args.cm_per_unit)


if __name__ == "__main__":
    main()
