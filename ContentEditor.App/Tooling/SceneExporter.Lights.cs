using System.Numerics;
using System.Text.Json;
using ContentPatcher;

namespace ContentEditor.App;

internal sealed partial class SceneExporter
{
    private readonly List<SceneLight> lights = new();

    private void ExportLight(SceneObject obj, int componentIndex, Light light, Matrix4x4 world)
    {
        var data = light.Data;
        var forward = Vector3.TransformNormal(-Vector3.UnitZ, world);
        var direction = NormalizeLightDirection(forward) ?? -Vector3.UnitZ;
        string type;
        float? range = null;
        float? innerConeAngle = null;
        float? outerConeAngle = null;
        RszFieldAccessorName<int>? unit = null;

        switch (light) {
            case PointLight:
                type = "point";
                range = FiniteFloat(RszFieldCache.PointLight.ReferenceEffectiveRange.GetOrDefault(data, float.NaN))
                    ?? FiniteFloat(RszFieldCache.PointLight.Radius.GetOrDefault(data, float.NaN));
                unit = RszFieldCache.PointLight.Unit;
                break;
            case SpotLight:
                type = "spot";
                range = FiniteFloat(RszFieldCache.SpotLight.ReferenceEffectiveRange.GetOrDefault(data, float.NaN))
                    ?? FiniteFloat(RszFieldCache.SpotLight.Radius.GetOrDefault(data, float.NaN));
                innerConeAngle = FiniteFloat(RszFieldCache.SpotLight.Spread.GetOrDefault(data, float.NaN));
                outerConeAngle = FiniteFloat(RszFieldCache.SpotLight.Cone.GetOrDefault(data, float.NaN));
                unit = RszFieldCache.SpotLight.Unit;
                break;
            case DirectionalLight:
                type = "directional";
                // CEE uses the authored Direction as a world-space vector.
                direction = NormalizeLightDirection(RszFieldCache.DirectionalLight.Direction.Get(data)) ?? direction;
                break;
            default:
                return;
        }

        int? unitValue = null;
        string? unitName = null;
        if (unit?.GetField(data.RszClass) is { } unitField) {
            unitValue = unit.Get(data);
            var descriptor = workspace.Env.TypeCache.GetEnumDescriptor(unitField.original_type, unitField.type);
            var label = descriptor.GetLabel(JsonSerializer.SerializeToElement(unitValue.Value));
            if (label.Length > 0) unitName = label;
        }

        var color = RszFieldCache.Light.Color.GetOrDefault(data, new Vector3(float.NaN));
        var intensity = FiniteFloat(RszFieldCache.Light.Intensity.GetOrDefault(data, float.NaN));
        var enabled = RszFieldCache.Light.Enabled.GetOrDefault(data, true);
        lights.Add(new SceneLight(obj.Id, componentIndex, obj.Name, type, enabled,
            VectorElements(world.Translation), VectorElements(direction), VectorElements(color),
            intensity, unitName, unitValue, range, innerConeAngle, outerConeAngle));
    }

    private static float? FiniteFloat(float value) => float.IsFinite(value) ? value : null;

    private static float[]? VectorElements(Vector3 value) =>
        float.IsFinite(value.X) && float.IsFinite(value.Y) && float.IsFinite(value.Z) ? [value.X, value.Y, value.Z] : null;

    private static Vector3? NormalizeLightDirection(Vector3 direction)
    {
        var lengthSquared = direction.LengthSquared();
        return lengthSquared > 0 && float.IsFinite(lengthSquared) ? Vector3.Normalize(direction) : null;
    }

    private sealed record SceneLight(int ObjectId, int ComponentIndex, string Name, string Type, bool Enabled,
        float[]? WorldPosition, float[]? WorldDirection, float[]? Color, float? Intensity,
        string? IntensityUnit, int? IntensityUnitValue, float? Range, float? InnerConeAngleDegrees, float? OuterConeAngleDegrees);
}
