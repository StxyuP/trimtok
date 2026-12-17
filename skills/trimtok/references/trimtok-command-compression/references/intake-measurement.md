# Intake measurement & duplicate verification

## state.db dedup (ground truth for intake)

Hermes `state.db` stores each message ~17x via micro-compaction snapshots. Every intake query must dedupe by `message_uid` or totals are inflated ~17x.

```sql
-- Distinct tool results above 200 chars, deduped by message_uid
select message_uid, tool_name, max(length(content)) as chars
from messages
where role='tool' and length(content) >= 200
group by message_uid
order by chars desc;

-- Exact duplicate detection: same content hash across distinct message_uids
select hash, count(distinct message_uid) as n, max(length(content)) as chars
from (
  select message_uid, sha1(content) as hash, length(content)
  from messages
  where role='tool' and length(content) >= 200
)
group by hash
having n > 1;
```

## usage.jsonl cross-check (ground truth for compression)

Read `~/.trimtok/usage.jsonl` + `.1`. Group by `hash`; count duplicate rows. Compare duplicate `before` chars against total intake chars for the real duplicate rate.

## Decision threshold

- Duplicate chars under ~5% of intake: no leak to fix. Do not build dedup infrastructure.
- Duplicate chars over ~5%: investigate the specific surface (tool, agent, hook) producing the duplicates.

## Cross-check rule

state.db intake should roughly match usage.jsonl `before` sums per compressed surface. Large gaps mean a surface isn't being logged — not that it's being duplicated.
