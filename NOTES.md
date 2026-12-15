# NOTES

## Decisions on points the brief left open
- **Late events** are kept and partitioned by their own UTC timestamp, never by the file they arrived in. The date in a daily file's name is only used to order files.
- **Extra `late-delivery/` folder:** any `*.jsonl` in it is read after the daily files, with the same cleaning rules. The folder is optional; if it is missing the run continues with a warning. Its path can be changed with `--late-dir`.
- **Naive timestamps** are read as Europe/Madrid, with the DST rules implemented by hand so the run does not depend on tzdata. `--naive-tz` overrides this (`UTC` or a fixed offset).
- **Publisher IDs** are matched case-insensitively, and the output uses the casing from `publishers.csv`. An ID that is not in the CSV keeps its own value and gets the name `UNKNOWN`; a missing ID becomes `UNKNOWN` for both.
- **Clicks** are counted even when their impression is missing or was rejected. `impression_id` is not validated.

## 1. Deduplication
Each line is validated first, and only then are valid events grouped by `event_id`, so a bad copy can never shadow a valid one. One copy per `event_id` is kept: the one with the latest `ingested_at` (missing or unparseable counts as oldest). On a tie the first copy seen wins, in a fixed file order (daily files by date, then name, then late-delivery files by name). Every losing copy is written to `rejects.jsonl` with reason `duplicate` and the winner's `file:line`, so nothing is dropped silently and reruns are byte-identical. If copies differ in `ts`, the winner's timestamp decides the partition and hour.

## 2. Reject vs. repair
- **Rejected** (to `_rejects/rejects.jsonl`): empty, malformed and non-object lines, missing `event_id`, unknown `event_type`, unparseable timestamps, timestamps outside `[2026-08-25, 2026-09-10)`, and impressions whose `price_micros` is unparseable, zero or negative. Guessing a timestamp would move events across hours or days, and guessing a price would invent spend, so dropping and logging is the safer call. Files with unexpected names are skipped and logged too.
- **Repaired or kept:** country spelling variants are normalised to `ES/FR/IT/PT/DE/GB` and anything else, including missing, goes to `XX`. Unknown publishers keep their events with the name `UNKNOWN`. Prices may be ints, floats or strings, including scientific notation. The price is ignored on bid requests and clicks. `ctr` and `spend_eur` use `Decimal` with `ROUND_HALF_UP` to 6 places, so there is no float drift.

## 3. Scale
At around 2 billion events a day, the dedup step breaks first. It holds every valid record in memory, raw line included, in one process, and the rejects list holds the raw lines of every bad row. Cross-file dedup also needs all copies of an `event_id` to meet, which at that size means a shuffle or merge keyed on `event_id`. I would convert the raw JSON to partitioned Parquet and do the dedup in Spark or DuckDB with `ROW_NUMBER() OVER (PARTITION BY event_id ORDER BY ingested_at DESC, source, line_no)`. The hourly aggregation then becomes a `GROUP BY` that writes directly to partitioned S3 output, with rejects written as a separate dataset.

## 4. Monitoring
1. **Reject rate by reason:** alert if rejects exceed 2x the 7-day baseline, or if any single reason (`invalid_json`, `invalid_ts`, `invalid_price`) jumps. This signals an upstream schema or adapter change.
2. **Duplicate rate and ingestion lag:** alert if the `duplicate` share goes above 2x baseline, or if the median `ingested_at - ts` goes above, say, 6 hours. This signals retry storms or delayed deliveries.
3. **Output completeness:** alert if yesterday's UTC partition is missing by 06:00 UTC, or if daily bid requests, impressions or spend fall more than 30% below the 7-day average. This signals a silent pipeline or filtering bug.

## 5. AI assistance
I used Claude to scaffold the CLI, draft the test cases, and review my code and test failures against the brief. One thing it got wrong that I caught: the first version rejected events whose date did not match the file name, which contradicts the rule that late events belong to their own date partition. A failing test and a line-by-line check against the brief showed it. I removed that rule and rewrote the tests that depended on it.