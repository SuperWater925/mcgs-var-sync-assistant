using System;
using System.Linq;

namespace PlcMcgsSync.App;

internal enum PickMode { All, SafeOnly, Clear }

internal readonly record struct ReviewCounts(int Eligible, int Safe, int Selected, int Forced, int Blocked)
{
    public bool? HeaderState => Selected == 0 ? false : Selected == Eligible ? true : null;
}

// The header, toolbar, keyboard and submit button operate on the same visible rows.
internal sealed class ReviewSelection
{
    private readonly ReviewRow[] _rows;
    public ReviewRow[] Visible { get; private set; }

    public ReviewSelection(ReviewRow[] rows) => _rows = Visible = rows;

    public void Filter(string? action, int tier)
    {
        bool Match(ReviewRow row) => (string.IsNullOrEmpty(action) || row.Item.Action == action) &&
            tier switch
            {
                1 => !row.Safe && !row.Blocked,
                2 => row.Safe,
                3 => row.Blocked,
                4 => row.HasReferences,
                _ => true
            };

        Visible = _rows.Where(Match).ToArray();
    }

    public int HiddenSelected => Visible.Length == _rows.Length ? 0 :
        _rows.Count(row => row.Available && row.Selected) - Visible.Count(row => row.Available && row.Selected);

    public ReviewCounts Count()
    {
        int eligible = 0, safe = 0, selected = 0, forced = 0, blocked = 0;
        foreach (var row in Visible)
        {
            if (row.Blocked) blocked++;
            if (!row.Available) continue;
            eligible++;
            if (row.Safe) safe++;
            if (!row.Selected) continue;
            selected++;
            if (row.HasReferences) forced++;
        }
        return new(eligible, safe, selected, forced, blocked);
    }

    public void Choose(PickMode mode)
    {
        foreach (var row in Visible)
            row.Selected = row.Available && (mode == PickMode.All || mode == PickMode.SafeOnly && row.Safe);
    }

    public void ToggleAll() => Choose(Count().HeaderState == true ? PickMode.Clear : PickMode.All);

    public void Toggle(ReviewRow row)
    {
        if (row.Available && Array.IndexOf(Visible, row) >= 0) row.Selected = !row.Selected;
    }
}
