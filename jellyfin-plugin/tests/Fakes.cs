using System;
using System.Collections.Generic;
using System.Reflection;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.MediaPreviewBridge.Tests;

/// <summary>
/// Stands in for a Jellyfin interface. Only the members a test names answer; any other call fails the test.
/// </summary>
/// <typeparam name="T">The interface.</typeparam>
public class Fake<T> : DispatchProxy
    where T : class
{
    private IReadOnlyDictionary<string, Func<object?[], object?>> _members = new Dictionary<string, Func<object?[], object?>>();

    /// <summary>Create the stand-in.</summary>
    /// <param name="members">Method name (<c>get_X</c> for property X) to its answer, given the call's arguments.</param>
    /// <returns>The stand-in.</returns>
    public static T With(Dictionary<string, Func<object?[], object?>> members)
    {
        var proxy = Create<T, Fake<T>>();
        ((Fake<T>)(object)proxy)._members = members;
        return proxy;
    }

    /// <inheritdoc />
    protected override object? Invoke(MethodInfo? targetMethod, object?[]? args) =>
        _members.TryGetValue(targetMethod!.Name, out var answer)
            ? answer(args ?? Array.Empty<object?>())
            : throw new InvalidOperationException($"unexpected call: {typeof(T).Name}.{targetMethod.Name}");
}

/// <summary>Keeps the text of every line logged.</summary>
/// <typeparam name="T">Logger category.</typeparam>
public sealed class RecordingLogger<T> : ILogger<T>
{
    /// <summary>Gets the lines logged so far.</summary>
    public List<string> Lines { get; } = new();

    /// <inheritdoc />
    public IDisposable? BeginScope<TState>(TState state)
        where TState : notnull => null;

    /// <inheritdoc />
    public bool IsEnabled(LogLevel logLevel) => true;

    /// <inheritdoc />
    public void Log<TState>(LogLevel logLevel, EventId eventId, TState state, Exception? exception, Func<TState, Exception?, string> formatter) =>
        Lines.Add(formatter(state, exception));
}
