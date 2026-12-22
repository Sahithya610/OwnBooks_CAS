# Historical Change Detection: Assumptions and Limitations

The pure detector in `app/changes/detector.py` compares two supplied report snapshots. It does not load reports from storage or add historical changes to an API response.

## Caller responsibilities

- The caller supplies snapshots belonging to the same investor. The detector rejects different `investor_ref` values.
- The caller selects the correct previous report. The detector does not independently validate statement-date ordering or decide how to break same-date ties.
- The caller supplies `is_complete`. The detector does not infer completeness from report status, job status, validation errors, or holding counts.
- The caller should provide snapshots with consistent folio hashing and normalized financial values.

## Holding identity and comparison

- A holding is identified only by trimmed/case-folded `folio_hash` plus ISIN normalized with the project helper.
- Folio hashes are expected to be generated consistently. The detector trims and case-folds them but does not validate their encoding or length.
- Scheme-code fallback is not supported. Scheme name and AMC are not alternative identity keys.
- Duplicate identity keys and incomplete identity keys are ambiguous. The detector does not guess pairings and includes affected holding IDs in ambiguity details.
- Unit values must be finite `Decimal` values or `None`. Missing units remain unavailable rather than being treated as zero.

## Snapshot completeness behavior

- An incomplete previous snapshot stops comparison and returns no holding changes.
- An incomplete current snapshot permits comparisons for uniquely matched holdings but suppresses new/removed classifications for unmatched holdings.
- An incomplete first report does not classify holdings as new.
- A complete first report can classify uniquely identified holdings as new.

Persistent uploads use `HistoricalComparisonService` to load the preceding completed snapshot for the authenticated account. Only explicit completeness flags establish completeness. Direct uploads have no database history.
