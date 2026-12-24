using System;
using System.IO;
using System.Threading;
using System.Threading.Tasks;
using Jellyfin.Database.Implementations.Enums;
using Jellyfin.Plugin.MediaPreviewBridge.Markers;
using MediaBrowser.Common.Configuration;
using MediaBrowser.Controller;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Library;
using MediaBrowser.Model.Serialization;
using Xunit;

namespace Jellyfin.Plugin.MediaPreviewBridge.Tests;

/// <summary>The marker files on disk, and the task that cleans them up.</summary>
public sealed class MarkerStoreTests : IDisposable
{
    private static readonly StoredMarkers Intro = new(1234, new[] { new StoredSegment(MediaSegmentType.Intro, 10, 20) });

    private readonly DirectoryInfo _plugins = Directory.CreateTempSubdirectory("bridge-plugins-");
    private readonly RecordingLogger<MarkerStoreSweepTask> _log = new();
    private readonly string _markers;

    /// <summary>Initializes a new instance of the <see cref="MarkerStoreTests"/> class with an empty plugin data folder.</summary>
    public MarkerStoreTests()
    {
        var plugin = new Plugin(
            Fake<IApplicationPaths>.With(new() { ["get_PluginsPath"] = _ => _plugins.FullName }),
            Fake<IXmlSerializer>.With(new()));
        _markers = Path.Combine(plugin.DataFolderPath, "markers");
    }

    /// <inheritdoc />
    public void Dispose() => _plugins.Delete(recursive: true);

    /// <summary>A path in the exception's message stays out of the server log.</summary>
    /// <returns>A task.</returns>
    [Fact]
    public async Task SweepLogsOnlyTheTypeOfAFailedDelete()
    {
        var id = Guid.NewGuid();
        MarkerStore.Save(id, Intro);
        var root = new AggregateFolder { Id = Guid.NewGuid() };
        var task = new MarkerStoreSweepTask(
            Fake<ILibraryManager>.With(new()
            {
                ["get_IsScanRunning"] = _ => false,
                ["get_RootFolder"] = _ => root,
                ["GetItemById"] = args => root.Id.Equals(args[0]) ? root : throw new IOException("Read-only file system : '/config/x'"),
            }),
            Fake<IServerApplicationHost>.With(new() { ["get_CoreStartupHasCompleted"] = _ => true }),
            _log);

        await task.ExecuteAsync(new Progress<double>(), CancellationToken.None);

        Assert.Contains($"Media Preview Bridge: couldn't remove the stored markers of {id} (IOException)", _log.Lines);
        Assert.Contains("Media Preview Bridge: marker cleanup checked 1 stored item(s), removed 0", _log.Lines);
    }

    /// <summary>The JSON reader's message can quote the file, so only its type is logged.</summary>
    [Fact]
    public void LoadLogsOnlyTheTypeOfAnUnreadableFile()
    {
        var id = Guid.NewGuid();
        MarkerStore.Save(id, Intro);
        File.WriteAllText(Path.Combine(_markers, id.ToString("N") + ".json"), "{\"FileSize\":\"/media/x.mkv\"}");

        Assert.Empty(MarkerStore.Load(id, _log).Segments);

        Assert.Equal(
            new[] { $"Media Preview Bridge: ignoring unreadable marker file for {id} (JsonException). The next push of markers replaces it" },
            _log.Lines);
    }
}
