using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;

namespace PlcMcgsSync.App;

internal sealed class EventPoller
{
    private long _sinceId;
    private int _polling;
    private readonly HashSet<(long, string, string, string)> _seen = new();
    private readonly Queue<(long, string, string, string)> _order = new();

    // A restarted service can expose a different SQLite registry with lower event IDs.
    public void Reconnect() => _sinceId = 0;

    public async Task PollAsync(IEngineApi api, Func<EngineEvent, Task> onEvent, CancellationToken ct)
    {
        if (Interlocked.Exchange(ref _polling, 1) != 0) return;
        try
        {
            ct.ThrowIfCancellationRequested();
            using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
            timeout.CancelAfter(TimeSpan.FromSeconds(8));
            var events = await api.GetEventsAsync(_sinceId, timeout.Token);
            foreach (var item in events.OrderBy(e => e.Id))
            {
                ct.ThrowIfCancellationRequested();
                if (item.Id <= _sinceId) continue;
                var key = (item.Id, item.BindingId, item.RunId, item.CreatedAt);
                if (_seen.Contains(key)) { _sinceId = item.Id; continue; }
                // Stay on the caller's UI context. A failed callback is retried on the next tick.
                await onEvent(item);
                _seen.Add(key);
                _order.Enqueue(key);
                if (_order.Count > 2048) _seen.Remove(_order.Dequeue());
                _sinceId = item.Id;
            }
        }
        finally
        {
            Volatile.Write(ref _polling, 0);
        }
    }
}
