using System;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Linq;
using System.Runtime.CompilerServices;

namespace RhinoAIBridge
{
    /// <summary>
    /// Cross-platform JPEG encoding.
    ///
    /// Rhino for Mac ships its own System.Drawing.Common, which has no
    /// ImageCodecInfo / EncoderParameters. Any method that merely *references*
    /// those types fails to JIT there (TypeLoadException), so the GDI+ path is
    /// isolated in its own non-inlined method and only reached on Windows.
    /// </summary>
    internal static class ImageEncoding
    {
        public static byte[] EncodeJpeg(Bitmap bmp, int quality)
        {
            if (OperatingSystem.IsWindows())
                return EncodeJpegGdiPlus(bmp, quality);

            using var ms = new MemoryStream();
            bmp.Save(ms, ImageFormat.Jpeg);
            return ms.ToArray();
        }

        [MethodImpl(MethodImplOptions.NoInlining)]
        private static byte[] EncodeJpegGdiPlus(Bitmap bmp, int quality)
        {
            using var ms = new MemoryStream();
            var enc = ImageCodecInfo.GetImageEncoders().FirstOrDefault(c => c.MimeType == "image/jpeg");
            if (enc == null)
            {
                bmp.Save(ms, ImageFormat.Jpeg);
                return ms.ToArray();
            }
            using var ep = new EncoderParameters(1);
            ep.Param[0] = new EncoderParameter(Encoder.Quality, (long)Math.Clamp(quality, 1, 100));
            bmp.Save(ms, enc, ep);
            return ms.ToArray();
        }
    }
}
