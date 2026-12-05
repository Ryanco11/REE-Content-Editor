using Hexa.NET.DirectXTex;
using ReeLib;
using ReeLib.DDS;
using ReeLib.Tex;
using SixLabors.ImageSharp;
using SixLabors.ImageSharp.Formats.Png;
using SixLabors.ImageSharp.PixelFormats;

namespace ContentEditor.App;

internal sealed partial class SceneExporter
{
    private enum TextureConversion { Raw, Normal, PackedNormal, Red, Blue, Alpha }
    private readonly Dictionary<(string Source, TextureConversion Conversion), TextureAsset?> textures = new();

    private static readonly HashSet<string> PackedNormalSlots = new(StringComparer.OrdinalIgnoreCase) {
        "NormalRoughnessCavityMap", "NormalRoughnessCavityMapBase", "NormalRoughnessOcclusionMap",
        "NormalRoughnessTranslucencyMap", "NormalRoughnessTranslucentMap", "NormalRoughnessAlphaMap",
        "NormalRoughnessHeightMap", "NRRTMap",
    };

    private Dictionary<string, int> ExportSurfaceTextures(List<TextureBinding> bindings)
    {
        TextureBinding? Find(string? role, params string[] slots) => bindings.FirstOrDefault(t =>
            t.TextureId != null && (role != null && t.Role == role || slots.Contains(t.Slot, StringComparer.OrdinalIgnoreCase)));

        var albedo = Find("albedo", "BaseColorMap", "BaseColorTexture", "AlbedoMap", "BaseDielectricMap");
        var normal = bindings.FirstOrDefault(t => t.TextureId != null && PackedNormalSlots.Contains(t.Slot))
            ?? Find("normal", "NormalMap", "NormalRoughnessMap", "NRMMap");
        var roughness = Find(null, "RoughnessMap", "Roughness");
        var ao = Find(null, "OcclusionMap", "AmbientOcclusionMap", "AOMap");
        var packedAo = Find(null, "AlphaTranslucentOcclusionCavityMap", "AlphaTranslucentOcclusionSSSMap", "AlphaCavityOcclusionTranslucentMap");
        var emissive = Find(null, "EmissiveMap", "EmissionMap");
        var packedNormal = normal != null && PackedNormalSlots.Contains(normal.Slot);

        var output = new Dictionary<string, int>();
        Add("baseColor", albedo, TextureConversion.Raw);
        Add("normal", normal, packedNormal ? TextureConversion.PackedNormal : TextureConversion.Normal);
        if (roughness != null || packedNormal) {
            Add("roughness", roughness ?? normal, TextureConversion.Red);
        } else if (normal?.Slot.Equals("NormalRoughnessMap", StringComparison.OrdinalIgnoreCase) == true) {
            Add("roughness", normal, TextureConversion.Alpha);
        }
        if (ao != null) {
            Add("ambientOcclusion", ao, TextureConversion.Red);
        } else {
            Add("ambientOcclusion", packedAo ?? (normal?.Slot.Equals("NormalRoughnessOcclusionMap", StringComparison.OrdinalIgnoreCase) == true ? normal : null), TextureConversion.Blue);
        }
        Add("emissive", emissive, TextureConversion.Raw);
        return output;

        void Add(string property, TextureBinding? binding, TextureConversion conversion)
        {
            if (binding == null) return;
            var id = conversion == TextureConversion.Raw ? binding.TextureId : ExportTexture(binding.Source, conversion)?.Id;
            if (id.HasValue) output.Add(property, id.Value);
        }
    }

    private TextureAsset? ExportTexture(string texturePath, TextureConversion conversion = TextureConversion.Raw)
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
            var key = (source, conversion);
            if (textures.TryGetValue(key, out var cached)) return cached;

            var id = textures.Count + 1;
            var suffix = conversion == TextureConversion.Raw ? "" : $"-{conversion.ToString().ToLowerInvariant()}";
            var relativePath = $"textures/{id:D4}-{SafeAssetName(source)}{suffix}.png";
            TextureAsset? result = null;
            if (TryWriteAsset(relativePath, source, path => {
                using var image = DecodeTexture(tex);
                SaveSceneTexture(image, conversion, path);
            })) {
                if (tex.Header.imageCount > 1) warnings.Add($"Only the first image was exported from multi-image texture: {source}");
                result = new TextureAsset(id, source, relativePath);
            }
            textures.Add(key, result);
            return result;
        } catch (Exception ex) {
            warnings.Add($"Could not export texture {texturePath}: {ex.Message}");
            return null;
        }
    }

    private static unsafe Image<Rgba32> DecodeTexture(TexFile tex)
    {
        if (!OperatingSystem.IsWindows()) {
            using var texture = new Graphics.Texture();
            return texture.LoadFromTex(tex).GetAsImage();
        }

        using var dds = tex.ConvertToDDS(maxMipCount: 1);
        if (dds.Header.mipMapCount == 0) throw new IOException("The texture has no readable mip levels.");
        var ddsBuffer = (MemoryStream)dds.FileHandler.Stream;
        var original = DirectXTex.CreateScratchImage();
        var converted = DirectXTex.CreateScratchImage();
        try {
            TexMetadata metadata = default;
            fixed (byte* bytes = ddsBuffer.GetBuffer()) {
                DirectXTex.LoadFromDDSMemory(bytes, (nuint)ddsBuffer.Length, DDSFlags.None, ref metadata, ref original).ThrowIf();
            }

            var format = (DxgiFormat)metadata.Format;
            var outputFormat = format.IsSRGB() ? DxgiFormat.R8G8B8A8_UNORM_SRGB : DxgiFormat.R8G8B8A8_UNORM;
            var pixels = original.GetImage(0, 0, 0);
            if (format != outputFormat) {
                if (format.IsBlockCompressedFormat()) {
                    DirectXTex.Decompress(pixels, (int)outputFormat, ref converted).ThrowIf();
                } else {
                    DirectXTex.Convert(pixels, (int)outputFormat, TexFilterFlags.Default, 0.5f, ref converted).ThrowIf();
                }
                pixels = converted.GetImage(0, 0, 0);
            }

            var image = new Image<Rgba32>((int)pixels->Width, (int)pixels->Height);
            var origin = (nint)pixels->Pixels;
            var rowPitch = (int)pixels->RowPitch;
            image.ProcessPixelRows(rows => {
                for (var y = 0; y < rows.Height; y++) {
                    new ReadOnlySpan<Rgba32>((void*)(origin + y * rowPitch), rows.Width).CopyTo(rows.GetRowSpan(y));
                }
            });
            return image;
        } finally {
            converted.Release();
            original.Release();
        }
    }

    private static void SaveSceneTexture(Image<Rgba32> image, TextureConversion conversion, string path)
    {
        var colorType = conversion == TextureConversion.Raw ? PngColorType.RgbWithAlpha : PngColorType.Rgb;
        if (conversion is TextureConversion.Red or TextureConversion.Blue or TextureConversion.Alpha) {
            using var mask = new Image<L8>(image.Width, image.Height);
            image.ProcessPixelRows(mask, (input, output) => {
                for (var y = 0; y < input.Height; y++) {
                    var src = input.GetRowSpan(y);
                    var dest = output.GetRowSpan(y);
                    for (var x = 0; x < src.Length; x++) {
                        var value = conversion == TextureConversion.Red ? src[x].R : conversion == TextureConversion.Blue ? src[x].B : src[x].A;
                        dest[x] = new L8(value);
                    }
                }
            });
            mask.Save(path, new PngEncoder { ColorType = PngColorType.Grayscale, CompressionLevel = PngCompressionLevel.BestSpeed });
            return;
        }

        if (conversion is TextureConversion.Normal or TextureConversion.PackedNormal) {
            image.ProcessPixelRows(rows => {
                for (var y = 0; y < rows.Height; y++) {
                    var row = rows.GetRowSpan(y);
                    foreach (ref var pixel in row) {
                        if (conversion == TextureConversion.PackedNormal) {
                            // NRRC/NRRO use signed-square G/A normal components. Rotate into UE's DirectX tangent basis.
                            var green = DecodePackedNormalChannel(pixel.G);
                            var alpha = DecodePackedNormalChannel(pixel.A);
                            pixel.R = (byte)Math.Clamp(green + alpha - 128, 0, 255);
                            pixel.G = (byte)Math.Clamp(alpha - green + 128, 0, 255);
                        }
                        pixel.B = 255;
                    }
                }
            });
        }

        image.Save(path, new PngEncoder { ColorType = colorType, CompressionLevel = PngCompressionLevel.BestSpeed });
    }

    private static int DecodePackedNormalChannel(byte channel)
    {
        var value = channel / 127.5 - 1;
        return (int)Math.Round(127.5 + Math.CopySign(value * value, value) * (127.5 / Math.Sqrt(2)));
    }
}
