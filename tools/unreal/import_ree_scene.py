"""Build or texture an Unreal Editor level from a REE Content Editor scene export."""

import argparse
from contextlib import contextmanager, nullcontext
from importlib import reload
import json
import math
from pathlib import Path
import re
import sys

import unreal

SCRIPT_DIR = str(Path(__file__).resolve().parent)
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)
if "ree_materials" in sys.modules:
    reload(sys.modules["ree_materials"])
from ree_materials import SceneMaterials, load_pillow, requires_pillow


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
    rows.append(to_unreal_world_axes(world_matrix[12:15], centimeters_per_unit) + (1.0,))
    return rows


def to_unreal_world_axes(vector, scale=1.0):
    return tuple(vector[axis] * sign * scale for axis, sign in zip(WORLD_AXES, WORLD_SIGNS))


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
        destinations = (mesh_folder, level + "_Collision", level + "_Materials")
        if unreal.EditorAssetLibrary.does_asset_exist(level) or any(unreal.EditorAssetLibrary.does_directory_exist(path) for path in destinations):
            raise ValueError(f"Choose a new level path. {level} or an associated import folder already exists.")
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


def read_instances(manifest, mesh_paths, centimeters_per_unit, allow_empty=False):
    if not math.isfinite(centimeters_per_unit) or centimeters_per_unit <= 0:
        raise ValueError("Centimeters per scene unit must be positive and finite.")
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
            instances.append((label, mesh_id, rows, instance.get("materialSetId")))
    if not instances and not allow_empty:
        raise ValueError("scene.json contains no usable mesh instances.")
    return instances, skipped


def read_collision(root, manifest, centimeters_per_unit):
    paths = {}
    for asset in manifest.get("collisionMeshes", []):
        path = (root / asset["path"]).resolve()
        if not path.is_relative_to(root) or path.suffix.lower() != ".fbx":
            raise ValueError(f"Invalid collision mesh path: {asset['path']}")
        if asset["id"] in paths:
            raise ValueError(f"Duplicate collision mesh ID: {asset['id']}")
        paths[asset["id"]] = path

    instances = []
    for entry in manifest.get("collisionInstances", []):
        try:
            mesh_id = entry["meshId"]
            if mesh_id not in paths:
                raise ValueError(f"Unknown collision mesh ID {mesh_id}.")
            rows = to_unreal_rows(entry["worldMatrix"], "fbx", centimeters_per_unit)
            instances.append((entry["name"], mesh_id, rows))
        except (KeyError, TypeError, ValueError) as error:
            unreal.log_warning(f"Skipped REE collision: {error}")
    return paths, instances


def import_collision_meshes(tools, content_path, paths, instances, centimeters_per_unit, world):
    imported = {}
    if not instances:
        return imported

    options, _ = import_options("fbx", centimeters_per_unit)
    with configure_importer("fbx", world):
        for mesh_id in dict.fromkeys(instance[1] for instance in instances):
            path = paths[mesh_id]
            try:
                mesh = import_static_mesh(tools, path, mesh_id, content_path, options)
                body = mesh.get_editor_property("body_setup")
                if body is None:
                    raise RuntimeError("Unreal did not create a BodySetup for this mesh.")
                body.set_editor_properties({
                    "collision_trace_flag": unreal.CollisionTraceFlag.CTF_USE_COMPLEX_AS_SIMPLE,
                    "double_sided_geometry": True,
                })
                if not unreal.EditorAssetLibrary.save_loaded_asset(mesh):
                    raise RuntimeError("Could not save the collision mesh.")
                imported[mesh_id] = mesh
            except (OSError, RuntimeError) as error:
                unreal.log_warning(f"Could not import collision {path}: {error}")
    return imported


def place_collision(actor_editor, instances, meshes):
    placed = 0
    for label, mesh_id, rows in instances:
        if mesh_id not in meshes:
            continue
        transform = make_transform(rows)
        actor = actor_editor.spawn_actor_from_class(
            unreal.StaticMeshActor, transform.translation, transform.rotation.rotator()
        )
        if not actor:
            unreal.log_warning(f"Could not place collision for {label}.")
            continue
        actor.set_actor_label(f"Collision_{label}")
        actor.set_folder_path("REE Collision")
        actor.set_actor_scale3d(transform.scale3d)
        component = actor.static_mesh_component
        component.set_static_mesh(meshes[mesh_id])
        component.set_collision_profile_name("BlockAll")
        component.set_collision_enabled(unreal.CollisionEnabled.QUERY_AND_PHYSICS)
        component.set_visibility(False)
        actor.set_actor_hidden_in_game(True)
        placed += 1
    return placed


def read_lights(manifest, centimeters_per_unit):
    lights = []
    for entry in manifest.get("lights", []):
        label = "REE light"
        try:
            kind = entry["type"]
            label = f"{entry['name']} ({kind} light)"
            if kind not in ("point", "spot", "directional"):
                raise ValueError("Unknown light type.")
            position, direction = entry["worldPosition"], entry["worldDirection"]
            vectors = (position, direction)
            color = entry.get("color")
            if color is not None:
                vectors += (color,)
            for vector in vectors:
                if len(vector) != 3 or not all(math.isfinite(value) for value in vector):
                    raise ValueError("Expected three finite vector components.")
            if not any(direction):
                raise ValueError("Expected a nonzero light direction.")
            for key in ("intensity", "range", "innerConeAngleDegrees", "outerConeAngleDegrees"):
                value = entry.get(key)
                if value is not None and not math.isfinite(value):
                    raise ValueError(f"Expected a finite {key}.")
            position = to_unreal_world_axes(position, centimeters_per_unit)
            direction = to_unreal_world_axes(direction)
            lights.append((label, kind, position, direction, entry))
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            unreal.log_warning(f"Skipped {label}: {error}")
    return lights


def place_lights(actor_editor, lights, centimeters_per_unit):
    classes = {"point": unreal.PointLight, "spot": unreal.SpotLight, "directional": unreal.DirectionalLight}
    units = {"lumen": unreal.LightUnits.LUMENS, "candela": unreal.LightUnits.CANDELAS}
    placed = 0
    for label, kind, position, direction, entry in lights:
        actor = None
        try:
            rotation = unreal.MathLibrary.make_rot_from_x(unreal.Vector(*direction))
            actor = actor_editor.spawn_actor_from_class(classes[kind], unreal.Vector(*position), rotation)
            if not actor:
                raise RuntimeError("Unreal could not spawn the light actor.")
            component = actor.get_editor_property("light_component")
            component.set_mobility(unreal.ComponentMobility.MOVABLE)
            actor.set_actor_label(label)
            actor.set_folder_path("REE Lights")

            intensity = entry.get("intensity")
            if kind != "directional":
                if intensity is not None:
                    unit = (entry.get("intensityUnit") or "").casefold()
                    component.set_intensity_units(units.get(unit, unreal.LightUnits.UNITLESS))
                light_range = entry.get("range")
                if light_range is not None:
                    component.set_attenuation_radius(max(0.0, light_range * centimeters_per_unit))
            if kind == "spot":
                inner = entry.get("innerConeAngleDegrees")
                outer = entry.get("outerConeAngleDegrees")
                # The manifest retains the full REE angles. Unreal expects half-angles.
                limit = 88.9
                if outer is not None:
                    limit = min(limit, max(0.0, outer / 2.0))
                    component.set_outer_cone_angle(limit)
                if inner is not None:
                    component.set_inner_cone_angle(min(limit, max(0.0, inner / 2.0)))
            if intensity is not None:
                component.set_intensity(max(0.0, intensity))
            if entry.get("color") is not None:
                component.set_light_color(unreal.LinearColor(*entry["color"], 1.0))
            if entry.get("enabled") is False:
                component.set_visibility(False)
            placed += 1
        except (AttributeError, RuntimeError, TypeError, ValueError, OverflowError) as error:
            if actor:
                actor_editor.destroy_actor(actor)
            unreal.log_warning(f"Could not place {label}: {error}")
    return placed


def assemble_level(folder, level_path="", centimeters_per_unit=CENTIMETERS_PER_SCENE_UNIT,
                   with_materials=True, with_collision=True):
    root, manifest, mesh_paths, mesh_scale = read_package(folder)
    mesh_format = manifest["meshFormat"]
    instances, skipped = read_instances(manifest, mesh_paths, centimeters_per_unit, allow_empty=True)
    lights = read_lights(manifest, centimeters_per_unit)
    collision_paths, colliders = read_collision(root, manifest, centimeters_per_unit) if with_collision else ({}, [])
    if not (instances or colliders or lights):
        raise ValueError("scene.json contains no usable mesh, collision or light instances.")
    with_materials = with_materials and bool(instances) and bool(manifest.get("textures"))
    if with_materials and requires_pillow(manifest):
        load_pillow()

    if unreal.EditorLoadingAndSavingUtils.get_dirty_map_packages():
        raise RuntimeError("Save the open level before importing. This script will open a new level.")
    level_path, mesh_folder = output_paths(root, level_path)
    level_editor = unreal.get_editor_subsystem(unreal.LevelEditorSubsystem)
    actor_editor = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    world = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem).get_editor_world()
    tools = unreal.AssetToolsHelpers.get_asset_tools()
    imported = {}
    if instances:
        # Keep the transient pipeline alive while Interchange resolves its soft object path.
        options, _pipeline = import_options(mesh_format, centimeters_per_unit / mesh_scale)
        with configure_importer(mesh_format, world):
            for mesh_id in dict.fromkeys(instance[1] for instance in instances):
                path = mesh_paths[mesh_id]
                try:
                    imported[mesh_id] = import_static_mesh(tools, path, mesh_id, mesh_folder, options)
                except (OSError, RuntimeError) as error:
                    unreal.log_warning(f"Could not import {path}: {error}")
    collision_assets = import_collision_meshes(
        tools, level_path + "_Collision", collision_paths, colliders, centimeters_per_unit, world
    )
    if not (imported or collision_assets or lights):
        raise RuntimeError("No meshes could be imported. See the Unreal Output Log.")

    if not level_editor.new_level(level_path):
        raise RuntimeError(f"Could not create the level {level_path}. Imported meshes are in {mesh_folder}.")
    materials = SceneMaterials(root, manifest, level_path + "_Materials") if with_materials else None
    if materials:
        world = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem).get_editor_world()
    placed = 0
    sheared = 0
    textured_slots = 0
    collision_count = place_collision(actor_editor, colliders, collision_assets)
    light_count = place_lights(actor_editor, lights, centimeters_per_unit)
    with configure_importer("glb", world) if materials else nullcontext():
        for label, mesh_id, rows, set_id in instances:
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
            if collision_count:
                actor.static_mesh_component.set_collision_enabled(unreal.CollisionEnabled.NO_COLLISION)
            actor.set_actor_scale3d(transform.scale3d)
            actor.set_actor_label(label)
            if materials:
                textured_slots += materials.assign(actor.static_mesh_component, mesh_id, set_id)
            placed += 1
            sheared += has_shear(rows)

    actor_editor.clear_actor_selection_set()
    if not level_editor.save_current_level():
        raise RuntimeError(f"Could not save {level_path}. The level is still open in the editor.")
    if sheared:
        unreal.log_warning(f"{sheared} placements contained shear. Unreal approximated them as actor transforms.")
    if len(colliders) > collision_count:
        unreal.log_warning(f"Skipped {len(colliders) - collision_count} authored collision instances.")
    for warning in manifest.get("warnings", []):
        unreal.log_warning(f"REE export: {warning}")
    unreal.log(f"Saved {level_path}. Placed {placed} actors from {len(imported)} static meshes. "
               f"Assigned {textured_slots} material slots and placed {collision_count} collision actors and {light_count} lights. "
               f"Skipped {skipped} render instances.")
    return level_path


def apply_materials_to_open_level(folder, centimeters_per_unit=CENTIMETERS_PER_SCENE_UNIT):
    root, manifest, mesh_paths, _ = read_package(folder)
    if not manifest.get("textures"):
        raise ValueError("This REE package has no exported textures.")
    instances, _ = read_instances(manifest, mesh_paths, centimeters_per_unit)
    if requires_pillow(manifest):
        load_pillow()

    world = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem).get_editor_world()
    level_path = world.get_path_name().split(".", 1)[0] if world else ""
    if not level_path.startswith("/Game/") or not unreal.EditorAssetLibrary.does_asset_exist(level_path):
        raise RuntimeError("Open the saved level assembled from this export first.")
    if unreal.EditorLoadingAndSavingUtils.get_dirty_map_packages():
        raise RuntimeError("Save your open level before applying materials.")

    # Previous versions stamped the source filename on each imported Static Mesh.
    source_ids = {path: mesh_id for mesh_id, path in mesh_paths.items()}
    by_object = {}
    by_mesh = {}
    for label, mesh_id, rows, set_id in instances:
        by_object.setdefault((mesh_id, label), []).append((rows[3][:3], set_id))
        by_mesh.setdefault(mesh_id, set()).add(set_id)

    materials = SceneMaterials(root, manifest, level_path + "_Materials")
    actor_editor = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    level_editor = unreal.get_editor_subsystem(unreal.LevelEditorSubsystem)
    source_cache = {}
    assigned = 0
    matched = 0
    ambiguous = 0
    with configure_importer("glb", world), unreal.ScopedEditorTransaction("Apply REE scene materials"):
        for actor in actor_editor.get_all_level_actors():
            if not isinstance(actor, unreal.StaticMeshActor):
                continue
            component = actor.static_mesh_component
            mesh = component.static_mesh
            if mesh is None:
                continue
            asset_path = mesh.get_path_name()
            if asset_path not in source_cache:
                import_data = mesh.get_editor_property("asset_import_data")
                filename = import_data.get_first_filename() if import_data else ""
                source_cache[asset_path] = source_ids.get(Path(filename).resolve()) if filename else None
            mesh_id = source_cache[asset_path]
            if mesh_id is None:
                continue
            matched += 1

            candidates = by_object.get((mesh_id, actor.get_actor_label()), [])
            possible_sets = {set_id for _, set_id in candidates} if candidates else by_mesh.get(mesh_id, set())
            if len(possible_sets) > 1 and candidates:
                loc = actor.get_actor_location()
                possible_sets = {set_id for origin, set_id in candidates
                                 if math.dist(origin, (loc.x, loc.y, loc.z)) <= 0.5}
            if len(possible_sets) != 1:
                ambiguous += 1
                continue
            assigned += materials.assign(component, mesh_id, next(iter(possible_sets)))

    if matched == 0:
        raise RuntimeError(f"No Static Mesh actors in {level_path} reference FBX or GLB files from {root}.")
    if assigned and not level_editor.save_current_level():
        raise RuntimeError(f"Could not save {level_path}. Its material changes are still open in the editor.")
    if ambiguous:
        unreal.log_warning(f"Skipped {ambiguous} actors with ambiguous REE material assignments.")
    unreal.log(f"{level_path}: matched {matched} REE actors and updated {assigned} material slots.")
    return assigned


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export_folder", nargs="?", default=EXPORT_FOLDER)
    parser.add_argument("--level", default=LEVEL_PATH)
    parser.add_argument("--cm-per-unit", type=float, default=CENTIMETERS_PER_SCENE_UNIT)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--materials-only", action="store_true", help="Apply textures to the open level.")
    modes.add_argument("--no-materials", action="store_true", help="Assemble the level without importing materials.")
    parser.add_argument("--no-collision", action="store_true", help="Skip authored static collision.")
    args = parser.parse_args()
    if not args.export_folder:
        parser.error("Set EXPORT_FOLDER in the script or supply the folder containing scene.json.")
    if args.materials_only:
        apply_materials_to_open_level(args.export_folder, args.cm_per_unit)
    else:
        assemble_level(args.export_folder, args.level, args.cm_per_unit, not args.no_materials, not args.no_collision)


if __name__ == "__main__":
    main()
