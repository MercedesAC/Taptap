# Hourly metrics pipeline

Turns daily ad-exchange event files (JSON Lines) into hourly metrics, one CSV per UTC date. Python standard library only, no third-party packages.

## Requirements
- Python 3.12 or newer. Nothing else is needed to run the pipeline.
- Naive timestamps are read as Europe/Madrid using DST rules built into `main.py`, so no `zoneinfo` or `tzdata` is required on any OS.

## Install
```bash
git clone <https://github.com/MercedesAC/Taptap>  
```
No other install step is needed.

## Run
Put the input files in a `data/` folder next to `main.py`:
```
data/
  events_2026-09-01.jsonl
  events_2026-09-02.jsonl
  events_2026-09-03.jsonl
  publishers.csv
```
Then run:
```bash
python main.py --input data --output out
```
On some systems the command is `python3` instead of `python`.

Relative paths are resolved against the folder that contains `main.py`, not against your current directory. So `--input data` always means the `data/` folder next to `main.py`, even if you run the command from somewhere else. Absolute paths also work.

### Options
| Option | Default | Meaning |
|---|---|---|
| `--input` | `data` | Folder with `events_YYYY-MM-DD.jsonl` files and `publishers.csv` |
| `--output` | `out` | Output folder (must be separate from the inputs) |
| `--late-dir` | `late-delivery` | Optional folder with late-arriving `*.jsonl` files, cleaned with the same rules. If it does not exist, the run continues without it. |
| `--naive-tz` | `Europe/Madrid` | How to read timestamps that have no timezone: `UTC`, `Europe/Madrid` or a fixed offset such as `+02:00` |

Events are partitioned by their own UTC timestamp, not by the file they arrived in, so a late event inside a daily file lands in its own date.

## Output
```
out/
  date=YYYY-MM-DD/metrics.csv     one file per event date (UTC)
  _rejects/rejects.jsonl          every discarded line: reason, source file, line number, raw line
  _summary.json                   run totals (see below)
```

`_summary.json` contains:
- `totals`: bid requests, impressions, clicks, CTR and spend over all dates
- `by_date`: the same metrics for each UTC date
- `events_accepted`: number of events kept after cleaning and deduplication
- `rows_rejected`: number of rejected lines
- `files_skipped`: number of files skipped (unexpected name or unreadable)
- `rejects_by_reason`: count of rejects per reason

Re-running over the same input produces byte-identical output: old `date=*` folders are removed first, everything is sorted, and no timestamps or run ids are written.

## Tests
The tests use pytest:
```bash
pip install pytest
python -m pytest -v
```
Tests live in `tests/`.

## Notes
Design decisions, trade-offs and next steps are in `NOTES.md`. The input data is not committed; the generated `out/` folder is.