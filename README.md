# redis-sizing-cli

Offline Redis Enterprise sizing CLI. Mirrors the methodology in
`~/.claude/skills/redis-sizing/SKILL.md` (canonical rulebook).

For when Claude is unreachable mid-customer-call. Audience: 1.

## Quick start

Run a fixture:

```bash
python3 redis_sizing.py briefs/manila-200gb-50k.json
```

Output is Markdown — copy into an email or paste into a deck.

### Quickest path: copy, edit, run a new brief

```bash
cd ~/redis-sizing-cli
cp briefs/manila-200gb-50k.json briefs/customer-name.json
vi briefs/customer-name.json                       # edit fields
python3 redis_sizing.py briefs/customer-name.json  # run
```

See [Authoring a new brief](#authoring-a-new-brief) below for the field reference.

## Files

```
redis_sizing.py        # The CLI. Pure stdlib, no third-party deps.
test_redis_sizing.py   # pytest regression suite (72 tests) — locks math against SKILL.md.
briefs/
  manila-200gb-50k.json     # v1 fixture: 200 GB / 50K hybrid, 4 envs (PROD/DR/UAT/DEV)
  takaful-5gb-5k.json       # v1 fixture: 4 GB / 5GB-5K SKU
  example-cache-no-ha.json  # v1 fixture: cache-tier, no-persistence
  manila-aa.json            # v2 fixture: Manila with Active-Active (2 clusters)
  jakarta-flex-vector.json  # v2 fixture: Flex + Query Engine vector search (AI startup)
  sg-vector-search.json     # v2 fixture: Query Engine only, 5M-vector RAG service
requirements-dev.txt   # pytest only — runtime is stdlib.
```

## Authoring a new brief

Copy a fixture and edit. Required fields:

| Field            | Type    | Notes |
|------------------|---------|-------|
| `client`         | string  | Free-form label |
| `deployment`     | enum    | `on-prem`, `aws`, `gcp`, `azure`, `alibaba`, `huawei` |
| `os`             | enum    | RE supported list (rhel-8/9, ubuntu-20.04/22.04, oracle/rocky/alma 8/9, amazon-2/2023) |
| `platform.arch`  | enum    | `x86` or `arm` |
| `platform.ht`    | enum    | `on` or `off` (`x86 + on` → SMT 2×; everything else → 1×) |
| `working_set_gb` | number  | Total dataset = working set (no separate cold tier in v1) |
| `ops_per_sec`    | number  | PROD throughput target |
| `tier`           | enum    | `cache` or `database` |
| `persistence`    | enum    | `none`, `rdb-1h`, `rdb-6h`, `rdb-12h`, `aof-1s`, `hybrid` |
| `shard_sku`      | enum    | `1GB-1K`, `5GB-5K`, `25GB-25K`, `AT-50GB-10K` |
| `environments[]` | list    | At least 1; each needs `name`, `ha`, `scale`, `ops_scale`. `nodes` defaults to 5 if HA else 3. Optional sub-objects: `active_active`, `flex`, `query_engine` (see below). |

### Optional environment sub-objects (v2)

**`active_active`** — Phase 3 AA sizing. Forces `ha: true` and AOF persistence. Requires `nodes >= 5`.
```json
"active_active": {
  "enabled": true,
  "percentage_of_dataset": 1.0,    // 0 < pct ≤ 1.0; default 1.0
  "num_clusters": 2,                // ≥ 2; default 2
  "symmetric": true                 // default true (all clusters identical)
}
```

**`flex`** — Phase 6.7 Auto-Tiering. RAM-only billing replaced with RBUs. Requires NVMe storage.
```json
"flex": {
  "enabled": true,
  "ram_ratio": 0.10,               // 0.10–0.50; default 0.10 (cost-optimized)
  "dataset_subset_gb": null         // optional; defaults to scaled working_set
}
```

**`query_engine`** — Phase 10 RediSearch. Adds index memory + QPF search vCPUs.
```json
"query_engine": {
  "enabled": true,
  "qpf_tier": 4,                   // 1, 2, 4, 6, 8, 10, 12, 14, 16
  "num_docs": 5000000,
  "schema": {
    "text":    [{"count": 1, "avg_terms_per_doc": 50, "sortable": false, "exact_phrase": false}],
    "numeric": [{"count": 2, "sortable": true}],
    "tag":     [{"count": 1, "num_unique_values": 500, "avg_per_doc": 2, "sortable": false}],
    "geo":     [{"count": 1}],
    "vector":  [{"count": 1, "dimension": 1024, "type": "FP32", "algorithm": "HNSW", "M": 16}]
  }
}
```
Vector `type` ∈ `FP32 | FP64 | INT8 | BFloat16`. Vector `algorithm` ∈ `FLAT | HNSW | SVS-VAMANA`.

## Run tests

```bash
pip install -r requirements-dev.txt   # one-time, dev only
pytest -v
```

All tests must pass. A failing test means the CLI has drifted from `SKILL.md` —
fix one or the other, do not skip the test.

## Scope (v2)

**In scope:**
- Standard shard sizing, HA, persistence (5 modes), node RAM auto-pick from `[32, 64, 96, 128, 192, 256, 384, 512]` GB ladder
- SMT multiplier per platform (`x86 + HT-on → 2×`; ARM / HT-off → `1×`)
- Up to 4 environments per brief (PROD / DR / UAT / DEV pattern)
- **Active-Active** (Phase 3): per-cluster vs deployed-total math, AA always-on HA constraint, AOF-only persistence, ≥5 nodes per cluster, default 2 participating clusters
- **Flex / Auto-Tiering** (Phase 6.7): RBU formula (50 GB / 5K ops, MAX of volume + traffic), RAM:Flash ratio (10–50%, default 10%), local NVMe + dual persistence
- **Query Engine / RediSearch** (Phase 10): per-field index memory (TEXT/NUMERIC/TAG/GEO/VECTOR with FLAT/HNSW/SVS-VAMANA), QPF tier table 1× through 16×, search vCPU added per shard

**Out of scope (still — use Claude for these):**
- RDI / Redis Data Integration (Phase 11) — eligibility check + PU sizing + staging DB
- Pricing tables (Phase 13) — list-price math, ARR / TCV
- Phase 6.3 instance-family auto-recommendation — CLI takes platform inputs; family pick is left to the SA / customer

## Source of truth

`~/.claude/skills/redis-sizing/SKILL.md` is canonical. When SKILL.md changes:
1. A regression test should fail (catches drift).
2. Bump `__version__` and `SKILL_MD_VERSION` constants in `redis_sizing.py`.
3. Add a new test case covering whatever changed.

Verify Redis Enterprise OS support matrix at deploy time:
https://redis.io/docs/latest/operate/rs/installing-upgrading/install/plan-deployment/supported-platforms/
