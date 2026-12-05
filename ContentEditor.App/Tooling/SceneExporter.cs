using System.Numerics;
using System.Text.Json;
using ContentEditor.App.FileLoaders;
using ContentPatcher;
using ReeLib;
using ReeLib.Tex;

namespace ContentEditor.App;

internal sealed class SceneExporter(ContentWorkspace workspace, string outputDirectory, string meshFormat)
{
    private readonly Dictionary<string, MeshAsset?> meshes = new(StringComparer.OrdinalIgnoreCase);
    private readonly Dictionary<string, MaterialSet> materialSets = new(StringComparer.OrdinalIgnoreCase);
    private readonly Dictionary<string, TextureAsset?> textures = new(StringComparer.OrdinalIgnoreCase);
    private readonly Dictionary<string, FileHandle?> resolvedResources = new(StringComparer.OrdinalIgnoreCase);
    private readonly List<SceneObject> objects = new();
    private readonly HashSet<Folder> visitedFolders = new();
    private readonly HashSet<string> warnings = new(StringComparer.Ordinal);

    private int meshFileNumber;
    private int textureFileNumber;
    private int meshInstanceCount;

    internal static ExportResult Export(Scene scene, string destination, string meshFormat)
    {
        return Export(scene.Workspace, scene.NestedScenes.Select(s => s.RootFolder), scene.Name, scene.ResourcePath, destination, meshFormat);
    }

    internal static ExportResult Export(ContentWorkspace workspace, IEnumerable<Folder> roots, string sceneName, string scenePath, string destination, string meshFormat)
    {
        if (meshFormat is not ("fbx" or "glb")) throw new ArgumentException("Unsupported scene mesh format.", nameof(meshFormat));

        var folderName = SafeAssetName(sceneName) + "-export";
        destination = Path.GetFullPath(destination);
        var stagingPath = Path.Combine(destination, ".scene-export-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(stagingPath);
        try {
            var exporter = new SceneExporter(workspace, stagingPath, meshFormat);
            foreach (var root in roots) {
                exporter.ExportFolder(root, root.Scene?.ResourcePath ?? scenePath);
            }

            var manifest = exporter.WriteManifest(scenePath);
            for (var suffix = 1; ; suffix++) {
                var packagePath = Path.Combine(destination, suffix == 1 ? folderName : $"{folderName}-{suffix}");
                try {
                    Directory.Move(stagingPath, packagePath);
                    return new ExportResult(packagePath, exporter.meshInstanceCount, manifest.Meshes.Length, manifest.Textures.Length, manifest.Warnings.Length);
                } catch (IOException) when (Directory.Exists(packagePath) || File.Exists(packagePath)) {
                    // A previous export or another process already owns this name.
                }
            }
        } finally {
            if (Directory.Exists(stagingPath)) Directory.Delete(stagingPath, recursive: true);
        }
    }

    private SceneManifest WriteManifest(string scenePath)
    {
        var manifest = new SceneManifest(
            1,
            scenePath,
            workspace.Env.Config.Game.name,
            meshFormat,
            CommonMeshResource.GetExportScale(meshFormat),
            new MatrixConvention("row-major", "row", "+Y", "-Z", "RE Engine scene units"),
            objects,
            meshes.Values.OfType<MeshAsset>().ToArray(),
            materialSets.Values.ToArray(),
            textures.Values.OfType<TextureAsset>().ToArray(),
            warnings.Order(StringComparer.Ordinal).ToArray());
        using var file = File.Create(Path.Combine(outputDirectory, "scene.json"));
        JsonSerializer.Serialize(file, manifest, new JsonSerializerOptions {
            PropertyNamingPolicy = JsonNamingPolicy.CamelCase,
            WriteIndented = true,
        });
        return manifest;
    }

    private void ExportFolder(Folder folder, string sourceScene)
    {
        if (!visitedFolders.Add(folder)) return;

        foreach (var obj in folder.GameObjects) {
            ExportObject(obj, null, folder.Path, sourceScene);
        }

        foreach (var child in folder.Children) {
            ExportFolder(child, sourceScene);
        }

        if (folder.ChildScene is { } childScene) {
            ExportFolder(childScene.RootFolder, childScene.ResourcePath);
        } else if (!string.IsNullOrEmpty(folder.ScenePath)) {
            warnings.Add($"Referenced scene is not loaded: {folder.ScenePath}");
        }
    }

    private void ExportObject(GameObject obj, int? parentId, string folderPath, string sourceScene)
    {
        var world = obj.WorldTransform;
        var matrix = MatrixElements(world);
        if (matrix == null) warnings.Add($"Non-finite world transform: {sourceScene} | {obj.Path}");

        var entry = new SceneObject(
            objects.Count + 1, parentId, obj.Name, folderPath, sourceScene,
            obj.Guid == Guid.Empty ? null : obj.Guid, obj.PrefabPath, obj.Draw, matrix, new List<MeshInstance>());
        objects.Add(entry);

        for (var index = 0; index < obj.Components.Count; index++) {
            var component = obj.Components[index];
            try {
                switch (component) {
                    case MeshComponent:
                        var meshPath = RszFieldCache.Mesh.Resource.Get(component.Data);
                        if (string.IsNullOrWhiteSpace(meshPath)) break;

                        var materialPath = RszFieldCache.Mesh.Material.Get(component.Data);
                        var parts = RszFieldCache.Mesh.PartsEnable.Get(component.Data);
                        var disabledGroups = parts?.Select((enabled, group) => (enabled, group))
                            .Where(part => part.enabled is false).Select(part => part.group).ToArray() ?? [];
                        AddMeshInstance(entry, index, meshPath, materialPath, matrix, disabledGroups);
                        break;
                    case CompositeMesh composite:
                        ExportComposite(entry, index, composite, world);
                        break;
                    case Ground or Foliage or BaseSingleMeshComponent or BaseMultiMeshComponent:
                        warnings.Add($"Generated geometry from {component.Classname} is not included.");
                        break;
                }
            } catch (Exception ex) {
                warnings.Add($"Could not export component {component.Classname} on {sourceScene} | {obj.Path}: {ex.Message}");
            }
        }

        foreach (var child in obj.Children) {
            ExportObject(child, entry.Id, folderPath, sourceScene);
        }
    }

    private void ExportComposite(SceneObject obj, int componentIndex, CompositeMesh composite, Matrix4x4 objectWorld)
    {
        foreach (var group in composite.Groups) {
            var meshPath = RszFieldCache.CompositeMesh.InstanceGroup.Mesh.Get(group);
            if (string.IsNullOrWhiteSpace(meshPath)) continue;

            var materialPath = RszFieldCache.CompositeMesh.InstanceGroup.Material.Get(group);
            foreach (var instance in RszFieldCache.CompositeMesh.InstanceGroup.Transforms.Instances(group)) {
                if (!RszFieldCache.CompositeMesh.TransformController.Enabled.Get(instance)) continue;

                var pos = RszFieldCache.CompositeMesh.TransformController.LocalPosition.Get(instance);
                var rot = RszFieldCache.CompositeMesh.TransformController.LocalRotation.Get(instance);
                var scale = RszFieldCache.CompositeMesh.TransformController.LocalScale.Get(instance);
                var world = Transform.GetMatrixFromTransforms(pos, rot, scale) * objectWorld;
                AddMeshInstance(obj, componentIndex, meshPath, materialPath, MatrixElements(world), []);
            }
        }
    }

    private void AddMeshInstance(SceneObject obj, int componentIndex, string meshPath, string? materialPath, float[]? world, int[] disabledGroups)
    {
        if (world == null) {
            warnings.Add($"Skipped mesh instance with a non-finite transform: {obj.SourceScene} | {obj.Name} | {meshPath}");
            return;
        }

        try {
            var meshHandle = ResolveResource(meshPath);
            if (meshHandle?.Resource is not CommonMeshResource mesh) {
                warnings.Add($"Could not resolve a supported mesh: {meshPath}");
                return;
            }

            var asset = ExportMesh(meshHandle, mesh);
            if (asset == null) return;

            var materialSet = ResolveMaterialSet(materialPath, meshHandle, mesh);
            obj.MeshInstances.Add(new MeshInstance(componentIndex, asset.Id, materialSet?.Id, world, disabledGroups));
            meshInstanceCount++;
        } catch (Exception ex) {
            warnings.Add($"Could not resolve mesh {meshPath}: {ex.Message}");
        }
    }

    private MeshAsset? ExportMesh(FileHandle handle, CommonMeshResource mesh)
    {
        var source = AssetSource(handle);
        if (meshes.TryGetValue(source, out var cached)) return cached;

        MeshAsset? result = null;
        var id = ++meshFileNumber;
        var relativePath = $"meshes/{id:D4}-{SafeAssetName(source)}.{meshFormat}";
        if (TryWriteAsset(relativePath, source, path => {
            var lod = mesh.NativeMesh.MeshData?.LODs.FirstOrDefault();
            if (lod == null || lod.FaceCount == 0) throw new IOException("The mesh has no LOD 0 triangles.");

            mesh.ExportToFile(path, includeLodsShadows: false, includeOcc: false);
        })) {
            var skinned = mesh.BoneCount > 0;
            if (skinned) warnings.Add($"Skinned mesh exported in its bind pose: {source}");
            result = new MeshAsset(id, source, relativePath, mesh.MaterialNames.ToArray(), skinned);
        }
        meshes.Add(source, result);
        return result;
    }

    private MaterialSet? ResolveMaterialSet(string? materialPath, FileHandle meshHandle, CommonMeshResource mesh)
    {
        // An explicitly assigned MDF takes precedence over imported or same-name materials.
        var explicitMaterial = !string.IsNullOrWhiteSpace(materialPath);
        try {
            if (!explicitMaterial) {
                if (mesh.ImportedMaterials != null) {
                    return ExportMaterialSet(AssetSource(meshHandle), mesh.ImportedMaterials);
                }
                materialPath = PathUtils.GetFilepathWithoutExtensionOrVersion(meshHandle.ResourcePath ?? meshHandle.Filepath).ToString() + ".mdf2";
            }

            var handle = ResolveResource(materialPath!);
            if (handle?.Resource is MaterialGroupWrapper materials) {
                return ExportMaterialSet(AssetSource(handle), materials);
            }
            warnings.Add($"Could not resolve materials: {materialPath}");
        } catch (Exception ex) {
            warnings.Add($"Could not export materials {materialPath}: {ex.Message}");
        }
        return null;
    }

    private MaterialSet ExportMaterialSet(string source, MaterialGroupWrapper group)
    {
        if (materialSets.TryGetValue(source, out var cached)) return cached;

        var bindings = new List<MaterialBinding>(group.Materials.Count);
        foreach (var material in group.Materials) {
            var maps = new List<TextureBinding>();
            foreach (var slot in material.Textures) {
                if (string.IsNullOrWhiteSpace(slot.texPath)) continue;

                var role = slot == material.AlbedoTexture ? "albedo"
                    : slot == material.NormalTexture ? "normal"
                    : slot == material.MapsTexture ? "packedMaps"
                    : null;
                var texture = ExportTexture(slot.texPath);
                maps.Add(new TextureBinding(slot.texType, role, slot.texPath, texture?.Id));
            }
            bindings.Add(new MaterialBinding(material.Name, material.NameHash, material.Data.Header.mmtrPath, material.IsTwoSided, maps));
        }

        var result = new MaterialSet(materialSets.Count + 1, source, bindings);
        materialSets.Add(source, result);
        return result;
    }

    private TextureAsset? ExportTexture(string texturePath)
    {
        try {
            var handle = ResolveResource(texturePath);
            if (handle == null) {
                warnings.Add($"Could not resolve texture: {texturePath}");
                return null;
            }

            var tex = handle.GetFile<TexFile>();
            if (tex.Header.flags.HasFlag(TexFlags.IsStreaming)) {
                var streaming = ResolveResource(PathUtils.GetStreamingPath(texturePath));
                if (streaming != null && !ReferenceEquals(streaming, handle)) {
                    handle = streaming;
                    tex = handle.GetFile<TexFile>();
                }
            }

            var source = AssetSource(handle);
            if (textures.TryGetValue(source, out var cached)) return cached;

            TextureAsset? result = null;
            var id = ++textureFileNumber;
            var relativePath = $"textures/{id:D4}-{SafeAssetName(source)}.dds";
            if (TryWriteAsset(relativePath, source, path => {
                using var stream = File.Create(path);
                var dds = tex.ConvertToDDS(new FileHandler(stream, path));
                if (dds.Header.mipMapCount == 0) throw new IOException("The texture has no readable mip levels.");
            })) {
                if (tex.Header.imageCount > 1) warnings.Add($"Only the first image was exported from multi-image texture: {source}");
                result = new TextureAsset(id, source, relativePath);
            }
            textures.Add(source, result);
            return result;
        } catch (Exception ex) {
            warnings.Add($"Could not export texture {texturePath}: {ex.Message}");
            return null;
        }
    }

    private FileHandle? ResolveResource(string path)
    {
        path = path.NormalizeFilepath();
        if (!resolvedResources.TryGetValue(path, out var handle)) {
            if (Path.IsPathFullyQualified(path)) {
                workspace.ResourceManager.TryGetOrLoadFile(path, out handle);
            } else {
                workspace.ResourceManager.TryResolveGameFile(path, out handle);
            }
            resolvedResources.Add(path, handle);
        }
        return handle;
    }

    private bool TryWriteAsset(string relativePath, string source, Action<string> writeAsset)
    {
        var path = Path.Combine(outputDirectory, relativePath);
        try {
            Directory.CreateDirectory(Path.GetDirectoryName(path)!);
            writeAsset(path);
            if (!File.Exists(path) || new FileInfo(path).Length == 0) throw new IOException("The exporter produced no file.");
            return true;
        } catch (Exception ex) {
            if (File.Exists(path)) File.Delete(path);
            warnings.Add($"Could not write {source}: {ex.Message}");
            return false;
        }
    }

    private static string AssetSource(FileHandle handle) => handle.TargetPath ?? handle.Filepath;

    private static string SafeAssetName(string path)
    {
        var name = PathUtils.GetFilenameWithoutExtensionOrVersion(path).ToString();
        foreach (var character in Path.GetInvalidFileNameChars()) {
            name = name.Replace(character, '_');
        }
        name = name[..Math.Min(name.Length, 72)].Trim(' ', '.');
        return name.Length == 0 ? "scene" : name;
    }

    private static float[]? MatrixElements(Matrix4x4 m)
    {
        float[] elements = [
            m.M11, m.M12, m.M13, m.M14,
            m.M21, m.M22, m.M23, m.M24,
            m.M31, m.M32, m.M33, m.M34,
            m.M41, m.M42, m.M43, m.M44
        ];
        return elements.All(float.IsFinite) ? elements : null;
    }

    internal sealed record ExportResult(string Directory, int MeshInstances, int Meshes, int Textures, int Warnings);

    private sealed record SceneManifest(
        int Version, string SourceScene, string Game, string MeshFormat, float MeshVertexScale, MatrixConvention MatrixConvention,
        List<SceneObject> Objects, MeshAsset[] Meshes, MaterialSet[] MaterialSets, TextureAsset[] Textures, string[] Warnings);
    private sealed record MatrixConvention(string Storage, string Vectors, string UpAxis, string ForwardAxis, string TranslationUnits);
    private sealed record SceneObject(
        int Id, int? ParentId, string Name, string FolderPath, string SourceScene, Guid? Guid,
        string? PrefabPath, bool Draw, float[]? WorldMatrix, List<MeshInstance> MeshInstances);
    private sealed record MeshInstance(int ComponentIndex, int MeshId, int? MaterialSetId, float[] WorldMatrix, int[] DisabledMeshGroups);
    private sealed record MeshAsset(int Id, string Source, string Path, string[] MaterialSlots, bool Skinned);
    private sealed record MaterialSet(int Id, string Source, List<MaterialBinding> Materials);
    private sealed record MaterialBinding(string Name, uint NameHash, string Shader, bool TwoSided, List<TextureBinding> Textures);
    private sealed record TextureBinding(string Slot, string? Role, string Source, int? TextureId);
    private sealed record TextureAsset(int Id, string Source, string Path);
}
