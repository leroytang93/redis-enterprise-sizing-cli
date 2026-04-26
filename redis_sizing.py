#!/usr/bin/env python3
"""
redis_sizing.py — Offline Redis Enterprise sizing CLI.

Mirrors the methodology in ~/.claude/skills/redis-sizing/SKILL.md (canonical).
Audience: 1 (Leroy). For when Claude is unreachable mid-customer-call.

Run:  python3 redis_sizing.py briefs/manila-200gb-50k.json
Test: pytest test_redis_sizing.py -v
"""

import json
import math
import sys
from pathlib import Path

__version__ = "1.0.0"
SKILL_MD_VERSION = "3.4.0"

# ---------------------------------------------------------------------------
# Lookup tables — sourced from SKILL.md (the canonical rulebook).
# ---------------------------------------------------------------------------

SHARD_SKUS = {
    "1GB-1K":      {"memory_gb": 1,  "ops":  1_000, "cpu_factor": 0.25},
    "5GB-5K":      {"memory_gb": 5,  "ops":  5_000, "cpu_factor": 0.50},
    "25GB-25K":    {"memory_gb": 25, "ops": 25_000, "cpu_factor": 1.00},
    "AT-50GB-10K": {"memory_gb": 50, "ops": 10_000, "cpu_factor": 1.00},
}

PERSISTENCE_DISK_MULT = {
    "none":    2,
    "rdb-1h":  5,
    "rdb-6h":  5,
    "rdb-12h": 5,
    "aof-1s":  5,
    "hybrid":  5,
}

PERSISTENCE_DISK_TYPE = {
    "none":    "SATA SSD acceptable",
    "rdb-1h":  "SATA SSD or NVMe",
    "rdb-6h":  "SATA SSD or NVMe",
    "rdb-12h": "SATA SSD or NVMe",
    "aof-1s":  "NVMe SSD (mandatory)",
    "hybrid":  "NVMe SSD (mandatory)",
}

# Subset of Redis Enterprise supported platforms.
# Verify current matrix at deployment time:
# https://redis.io/docs/latest/operate/rs/installing-upgrading/install/plan-deployment/supported-platforms/
SUPPORTED_OS = [
    "rhel-8", "rhel-9",
    "ubuntu-20.04", "ubuntu-22.04",
    "oracle-linux-8", "oracle-linux-9",
    "rocky-8", "rocky-9",
    "alma-8", "alma-9",
    "amazon-linux-2", "amazon-linux-2023",
]

DEPLOYMENT_OPTIONS = ["on-prem", "aws", "gcp", "azure", "alibaba", "huawei"]
TIER_OPTIONS = ["cache", "database"]

NODE_RAM_LADDER = [32, 64, 96, 128, 192, 256, 384, 512]

RAM_HEADROOM = 0.65
CPU_OVERHEAD = 1.25
PROXY_OPS_PER_THREAD = 50_000
PROXY_VCPU_MIN = 2
OS_OVERHEAD_VCPU = 2
MIN_VCPU_PER_NODE = 4
OS_DISK_OVERHEAD_GB = 30
QUORUM_MIN_NODES = 3

PROD_TIER_NAMES = {"PROD", "DR", "PRODUCTION", "PROD-DR"}
NONPROD_TIER_NAMES = {"UAT", "DEV", "PREPROD", "TEST", "STAGING"}


# ---------------------------------------------------------------------------
# Validation — fail fast with a one-line stderr message, exit 1.
# ---------------------------------------------------------------------------

def fail(msg):
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def validate_brief(brief, source):
    required = ["client", "deployment", "os", "platform", "working_set_gb",
                "ops_per_sec", "tier", "persistence", "shard_sku", "environments"]
    for field in required:
        if field not in brief:
            fail(f"{source}: missing required field '{field}'")

    if brief["deployment"] not in DEPLOYMENT_OPTIONS:
        fail(f"{source}: deployment '{brief['deployment']}' not in {DEPLOYMENT_OPTIONS}")
    if brief["os"] not in SUPPORTED_OS:
        fail(f"{source}: os value '{brief['os']}' not in supported list. "
             f"Allowed: {', '.join(SUPPORTED_OS)}. Verify current matrix at "
             f"https://redis.io/docs/latest/operate/rs/installing-upgrading/install/plan-deployment/supported-platforms/")
    plat = brief["platform"]
    if not isinstance(plat, dict):
        fail(f"{source}: platform must be an object with arch + ht fields")
    if plat.get("arch") not in ("x86", "arm"):
        fail(f"{source}: platform.arch must be 'x86' or 'arm', got {plat.get('arch')!r}")
    if plat.get("ht") not in ("on", "off"):
        fail(f"{source}: platform.ht must be 'on' or 'off', got {plat.get('ht')!r}")
    if brief["tier"] not in TIER_OPTIONS:
        fail(f"{source}: tier must be one of {TIER_OPTIONS}, got {brief['tier']!r}")
    if brief["persistence"] not in PERSISTENCE_DISK_MULT:
        fail(f"{source}: persistence '{brief['persistence']}' not in {sorted(PERSISTENCE_DISK_MULT)}")
    if brief["shard_sku"] not in SHARD_SKUS:
        fail(f"{source}: shard_sku '{brief['shard_sku']}' not in {sorted(SHARD_SKUS)}")
    if not isinstance(brief["working_set_gb"], (int, float)) or brief["working_set_gb"] <= 0:
        fail(f"{source}: working_set_gb must be a positive number, got {brief['working_set_gb']!r}")
    if not isinstance(brief["ops_per_sec"], (int, float)) or brief["ops_per_sec"] <= 0:
        fail(f"{source}: ops_per_sec must be a positive number, got {brief['ops_per_sec']!r}")

    envs = brief["environments"]
    if not isinstance(envs, list) or len(envs) == 0:
        fail(f"{source}: environments must be a non-empty list")
    for i, env in enumerate(envs):
        for field in ("name", "ha", "scale", "ops_scale"):
            if field not in env:
                fail(f"{source}: environments[{i}] missing field '{field}'")
        if not isinstance(env["ha"], bool):
            fail(f"{source}: environments[{i}].ha must be true or false")
        nodes = env.get("nodes", 5 if env["ha"] else 3)
        if not isinstance(nodes, int) or nodes < QUORUM_MIN_NODES:
            fail(f"{source}: environments[{i}] '{env['name']}' nodes={nodes} below "
                 f"Redis Enterprise quorum minimum of {QUORUM_MIN_NODES}")


# ---------------------------------------------------------------------------
# Math (Phases 3-6 of SKILL.md)
# ---------------------------------------------------------------------------

def smt_multiplier(arch, ht):
    """Phase 6 Step 3: x86 + HT-on shares execution units → 2×; everything else → 1×."""
    return 2 if (arch == "x86" and ht == "on") else 1


def size_environment(env, brief):
    """Compute one environment's full sizing. Returns a flat dict of all numbers."""
    sku = SHARD_SKUS[brief["shard_sku"]]
    name = env["name"]
    ha = env["ha"]
    scale = env["scale"]
    ops_scale = env["ops_scale"]
    nodes = env.get("nodes", 5 if ha else 3)

    # Phase 3 — scale dataset and throughput per env.
    env_dataset = brief["working_set_gb"] * scale
    env_ops = brief["ops_per_sec"] * ops_scale
    size_with_ha = env_dataset * 2 if ha else env_dataset

    # Phase 4 — shards (memory and throughput drivers, take MAX).
    # Compute master shards from non-HA dataset, then derive replica + total.
    # This avoids the "size_with_HA double-counts" footgun in SKILL.md Phase 4 prose.
    rep = 2 if ha else 1
    mem_master = math.ceil(env_dataset / sku["memory_gb"])
    thru_master = math.ceil(env_ops / sku["ops"])
    mem_total = mem_master * rep
    thru_total = thru_master * rep
    total_shards = max(mem_total, thru_total)
    master = total_shards // rep
    replica = total_shards - master

    # Phase 5 — vCPU per cluster (Leroy formula, pre-SMT).
    vcpu_ops = total_shards * sku["cpu_factor"]
    vcpu_ops_overhead = vcpu_ops * CPU_OVERHEAD
    vcpu_proxy_raw = (total_shards * sku["ops"]) / PROXY_OPS_PER_THREAD
    vcpu_proxy = max(vcpu_proxy_raw, PROXY_VCPU_MIN)
    leroy_vcpu = vcpu_ops_overhead + vcpu_proxy

    # Phase 6 Step 1-2 — node count and node RAM.
    failover_nodes = nodes - 1
    if failover_nodes < 1:
        fail(f"{name}: nodes={nodes} too low — need at least {QUORUM_MIN_NODES} for failover headroom")
    ram_per_node_required = size_with_ha / failover_nodes

    chosen_ram = None
    for tier in NODE_RAM_LADDER:
        if tier * RAM_HEADROOM >= ram_per_node_required:
            chosen_ram = tier
            break
    if chosen_ram is None:
        fail(f"{name}: required RAM per node ({ram_per_node_required:.1f} GB) exceeds "
             f"largest ladder tier ({NODE_RAM_LADDER[-1]} GB at {int(RAM_HEADROOM*100)}%). "
             f"Increase 'nodes' in the brief.")

    # Phase 6 Step 3 — vCPU per node (apply SMT multiplier).
    smt = smt_multiplier(brief["platform"]["arch"], brief["platform"]["ht"])
    base_vcpu = math.ceil(leroy_vcpu / nodes)
    provisioned_vcpu_per_node = max(base_vcpu * smt + OS_OVERHEAD_VCPU, MIN_VCPU_PER_NODE)
    total_provisioned_vcpu = provisioned_vcpu_per_node * nodes

    # Phase 6 Step 4 — disk per node.
    disk_mult = PERSISTENCE_DISK_MULT[brief["persistence"]]
    persistent_disk = chosen_ram * disk_mult
    disk_per_node = persistent_disk + OS_DISK_OVERHEAD_GB
    disk_type = PERSISTENCE_DISK_TYPE[brief["persistence"]]

    return {
        "name": name,
        "ha": ha,
        "scale": scale,
        "ops_scale": ops_scale,
        "env_dataset_gb": env_dataset,
        "env_ops_per_sec": env_ops,
        "size_with_HA_gb": size_with_ha,
        "shard_sku": brief["shard_sku"],
        "shard_size_gb": sku["memory_gb"],
        "shard_ops": sku["ops"],
        "cpu_factor": sku["cpu_factor"],
        "mem_master_shards": mem_master,
        "mem_total_shards": mem_total,
        "thru_master_shards": thru_master,
        "thru_total_shards": thru_total,
        "total_shards": total_shards,
        "master_shards": master,
        "replica_shards": replica,
        "vcpu_ops": vcpu_ops,
        "vcpu_ops_overhead": vcpu_ops_overhead,
        "vcpu_proxy": vcpu_proxy,
        "leroy_vcpu": leroy_vcpu,
        "smt_multiplier": smt,
        "base_vcpu_per_node": base_vcpu,
        "provisioned_vcpu_per_node": provisioned_vcpu_per_node,
        "total_provisioned_vcpu": total_provisioned_vcpu,
        "nodes": nodes,
        "node_ram_gb": chosen_ram,
        "ram_per_node_required_gb": ram_per_node_required,
        "persistent_disk_gb": persistent_disk,
        "disk_per_node_gb": disk_per_node,
        "disk_type": disk_type,
    }


def license_tier(env_name, env):
    """Map env to prod/nonprod license tier. Override via env.license_tier."""
    explicit = env.get("license_tier")
    if explicit in ("prod", "nonprod"):
        return explicit
    upper = env_name.upper()
    if upper in PROD_TIER_NAMES:
        return "prod"
    if upper in NONPROD_TIER_NAMES:
        return "nonprod"
    return "prod" if env["ha"] else "nonprod"


# ---------------------------------------------------------------------------
# Output rendering — Phase 7 (per-env), Phase 8 (table), Phase 9 (deal summary)
# ---------------------------------------------------------------------------

def _fmt_num(x):
    """Render an int as int, a clean float as int, otherwise as a short float."""
    if isinstance(x, float) and x.is_integer():
        return str(int(x))
    return f"{x:g}"


def render_env_block(s):
    ha_str = "HA on" if s["ha"] else "no HA"
    rep = 2 if s["ha"] else 1
    out = []
    out.append(f"### {s['name']} ({ha_str}, {_fmt_num(s['env_dataset_gb'])} GB dataset)\n")
    out.append(f"**Dataset:** {_fmt_num(s['env_dataset_gb'])} GB")
    if s["ha"]:
        out.append(f"**Size with HA (per cluster):** "
                   f"2 × {_fmt_num(s['env_dataset_gb'])} GB = "
                   f"{_fmt_num(s['size_with_HA_gb'])} GB")
    else:
        out.append(f"**Size (no HA):** {_fmt_num(s['size_with_HA_gb'])} GB")
    out.append(f"**Shards Required (Memory):** "
               f"ceil({_fmt_num(s['env_dataset_gb'])} / {s['shard_size_gb']}) × {rep} "
               f"= **{s['mem_total_shards']} Shards**")
    out.append(f"**Shards Required (Throughput):** "
               f"ceil({_fmt_num(s['env_ops_per_sec'])} / {s['shard_ops']:,}) × {rep} "
               f"= **{s['thru_total_shards']} Shards**")
    driver = "memory" if s["mem_total_shards"] >= s["thru_total_shards"] else "throughput"
    out.append(f"**Total Shards (per cluster):** **{s['total_shards']} Shards "
               f"({s['master_shards']} Master + {s['replica_shards']} Replica)** — {driver}-driven\n")

    out.append("**vCPU per cluster (Leroy formula, pre-SMT):**")
    out.append(f"- vCPU (Ops) = {s['total_shards']} × {s['cpu_factor']} = "
               f"{_fmt_num(s['vcpu_ops'])}")
    out.append(f"- vCPU (Ops) with overhead × 1.25 = {_fmt_num(s['vcpu_ops_overhead'])}")
    out.append(f"- vCPU (Proxy) = max(({s['total_shards']} × {s['shard_ops']:,}) / 50,000, 2) "
               f"= {_fmt_num(s['vcpu_proxy'])}")
    out.append(f"- **Total vCPU per cluster: {_fmt_num(s['leroy_vcpu'])}**\n")

    out.append("**Node sizing:**")
    out.append(f"- Nodes: **{s['nodes']}** "
               f"(reserves 1 for failover; required RAM/node = "
               f"{_fmt_num(s['size_with_HA_gb'])} / {s['nodes'] - 1} = "
               f"{s['ram_per_node_required_gb']:.1f} GB)")
    out.append(f"- RAM per node: **{s['node_ram_gb']} GB** "
               f"(usable at 65%: {s['node_ram_gb'] * 0.65:.1f} GB ≥ "
               f"{s['ram_per_node_required_gb']:.1f} required)")
    out.append(f"- vCPU per node: ceil({_fmt_num(s['leroy_vcpu'])}/{s['nodes']}) × "
               f"{s['smt_multiplier']} (SMT) + 2 (OS) "
               f"= **{s['provisioned_vcpu_per_node']} vCPU/node** "
               f"({s['total_provisioned_vcpu']} total provisioned)")
    out.append(f"- Disk per node: {s['node_ram_gb']} GB × "
               f"{PERSISTENCE_DISK_MULT_LABEL(s)}× + 30 GB OS "
               f"= **{s['disk_per_node_gb']} GB {s['disk_type']}**")
    return "\n".join(out)


def PERSISTENCE_DISK_MULT_LABEL(s):
    """Format the disk multiplier with a comment on which rule applied."""
    mult = (s["disk_per_node_gb"] - OS_DISK_OVERHEAD_GB) // s["node_ram_gb"]
    return f"{mult}"


def render_summary_table(env_sizes, shard_sku):
    out = []
    out.append(f"## Summary table — Sizing based off: {shard_sku} License\n")
    out.append("| Env | HA | Master | Replica | Total Shards | Leroy vCPU | "
               "vCPU/node | Nodes | RAM/node | Disk/node |")
    out.append("|-----|----|--------|---------|-------------|----------|-----------|"
               "-------|----------|-----------|")
    for s in env_sizes:
        ha = "Yes" if s["ha"] else "No"
        out.append(
            f"| {s['name']} | {ha} | {s['master_shards']} | {s['replica_shards']} | "
            f"{s['total_shards']} | {_fmt_num(s['leroy_vcpu'])} | "
            f"{s['provisioned_vcpu_per_node']} | {s['nodes']} | "
            f"{s['node_ram_gb']} GB | {s['disk_per_node_gb']} GB |"
        )
    return "\n".join(out)


def render_deal_summary(env_sizes, brief):
    out = []
    out.append("## Deal sizing summary\n")
    out.append("**Total shards across environments:**")
    grand = 0
    for s in env_sizes:
        out.append(f"- {s['name']}: {s['total_shards']}")
        grand += s["total_shards"]
    out.append(f"- **Grand total: {grand}**\n")

    prod_shards = 0
    nonprod_shards = 0
    for s, env in zip(env_sizes, brief["environments"]):
        tier = license_tier(s["name"], env)
        if tier == "prod":
            prod_shards += s["total_shards"]
        else:
            nonprod_shards += s["total_shards"]

    sku_name = brief["shard_sku"]
    sku_meta = SHARD_SKUS[sku_name]
    sku_pretty = f"{sku_meta['memory_gb']} GB / {sku_meta['ops']:,} ops/sec"
    tier_label = brief["tier"].title()
    out.append("**License unit breakdown by SKU:**")
    out.append(f"- Production - {tier_label} - {sku_pretty}: **{prod_shards} shards**")
    out.append(f"- Non-Production - {tier_label} - {sku_pretty}: **{nonprod_shards} shards**\n")

    total_leroy = sum(s["leroy_vcpu"] for s in env_sizes)
    total_prov = sum(s["total_provisioned_vcpu"] for s in env_sizes)
    total_ram = sum(s["node_ram_gb"] * s["nodes"] for s in env_sizes)
    total_disk = sum(s["disk_per_node_gb"] * s["nodes"] for s in env_sizes)
    total_nodes = sum(s["nodes"] for s in env_sizes)
    smt = smt_multiplier(brief["platform"]["arch"], brief["platform"]["ht"])

    out.append("**Compute footprint:**")
    out.append(f"- Total vCPU (Leroy formula, pre-SMT): **{_fmt_num(total_leroy)}**")
    out.append(f"- Total vCPU to provision (post-SMT × {smt}): **{total_prov}**")
    out.append(f"- Total RAM: **{total_ram} GB**")
    out.append(f"- Total persistent disk: **{total_disk} GB** ({env_sizes[0]['disk_type']})")
    out.append(f"- Total nodes: **{total_nodes}** (across {len(env_sizes)} clusters)")
    out.append(f"- Platform: {brief['deployment']}, "
               f"{brief['platform']['arch']}-HT-{brief['platform']['ht']}, {brief['os']}\n")

    out.append("**Deal scope flags (v1 — restricted from full SKILL.md):**")
    out.append("- ✗ Active-Active (out of scope; use Claude when AA is in scope)")
    out.append("- ✗ Redis Query Engine / RediSearch (out of scope)")
    out.append("- ✗ RDI / Redis Data Integration (out of scope)")
    out.append("- ✗ Flex / Auto-Tiering RBU sizing (out of scope)")
    out.append("- ✗ Pricing tables (Phase 13 — out of scope)")
    out.append(f"- Persistence: {brief['persistence']} on all environments")
    out.append("- Enterprise Support: mandatory (always included)")
    return "\n".join(out)


def render_full_report(brief, env_sizes):
    out = []
    out.append(f"# Redis Enterprise Sizing — {brief['client']}\n")
    out.append("## Assumptions\n")
    out.append(f"- **Working set:** {_fmt_num(brief['working_set_gb'])} GB")
    out.append(f"- **Throughput target (PROD):** {brief['ops_per_sec']:,} ops/sec")
    out.append(f"- **Deployment:** {brief['deployment']}, {brief['os']}")
    smt = smt_multiplier(brief["platform"]["arch"], brief["platform"]["ht"])
    out.append(f"- **Platform:** {brief['platform']['arch']} with HT {brief['platform']['ht']} "
               f"→ SMT multiplier {smt}×")
    out.append(f"- **Tier:** {brief['tier']}")
    out.append(f"- **Persistence:** {brief['persistence']} → "
               f"{PERSISTENCE_DISK_TYPE[brief['persistence']]}")
    out.append(f"- **Shard SKU:** {brief['shard_sku']}")
    out.append(f"- **Generated by:** redis_sizing.py v{__version__} "
               f"(matches SKILL.md v{SKILL_MD_VERSION})")
    out.append("\n---\n")
    for s in env_sizes:
        out.append(render_env_block(s))
        out.append("\n---\n")
    out.append(render_summary_table(env_sizes, brief["shard_sku"]))
    out.append("\n")
    out.append(render_deal_summary(env_sizes, brief))
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Public API + CLI entrypoint
# ---------------------------------------------------------------------------

def size_brief(brief):
    """Pure function: dict in, structured sizing out. Used by tests and CLI."""
    validate_brief(brief, "<brief>")
    env_sizes = [size_environment(env, brief) for env in brief["environments"]]
    return {"brief": brief, "environments": env_sizes}


def main(argv):
    if len(argv) < 2 or argv[1] in ("-h", "--help"):
        print(f"redis_sizing.py v{__version__} — offline Redis Enterprise sizing CLI")
        print(f"Mirrors methodology in SKILL.md v{SKILL_MD_VERSION}")
        print()
        print("Usage:")
        print("  python3 redis_sizing.py <brief.json>")
        print()
        print("Example:")
        print("  python3 redis_sizing.py briefs/manila-200gb-50k.json")
        return 0 if (len(argv) >= 2 and argv[1] in ("-h", "--help")) else 1

    path = Path(argv[1])
    if not path.exists():
        fail(f"brief file not found: {path}")
    try:
        brief = json.loads(path.read_text())
    except json.JSONDecodeError as e:
        fail(f"{path}: invalid JSON — {e.msg} at line {e.lineno} col {e.colno}")

    validate_brief(brief, str(path))
    env_sizes = [size_environment(env, brief) for env in brief["environments"]]
    print(render_full_report(brief, env_sizes))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
