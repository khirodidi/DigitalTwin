# Localisation CSV drop folder

Put the CSV your external localisation simulator writes here — for example a
Ptolemy II / VisualSense run. The backend follows the file live: every row the
writer appends is published within one poll interval (100 ms by default), so
the dashboard moves as the simulation runs.

Select the file in **⚙️ Configuration → 🛰️ Simulator**, press **Read columns**
to map them, then **Start**.

This folder is bind-mounted into the backend container at `/app/data`, so a
file written here on the host is visible inside Docker immediately.

## Row formats

Either works — pick the matching **position mode** in the UI.

**The row already names a cell:**

```csv
time,asset_id,sensor_id
0.0,W01,S07
0.5,W02,S12
```

**The row carries coordinates** (VisualSense models nodes in continuous 2D
space, so this is the usual case). Set the origin, cell size and whether the
y axis points up; positions outside the floor are clamped to the edge cell
rather than dropped:

```csv
time,node,x,y
0.0,W01,12.5,34.0
0.5,W02,48.2,11.7
```

A header is detected automatically. Without one, give column *indices*
(`0`, `1`, `2`) instead of names.

## Notes

- A restart of the writer is handled: truncating the file, rewriting it, or
  deleting and recreating it all cause a clean reread.
- A row still being written is held until its newline arrives, so a partial
  line is never parsed.
- Timestamps that are not ISO-8601 dates, such as simulation time (`0.5`), are
  replaced by the arrival time: the engine accepts real dates only.
- By default only rows added after **Start** are used. Tick *Replay the whole
  file on start* to begin with the rows already there.
- The asset column must hold the asset IDs configured in the Workers tab
  (`W01`, `F01`, …); an unknown ID appears as a new, unauthorised asset.
- CSV files here are git-ignored; this README is not.
