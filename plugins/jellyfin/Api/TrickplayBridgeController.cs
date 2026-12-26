using System;
using System.IO;
using System.Linq;
using System.Net.Mime;
using System.Threading;
using System.Threading.Tasks;
#if JF12
using Jellyfin.Data.Enums;
using Jellyfin.Database.Implementations.Enums;
using MediaBrowser.Controller.Dto;
#endif
using Jellyfin.Database.Implementations.Entities;
using MediaBrowser.Common.Configuration;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Library;
using MediaBrowser.Controller.Providers;
using MediaBrowser.Controller.Trickplay;
using MediaBrowser.Model.IO;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Extensions.Logging;
using SkiaSharp;

namespace Jellyfin.Plugin.MediaPreviewBridge.Api;

/// <summary>
/// REST endpoints (ping, path resolution, trickplay) that register externally-published trickplay
/// tiles with Jellyfin's TrickplayInfos store. Saves the publisher
/// from having to flip <c>ExtractTrickplayImagesDuringLibraryScan</c>
/// (and racing concurrent library scans) just to make Jellyfin notice
/// tiles that are already on disk.
/// </summary>
[ApiController]
// Admin-only — string-literal because Jellyfin.Api.Constants.Policies
// isn't on the plugin's assembly classpath. The names are stable per
// release-10.11.z's Jellyfin.Server/Extensions/ApiServiceCollectionExtensions.cs.
[Authorize(Policy = "RequiresElevation")]
[Route("MediaPreviewBridge")]
[Produces(MediaTypeNames.Application.Json)]
public class TrickplayBridgeController : ControllerBase
{
    private readonly ILibraryManager _libraryManager;
    private readonly ITrickplayManager _trickplayManager;
    private readonly IApplicationPaths _appPaths;
    private readonly IFileSystem _fileSystem;
    private readonly ILogger<TrickplayBridgeController> _logger;

    /// <summary>
    /// Initialises a new instance.
    /// </summary>
    /// <param name="libraryManager">Jellyfin's library manager (for item lookup).</param>
    /// <param name="trickplayManager">Jellyfin's trickplay manager (for SaveTrickplayInfo + path resolution).</param>
    /// <param name="appPaths">Jellyfin's application paths (for reporting the data-folder trickplay root).</param>
    /// <param name="fileSystem">Jellyfin's file system (for a synchronous item refresh).</param>
    /// <param name="logger">DI logger.</param>
    public TrickplayBridgeController(
        ILibraryManager libraryManager,
        ITrickplayManager trickplayManager,
        IApplicationPaths appPaths,
        IFileSystem fileSystem,
        ILogger<TrickplayBridgeController> logger)
    {
        _libraryManager = libraryManager;
        _trickplayManager = trickplayManager;
        _appPaths = appPaths;
        _fileSystem = fileSystem;
        _logger = logger;
    }

    /// <summary>
    /// Health-probe + plugin-detection endpoint: a 200 tells the
    /// publisher that the plugin is installed.
    ///
    /// Also reports <c>trickplayRoot</c> — Jellyfin's trickplay data
    /// folder expressed relative to the program-data (config) root,
    /// e.g. <c>data/trickplay</c>. The publisher uses this to locate
    /// the off-media (<c>SaveTrickplayWithMedia=false</c>) destination
    /// inside a config dir it has mounted, without hard-coding a path
    /// that moved between Jellyfin versions.
    ///
    /// <c>features</c> lists the capabilities this build serves, so the
    /// publisher can tell a markers-capable Bridge from an older one.
    /// </summary>
    /// <returns>200 with a tiny JSON body identifying the plugin.</returns>
    [HttpGet("Ping")]
    [AllowAnonymous]
    public IActionResult Ping()
    {
        return Ok(new
        {
            plugin = "MediaPreviewBridge",
            version = Plugin.Instance?.Version?.ToString() ?? "unknown",
            ok = true,
            trickplayRoot = GetRelativeTrickplayRoot(),
            features = new[] { "trickplay", "markers", "refresh-if-changed" },
        });
    }

    /// <summary>
    /// Jellyfin's off-media trickplay folder relative to the program-data
    /// (config) root — e.g. <c>data/trickplay</c>. Resolved live from
    /// <see cref="IApplicationPaths" /> so it tracks whatever the running
    /// server uses (the absolute location moved between 10.10 and 10.11).
    /// </summary>
    private string GetRelativeTrickplayRoot()
    {
        try
        {
            return Path.GetRelativePath(_appPaths.ProgramDataPath, _appPaths.TrickplayPath);
        }
        catch (Exception exc)
        {
            _logger.LogDebug(exc, "Media Preview Bridge: could not derive relative trickplay root");
            return Path.Combine("data", "trickplay");
        }
    }

    /// <summary>
    /// Resolve an absolute file path to its Jellyfin item id.
    ///
    /// Wraps <c>ILibraryManager.FindByPath</c> (plus, on Jellyfin 12, the alternate
    /// versions it skips), which is a single equality lookup against an indexed column on the BaseItems
    /// table — sub-millisecond on libraries of any size. Lets the
    /// publisher skip the public <c>/Items?searchTerm=…</c> API,
    /// whose full-text title index silently strips tokens like
    /// <c>4K</c>, <c>HDR</c>, <c>DV</c> and release-group brackets
    /// (so a filename like <c>Test (2024) [imdb-…][HDR10][x265]-NAHOM.mkv</c>
    /// returns no hits even though the item is indexed).
    /// </summary>
    /// <param name="path">Absolute file path as Jellyfin sees it (must match the indexed Path column exactly).</param>
    /// <returns>200 with <c>{itemId, name, type}</c> on a hit, 404 when no item has that path.</returns>
    [HttpGet("ResolvePath")]
    [ProducesResponseType(StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public IActionResult ResolvePath([FromQuery] string? path)
    {
        if (string.IsNullOrWhiteSpace(path))
        {
            return BadRequest(new { error = "path query parameter is required" });
        }

        var item = _libraryManager.FindByPath(path, isFolder: false);
#if JF12
        item ??= FindAlternateVersionByPath(path);
#endif
        if (item is null)
        {
            return NotFound(new { error = $"no item with path {path}" });
        }

        return Ok(new
        {
            itemId = item.Id,
            name = item.Name,
            type = item.GetType().Name,
        });
    }

#if JF12
    /// <summary>
    /// The alternate version (or other owned, non-extra item) whose file is at <paramref name="path"/>.
    ///
    /// Jellyfin 12 merges versions of an episode or movie into one item. Each version keeps its own item row, with
    /// <c>PrimaryVersionId</c> and <c>OwnerId</c> set, and its id is that version's <c>MediaSource.Id</c> (the id the
    /// web player fetches media segments by). Item queries leave those rows out unless <c>IncludeOwnedItems</c> is
    /// set, and <c>FindByPath</c> doesn't set it, so it never finds a version's file. Same query as <c>FindByPath</c>
    /// otherwise.
    /// </summary>
    /// <param name="path">Absolute file path as Jellyfin sees it.</param>
    /// <returns>The newest matching item, or null.</returns>
    private BaseItem? FindAlternateVersionByPath(string path)
    {
        return _libraryManager.GetItemList(new InternalItemsQuery
        {
            Path = path,
            IsFolder = false,
            IncludeOwnedItems = true,
            OrderBy = [(ItemSortBy.DateCreated, SortOrder.Descending)],
            Limit = 1,
            DtoOptions = new DtoOptions(true),
        }).FirstOrDefault();
    }
#endif

    /// <summary>
    /// Refresh an item now, and wait for it, when its file changed since Jellyfin last read it.
    ///
    /// On its first refresh after a file's modified time moves by more than a second, Jellyfin deletes the item's
    /// extracted data, trickplay included ("File changed, pruning extracted data"). A publisher that writes new
    /// tiles for a changed file before that refresh has run loses them to it. Calling this first lets Jellyfin do
    /// its clean-up (and re-read the file) before the tiles are written. Does nothing when the file is unchanged.
    /// </summary>
    /// <param name="itemId">Jellyfin item id (GUID with or without dashes).</param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>200 with <c>{refreshed}</c>, 404 if the item is missing.</returns>
    [HttpPost("RefreshIfChanged/{itemId:guid}")]
    [ProducesResponseType(StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> RefreshIfChanged([FromRoute] Guid itemId, CancellationToken cancellationToken)
    {
        var item = _libraryManager.GetItemById<BaseItem>(itemId);
        if (item is null)
        {
            return NotFound(new { error = $"item {itemId:D} not found" });
        }

        if (!item.RequiresRefresh())
        {
            return Ok(new { refreshed = false });
        }

        _logger.LogInformation("MediaPreviewBridge: {Path} changed since Jellyfin last read it; refreshing it before new trickplay is saved", item.Path);
        await item.RefreshMetadata(new MetadataRefreshOptions(new DirectoryService(_fileSystem)), cancellationToken).ConfigureAwait(false);
        return Ok(new { refreshed = true });
    }

    /// <summary>
    /// Register the trickplay tiles a publisher just wrote for a media
    /// item. Jellyfin scans the per-resolution sub-directory, computes
    /// <see cref="TrickplayInfo" /> from the on-disk files, and persists
    /// it via <c>ITrickplayManager.SaveTrickplayInfo</c> — no ffmpeg, no
    /// flag flip.
    ///
    /// The sheet directory is resolved with
    /// <c>ITrickplayManager.GetTrickplayDirectory(item, tileW, tileH, width, saveWithMedia)</c>,
    /// so the publisher and Jellyfin agree on the location for *both*
    /// layouts regardless of Jellyfin version: <paramref name="saveWithMedia" />
    /// <c>true</c> → <c>&lt;media&gt;/&lt;basename&gt;.trickplay/&lt;width&gt; - &lt;tileW&gt;x&lt;tileH&gt;</c>;
    /// <c>false</c> → Jellyfin's data folder (<c>&lt;config&gt;/data/trickplay/&lt;id[..2]&gt;/&lt;id&gt;/…</c>).
    /// </summary>
    /// <param name="itemId">Jellyfin item id (GUID with or without dashes).</param>
    /// <param name="width">Trickplay resolution width in pixels (default 320).</param>
    /// <param name="intervalMs">Frame interval in milliseconds (default 10000 = one frame every 10s).</param>
    /// <param name="saveWithMedia">
    /// Where the publisher wrote the tiles. <c>true</c> (default) = next to the
    /// media file (back-compat); <c>false</c> = Jellyfin's data folder. Must match
    /// the library's <c>SaveTrickplayWithMedia</c> option for playback to find them.
    /// </param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>204 on success, 404 if the item or sheet directory is missing, 400 on bad input.</returns>
    [HttpPost("Trickplay/{itemId:guid}")]
    [ProducesResponseType(StatusCodes.Status204NoContent)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> RegisterTrickplay(
        [FromRoute] Guid itemId,
        [FromQuery] int width = 320,
        [FromQuery] int intervalMs = 10000,
        [FromQuery] bool saveWithMedia = true,
        CancellationToken cancellationToken = default)
    {
        if (width <= 0 || intervalMs <= 0)
        {
            return BadRequest(new { error = "width and intervalMs must be positive" });
        }

        var item = _libraryManager.GetItemById<BaseItem>(itemId);
        if (item is null)
        {
            return NotFound(new { error = $"item {itemId:D} not found" });
        }
        if (item is not Video)
        {
            return BadRequest(new { error = $"item {itemId:D} is not a video" });
        }

        // We always use Jellyfin's standard 10x10 tile layout — matches
        // what JellyfinTrickplayAdapter writes. Hard-coded here so the
        // wire format stays single-shape; extending later is easy.
        const int tileWidth = 10;
        const int tileHeight = 10;

        // Ask Jellyfin itself where the tiles live for this layout +
        // resolution. This returns the full per-resolution leaf dir
        // ("<width> - <tileW>x<tileH>" appended) and is version-proof —
        // it tracks the 10.10->10.11 data-folder move and honours
        // saveWithMedia, so the publisher and the server never disagree.
        var sheetsDir = _trickplayManager.GetTrickplayDirectory(item, tileWidth, tileHeight, width, saveWithMedia);

        if (!Directory.Exists(sheetsDir))
        {
            return NotFound(new
            {
                error = $"tile folder does not exist: {sheetsDir}",
                hint = "Write the tiles to that folder first, then call this endpoint again.",
            });
        }

        var sheetFiles = Directory
            .EnumerateFiles(sheetsDir, "*.jpg")
            .Select(p =>
            {
                var name = Path.GetFileNameWithoutExtension(p);
                return int.TryParse(name, System.Globalization.NumberStyles.None, System.Globalization.CultureInfo.InvariantCulture, out var idx)
                    ? (Index: idx, Path: p)
                    : (Index: -1, Path: p);
            })
            .Where(t => t.Index >= 0)
            .OrderBy(t => t.Index)
            .ToList();

        if (sheetFiles.Count == 0)
        {
            return NotFound(new { error = $"no tiles named 0.jpg, 1.jpg and so on in {sheetsDir}" });
        }

        // Measure both the first sheet (for thumb dimensions) and the
        // last sheet (for partial-fill detection). Jellyfin's HLS
        // playlist generator uses ThumbnailCount as the *individual
        // thumbnail* count and divides by tileWidth*tileHeight to
        // figure out how many sheets to reference — so we MUST count
        // real thumbnails, not sheet files. (Jellyfin's own
        // import-existing branch sets ThumbnailCount = existingFiles.Length
        // which is the SHEET count and produces a broken playlist —
        // see Jellyfin issue #12887. Don't follow that path.)
        var firstSheetPath = sheetFiles[0].Path;
        var lastSheetPath = sheetFiles[^1].Path;
        int thumbWidth, thumbHeight, lastSheetFilled;
        try
        {
            using var firstSheet = SKBitmap.Decode(firstSheetPath);
            if (firstSheet is null)
            {
                return BadRequest(new { error = $"couldn't read the first tile image {firstSheetPath}; check that it is a valid JPEG" });
            }
            thumbWidth = firstSheet.Width / tileWidth;
            thumbHeight = firstSheet.Height / tileHeight;

            using var lastSheet = SKBitmap.Decode(lastSheetPath);
            if (lastSheet is null)
            {
                return BadRequest(new { error = $"couldn't read the last tile image {lastSheetPath}; check that it is a valid JPEG" });
            }
            lastSheetFilled = CountTilesBeforeBlack(lastSheet, tileWidth, tileHeight, thumbWidth, thumbHeight);
        }
        catch (Exception exc)
        {
            return BadRequest(new { error = $"couldn't read a tile image: {exc.Message}" });
        }

        if (thumbWidth <= 0 || thumbHeight <= 0)
        {
            return BadRequest(new { error = $"couldn't work out the thumbnail size from {firstSheetPath} (got {thumbWidth}x{thumbHeight})" });
        }

        var thumbnailCount = CountThumbnails(sheetFiles.Count, tileWidth * tileHeight, lastSheetFilled, item.RunTimeTicks, intervalMs);

        // Bandwidth is in bits/sec — Jellyfin's HLS playlist surfaces it
        // as max-bitrate metadata. Compute per-tile size from the sheet
        // average so the value scales with the actual data we wrote.
        long totalBytes = sheetFiles.Sum(t => new FileInfo(t.Path).Length);
        var avgTileBytes = Math.Max(1, totalBytes / Math.Max(1, thumbnailCount));
        var bandwidth = (int)(avgTileBytes * 8 * 1000 / intervalMs);

        var info = new TrickplayInfo
        {
            ItemId = item.Id,
            Width = width,
            Height = thumbHeight,
            TileWidth = tileWidth,
            TileHeight = tileHeight,
            ThumbnailCount = thumbnailCount,
            Interval = intervalMs,
            Bandwidth = bandwidth,
        };

        await _trickplayManager.SaveTrickplayInfo(info).ConfigureAwait(false);

        _logger.LogInformation(
            "MediaPreviewBridge: registered trickplay for {ItemId} " +
            "({Sheets} sheets, {Thumbs} thumbs, {Width}x{Height} px tiles, " +
            "{Interval}ms interval, {Bandwidth} bits/s)",
            item.Id,
            sheetFiles.Count,
            thumbnailCount,
            width,
            thumbHeight,
            intervalMs,
            bandwidth);

        return NoContent();
    }

    /// <summary>
    /// How many thumbnails the sheets hold. The publisher pads the last sheet with black, so its pixels alone can't
    /// tell an empty slot from a black thumbnail (a fade-out, credits over black). One thumbnail starts at every
    /// interval of the item's length, so the length gives the count when Jellyfin knows it. That is the length of
    /// the file, whose sound often runs a little past the last picture, so a last interval of up to a second counts
    /// only when the pixels show a thumbnail there. They also show more in a file longer than Jellyfin thinks. Either
    /// way the last thumbnail is on the last sheet.
    /// </summary>
    private static int CountThumbnails(int sheetCount, int tilesPerSheet, int tilesBeforeBlack, long? runTimeTicks, int intervalMs)
    {
        var onEarlierSheets = (sheetCount - 1) * tilesPerSheet;
        var fromPixels = onEarlierSheets + tilesBeforeBlack;
        var pictureMs = TimeSpan.FromTicks(runTimeTicks ?? 0).TotalMilliseconds - 1000;
        var fromLength = Math.Ceiling(pictureMs / intervalMs);
        return (int)Math.Clamp(Math.Max(fromPixels, fromLength), onEarlierSheets + 1, onEarlierSheets + tilesPerSheet);
    }

    /// <summary>
    /// Count the tiles of a sheet up to and including its last one that isn't black. Walks from the last position
    /// backwards; 0 when every tile is black.
    /// </summary>
    private static int CountTilesBeforeBlack(SKBitmap sheet, int tileWidth, int tileHeight, int thumbWidth, int thumbHeight)
    {
        var totalSlots = tileWidth * tileHeight;
        for (var slot = totalSlots - 1; slot >= 0; slot--)
        {
            var col = slot % tileWidth;
            var row = slot / tileWidth;
            // Probe a single pixel near the centre of the tile — far
            // cheaper than scanning the whole tile, and an empty slot
            // is uniformly black (the bg colour the publisher paints
            // into the sheet image), so any non-black centre means the
            // tile was filled.
            var px = sheet.GetPixel(col * thumbWidth + thumbWidth / 2, row * thumbHeight + thumbHeight / 2);
            if (px.Red > 4 || px.Green > 4 || px.Blue > 4)
            {
                return slot + 1;
            }
        }
        return 0;
    }
}
