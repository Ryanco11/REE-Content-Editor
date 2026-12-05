using System.Numerics;
using Assimp;
using ContentEditor.App.Graphics;
using ContentPatcher;
using ReeLib;
using ReeLib.via;

namespace ContentEditor.App;

internal sealed partial class SceneExporter
{
    private readonly Dictionary<string, CollisionMesh?> collisionMeshes = new(StringComparer.OrdinalIgnoreCase);
    private readonly List<CollisionInstance> collisionInstances = new();

    private void ExportColliders(SceneObject obj, int componentIndex, Colliders colliders, Matrix4x4 world)
    {
        var primitives = new ShapeBuilder(ShapeBuilder.GeometryType.Filled, MeshLayout.PositionOnly);
        var parents = new HashSet<RszInstance>();
        foreach (var collider in colliders.EnumerableColliders) {
            var shape = RszFieldCache.Collider.Shape.Get(collider);
            if (shape != null) ExportColliderShape(obj, componentIndex, shape, world, primitives, parents);
        }

        if (primitives.ShapeCount == 0) return;
        var source = $"{obj.SourceScene} | {obj.FolderPath} | {obj.Name} ({obj.Id}, {componentIndex})";
        var asset = ExportCollisionMesh(source, obj.Name, mesh => AddPrimitives(mesh, primitives));
        AddCollisionInstance(obj, componentIndex, asset, world);
    }

    private void ExportColliderShape(SceneObject obj, int componentIndex, RszInstance shape, Matrix4x4 world,
        ShapeBuilder primitives, HashSet<RszInstance> parents)
    {
        switch (shape.RszClass.name) {
            case "via.physics.MeshShape":
                var path = RszFieldCache.MeshShape.Mesh.Get(shape);
                if (string.IsNullOrWhiteSpace(path)) return;
                var handle = ResolveResource(path);
                if (handle == null || handle.Format.format != KnownFileFormats.CollisionMesh) {
                    warnings.Add($"Could not resolve collision mesh: {path}");
                    return;
                }
                var source = AssetSource(handle);
                var asset = ExportCollisionMesh(source, source, mesh => AddCollisionResource(mesh, handle.GetFile<McolFile>().bvh));
                var offset = RszFieldCache.MeshShape.TransformMatrix.Get(shape).ToSystem();
                AddCollisionInstance(obj, componentIndex, asset, offset * world);
                break;
            case "via.physics.StaticCompoundShape":
                if (!parents.Add(shape)) {
                    warnings.Add($"Skipped a cyclic compound collider on {obj.SourceScene} | {obj.Name}.");
                    return;
                }
                foreach (var entry in RszFieldCache.StaticCompoundShape.Shapes.Get(shape).OfType<RszInstance>()) {
                    var child = RszFieldCache.StaticCompoundShape.Instance.Shape.Get(entry);
                    if (child != null) ExportColliderShape(obj, componentIndex, child, world, primitives, parents);
                }
                parents.Remove(shape);
                break;
            case "via.physics.AabbShape":
                primitives.Add(RszFieldCache.AabbShape.Aabb.Get(shape));
                break;
            case "via.physics.BoxShape":
                primitives.Add(RszFieldCache.BoxShape.Box.Get(shape));
                break;
            case "via.physics.SphereShape":
            case "via.physics.ContinuousSphereShape":
                primitives.Add(RszFieldCache.SphereShape.Sphere.Get(shape));
                break;
            case "via.physics.CapsuleShape":
            case "via.physics.ContinuousCapsuleShape":
                primitives.Add(RszFieldCache.CapsuleShape.Capsule.Get(shape));
                break;
            case "via.physics.CylinderShape":
                primitives.Add(RszFieldCache.CylinderShape.Cylinder.Get(shape));
                break;
            default:
                warnings.Add($"Collision shape {shape.RszClass.name} is not included.");
                break;
        }
    }

    private void AddCollisionInstance(SceneObject obj, int componentIndex, CollisionMesh? asset, Matrix4x4 world)
    {
        if (asset == null) return;
        var matrix = MatrixElements(world);
        if (matrix == null) {
            warnings.Add($"Skipped collision on {obj.SourceScene} | {obj.Name} with a non-finite transform.");
            return;
        }
        collisionInstances.Add(new CollisionInstance(obj.Id, componentIndex, obj.Name, asset.Id, matrix));
    }

    private CollisionMesh? ExportCollisionMesh(string source, string name, Action<Assimp.Mesh> fill)
    {
        if (collisionMeshes.TryGetValue(source, out var cached)) return cached;

        var id = collisionMeshes.Count + 1;
        var relativePath = $"collision/{id:D4}-{SafeAssetName(name)}.fbx";
        CollisionMesh? result = null;
        if (TryWriteAsset(relativePath, source, path => {
            var mesh = new Assimp.Mesh("Collision", PrimitiveType.Triangle);
            fill(mesh);
            if (mesh.FaceCount == 0) throw new IOException("The collider has no triangles.");

            var scene = new Assimp.Scene { RootNode = new Assimp.Node("CollisionRoot") };
            var node = new Assimp.Node("CollisionMesh", scene.RootNode);
            node.MeshIndices.Add(0);
            scene.RootNode.Children.Add(node);
            scene.Meshes.Add(mesh);
            scene.Materials.Add(new Assimp.Material { Name = "Collision" });
            using var context = new AssimpContext();
            context.ExportFile(scene, path, "fbx");
        })) {
            result = new CollisionMesh(id, source, relativePath);
        }

        collisionMeshes.Add(source, result);
        return result;
    }

    private static void AddCollisionResource(Assimp.Mesh mesh, BvhData? bvh)
    {
        if (bvh == null) return;
        mesh.Vertices.AddRange(bvh.vertices);
        foreach (var tri in bvh.triangles) {
            if ((uint)tri.posIndex1 >= mesh.VertexCount || (uint)tri.posIndex2 >= mesh.VertexCount || (uint)tri.posIndex3 >= mesh.VertexCount) continue;
            mesh.Faces.Add(new Assimp.Face([tri.posIndex1, tri.posIndex2, tri.posIndex3]));
        }

        var primitives = new ShapeBuilder(ShapeBuilder.GeometryType.Filled, MeshLayout.PositionOnly);
        foreach (var box in bvh.boxes) primitives.Add(box.box);
        foreach (var sphere in bvh.spheres) primitives.Add(sphere.sphere);
        foreach (var capsule in bvh.capsules) primitives.Add(capsule.capsule);
        if (primitives.ShapeCount > 0) AddPrimitives(mesh, primitives);
    }

    private static void AddPrimitives(Assimp.Mesh mesh, ShapeBuilder primitives)
    {
        float[] coordinates = [];
        int[] indices = [];
        AABB bounds = AABB.MaxMin;
        primitives.UpdateMesh(ref coordinates, ref indices, ref bounds);
        var firstVertex = mesh.VertexCount;
        for (var i = 0; i < coordinates.Length; i += 3) {
            mesh.Vertices.Add(new Vector3(coordinates[i], coordinates[i + 1], coordinates[i + 2]));
        }
        for (var i = 0; i < indices.Length; i += 3) {
            mesh.Faces.Add(new Assimp.Face([firstVertex + indices[i], firstVertex + indices[i + 1], firstVertex + indices[i + 2]]));
        }
    }

    private sealed record CollisionMesh(int Id, string Source, string Path);
    private sealed record CollisionInstance(int ObjectId, int ComponentIndex, string Name, int MeshId, float[] WorldMatrix);
}
