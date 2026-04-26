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
    SHARD_SKUS,
    NODE_RAM_LADDER,
    SUPPORTED_OS,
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
