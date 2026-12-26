using System;
using System.Collections.Generic;
using System.IO;
using System.Threading.Tasks;
using Jellyfin.Database.Implementations.Entities;
using Jellyfin.Plugin.MediaPreviewBridge.Api;
using MediaBrowser.Common.Configuration;
using MediaBrowser.Controller.Entities.Movies;
using MediaBrowser.Controller.Library;
using MediaBrowser.Controller.Trickplay;
using MediaBrowser.Model.IO;
using Microsoft.AspNetCore.Mvc;
using SkiaSharp;
using Xunit;

namespace Jellyfin.Plugin.MediaPreviewBridge.Tests;

/// <summary>The thumbnail count Jellyfin is given for the sheets on disk.</summary>
public sealed class RegisterTrickplayTests : IDisposable
{
    private const int TilesPerRow = 10;

    // A multiple of JPEG's 16 px block, so a bright thumbnail never bleeds into the black one beside it.
    private const int ThumbSize = 32;

    private readonly DirectoryInfo _sheets = Directory.CreateTempSubdirectory("bridge-sheets-");

    /// <inheritdoc />
    public void Dispose() => _sheets.Delete(recursive: true);

    /// <summary>
    /// Black slots at the end of the last sheet are padding or real black thumbnails (a fade-out); only the item's
    /// length tells them apart, and it can't move the count off the last sheet that exists.
    /// </summary>
    /// <param name="sheets">Sheets on disk; all but the last are full.</param>
    /// <param name="brightOnLastSheet">Thumbnails on the last sheet before the black starts.</param>
    /// <param name="runtimeMs">The item's length in milliseconds, or null when Jellyfin doesn't know it.</param>
    /// <param name="expected">The count to register, at one thumbnail every 10 seconds.</param>
    /// <returns>A task.</returns>
    [Theory]
    [InlineData(1, 30, 360_000, 36)] // ends on black
    [InlineData(1, 30, 352_000, 36)] // the last thumbnail covers less than a whole interval
    [InlineData(1, 36, 360_023, 36)] // the sound runs a little past the last picture
    [InlineData(1, 37, 360_023, 37)] // so does the picture
    [InlineData(2, 0, 1_050_000, 105)] // nothing but black on the last sheet
    [InlineData(1, 36, 360_000, 36)] // ends on a bright thumbnail
    [InlineData(1, 30, null, 30)]
    [InlineData(1, 30, 0, 30)]
    [InlineData(2, 0, null, 101)]
    [InlineData(1, 30, 200_000, 30)] // more thumbnails than the length asks for
    [InlineData(2, 0, 500_000, 101)] // the length ends before the last sheet
    [InlineData(1, 30, 5_000_000, 100)] // the length ends after the last sheet
    public async Task CountsThumbnails(int sheets, int brightOnLastSheet, int? runtimeMs, int expected)
    {
        for (var i = 0; i < sheets; i++)
        {
            WriteSheet(i, i == sheets - 1 ? brightOnLastSheet : TilesPerRow * TilesPerRow);
        }

        var item = new Movie { Id = Guid.NewGuid(), RunTimeTicks = runtimeMs * TimeSpan.TicksPerMillisecond };
        TrickplayInfo? saved = null;
        var controller = new TrickplayBridgeController(
            Fake<ILibraryManager>.With(new() { ["GetItemById"] = args => item.Id.Equals(args[0]) ? item : null }),
            Fake<ITrickplayManager>.With(new()
            {
                ["GetTrickplayDirectory"] = _ => _sheets.FullName,
                ["SaveTrickplayInfo"] = args =>
                {
                    saved = (TrickplayInfo)args[0]!;
                    return Task.CompletedTask;
                },
            }),
            Fake<IApplicationPaths>.With(new()),
            Fake<IFileSystem>.With(new()),
            new RecordingLogger<TrickplayBridgeController>());

        var result = await controller.RegisterTrickplay(item.Id, width: ThumbSize, intervalMs: 10_000);

        Assert.IsType<NoContentResult>(result);
        Assert.Equal(expected, saved!.ThumbnailCount);
    }

    private void WriteSheet(int index, int bright)
    {
        using var sheet = new SKBitmap(TilesPerRow * ThumbSize, TilesPerRow * ThumbSize);
        using (var canvas = new SKCanvas(sheet))
        using (var paint = new SKPaint { Color = SKColors.White })
        {
            canvas.Clear(SKColors.Black);
            for (var slot = 0; slot < bright; slot++)
            {
                canvas.DrawRect(slot % TilesPerRow * ThumbSize, slot / TilesPerRow * ThumbSize, ThumbSize, ThumbSize, paint);
            }
        }

        using var file = File.Create(Path.Combine(_sheets.FullName, $"{index}.jpg"));
        sheet.Encode(file, SKEncodedImageFormat.Jpeg, 85);
    }
}
