"""Create simple Unreal materials for REE scene-export material bindings."""

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from math import copysign, sqrt
from pathlib import Path
import re
import struct
import sys

import unreal


PACKED_NORMAL_SLOTS = {
    "normalroughnesscavitymap", "normalroughnesscavitymapbase",
    "normalroughnessocclusionmap", "normalroughnesstranslucencymap",
    "normalroughnesstranslucentmap", "normalroughnessalphamap",
    "normalroughnessheightmap", "nrrtmap",
}


def sanitized_name(text):
    return re.sub(r"[^A-Za-z0-9_]+", "_", text).strip("_")[:72] or "Material"


def canonical_slot(name):
    return re.sub(r"[^a-z0-9]+", "", name.casefold())


def load_pillow():
    try:
        from PIL import Image, ImageChops
    except ModuleNotFoundError as error:
        deps = Path(__file__).resolve().parents[2] / "build" / "unreal-python"
        if not (deps / "PIL").is_dir():
            raise RuntimeError("Pillow is required for DDS textures. See the Unreal material setup in README.md.") from error
        sys.path.insert(0, str(deps))
        from PIL import Image, ImageChops
    return Image, ImageChops


def pillow_dds(data):
    # Pillow decodes BC1-3 via their DXT FourCCs. A DX10 header wraps the
    # same blocks in these REE exports, including the sRGB variants.
    if data[:4] == b"DDS " and len(data) >= 148 and data[84:88] == b"DX10":
        dxgi, dimension, _, array_size = struct.unpack_from("<4I", data, 128)
        if 70 <= dxgi <= 78 and dimension == 3 and array_size == 1:
            fourcc = (b"DXT1", b"DXT3", b"DXT5")[(dxgi - 70) // 3]
            return data[:84] + fourcc + data[88:128] + data[148:]
    return data


@dataclass(frozen=True)
class SurfaceTexture:
    texture_id: int
    conversion: str

    @property
    def is_normal(self):
        return self.conversion in {"normal", "packed_normal", "ready_normal"}

    @property
    def is_color(self):
        return self.conversion in {"color", "ready_color"}


def requires_pillow(manifest):
    return any("surfaceTextures" not in mat and mat.get("textures")
               for group in manifest.get("materialSets", []) for mat in group["materials"])


def select_surface_textures(material):
    if "surfaceTextures" in material:
        targets = {
            "baseColor": ("MP_BASE_COLOR", "ready_color"),
            "normal": ("MP_NORMAL", "ready_normal"),
            "roughness": ("MP_ROUGHNESS", "ready_mask"),
            "ambientOcclusion": ("MP_AMBIENT_OCCLUSION", "ready_mask"),
            "emissive": ("MP_EMISSIVE_COLOR", "ready_color"),
        }
        return {
            targets[role][0]: SurfaceTexture(texture_id, targets[role][1])
            for role, texture_id in material["surfaceTextures"].items()
            if role in targets and texture_id is not None
        }

    bindings = [t for t in material.get("textures", []) if t.get("textureId") is not None]

    def find(slots=(), role=None):
        return next((t for t in bindings if t["slot"].casefold() in slots
                     or (role is not None and t.get("role") == role)), None)

    def source(binding, conversion):
        return SurfaceTexture(binding["textureId"], conversion) if binding else None

    albedo = find({"basecolormap", "basecolortexture", "albedomap", "basedielectricmap"}, "albedo")
    normal = find(PACKED_NORMAL_SLOTS | {"normalmap", "normalroughnessmap", "nrmmap"}, "normal")
    roughness = find({"roughnessmap", "roughness"})
    occlusion = find({"occlusionmap", "ambientocclusionmap", "aomap"})
    emissive = find({"emissivemap", "emissionmap"})
    packed_occlusion = find({
        "alphatranslucentocclusioncavitymap", "alphatranslucentocclusionsssmap",
        "alphacavityocclusiontranslucentmap",
    })

    normal_slot = normal["slot"].casefold() if normal else ""
    packed = normal_slot in PACKED_NORMAL_SLOTS
    roughness_source = source(roughness, "mask_r")
    if roughness_source is None:
        if packed:
            roughness_source = source(normal, "mask_r")
        elif normal_slot == "normalroughnessmap":
            roughness_source = source(normal, "mask_a")
    ao_source = source(occlusion, "mask_r") or source(packed_occlusion, "mask_b")
    if ao_source is None and normal_slot == "normalroughnessocclusionmap":
        ao_source = source(normal, "mask_b")

    return {
        "MP_BASE_COLOR": source(albedo, "color"),
        "MP_NORMAL": source(normal, "packed_normal" if packed else "normal"),
        "MP_ROUGHNESS": roughness_source,
        "MP_AMBIENT_OCCLUSION": ao_source,
        "MP_EMISSIVE_COLOR": source(emissive, "color"),
    }


class SceneMaterials:
    def __init__(self, root, manifest, content_path):
        self.root = root
        self.content_path = content_path
        self.tools = unreal.AssetToolsHelpers.get_asset_tools()
        self.sets = {
            group["id"]: group["materials"] for group in manifest.get("materialSets", [])
        }
        self.mesh_slots = {
            mesh["id"]: mesh["materialSlots"] for mesh in manifest.get("meshes", [])
        }
        self.textures = {texture["id"]: texture for texture in manifest.get("textures", [])}
        self.texture_cache = {}
        self.material_cache = {}
        self.slot_cache = {}
        self.image_modules = None
        self.warned = set()
        package_id = sha256(str(root).encode("utf-8")).hexdigest()[:12]
        saved = Path(unreal.Paths.convert_relative_path_to_full(unreal.Paths.project_saved_dir()))
        self.png_cache = saved / "REEImportTextures" / package_id

    def warn_once(self, message):
        if message not in self.warned:
            self.warned.add(message)
            unreal.log_warning(message)

    def write_png(self, source_data, output_path, conversion):
        if self.image_modules is None:
            self.image_modules = load_pillow()
        image, chops = self.image_modules
        with image.open(BytesIO(pillow_dds(source_data))) as source:
            rgba = source.convert("RGBA")
        if conversion == "color":
            result = rgba.convert("RGB")
        else:
            red, green, blue, alpha = rgba.split()
            if conversion == "packed_normal":
                # NRRC/NRRO store bent normal channels in G/A. Undo the signed
                # square encoding and rotate the tangent basis for UE's DirectX maps.
                def decode(value):
                    signed = value / 127.5 - 1.0
                    return round(127.5 + copysign(signed * signed, signed) * (127.5 / sqrt(2.0)))

                lut = [decode(i) for i in range(256)]
                green = green.point(lut)
                alpha = alpha.point(lut)
                red = chops.add(green, alpha, offset=-128)
                green = chops.subtract(alpha, green, offset=128)
            if conversion in {"packed_normal", "normal"}:
                result = image.merge("RGB", (red, green, image.new("L", rgba.size, 255)))
            else:
                result = {"mask_r": red, "mask_b": blue, "mask_a": alpha}[conversion]
        output_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = output_path.with_suffix(".tmp")
        try:
            result.save(temp_path, format="PNG", compress_level=1)
            temp_path.replace(output_path)
        finally:
            temp_path.unlink(missing_ok=True)

    def import_texture(self, spec):
        if spec in self.texture_cache:
            return self.texture_cache[spec]

        texture = None
        try:
            source = (self.root / self.textures[spec.texture_id]["path"]).resolve()
            if not source.is_relative_to(self.root):
                raise ValueError(f"Texture path is outside the export folder: {source}")
            source_data = source.read_bytes()
            digest = sha256(source_data).hexdigest()[:10]
            name = f"T_{spec.texture_id}_{sanitized_name(source.stem)}_{spec.conversion}_{digest}"
            asset_path = f"{self.content_path}/Textures/{name}"
            if unreal.EditorAssetLibrary.does_asset_exist(asset_path):
                texture = unreal.EditorAssetLibrary.load_asset(asset_path)
            else:
                if spec.conversion.startswith("ready_"):
                    if source.suffix.lower() != ".png":
                        raise ValueError(f"Expected a prepared PNG for {source.name}.")
                    filename = source
                else:
                    filename = self.png_cache / f"{name}.png"
                    if not filename.is_file():
                        self.write_png(source_data, filename, spec.conversion)
                task = unreal.AssetImportTask()
                task.set_editor_properties({
                    "filename": str(filename),
                    "destination_path": f"{self.content_path}/Textures",
                    "destination_name": name,
                    "automated": True,
                    "replace_existing": False,
                    "save": False,
                })
                self.tools.import_asset_tasks([task])
                texture = next((asset for asset in task.get_objects() if isinstance(asset, unreal.Texture2D)), None)
                if texture is None:
                    raise RuntimeError(f"Unreal could not import {filename.name}.")

                compression = (
                    unreal.TextureCompressionSettings.TC_NORMALMAP if spec.is_normal
                    else unreal.TextureCompressionSettings.TC_DEFAULT if spec.is_color
                    else unreal.TextureCompressionSettings.TC_MASKS
                )
                texture.set_editor_properties({
                    "compression_settings": compression,
                    "srgb": spec.is_color,
                    "flip_green_channel": False,
                    "virtual_texture_streaming": False,
                })
                if not unreal.EditorAssetLibrary.save_loaded_asset(texture):
                    raise RuntimeError(f"Could not save {asset_path}.")
            if not isinstance(texture, unreal.Texture2D):
                raise RuntimeError(f"{asset_path} is not a Texture2D.")
        except (KeyError, OSError, RuntimeError, ValueError) as error:
            self.warn_once(f"Could not import REE texture {spec.texture_id} ({spec.conversion}): {error}")
            texture = None
        self.texture_cache[spec] = texture
        return texture

    def material_for(self, definition):
        specs = select_surface_textures(definition)
        connections = [(prop, spec, self.import_texture(spec)) for prop, spec in specs.items() if spec]
        connections = [(prop, spec, tex) for prop, spec, tex in connections if tex is not None]
        if not connections:
            return None  # Keep Unreal's default or the user's existing override.

        two_sided = bool(definition.get("twoSided", False))
        signature = (two_sided, tuple((prop, tex.get_path_name()) for prop, _, tex in connections))
        if signature in self.material_cache:
            return self.material_cache[signature]

        digest = sha256(repr(signature).encode("utf-8")).hexdigest()[:10]
        name = f"M_{sanitized_name(definition['name'])}_{digest}"
        asset_path = f"{self.content_path}/Materials/{name}"
        if unreal.EditorAssetLibrary.does_asset_exist(asset_path):
            material = unreal.EditorAssetLibrary.load_asset(asset_path)
        else:
            material = self.tools.create_asset(name, f"{self.content_path}/Materials", unreal.Material, unreal.MaterialFactoryNew())
            if material is None:
                raise RuntimeError(f"Could not create {asset_path}.")
            material.set_editor_property("two_sided", two_sided)
            editor = unreal.MaterialEditingLibrary
            for index, (prop, spec, texture) in enumerate(connections):
                node = editor.create_material_expression(material, unreal.MaterialExpressionTextureSample, -450, index * 235)
                node.set_editor_property("texture", texture)
                sampler = (
                    unreal.MaterialSamplerType.SAMPLERTYPE_NORMAL
                    if spec.is_normal
                    else unreal.MaterialSamplerType.SAMPLERTYPE_COLOR if spec.is_color
                    else unreal.MaterialSamplerType.SAMPLERTYPE_MASKS
                )
                node.set_editor_property("sampler_type", sampler)
                output = "RGB" if spec.is_color or spec.is_normal else "R"
                if not editor.connect_material_property(node, output, getattr(unreal.MaterialProperty, prop)):
                    raise RuntimeError(f"Could not connect {prop} on {asset_path}.")
            editor.recompile_material(material)
            if not unreal.EditorAssetLibrary.save_loaded_asset(material):
                raise RuntimeError(f"Could not save {asset_path}.")
        self.material_cache[signature] = material
        return material

    def material_slots(self, mesh, mesh_id, set_id):
        key = (mesh.get_path_name(), set_id)
        if key in self.slot_cache:
            return self.slot_cache[key]

        definitions = self.sets[set_id]
        exact = {entry["name"].casefold(): entry for entry in definitions}
        canonical = {}
        for entry in definitions:
            canonical.setdefault(canonical_slot(entry["name"]), []).append(entry)
        slots = mesh.get_editor_property("static_materials")
        results = []
        for index, slot in enumerate(slots):
            names = [
                str(slot.get_editor_property("imported_material_slot_name")),
                str(slot.get_editor_property("material_slot_name")),
            ]
            definition = next((exact[n.casefold()] for n in names if n.casefold() in exact), None)
            if definition is None:
                for name in names:
                    candidates = canonical.get(canonical_slot(name), [])
                    if len(candidates) == 1:
                        definition = candidates[0]
                        break
            if definition is None and len(slots) == 1 and len(self.mesh_slots[mesh_id]) == 1:
                definition = exact.get(self.mesh_slots[mesh_id][0].casefold())
            if definition is None:
                self.warn_once(f"No REE material match for {mesh.get_name()} slot {names[0]} (material set {set_id}).")
                continue
            try:
                material = self.material_for(definition)
                if material is not None:
                    results.append((index, material))
            except (RuntimeError, ValueError) as error:
                self.warn_once(f"Could not create material {definition['name']}: {error}")
        self.slot_cache[key] = results
        return results

    def assign(self, component, mesh_id, set_id):
        if set_id not in self.sets:
            return 0
        changes = 0
        for index, material in self.material_slots(component.static_mesh, mesh_id, set_id):
            if component.get_material(index) != material:
                if changes == 0:
                    component.modify()
                component.set_material(index, material)
                changes += 1
        return changes
