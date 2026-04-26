#!/usr/bin/env python3
"""
redis_sizing.py — Offline Redis Enterprise sizing CLI.

Mirrors the methodology in ~/.claude/skills/redis-sizing/SKILL.md (canonical).
Audience: 1 (Leroy). For when Claude is unreachable mid-customer-call.

v2.0.0 adds: Active-Active (Phase 3 AA), Flex / Auto-Tiering (Phase 6.7),
             Query Engine / RediSearch (Phase 10).
v1.0.0 covered: standard shards, HA, persistence, node sizing.

Run:  python3 redis_sizing.py briefs/manila-200gb-50k.json
Test: pytest test_redis_sizing.py -v
"""

import json
import math
import sys
from pathlib import Path

__version__ = "2.0.2"
SKILL_MD_VERSION = "3.5.0"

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

# --- Active-Active (Phase 3) ---
AA_CRDT_OVERHEAD = 2          # Per Redis docs: up to 2× per instance for CRDT metadata + replication backlog
AA_HA_OVERHEAD = 2            # HA replication, mandatory for AA (replicas needed for AA sync)
DEFAULT_AA_CLUSTERS = 2
AA_MIN_NODES = 5              # 3-node AA must NOT use quorum nodes — enforce 5+
AA_ALLOWED_PERSISTENCE = {"aof-1s", "none"}  # RDB and hybrid blocked; "none" allowed for cache-AA edge case

# --- Flex / Auto-Tiering (Phase 6.7) ---
FLEX_RBU_GB = 50              # Each Flex RBU = 50 GB capacity
FLEX_RBU_OPS = 5_000          # Each Flex RBU = 5K ops/sec
FLEX_DEFAULT_RAM_RATIO = 0.10 # 10% RAM, 90% Flash (cost-optimized default)
FLEX_FLASH_HEADROOM = 1.2     # 20% headroom for compaction / write amplification
FLEX_DUAL_PERSISTENCE_MULT = 2  # Flex DBs persist primary AND replica shards (dual)

# --- Query Engine / RediSearch (Phase 10) ---
# QPF tier table — vCPU per shard for search (pre-SMT, Leroy formula).
QPF_TIERS = {
    1:  1,   # Standard
    2:  3,
    4:  6,
    6:  9,
    8:  12,
    10: 15,
    12: 18,
    14: 21,
    16: 24,
}

# Vector field bytes per value by type.
VECTOR_TYPE_BYTES = {
    "FP32":     4,
    "FP64":     8,
    "INT8":     1,
    "BFloat16": 2,
}

VECTOR_ALGORITHMS = ["FLAT", "HNSW", "SVS-VAMANA"]
HNSW_DEFAULT_M = 16

# Index memory rule-of-thumb constants from SKILL.md Phase 10.2.
TEXT_BYTES_PER_TERM = 7
TEXT_TERM_USABILITY = 0.4
TEXT_DOC_FRAGMENTATION = 1.3
TEXT_MISC_OVERHEAD = 1.6
TEXT_EXACT_PHRASE_MULT = 1.30
NUMERIC_BYTES_PER_DOC = 16
NUMERIC_SORTABLE_BYTES = 8
TAG_BYTES_PER_UNIQUE = 32
TAG_BYTES_PER_DOC_REF = 16
GEO_BYTES_PER_DOC = 24

REDIS_INTERNAL_RESERVE = 0.20  # 20% of node vCPU reserved for Redis internals (used to cap search vCPU)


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
        validate_aa(env, brief, f"{source} env[{i}] '{env['name']}'")
        validate_flex(env, f"{source} env[{i}] '{env['name']}'")
        validate_query_engine(env, f"{source} env[{i}] '{env['name']}'")


def validate_aa(env, brief, prefix):
    aa = env.get("active_active") or {}
    if not aa.get("enabled"):
        return
    # AA constraint: AOF only (RDB blocked); also tolerate "none" for cache-AA.
    if brief["persistence"] not in AA_ALLOWED_PERSISTENCE:
        fail(f"{prefix}: Active-Active requires AOF or no persistence; "
             f"got '{brief['persistence']}'. RDB and hybrid blocked on AA databases.")
    # AA constraint: HA mandatory.
    if not env.get("ha"):
        fail(f"{prefix}: Active-Active requires ha=true (HA mandatory — "
             f"AA sync uses replica shards). Set ha=true on the env.")
    pct = aa.get("percentage_of_dataset", 1.0)
    if not (0 < pct <= 1.0):
        fail(f"{prefix}: active_active.percentage_of_dataset must be in (0, 1], got {pct}")
    n = aa.get("num_clusters", DEFAULT_AA_CLUSTERS)
    if not isinstance(n, int) or n < 2:
        fail(f"{prefix}: active_active.num_clusters must be integer ≥ 2, got {n}")
    nodes = env.get("nodes", 5 if env["ha"] else 3)
    if nodes < AA_MIN_NODES:
        fail(f"{prefix}: AA requires nodes ≥ {AA_MIN_NODES}; 3-node AA clusters must NOT "
             f"use quorum nodes (no replica shards available on quorum-only nodes for AA sync). "
             f"Got nodes={nodes}.")


def validate_flex(env, prefix):
    flex = env.get("flex") or {}
    if not flex.get("enabled"):
        return
    ratio = flex.get("ram_ratio", FLEX_DEFAULT_RAM_RATIO)
    if not (0.10 <= ratio <= 0.50):
        fail(f"{prefix}: flex.ram_ratio must be 0.10-0.50, got {ratio}")
    subset = flex.get("dataset_subset_gb")
    if subset is not None and (not isinstance(subset, (int, float)) or subset <= 0):
        fail(f"{prefix}: flex.dataset_subset_gb must be positive number or null, got {subset!r}")


def validate_query_engine(env, prefix):
    qe = env.get("query_engine") or {}
    if not qe.get("enabled"):
        return
    qpf = qe.get("qpf_tier", 1)
    if qpf not in QPF_TIERS:
        fail(f"{prefix}: query_engine.qpf_tier must be one of {sorted(QPF_TIERS)}, got {qpf}")
    if not isinstance(qe.get("num_docs"), (int, float)) or qe["num_docs"] <= 0:
        fail(f"{prefix}: query_engine.num_docs must be a positive number, got {qe.get('num_docs')!r}")
    schema = qe.get("schema", {})
    if not isinstance(schema, dict):
        fail(f"{prefix}: query_engine.schema must be an object")
    for vec in schema.get("vector", []):
        if vec.get("type") not in VECTOR_TYPE_BYTES:
            fail(f"{prefix}: vector.type must be one of {sorted(VECTOR_TYPE_BYTES)}, got {vec.get('type')!r}")
        if vec.get("algorithm") not in VECTOR_ALGORITHMS:
            fail(f"{prefix}: vector.algorithm must be one of {VECTOR_ALGORITHMS}, got {vec.get('algorithm')!r}")
        if not isinstance(vec.get("dimension"), int) or vec["dimension"] <= 0:
            fail(f"{prefix}: vector.dimension must be a positive integer, got {vec.get('dimension')!r}")


# ---------------------------------------------------------------------------
# Math: SMT, AA, Flex, Query Engine
# ---------------------------------------------------------------------------

def smt_multiplier(arch, ht):
    """Phase 6 Step 3: x86 + HT-on shares execution units → 2×; everything else → 1×."""
    return 2 if (arch == "x86" and ht == "on") else 1


def shard_distribution(total_shards, nodes):
    """
    Even shard placement across nodes (Redis Enterprise auto-balances).
    Returns {min_per_node, max_per_node, nodes_at_max, nodes_at_min, summary_str}.
    For HA, master/replica are placed on different nodes — RE enforces this constraint;
    the per-node count returned here is masters + replicas combined.
    """
    if nodes == 0:
        return {"min_per_node": 0, "max_per_node": 0, "nodes_at_max": 0,
                "nodes_at_min": 0, "summary": "no nodes"}
    max_per = math.ceil(total_shards / nodes)
    min_per = math.floor(total_shards / nodes)
    if max_per == min_per:
        return {"min_per_node": min_per, "max_per_node": max_per,
                "nodes_at_max": nodes, "nodes_at_min": 0,
                "summary": f"{nodes} nodes × {max_per} shards"}
    nodes_at_max = total_shards - (min_per * nodes)
    nodes_at_min = nodes - nodes_at_max
    parts = []
    if nodes_at_max:
        parts.append(f"{nodes_at_max} node{'s' if nodes_at_max != 1 else ''} × {max_per} shard{'s' if max_per != 1 else ''}")
    if nodes_at_min:
        parts.append(f"{nodes_at_min} node{'s' if nodes_at_min != 1 else ''} × {min_per} shard{'s' if min_per != 1 else ''}")
    return {
        "min_per_node": min_per,
        "max_per_node": max_per,
        "nodes_at_max": nodes_at_max,
        "nodes_at_min": nodes_at_min,
        "summary": " + ".join(parts),
    }


def compute_qe_index_memory_gb(qe, ha):
    """Phase 10.2 — estimate Query Engine index memory (returns GB, replication-included)."""
    if not qe or not qe.get("enabled"):
        return 0.0
    schema = qe.get("schema", {})
    n = qe["num_docs"]
    total_bytes = 0.0

    # TEXT — full-text inverted index.
    for f in schema.get("text", []):
        cnt = f.get("count", 1)
        avg_terms = f.get("avg_terms_per_doc", 100)
        b = (n * avg_terms * TEXT_BYTES_PER_TERM
             * TEXT_TERM_USABILITY * TEXT_DOC_FRAGMENTATION * TEXT_MISC_OVERHEAD)
        if f.get("exact_phrase"):
            b *= TEXT_EXACT_PHRASE_MULT
        if f.get("sortable"):
            b += n * f.get("avg_field_bytes", 50)
        total_bytes += b * cnt

    # NUMERIC — B-tree.
    for f in schema.get("numeric", []):
        cnt = f.get("count", 1)
        b = n * NUMERIC_BYTES_PER_DOC
        if f.get("sortable"):
            b += n * NUMERIC_SORTABLE_BYTES
        total_bytes += b * cnt

    # TAG — value-set + per-doc references.
    for f in schema.get("tag", []):
        cnt = f.get("count", 1)
        n_unique = f.get("num_unique_values", 100)
        avg_per_doc = f.get("avg_per_doc", 1)
        b = n_unique * TAG_BYTES_PER_UNIQUE + n * avg_per_doc * TAG_BYTES_PER_DOC_REF
        if f.get("sortable"):
            b += n * f.get("avg_tag_bytes", 20)
        total_bytes += b * cnt

    # GEO — geohash + pointer.
    for f in schema.get("geo", []):
        cnt = f.get("count", 1)
        total_bytes += n * GEO_BYTES_PER_DOC * cnt

    # VECTOR — FLAT / HNSW / SVS-VAMANA.
    for f in schema.get("vector", []):
        cnt = f.get("count", 1)
        dim = f["dimension"]
        bpv = VECTOR_TYPE_BYTES[f["type"]]
        algo = f["algorithm"]
        if algo == "FLAT":
            b = n * dim * bpv
        elif algo == "HNSW":
            M = f.get("M", HNSW_DEFAULT_M)
            b = n * (dim * bpv + M * 2 * 8)  # graph edges, both layers
        elif algo == "SVS-VAMANA":
            # Conservative ~70% of HNSW (compression varies by config).
            M = f.get("M", HNSW_DEFAULT_M)
            b = n * (dim * bpv + M * 2 * 8) * 0.7
        else:
            fail(f"vector.algorithm '{algo}' not supported (validation should have caught this)")
        total_bytes += b * cnt

    gb = total_bytes / (1024 ** 3)
    # Replication factor — index is replicated alongside data.
    return gb * (2 if ha else 1)


def compute_qe_search_vcpu_per_cluster(qe, total_shards):
    """Phase 10.3 — search vCPU = QPF table × shards (pre-SMT)."""
    if not qe or not qe.get("enabled"):
        return 0
    qpf = qe.get("qpf_tier", 1)
    return QPF_TIERS[qpf] * total_shards


def compute_aa_per_cluster_gb(env, brief, effective_data_gb):
    """
    Phase 3 AA — per-cluster memory.
    aa_portion × 2 (CRDT) × 2 (HA) + ha_only_portion × 2 (HA)
    Returns dict with per-cluster + deployed totals.
    """
    aa = env.get("active_active") or {}
    if not aa.get("enabled"):
        return None
    pct = aa.get("percentage_of_dataset", 1.0)
    n_clusters = aa.get("num_clusters", DEFAULT_AA_CLUSTERS)
    aa_dataset = effective_data_gb * pct
    ha_only_dataset = effective_data_gb - aa_dataset
    aa_per_cluster = aa_dataset * AA_CRDT_OVERHEAD * AA_HA_OVERHEAD  # × 4
    ha_only_per_cluster = ha_only_dataset * AA_HA_OVERHEAD            # × 2
    total_per_cluster = aa_per_cluster + ha_only_per_cluster
    total_deployed = total_per_cluster * n_clusters
    return {
        "enabled": True,
        "percentage_of_dataset": pct,
        "num_clusters": n_clusters,
        "symmetric": aa.get("symmetric", True),
        "aa_dataset_gb": aa_dataset,
        "ha_only_dataset_gb": ha_only_dataset,
        "aa_per_cluster_gb": aa_per_cluster,
        "ha_only_per_cluster_gb": ha_only_per_cluster,
        "total_per_cluster_gb": total_per_cluster,
        "total_deployed_gb": total_deployed,
    }


def compute_flex(env, brief, effective_data_gb):
    """Phase 6.7 — Flex / Auto-Tiering RBU sizing."""
    flex = env.get("flex") or {}
    if not flex.get("enabled"):
        return None
    env_ops = brief["ops_per_sec"] * env["ops_scale"]
    flex_dataset = flex.get("dataset_subset_gb") or effective_data_gb
    ram_ratio = flex.get("ram_ratio", FLEX_DEFAULT_RAM_RATIO)
    rep = 2 if env["ha"] else 1

    rbus_volume = math.ceil((flex_dataset * rep) / FLEX_RBU_GB)
    rbus_traffic = math.ceil((env_ops * rep) / FLEX_RBU_OPS)
    total_rbus = max(rbus_volume, rbus_traffic)

    ram_required = flex_dataset * ram_ratio * rep
    flash_required = flex_dataset * (1 - ram_ratio) * FLEX_FLASH_HEADROOM * rep

    return {
        "enabled": True,
        "flex_dataset_gb": flex_dataset,
        "ram_ratio": ram_ratio,
        "rbus_by_volume": rbus_volume,
        "rbus_by_traffic": rbus_traffic,
        "total_rbus": total_rbus,
        "ram_required_gb": ram_required,
        "flash_required_gb": flash_required,
    }


# ---------------------------------------------------------------------------
# Main orchestrator: size_environment
# ---------------------------------------------------------------------------

def size_environment(env, brief):
    """Compute one environment's full sizing across all enabled features."""
    sku = SHARD_SKUS[brief["shard_sku"]]
    name = env["name"]
    ha = env["ha"]
    scale = env["scale"]
    ops_scale = env["ops_scale"]
    nodes = env.get("nodes", 5 if ha else 3)

    # AA forces HA on (validation already enforced).
    aa_cfg = env.get("active_active") or {}
    if aa_cfg.get("enabled"):
        ha = True

    # Phase 3 — base dataset and throughput.
    env_dataset = brief["working_set_gb"] * scale
    env_ops = brief["ops_per_sec"] * ops_scale

    # Phase 10 — Query Engine: add index memory to dataset BEFORE shard math.
    qe = env.get("query_engine") or {}
    index_memory_gb = compute_qe_index_memory_gb(qe, ha) if qe.get("enabled") else 0.0
    effective_data_gb = env_dataset + index_memory_gb

    # Phase 6.7 — Flex (replaces shard sizing if enabled).
    flex_data = compute_flex(env, brief, effective_data_gb)

    # Phase 3 AA — wraps per-cluster sizing.
    aa_data = compute_aa_per_cluster_gb(env, brief, effective_data_gb)
    n_clusters = aa_data["num_clusters"] if aa_data else 1

    # Phase 4 — Shard count (memory + throughput drivers).
    rep = 2 if ha else 1
    if flex_data:
        # Flex sizing is RBU-driven; we don't compute memory shards in the same way.
        # Treat each RBU as one master+replica pair for node-sizing accounting.
        total_shards = flex_data["total_rbus"]
        master = total_shards // rep if rep > 1 else total_shards
        replica = total_shards - master
        mem_total_shards = total_shards
        thru_total_shards = total_shards
        size_per_cluster_gb = flex_data["ram_required_gb"]  # only RAM portion needs RAM-based nodes
    elif aa_data:
        # AA per-cluster: shards sized by per-cluster effective memory.
        # Memory math: per-cluster memory (after AA + HA overhead) drives shard count.
        per_cluster_mem = aa_data["total_per_cluster_gb"]
        mem_total_shards = math.ceil(per_cluster_mem / sku["memory_gb"])
        # Round to even for clean master/replica split (HA always on for AA).
        if mem_total_shards % 2 == 1:
            mem_total_shards += 1
        thru_master = math.ceil(env_ops / sku["ops"])
        thru_total_shards = thru_master * 2  # HA always on for AA
        total_shards = max(mem_total_shards, thru_total_shards)
        master = total_shards // 2
        replica = total_shards // 2
        size_per_cluster_gb = per_cluster_mem
    else:
        # Standard path: Query Engine may have inflated effective_data_gb.
        size_per_cluster_gb = effective_data_gb * rep
        mem_master = math.ceil(effective_data_gb / sku["memory_gb"])
        thru_master = math.ceil(env_ops / sku["ops"])
        mem_total_shards = mem_master * rep
        thru_total_shards = thru_master * rep
        total_shards = max(mem_total_shards, thru_total_shards)
        master = total_shards // rep
        replica = total_shards - master

    # Phase 5 — vCPU per cluster (Leroy formula, pre-SMT).
    vcpu_ops = total_shards * sku["cpu_factor"]
    vcpu_ops_overhead = vcpu_ops * CPU_OVERHEAD
    vcpu_proxy_raw = (total_shards * sku["ops"]) / PROXY_OPS_PER_THREAD
    vcpu_proxy = max(vcpu_proxy_raw, PROXY_VCPU_MIN)
    base_leroy_vcpu = vcpu_ops_overhead + vcpu_proxy

    # Phase 10.6 — Query Engine adds search vCPU per shard.
    search_vcpu = compute_qe_search_vcpu_per_cluster(qe, total_shards)
    leroy_vcpu = base_leroy_vcpu + search_vcpu

    # Phase 6 Step 1-2 — node count + node RAM.
    failover_nodes = nodes - 1
    if failover_nodes < 1:
        fail(f"{name}: nodes={nodes} too low — need at least {QUORUM_MIN_NODES} for failover headroom")
    ram_per_node_required = size_per_cluster_gb / failover_nodes

    chosen_ram = None
    for tier in NODE_RAM_LADDER:
        if tier * RAM_HEADROOM >= ram_per_node_required:
            chosen_ram = tier
            break
    if chosen_ram is None:
        fail(f"{name}: required RAM per node ({ram_per_node_required:.1f} GB) exceeds "
             f"largest ladder tier ({NODE_RAM_LADDER[-1]} GB at {int(RAM_HEADROOM*100)}%). "
             f"Increase 'nodes' in the brief.")

    # Phase 6 Step 3 — vCPU per node (apply SMT).
    smt = smt_multiplier(brief["platform"]["arch"], brief["platform"]["ht"])
    base_vcpu = math.ceil(leroy_vcpu / nodes)
    provisioned_vcpu_per_node = max(base_vcpu * smt + OS_OVERHEAD_VCPU, MIN_VCPU_PER_NODE)
    total_provisioned_vcpu = provisioned_vcpu_per_node * nodes

    # Phase 6 Step 4 — disk per node.
    disk_mult = PERSISTENCE_DISK_MULT[brief["persistence"]]
    if flex_data:
        # Flex: persistent disk × dual_persistence + flash for cold tier.
        persistent_disk = chosen_ram * disk_mult * FLEX_DUAL_PERSISTENCE_MULT
        flash_per_node = math.ceil(flex_data["flash_required_gb"] / nodes)
        disk_per_node = persistent_disk + flash_per_node + OS_DISK_OVERHEAD_GB
        disk_type = "Local NVMe SSD (mandatory for Flex)"
    else:
        persistent_disk = chosen_ram * disk_mult
        flash_per_node = 0
        disk_per_node = persistent_disk + OS_DISK_OVERHEAD_GB
        disk_type = PERSISTENCE_DISK_TYPE[brief["persistence"]]

    # Deployed totals (× num_clusters for AA).
    deployed_shards = total_shards * n_clusters
    deployed_vcpu = leroy_vcpu * n_clusters
    deployed_provisioned_vcpu = total_provisioned_vcpu * n_clusters
    deployed_nodes = nodes * n_clusters

    # Shard-per-node distribution (RE auto-balances master/replica across nodes).
    shard_dist = shard_distribution(total_shards, nodes)

    return {
        "name": name,
        "ha": ha,
        "scale": scale,
        "ops_scale": ops_scale,
        "env_dataset_gb": env_dataset,
        "env_ops_per_sec": env_ops,
        "index_memory_gb": index_memory_gb,
        "effective_data_gb": effective_data_gb,
        "size_per_cluster_gb": size_per_cluster_gb,
        "shard_sku": brief["shard_sku"],
        "shard_size_gb": sku["memory_gb"],
        "shard_ops": sku["ops"],
        "cpu_factor": sku["cpu_factor"],
        "mem_total_shards": mem_total_shards,
        "thru_total_shards": thru_total_shards,
        "total_shards": total_shards,
        "master_shards": master,
        "replica_shards": replica,
        "vcpu_ops": vcpu_ops,
        "vcpu_ops_overhead": vcpu_ops_overhead,
        "vcpu_proxy": vcpu_proxy,
        "base_leroy_vcpu": base_leroy_vcpu,
        "search_vcpu": search_vcpu,
        "leroy_vcpu": leroy_vcpu,
        "smt_multiplier": smt,
        "base_vcpu_per_node": base_vcpu,
        "provisioned_vcpu_per_node": provisioned_vcpu_per_node,
        "total_provisioned_vcpu": total_provisioned_vcpu,
        "nodes": nodes,
        "node_ram_gb": chosen_ram,
        "ram_per_node_required_gb": ram_per_node_required,
        "persistent_disk_gb": persistent_disk,
        "flash_per_node_gb": flash_per_node,
        "disk_per_node_gb": disk_per_node,
        "disk_type": disk_type,
        # AA / Flex / QE attachments
        "aa": aa_data,
        "flex": flex_data,
        "query_engine": {
            "enabled": True,
            "qpf_tier": qe.get("qpf_tier", 1),
            "qpf_vcpu_per_shard": QPF_TIERS[qe.get("qpf_tier", 1)],
            "num_docs": qe.get("num_docs"),
            "schema": qe.get("schema", {}),
            "index_memory_gb": index_memory_gb,
            "search_vcpu_per_cluster": search_vcpu,
        } if qe.get("enabled") else None,
        # Deployed totals (matter for AA).
        "n_clusters": n_clusters,
        "deployed_shards": deployed_shards,
        "deployed_vcpu": deployed_vcpu,
        "deployed_provisioned_vcpu": deployed_provisioned_vcpu,
        "deployed_nodes": deployed_nodes,
        # Shard placement breakdown across nodes.
        "shard_distribution": shard_dist,
    }


def license_tier(env_name, env):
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
# Output rendering
# ---------------------------------------------------------------------------

def _fmt_num(x):
    if isinstance(x, float) and x.is_integer():
        return str(int(x))
    if isinstance(x, float):
        return f"{x:.2f}".rstrip("0").rstrip(".")
    return f"{x:g}"


def render_env_block(s, brief):
    ha_str = "HA on" if s["ha"] else "no HA"
    extras = []
    if s["aa"]:
        extras.append(f"AA × {s['aa']['num_clusters']} clusters")
    if s["flex"]:
        extras.append("Flex")
    if s["query_engine"]:
        extras.append(f"Query Engine QPF {s['query_engine']['qpf_tier']}×")
    extra_str = f", {', '.join(extras)}" if extras else ""

    out = []
    out.append(f"### {s['name']} ({ha_str}, {_fmt_num(s['env_dataset_gb'])} GB dataset{extra_str})\n")
    out.append(f"**Dataset:** {_fmt_num(s['env_dataset_gb'])} GB")

    # Query Engine sub-section (added before shard math).
    if s["query_engine"]:
        qe = s["query_engine"]
        out.append(f"**Query Engine index memory:** {_fmt_num(s['index_memory_gb'])} GB "
                   f"(replication-included; based on {qe['num_docs']:,} docs)")
        out.append(f"**Effective data for shard math:** {_fmt_num(s['effective_data_gb'])} GB "
                   f"(dataset + index)")

    # AA sub-section.
    if s["aa"]:
        aa = s["aa"]
        out.append("")
        out.append("**Active-Active per-cluster memory:**")
        out.append(f"- AA portion: {_fmt_num(aa['aa_dataset_gb'])} GB × 2 (CRDT) × 2 (HA) "
                   f"= **{_fmt_num(aa['aa_per_cluster_gb'])} GB**")
        if aa['ha_only_dataset_gb'] > 0:
            out.append(f"- HA-only portion: {_fmt_num(aa['ha_only_dataset_gb'])} GB × 2 (HA) "
                       f"= {_fmt_num(aa['ha_only_per_cluster_gb'])} GB")
        out.append(f"- **Total per cluster: {_fmt_num(aa['total_per_cluster_gb'])} GB** "
                   f"(participating clusters: {aa['num_clusters']})")
        out.append(f"- **Total deployed memory: {_fmt_num(aa['total_per_cluster_gb'])} × "
                   f"{aa['num_clusters']} = {_fmt_num(aa['total_deployed_gb'])} GB**")
    elif s["flex"]:
        # Flex skips the standard "size with HA" line — RAM/Flash split is shown in the Flex sub-section.
        pass
    elif s["ha"]:
        out.append(f"**Size with HA (per cluster):** "
                   f"2 × {_fmt_num(s['effective_data_gb'])} GB = "
                   f"{_fmt_num(s['size_per_cluster_gb'])} GB")
    else:
        out.append(f"**Size (no HA):** {_fmt_num(s['size_per_cluster_gb'])} GB")

    # Flex sub-section.
    if s["flex"]:
        f = s["flex"]
        out.append("")
        out.append(f"**Flex / Auto-Tiering ({_fmt_num(f['ram_ratio']*100)}% RAM ratio):**")
        out.append(f"- RBUs by volume: ceil({_fmt_num(f['flex_dataset_gb'])} × "
                   f"{2 if s['ha'] else 1} / 50) = **{f['rbus_by_volume']} RBUs**")
        out.append(f"- RBUs by throughput: ceil({_fmt_num(s['env_ops_per_sec'])} × "
                   f"{2 if s['ha'] else 1} / 5,000) = **{f['rbus_by_traffic']} RBUs**")
        out.append(f"- **Total RBUs (MAX): {f['total_rbus']}**")
        out.append(f"- RAM required (DB-level): {_fmt_num(f['ram_required_gb'])} GB")
        out.append(f"- Flash required (DB-level, 20% headroom): {_fmt_num(f['flash_required_gb'])} GB")
        out.append(f"- Storage type: Local NVMe SSD (mandatory)")
    elif s["aa"]:
        # AA: shards sized from per-cluster memory (which already includes CRDT × 2 + HA × 2).
        out.append("")
        out.append(f"**Shards Required (Memory, per cluster):** "
                   f"ceil({_fmt_num(s['size_per_cluster_gb'])} / {s['shard_size_gb']}) "
                   f"= **{s['mem_total_shards']} Shards**")
        out.append(f"**Shards Required (Throughput, per cluster):** "
                   f"ceil({_fmt_num(s['env_ops_per_sec'])} / {s['shard_ops']:,}) × 2 "
                   f"= **{s['thru_total_shards']} Shards**")
    else:
        # Standard shard counts.
        rep = 2 if s["ha"] else 1
        out.append("")
        out.append(f"**Shards Required (Memory):** "
                   f"ceil({_fmt_num(s['effective_data_gb'])} / {s['shard_size_gb']}) × {rep} "
                   f"= **{s['mem_total_shards']} Shards**")
        out.append(f"**Shards Required (Throughput):** "
                   f"ceil({_fmt_num(s['env_ops_per_sec'])} / {s['shard_ops']:,}) × {rep} "
                   f"= **{s['thru_total_shards']} Shards**")

    if s["flex"]:
        f = s["flex"]
        flex_driver = "volume" if f["rbus_by_volume"] >= f["rbus_by_traffic"] else "throughput"
        driver = f"{flex_driver}-driven (Flex RBU)"
    else:
        driver = "memory-driven" if s["mem_total_shards"] >= s["thru_total_shards"] else "throughput-driven"
    if s["aa"]:
        out.append(f"**Total Shards per cluster:** **{s['total_shards']} Shards "
                   f"({s['master_shards']} Master + {s['replica_shards']} Replica)** — {driver}")
        out.append(f"**TOTAL DEPLOYED SHARDS: {s['total_shards']} × {s['n_clusters']} = "
                   f"**{s['deployed_shards']}** across all participating clusters**")
    else:
        out.append(f"**Total Shards (per cluster):** **{s['total_shards']} Shards "
                   f"({s['master_shards']} Master + {s['replica_shards']} Replica)** — {driver}")

    # vCPU section.
    out.append("")
    out.append("**vCPU per cluster (Leroy formula, pre-SMT):**")
    out.append(f"- vCPU (Ops) = {s['total_shards']} × {s['cpu_factor']} = "
               f"{_fmt_num(s['vcpu_ops'])}")
    out.append(f"- vCPU (Ops) with overhead × 1.25 = {_fmt_num(s['vcpu_ops_overhead'])}")
    out.append(f"- vCPU (Proxy) = max(({s['total_shards']} × {s['shard_ops']:,}) / 50,000, 2) "
               f"= {_fmt_num(s['vcpu_proxy'])}")
    out.append(f"- Base vCPU per cluster = {_fmt_num(s['base_leroy_vcpu'])}")
    if s["search_vcpu"]:
        qe = s["query_engine"]
        out.append(f"- + Query Engine vCPU = {s['total_shards']} shards × "
                   f"{qe['qpf_vcpu_per_shard']} (QPF {qe['qpf_tier']}× table) "
                   f"= **{s['search_vcpu']}**")
    out.append(f"- **Total vCPU per cluster: {_fmt_num(s['leroy_vcpu'])}**")
    if s["aa"]:
        out.append(f"- **TOTAL DEPLOYED vCPU: {_fmt_num(s['leroy_vcpu'])} × "
                   f"{s['n_clusters']} = {_fmt_num(s['deployed_vcpu'])}**")

    # Node sizing.
    out.append("")
    out.append("**Node sizing (per cluster):**")
    out.append(f"- Nodes: **{s['nodes']}** "
               f"(reserves 1 for failover; required RAM/node = "
               f"{_fmt_num(s['size_per_cluster_gb'])} / {s['nodes'] - 1} = "
               f"{s['ram_per_node_required_gb']:.1f} GB)")
    out.append(f"- RAM per node: **{s['node_ram_gb']} GB** "
               f"(usable at 65%: {s['node_ram_gb'] * 0.65:.1f} GB ≥ "
               f"{s['ram_per_node_required_gb']:.1f} required)")
    out.append(f"- vCPU per node: ceil({_fmt_num(s['leroy_vcpu'])}/{s['nodes']}) × "
               f"{s['smt_multiplier']} (SMT) + 2 (OS) "
               f"= **{s['provisioned_vcpu_per_node']} vCPU/node** "
               f"({s['total_provisioned_vcpu']} per cluster)")
    if s["flex"]:
        out.append(f"- Disk per node: {s['node_ram_gb']} × 5 (persistence) × 2 (Flex dual) "
                   f"+ {s['flash_per_node_gb']} GB Flash + 30 GB OS "
                   f"= **{s['disk_per_node_gb']} GB {s['disk_type']}**")
    else:
        mult = (s["disk_per_node_gb"] - OS_DISK_OVERHEAD_GB) // s["node_ram_gb"]
        out.append(f"- Disk per node: {s['node_ram_gb']} GB × {mult}× + 30 GB OS "
                   f"= **{s['disk_per_node_gb']} GB {s['disk_type']}**")
    # Shards-per-node distribution.
    sd = s["shard_distribution"]
    if sd["min_per_node"] == sd["max_per_node"]:
        out.append(f"- Shards per node: **{sd['summary']}** "
                   f"(RE auto-balances; master + replica spread across different nodes for HA)")
    else:
        out.append(f"- Shards per node: **~{sd['max_per_node']}** "
                   f"({sd['summary']}, RE auto-balances across nodes; "
                   f"master + replica land on different nodes for HA)")
    if s["aa"]:
        out.append(f"- **TOTAL DEPLOYED NODES: {s['nodes']} × {s['n_clusters']} = "
                   f"**{s['deployed_nodes']}** across all participating clusters**")

    return "\n".join(out)


def render_summary_table(env_sizes, shard_sku):
    out = []
    out.append(f"## Summary table — Sizing based off: {shard_sku} License\n")
    out.append("| Env | HA | AA | Master | Replica | Total Shards | Shards/node | Deployed Shards | "
               "Leroy vCPU | vCPU/node | Nodes (deployed) | RAM/node | Disk/node |")
    out.append("|-----|----|----|----|----|----|----|----|----|----|----|----|----|")
    for s in env_sizes:
        ha = "Yes" if s["ha"] else "No"
        aa = f"× {s['n_clusters']}" if s["aa"] else "—"
        nodes_str = f"{s['nodes']}" + (f" ({s['deployed_nodes']})" if s["aa"] else "")
        sd = s["shard_distribution"]
        if sd["min_per_node"] == sd["max_per_node"]:
            shards_per_node_cell = f"{sd['max_per_node']}"
        else:
            shards_per_node_cell = f"{sd['min_per_node']}–{sd['max_per_node']}"
        out.append(
            f"| {s['name']} | {ha} | {aa} | {s['master_shards']} | {s['replica_shards']} | "
            f"{s['total_shards']} | {shards_per_node_cell} | {s['deployed_shards']} | "
            f"{_fmt_num(s['leroy_vcpu'])} | {s['provisioned_vcpu_per_node']} | "
            f"{nodes_str} | {s['node_ram_gb']} GB | {s['disk_per_node_gb']} GB |"
        )
    return "\n".join(out)


def render_deal_summary(env_sizes, brief):
    out = []
    out.append("## Deal sizing summary\n")
    out.append("**Total shards across environments (deployed):**")
    grand = 0
    for s in env_sizes:
        line = f"- {s['name']}: {s['deployed_shards']}"
        if s["aa"]:
            line += f" ({s['total_shards']} per cluster × {s['n_clusters']} clusters)"
        out.append(line)
        grand += s["deployed_shards"]
    out.append(f"- **Grand total: {grand}**\n")

    # License unit breakdown — shards (standard) and RBUs (Flex).
    prod_shards = 0
    nonprod_shards = 0
    prod_rbus = 0
    nonprod_rbus = 0
    for s, env in zip(env_sizes, brief["environments"]):
        tier = license_tier(s["name"], env)
        deployed = s["deployed_shards"]
        if s["flex"]:
            rbu_count = s["flex"]["total_rbus"] * s["n_clusters"]
            if tier == "prod":
                prod_rbus += rbu_count
            else:
                nonprod_rbus += rbu_count
        else:
            if tier == "prod":
                prod_shards += deployed
            else:
                nonprod_shards += deployed

    sku_meta = SHARD_SKUS[brief["shard_sku"]]
    sku_pretty = f"{sku_meta['memory_gb']} GB / {sku_meta['ops']:,} ops/sec"
    tier_label = brief["tier"].title()
    out.append("**License unit breakdown by SKU:**")
    if prod_shards or nonprod_shards:
        out.append(f"- Production - {tier_label} - {sku_pretty}: **{prod_shards} shards**")
        out.append(f"- Non-Production - {tier_label} - {sku_pretty}: **{nonprod_shards} shards**")
    if prod_rbus or nonprod_rbus:
        out.append(f"- Production - Flex / Auto-Tiering RBUs (50 GB / 5K ops): **{prod_rbus} RBUs**")
        out.append(f"- Non-Production - Flex / Auto-Tiering RBUs: **{nonprod_rbus} RBUs**")

    # Query Engine licensing.
    qe_envs = [s for s in env_sizes if s["query_engine"]]
    if qe_envs:
        for qe_env in qe_envs:
            qe = qe_env["query_engine"]
            out.append(f"- Redis Query Engine — QPF {qe['qpf_tier']}× ({qe_env['name']}): "
                       f"{qe_env['total_shards']} shards × {qe['qpf_vcpu_per_shard']} search vCPUs/shard "
                       f"= {qe['search_vcpu_per_cluster']} search vCPUs per cluster")

    out.append("")
    total_leroy = sum(s["deployed_vcpu"] for s in env_sizes)
    total_prov = sum(s["deployed_provisioned_vcpu"] for s in env_sizes)
    total_ram = sum(s["node_ram_gb"] * s["deployed_nodes"] for s in env_sizes)
    total_disk = sum(s["disk_per_node_gb"] * s["deployed_nodes"] for s in env_sizes)
    total_flash = sum(s["flash_per_node_gb"] * s["deployed_nodes"] for s in env_sizes)
    total_nodes = sum(s["deployed_nodes"] for s in env_sizes)
    smt = smt_multiplier(brief["platform"]["arch"], brief["platform"]["ht"])

    out.append("**Compute footprint (deployed totals across all clusters):**")
    out.append(f"- Total vCPU (Leroy formula, pre-SMT): **{_fmt_num(total_leroy)}**")
    out.append(f"- Total vCPU to provision (post-SMT × {smt}): **{total_prov}**")
    out.append(f"- Total RAM: **{total_ram} GB**")
    out.append(f"- Total persistent disk: **{total_disk} GB**")
    if total_flash:
        out.append(f"- Total Flash storage (Flex only): **{total_flash} GB** (local NVMe required)")
    out.append(f"- Total nodes: **{total_nodes}**")
    out.append(f"- Platform: {brief['deployment']}, "
               f"{brief['platform']['arch']}-HT-{brief['platform']['ht']}, {brief['os']}\n")

    aa_envs = [s for s in env_sizes if s["aa"]]
    flex_envs = [s for s in env_sizes if s["flex"]]
    out.append("**Deal scope flags:**")
    if aa_envs:
        details = ", ".join(f"{s['name']}: {s['n_clusters']} clusters" for s in aa_envs)
        out.append(f"- ✓ Active-Active ({details})")
    else:
        out.append("- ✗ Active-Active")
    if qe_envs:
        details = ", ".join(f"{s['name']}: QPF {s['query_engine']['qpf_tier']}×" for s in qe_envs)
        out.append(f"- ✓ Redis Query Engine ({details})")
    else:
        out.append("- ✗ Redis Query Engine")
    if flex_envs:
        details = ", ".join(f"{s['name']}: {s['flex']['total_rbus']} RBUs" for s in flex_envs)
        out.append(f"- ✓ Flex / Auto-Tiering ({details})")
    else:
        out.append("- ✗ Flex / Auto-Tiering")
    out.append("- ✗ RDI / Redis Data Integration (still out of scope; use Claude)")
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
        out.append(render_env_block(s, brief))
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
        print("Supports: standard shards, HA, persistence, AA, Flex, Query Engine.")
        print("Out of scope: RDI, pricing.")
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
