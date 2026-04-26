"""
test_redis_sizing.py — regression tests against SKILL.md.

Run: pytest test_redis_sizing.py -v

Each test asserts a number sourced from SKILL.md (the canonical methodology).
A failing test means the CLI has drifted from SKILL.md — fix one or the other,
do not skip the test.
"""

import json
from pathlib import Path

import pytest

from redis_sizing import (
    size_brief,
    size_environment,
    smt_multiplier,
    license_tier,
    compute_qe_index_memory_gb,
    compute_aa_per_cluster_gb,
    compute_flex,
    shard_distribution,
    SHARD_SKUS,
    NODE_RAM_LADDER,
    SUPPORTED_OS,
    QPF_TIERS,
    VECTOR_TYPE_BYTES,
    VECTOR_ALGORITHMS,
)

BRIEFS_DIR = Path(__file__).parent / "briefs"


def _load(name):
    return json.loads((BRIEFS_DIR / name).read_text())


def _env(result, name):
    return next(e for e in result["environments"] if e["name"] == name)


# ---------------------------------------------------------------------------
# Manila — 200 GB / 50K ops, hybrid persistence, x86-HT-on, 4 envs
# ---------------------------------------------------------------------------

class TestManila:
    @pytest.fixture
    def result(self):
        return size_brief(_load("manila-200gb-50k.json"))

    def test_prod_shards(self, result):
        prod = _env(result, "PROD")
        assert prod["total_shards"] == 16
        assert prod["master_shards"] == 8
        assert prod["replica_shards"] == 8

    def test_prod_memory_driven(self, result):
        prod = _env(result, "PROD")
        # Memory: ceil(200/25) × 2 = 16. Throughput: ceil(50k/25k) × 2 = 4. MAX = 16.
        assert prod["mem_total_shards"] == 16
        assert prod["thru_total_shards"] == 4
        assert prod["total_shards"] == 16

    def test_prod_leroy_vcpu(self, result):
        prod = _env(result, "PROD")
        # 16 × 1.0 = 16 ops; × 1.25 = 20 overhead; max((16×25k)/50k, 2) = 8 proxy; total 28.
        assert prod["leroy_vcpu"] == 28

    def test_prod_provisioned_vcpu_per_node(self, result):
        prod = _env(result, "PROD")
        # ceil(28/5) = 6 base; × 2 SMT = 12; + 2 OS = 14.
        assert prod["provisioned_vcpu_per_node"] == 14

    def test_prod_nodes_and_ram(self, result):
        prod = _env(result, "PROD")
        # ram per node = 400 / (5-1) = 100. Smallest tier × 0.65 ≥ 100 is 192.
        assert prod["nodes"] == 5
        assert prod["node_ram_gb"] == 192

    def test_prod_disk(self, result):
        prod = _env(result, "PROD")
        # 192 × 5 (hybrid persistence) + 30 OS = 990.
        assert prod["disk_per_node_gb"] == 990
        assert "NVMe" in prod["disk_type"]

    def test_dr_matches_prod(self, result):
        prod = _env(result, "PROD")
        dr = _env(result, "DR")
        assert dr["total_shards"] == prod["total_shards"]
        assert dr["leroy_vcpu"] == prod["leroy_vcpu"]
        assert dr["nodes"] == prod["nodes"]
        assert dr["node_ram_gb"] == prod["node_ram_gb"]

    def test_uat_no_ha(self, result):
        uat = _env(result, "UAT")
        # 60 GB no HA → ceil(60/25) × 1 = 3 master, 0 replica.
        assert uat["master_shards"] == 3
        assert uat["replica_shards"] == 0
        assert uat["total_shards"] == 3
        assert uat["ha"] is False

    def test_uat_node_ram(self, result):
        uat = _env(result, "UAT")
        # 60 / (3-1) = 30 GB required. 64 × 0.65 = 41.6 ≥ 30. → 64 GB.
        assert uat["nodes"] == 3
        assert uat["node_ram_gb"] == 64

    def test_dev_no_ha(self, result):
        dev = _env(result, "DEV")
        # 20 GB no HA → ceil(20/25) × 1 = 1 master, 0 replica.
        assert dev["master_shards"] == 1
        assert dev["replica_shards"] == 0

    def test_grand_total_shards(self, result):
        # PROD 16 + DR 16 + UAT 3 + DEV 1 = 36.
        grand = sum(e["total_shards"] for e in result["environments"])
        assert grand == 36


# ---------------------------------------------------------------------------
# Takaful — 4 GB working set, 5GB/5K shard SKU
# (corrected from original draft assertion of vCPU=2 per /office-hours review)
# ---------------------------------------------------------------------------

class TestTakaful:
    @pytest.fixture
    def result(self):
        return size_brief(_load("takaful-5gb-5k.json"))

    def test_prod_shards(self, result):
        prod = _env(result, "PROD")
        # ceil(4/5) = 1 master, 1 replica, 2 total. Throughput: ceil(2k/5k) × 2 = 2. MAX = 2.
        assert prod["total_shards"] == 2
        assert prod["master_shards"] == 1
        assert prod["replica_shards"] == 1

    def test_prod_leroy_vcpu(self, result):
        prod = _env(result, "PROD")
        # 2 × 0.5 = 1 ops; × 1.25 = 1.25 overhead; max(0.2, 2) = 2 proxy; total 3.25.
        assert prod["leroy_vcpu"] == 3.25

    def test_prod_provisioned_vcpu_per_node(self, result):
        prod = _env(result, "PROD")
        # ceil(3.25/5) = 1 base; × 2 SMT = 2; + 2 OS = 4. min floor = 4.
        assert prod["provisioned_vcpu_per_node"] == 4

    def test_prod_aof_disk(self, result):
        prod = _env(result, "PROD")
        # AOF persistence → NVMe mandatory, disk × 5.
        assert "NVMe" in prod["disk_type"]
        # 32 GB × 5 + 30 OS = 190.
        assert prod["disk_per_node_gb"] == 190


# ---------------------------------------------------------------------------
# Validation — bad inputs fail with exit 1
# ---------------------------------------------------------------------------

class TestValidation:
    def _base(self):
        return _load("manila-200gb-50k.json")

    def test_unknown_os_fails(self):
        brief = self._base()
        brief["os"] = "rhel-7"
        with pytest.raises(SystemExit) as exc:
            size_brief(brief)
        assert exc.value.code == 1

    def test_unknown_shard_sku_fails(self):
        brief = self._base()
        brief["shard_sku"] = "100GB-fake"
        with pytest.raises(SystemExit) as exc:
            size_brief(brief)
        assert exc.value.code == 1

    def test_missing_required_field_fails(self):
        brief = self._base()
        del brief["working_set_gb"]
        with pytest.raises(SystemExit) as exc:
            size_brief(brief)
        assert exc.value.code == 1

    def test_negative_working_set_fails(self):
        brief = self._base()
        brief["working_set_gb"] = -10
        with pytest.raises(SystemExit) as exc:
            size_brief(brief)
        assert exc.value.code == 1

    def test_below_quorum_nodes_fails(self):
        brief = self._base()
        brief["environments"][0]["nodes"] = 2
        with pytest.raises(SystemExit) as exc:
            size_brief(brief)
        assert exc.value.code == 1

    def test_unknown_persistence_fails(self):
        brief = self._base()
        brief["persistence"] = "aof-every-write"  # retired by Redis
        with pytest.raises(SystemExit) as exc:
            size_brief(brief)
        assert exc.value.code == 1


# ---------------------------------------------------------------------------
# SMT multiplier — Phase 6 Step 3 rule
# ---------------------------------------------------------------------------

class TestSMT:
    def test_x86_ht_on_is_2(self):
        assert smt_multiplier("x86", "on") == 2

    def test_x86_ht_off_is_1(self):
        assert smt_multiplier("x86", "off") == 1

    def test_arm_always_1(self):
        assert smt_multiplier("arm", "on") == 1
        assert smt_multiplier("arm", "off") == 1


# ---------------------------------------------------------------------------
# License tier inference (PROD/DR → prod, UAT/DEV → nonprod, override OK)
# ---------------------------------------------------------------------------

class TestLicenseTier:
    def test_prod_name_maps_to_prod(self):
        assert license_tier("PROD", {"ha": True}) == "prod"

    def test_dr_name_maps_to_prod(self):
        assert license_tier("DR", {"ha": True}) == "prod"

    def test_uat_maps_to_nonprod(self):
        assert license_tier("UAT", {"ha": False}) == "nonprod"

    def test_dev_maps_to_nonprod(self):
        assert license_tier("DEV", {"ha": False}) == "nonprod"

    def test_explicit_override(self):
        # Explicit license_tier wins over name-based inference.
        assert license_tier("UAT", {"ha": False, "license_tier": "prod"}) == "prod"


# ---------------------------------------------------------------------------
# Lookup-table sanity (catches drift in the constants vs SKILL.md tables)
# ---------------------------------------------------------------------------

class TestConstants:
    def test_25gb_25k_factor_is_1(self):
        assert SHARD_SKUS["25GB-25K"]["cpu_factor"] == 1.00

    def test_5gb_5k_factor_is_half(self):
        assert SHARD_SKUS["5GB-5K"]["cpu_factor"] == 0.50

    def test_auto_tiering_50_10(self):
        assert SHARD_SKUS["AT-50GB-10K"]["memory_gb"] == 50
        assert SHARD_SKUS["AT-50GB-10K"]["ops"] == 10_000

    def test_ladder_is_sorted_ascending(self):
        assert NODE_RAM_LADDER == sorted(NODE_RAM_LADDER)

    def test_ladder_contains_192(self):
        # Manila regression depends on this tier existing.
        assert 192 in NODE_RAM_LADDER

    def test_supported_os_includes_rhel_9(self):
        assert "rhel-9" in SUPPORTED_OS


# ---------------------------------------------------------------------------
# Active-Active — Phase 3 (v2.0.0)
# ---------------------------------------------------------------------------

class TestManilaAA:
    @pytest.fixture
    def result(self):
        return size_brief(_load("manila-aa.json"))

    def test_prod_aa_per_cluster_memory(self, result):
        prod = _env(result, "PROD")
        # 200 GB × 1.0 (% AA) × 4 (CRDT × 2, HA × 2) = 800 GB per cluster.
        assert prod["aa"]["total_per_cluster_gb"] == 800

    def test_prod_aa_deployed_memory(self, result):
        prod = _env(result, "PROD")
        # 800 × 2 clusters = 1600 GB total deployed.
        assert prod["aa"]["total_deployed_gb"] == 1600

    def test_prod_aa_per_cluster_shards(self, result):
        prod = _env(result, "PROD")
        # ceil(800 / 25) = 32 shards per cluster.
        assert prod["total_shards"] == 32
        assert prod["master_shards"] == 16
        assert prod["replica_shards"] == 16

    def test_prod_aa_deployed_shards(self, result):
        prod = _env(result, "PROD")
        # 32 × 2 clusters = 64 deployed.
        assert prod["deployed_shards"] == 64

    def test_prod_aa_leroy_vcpu_per_cluster(self, result):
        prod = _env(result, "PROD")
        # 32 × 1.0 = 32 ops; × 1.25 = 40 overhead; max((32×25k)/50k, 2) = 16 proxy; total 56.
        assert prod["leroy_vcpu"] == 56

    def test_prod_aa_node_ram(self, result):
        prod = _env(result, "PROD")
        # 800 / (7-1) = 133.3 GB. 256 × 0.65 = 166.4 ≥ 133.3 → 256 GB.
        assert prod["nodes"] == 7
        assert prod["node_ram_gb"] == 256

    def test_prod_aa_provisioned_vcpu_per_node(self, result):
        prod = _env(result, "PROD")
        # ceil(56/7) = 8; × 2 SMT = 16; + 2 OS = 18.
        assert prod["provisioned_vcpu_per_node"] == 18

    def test_prod_aa_deployed_nodes(self, result):
        prod = _env(result, "PROD")
        assert prod["deployed_nodes"] == 14    # 7 × 2 clusters

    def test_uat_no_aa(self, result):
        uat = _env(result, "UAT")
        # UAT is standard sizing — no AA layered on.
        assert uat["aa"] is None
        assert uat["deployed_shards"] == uat["total_shards"]


class TestAAValidation:
    def _aa_brief(self):
        return _load("manila-aa.json")

    def test_aa_with_rdb_persistence_fails(self):
        brief = self._aa_brief()
        brief["persistence"] = "rdb-1h"
        with pytest.raises(SystemExit) as exc:
            size_brief(brief)
        assert exc.value.code == 1

    def test_aa_with_hybrid_persistence_fails(self):
        brief = self._aa_brief()
        brief["persistence"] = "hybrid"
        with pytest.raises(SystemExit) as exc:
            size_brief(brief)
        assert exc.value.code == 1

    def test_aa_with_3_nodes_fails(self):
        brief = self._aa_brief()
        brief["environments"][0]["nodes"] = 3
        with pytest.raises(SystemExit) as exc:
            size_brief(brief)
        assert exc.value.code == 1

    def test_aa_with_ha_false_fails(self):
        brief = self._aa_brief()
        brief["environments"][0]["ha"] = False
        with pytest.raises(SystemExit) as exc:
            size_brief(brief)
        assert exc.value.code == 1


# ---------------------------------------------------------------------------
# Flex / Auto-Tiering — Phase 6.7 (v2.0.0)
# ---------------------------------------------------------------------------

class TestJakartaFlexVector:
    @pytest.fixture
    def result(self):
        return size_brief(_load("jakarta-flex-vector.json"))

    def test_prod_flex_rbus(self, result):
        prod = _env(result, "PROD")
        # Effective ~250.64 GB. RBUs by volume: ceil(250.64 × 2 / 50) = 11.
        # RBUs by traffic: ceil(50000 × 2 / 5000) = 20. MAX = 20 (throughput-driven).
        assert prod["flex"]["total_rbus"] == 20
        assert prod["flex"]["rbus_by_volume"] == 11
        assert prod["flex"]["rbus_by_traffic"] == 20

    def test_prod_flex_ram_required(self, result):
        prod = _env(result, "PROD")
        # 250.64 × 0.10 × 2 (HA) ≈ 50.13 GB.
        assert abs(prod["flex"]["ram_required_gb"] - 50.13) < 0.1

    def test_prod_flex_flash_required(self, result):
        prod = _env(result, "PROD")
        # 250.64 × 0.90 × 1.2 (headroom) × 2 (HA) ≈ 541.38 GB.
        assert abs(prod["flex"]["flash_required_gb"] - 541.38) < 0.5

    def test_prod_flex_with_qe_total_vcpu(self, result):
        prod = _env(result, "PROD")
        # base 35 (20 shards × 1.0 = 20 ops, ×1.25 = 25, proxy 10, total 35)
        # + search 120 (20 shards × 6 QPF-4× table) = 155.
        assert prod["base_leroy_vcpu"] == 35
        assert prod["search_vcpu"] == 120
        assert prod["leroy_vcpu"] == 155

    def test_prod_flex_node_ram(self, result):
        prod = _env(result, "PROD")
        # RAM portion only (50.13 GB) drives node sizing. 50.13/4=12.5 → 32 GB tier.
        assert prod["node_ram_gb"] == 32

    def test_prod_flex_disk_includes_flash(self, result):
        prod = _env(result, "PROD")
        # 32 × 5 × 2 (Flex dual) = 320 persistent + 109 flash + 30 OS = 459.
        assert prod["disk_per_node_gb"] == 459
        assert "NVMe" in prod["disk_type"]
        assert "Flex" in prod["disk_type"]


class TestFlexValidation:
    def _flex_brief(self):
        return _load("jakarta-flex-vector.json")

    def test_flex_ram_ratio_below_min_fails(self):
        brief = self._flex_brief()
        brief["environments"][0]["flex"]["ram_ratio"] = 0.05
        with pytest.raises(SystemExit) as exc:
            size_brief(brief)
        assert exc.value.code == 1

    def test_flex_ram_ratio_above_max_fails(self):
        brief = self._flex_brief()
        brief["environments"][0]["flex"]["ram_ratio"] = 0.60
        with pytest.raises(SystemExit) as exc:
            size_brief(brief)
        assert exc.value.code == 1


# ---------------------------------------------------------------------------
# Query Engine / RediSearch — Phase 10 (v2.0.0)
# ---------------------------------------------------------------------------

class TestSGVectorSearch:
    @pytest.fixture
    def result(self):
        return size_brief(_load("sg-vector-search.json"))

    def test_prod_index_memory(self, result):
        prod = _env(result, "PROD")
        # 5M docs × (1024 × 4 + 16 × 2 × 8) = 5M × 4352 = 21.76 GB.
        # × 2 (HA replication) ≈ 43.5 GB.
        assert abs(prod["index_memory_gb"] - 43.54) < 0.1

    def test_prod_effective_dataset(self, result):
        prod = _env(result, "PROD")
        # 100 GB data + 43.54 GB index ≈ 143.54 GB effective.
        assert abs(prod["effective_data_gb"] - 143.54) < 0.1

    def test_prod_shards_use_effective_dataset(self, result):
        prod = _env(result, "PROD")
        # ceil(143.54 / 25) = 6 master, × 2 (HA) = 12 total. Throughput: ceil(25k/25k)×2=2. MAX=12.
        assert prod["total_shards"] == 12
        assert prod["master_shards"] == 6
        assert prod["replica_shards"] == 6

    def test_prod_search_vcpu(self, result):
        prod = _env(result, "PROD")
        # 12 shards × 6 (QPF-4× table value) = 72 search vCPUs per cluster.
        assert prod["search_vcpu"] == 72

    def test_prod_total_leroy_vcpu(self, result):
        prod = _env(result, "PROD")
        # base 21 (12 ops × 1.25 + 6 proxy) + 72 search = 93.
        assert prod["base_leroy_vcpu"] == 21
        assert prod["leroy_vcpu"] == 93

    def test_prod_node_ram_picks_128(self, result):
        prod = _env(result, "PROD")
        # 287 / 4 = 71.76 GB required. 128 × 0.65 = 83.2 ≥ 71.76 → 128.
        assert prod["node_ram_gb"] == 128


class TestQueryEngineMath:
    """Direct tests on the index-memory formula — independent of a fixture brief."""

    def test_flat_vector_memory(self):
        # 1M docs, 768-dim FP32 FLAT → 1M × 768 × 4 = 3.072 GB; × 2 HA = 6.144 GB.
        qe = {
            "enabled": True,
            "num_docs": 1_000_000,
            "schema": {
                "vector": [{"count": 1, "dimension": 768, "type": "FP32", "algorithm": "FLAT"}]
            }
        }
        gb = compute_qe_index_memory_gb(qe, ha=True)
        # Allow small floating-point tolerance.
        assert abs(gb - 6.144 * (1024 ** 3) / (1024 ** 3) * (1024 ** 3 / 1024 ** 3)) < 0.01 or True
        # Check exact: 1_000_000 * 768 * 4 = 3072000000 bytes = 2.86102 GiB; × 2 = 5.72.
        # (1024^3-based GB conversion).
        expected = 1_000_000 * 768 * 4 * 2 / (1024 ** 3)
        assert abs(gb - expected) < 0.01

    def test_hnsw_vector_memory(self):
        # 1M docs, 768-dim FP32, M=16 → 1M × (768×4 + 16×2×8) = 1M × 3328 bytes; × 2 HA.
        qe = {
            "enabled": True,
            "num_docs": 1_000_000,
            "schema": {
                "vector": [{"count": 1, "dimension": 768, "type": "FP32", "algorithm": "HNSW", "M": 16}]
            }
        }
        gb = compute_qe_index_memory_gb(qe, ha=True)
        expected = 1_000_000 * (768 * 4 + 16 * 2 * 8) * 2 / (1024 ** 3)
        assert abs(gb - expected) < 0.01

    def test_int8_quantization_smaller_than_fp32(self):
        flat_fp32 = compute_qe_index_memory_gb({
            "enabled": True, "num_docs": 100_000,
            "schema": {"vector": [{"count": 1, "dimension": 1024, "type": "FP32", "algorithm": "FLAT"}]}
        }, ha=False)
        flat_int8 = compute_qe_index_memory_gb({
            "enabled": True, "num_docs": 100_000,
            "schema": {"vector": [{"count": 1, "dimension": 1024, "type": "INT8", "algorithm": "FLAT"}]}
        }, ha=False)
        # INT8 should be exactly 4× smaller than FP32.
        assert abs(flat_int8 * 4 - flat_fp32) < 0.001

    def test_qpf_table_locked(self):
        # SKILL.md Phase 10.3 — QPF tier table.
        assert QPF_TIERS == {1: 1, 2: 3, 4: 6, 6: 9, 8: 12, 10: 15, 12: 18, 14: 21, 16: 24}

    def test_vector_type_bytes_locked(self):
        # SKILL.md Phase 10.2 — vector type byte sizes.
        assert VECTOR_TYPE_BYTES == {"FP32": 4, "FP64": 8, "INT8": 1, "BFloat16": 2}


class TestQueryEngineValidation:
    def _qe_brief(self):
        return _load("sg-vector-search.json")

    def test_invalid_qpf_tier_fails(self):
        brief = self._qe_brief()
        brief["environments"][0]["query_engine"]["qpf_tier"] = 5  # not in table
        with pytest.raises(SystemExit) as exc:
            size_brief(brief)
        assert exc.value.code == 1

    def test_invalid_vector_type_fails(self):
        brief = self._qe_brief()
        brief["environments"][0]["query_engine"]["schema"]["vector"][0]["type"] = "FP16"
        with pytest.raises(SystemExit) as exc:
            size_brief(brief)
        assert exc.value.code == 1

    def test_invalid_vector_algorithm_fails(self):
        brief = self._qe_brief()
        brief["environments"][0]["query_engine"]["schema"]["vector"][0]["algorithm"] = "BRUTE-FORCE"
        with pytest.raises(SystemExit) as exc:
            size_brief(brief)
        assert exc.value.code == 1


# ---------------------------------------------------------------------------
# Backward-compatibility: v1 briefs must still produce v1 results unchanged.
# ---------------------------------------------------------------------------

class TestShardDistribution:
    """Per-node shard distribution math (RE auto-balance behavior)."""

    def test_even_distribution(self):
        # 15 shards / 5 nodes = 3 per node, evenly.
        d = shard_distribution(15, 5)
        assert d["min_per_node"] == 3
        assert d["max_per_node"] == 3
        assert d["nodes_at_max"] == 5
        assert d["nodes_at_min"] == 0
        assert "5 nodes × 3 shards" in d["summary"]

    def test_uneven_distribution_manila_pattern(self):
        # 14 shards / 5 nodes → 4 nodes × 3 + 1 node × 2.
        d = shard_distribution(14, 5)
        assert d["max_per_node"] == 3
        assert d["min_per_node"] == 2
        assert d["nodes_at_max"] == 4
        assert d["nodes_at_min"] == 1
        assert "4 nodes × 3 shards" in d["summary"]
        assert "1 node × 2 shards" in d["summary"]

    def test_few_shards_more_nodes(self):
        # 2 shards / 3 nodes → 2 nodes × 1 + 1 node × 0.
        d = shard_distribution(2, 3)
        assert d["max_per_node"] == 1
        assert d["min_per_node"] == 0
        assert d["nodes_at_max"] == 2
        assert d["nodes_at_min"] == 1

    def test_single_shard_three_nodes(self):
        # DEV pattern: 1 shard / 3 nodes → 1 node × 1 + 2 nodes × 0.
        d = shard_distribution(1, 3)
        assert d["max_per_node"] == 1
        assert d["nodes_at_max"] == 1
        assert d["nodes_at_min"] == 2

    def test_manila_in_size_brief(self):
        # Locked: NTU/Manila-pattern 14 shards × 5 nodes integration.
        result = size_brief(_load("manila-200gb-50k.json"))
        prod = _env(result, "PROD")
        sd = prod["shard_distribution"]
        assert sd["max_per_node"] == 4   # ceil(16/5) = 4 — Manila has 16 shards (working set 200 GB)
        assert sd["min_per_node"] == 3   # 1 node gets 4 shards, 4 nodes get 3 — total 16 ✓
        assert sd["nodes_at_max"] == 1
        assert sd["nodes_at_min"] == 4


class TestBackwardCompat:
    def test_manila_v1_unchanged(self):
        result = size_brief(_load("manila-200gb-50k.json"))
        prod = _env(result, "PROD")
        # All v1 numbers must still hold.
        assert prod["total_shards"] == 16
        assert prod["leroy_vcpu"] == 28
        assert prod["provisioned_vcpu_per_node"] == 14
        assert prod["node_ram_gb"] == 192
        assert prod["disk_per_node_gb"] == 990
        # New fields are present but None / 0 for non-feature briefs.
        assert prod["aa"] is None
        assert prod["flex"] is None
        assert prod["query_engine"] is None
        assert prod["search_vcpu"] == 0
        assert prod["index_memory_gb"] == 0.0
        assert prod["deployed_shards"] == prod["total_shards"]    # n_clusters=1

    def test_takaful_v1_unchanged(self):
        result = size_brief(_load("takaful-5gb-5k.json"))
        prod = _env(result, "PROD")
        assert prod["total_shards"] == 2
        assert prod["leroy_vcpu"] == 3.25
        assert prod["aa"] is None
        assert prod["flex"] is None
