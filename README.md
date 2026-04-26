# redis-sizing-cli

Offline Redis Enterprise sizing CLI. Mirrors the methodology in
`~/.claude/skills/redis-sizing/SKILL.md` (canonical rulebook).

For when Claude is unreachable mid-customer-call. Audience: 1.

## Quick start

```bash
python3 redis_sizing.py briefs/manila-200gb-50k.json
```

Output is Markdown — copy into an email or paste into a deck.

## Files

```
redis_sizing.py        # The CLI. Pure stdlib, no third-party deps.
test_redis_sizing.py   # pytest regression suite — locks math against SKILL.md.
briefs/
  manila-200gb-50k.json   # Locked regression fixture (200 GB / 50K hybrid)
  takaful-5gb-5k.json     # Locked regression fixture (4 GB / 5GB-5K SKU)
  example-cache-no-ha.json  # Sample cache-tier, no-persistence brief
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
| `environments[]` | list    | At least 1; each needs `name`, `ha`, `scale`, `ops_scale`. `nodes` defaults to 5 if HA else 3. |

## Run tests

```bash
pip install -r requirements-dev.txt   # one-time, dev only
pytest -v
```

All tests must pass. A failing test means the CLI has drifted from `SKILL.md` —
fix one or the other, do not skip the test.

## Scope (v1)

In scope:
- Single cluster (no Active-Active)
- Up to 4 environments per brief (PROD / DR / UAT / DEV pattern)
- Standard shard SKUs and the 4 persistence modes
- Auto-pick node RAM from the tier ladder `[32, 64, 96, 128, 192, 256, 384, 512]`
- SMT multiplier per platform

Out of scope (use Claude for these):
- Active-Active (Phase 3 AA portion of SKILL.md)
- RediSearch / Query Engine (Phase 10)
- RDI / Redis Data Integration (Phase 11)
- Flex / Auto-Tiering RBU sizing (Phase 6.7)
- Pricing tables (Phase 13)
- Phase 6.3 instance-family auto-recommendation

## Source of truth

`~/.claude/skills/redis-sizing/SKILL.md` is canonical. When SKILL.md changes:
1. A regression test should fail (catches drift).
2. Bump `__version__` and `SKILL_MD_VERSION` constants in `redis_sizing.py`.
3. Add a new test case covering whatever changed.

Verify Redis Enterprise OS support matrix at deploy time:
https://redis.io/docs/latest/operate/rs/installing-upgrading/install/plan-deployment/supported-platforms/
