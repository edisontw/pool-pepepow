from __future__ import annotations

import asyncio
import io
import importlib.util
import json
import re
import sys
import tempfile
import unittest
import urllib.error
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

POOL_CORE_DIR = Path(__file__).resolve().parents[1] / "apps" / "pool-core"
sys.path.insert(0, str(POOL_CORE_DIR))


def _load_module(module_name: str, filename: str):
    spec = importlib.util.spec_from_file_location(module_name, POOL_CORE_DIR / filename)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


pool_core_config = _load_module("pool_core_config", "config.py")
sys.modules["config"] = pool_core_config
stratum_ingress = _load_module("pool_core_stratum_ingress", "stratum_ingress.py")
pool_core_daemon_rpc = sys.modules["daemon_rpc"]
stratum_protocol = sys.modules["stratum_protocol"]
template_jobs = sys.modules["template_jobs"]

PoolCoreConfig = pool_core_config.PoolCoreConfig
StratumIngressService = stratum_ingress.StratumIngressService
DaemonRpcUnavailableError = pool_core_daemon_rpc.DaemonRpcUnavailableError
DaemonRpcResponseError = pool_core_daemon_rpc.DaemonRpcResponseError
SessionStats = stratum_ingress.SessionStats
SubmitAssessment = stratum_ingress.SubmitAssessment


class SuccessfulTemplateRpcClient:
    def __init__(
        self,
        *,
        allow_submitblock: bool = False,
        submitblock_result: object = None,
        best_block_hash: str | None = None,
    ) -> None:
        self.submitblock_calls: list[tuple[object, ...]] = []
        self._allow_submitblock = allow_submitblock
        self._submitblock_result = submitblock_result
        self._best_block_hash = best_block_hash or ("1" * 64)

    def get_block_template(self) -> dict[str, object]:
        return {
            "previousblockhash": "1" * 64,
            "transactions": [
                {
                    "data": (
                        "01000000010000000000000000000000000000000000000000000000000000000000000000"
                        "00000000ffffffff0100000000000000000000000000"
                    ),
                }
            ],
            "coinbaseaux": {"flags": "f00d"},
            "coinbasevalue": 5_000_000_000,
            "bits": "1c0ffff0",
            "target": "0f" * 32,
            "height": 123456,
            "version": 536870912,
            "curtime": 1713225600,
        }

    def submitblock(self, *args: object) -> object:
        self.submitblock_calls.append(args)
        if not self._allow_submitblock:
            raise AssertionError("submitblock must not be called during dry-run prep")
        return self._submitblock_result

    def get_best_block_hash(self) -> str:
        return self._best_block_hash


class PartialTemplateRpcClient(SuccessfulTemplateRpcClient):
    def get_block_template(self) -> dict[str, object]:
        payload = super().get_block_template()
        payload["transactions"] = [{"hash": "2" * 64}]
        return payload


class ErroringSubmitblockRpcClient(SuccessfulTemplateRpcClient):
    def submitblock(self, *args: object) -> object:
        self.submitblock_calls.append(args)
        raise RuntimeError("submitblock failed")


class FollowupFoundRpcClient:
    def get_block_header(self, block_hash: str) -> dict[str, object]:
        return {"hash": block_hash, "height": 123456}


class FollowupInactiveRpcClient:
    def get_block_header(self, block_hash: str) -> dict[str, object]:
        return {"hash": block_hash, "height": 123456, "confirmations": -1}


class FollowupNotFoundRpcClient:
    def get_block_header(self, block_hash: str) -> dict[str, object]:
        raise DaemonRpcResponseError(
            "RPC getblockheader error: {'code': -5, 'message': 'Block not found'}"
        )


class FollowupErrorRpcClient:
    def get_block_header(self, block_hash: str) -> dict[str, object]:
        raise DaemonRpcUnavailableError("RPC getblockheader failed: connection refused")


class FailingTemplateRpcClient:
    def get_block_template(self) -> dict[str, object]:
        raise DaemonRpcUnavailableError("template RPC unavailable")


class EmptyMasternodeTemplateRpcClient(SuccessfulTemplateRpcClient):
    def get_block_template(self) -> dict[str, object]:
        payload = super().get_block_template()
        payload["masternode"] = {}
        payload["foundation"] = [
            {
                "script": "76a9143ec00d0d0e9a538b564d0bae64e1076d7ddd286688ac",
                "amount": 0,
            }
        ]
        return payload


class SequencedTemplateRpcClient(SuccessfulTemplateRpcClient):
    def __init__(self, prevhashes: list[str]) -> None:
        super().__init__()
        self._prevhashes = list(prevhashes)
        self._index = 0

    def get_block_template(self) -> dict[str, object]:
        payload = super().get_block_template()
        payload["previousblockhash"] = self._prevhashes[
            min(self._index, len(self._prevhashes) - 1)
        ]
        payload["height"] = 123456 + min(self._index, len(self._prevhashes) - 1)
        payload["curtime"] = 1713225600 + (min(self._index, len(self._prevhashes) - 1) * 15)
        self._index += 1
        return payload


class MutableTemplateRpcClient(SuccessfulTemplateRpcClient):
    def __init__(self, prevhash: str = "1" * 64) -> None:
        super().__init__()
        self._prevhash = prevhash
        self._height = 123456
        self._curtime = 1713225600

    def set_prevhash(self, prevhash: str) -> None:
        self._prevhash = prevhash
        self._height += 1
        self._curtime += 15

    def get_block_template(self) -> dict[str, object]:
        payload = super().get_block_template()
        payload["previousblockhash"] = self._prevhash
        payload["height"] = self._height
        payload["curtime"] = self._curtime
        return payload


class StratumIngressTests(unittest.IsolatedAsyncioTestCase):
    def test_load_config_clamps_hashrate_assumed_share_difficulty_to_pool_floor(self):
        with mock.patch.dict(
            "os.environ",
            {"PEPEPOW_POOL_CORE_HASHRATE_ASSUMED_SHARE_DIFFICULTY": "1e-08"},
            clear=False,
        ):
            config = pool_core_config.load_config()

        self.assertEqual(config.hashrate_assumed_share_difficulty, 0.001)
        self.assertEqual(config.estimated_hashrate_assumed_share_difficulty, 0.001)

    def test_load_config_defaults_vardiff_on_for_pool_and_off_for_solo(self):
        for mining_mode, expected in (("pool", True), ("solo", False)):
            with self.subTest(mining_mode=mining_mode):
                with mock.patch.dict(
                    "os.environ",
                    {"PEPEPOW_POOL_CORE_MINING_MODE": mining_mode},
                    clear=True,
                ):
                    config = pool_core_config.load_config()
                self.assertEqual(config.stratum_vardiff_enabled, expected)

    def test_load_config_reads_stratum_vardiff_settings(self):
        with mock.patch.dict(
            "os.environ",
            {
                "PEPEPOW_POOL_CORE_STRATUM_VARDIFF_ENABLED": "true",
                "PEPEPOW_POOL_CORE_STRATUM_VARDIFF_INITIAL_DIFFICULTY": "0.2",
                "PEPEPOW_POOL_CORE_STRATUM_VARDIFF_MIN_DIFFICULTY": "0.02",
                "PEPEPOW_POOL_CORE_STRATUM_VARDIFF_MAX_DIFFICULTY": "32",
                "PEPEPOW_POOL_CORE_STRATUM_VARDIFF_RETARGET_INTERVAL_SECONDS": "90",
                "PEPEPOW_POOL_CORE_STRATUM_VARDIFF_MIN_SHARES": "5",
            },
            clear=False,
        ):
            config = pool_core_config.load_config()

        self.assertTrue(config.stratum_vardiff_enabled)
        self.assertEqual(config.stratum_vardiff_initial_difficulty, 0.2)
        self.assertEqual(config.stratum_vardiff_min_difficulty, 0.02)
        self.assertEqual(config.stratum_vardiff_max_difficulty, 32.0)
        self.assertEqual(config.stratum_vardiff_retarget_interval_seconds, 90.0)
        self.assertEqual(config.stratum_vardiff_min_shares, 5)

    def test_load_config_reads_stratum_wire_difficulty_scale(self):
        with mock.patch.dict(
            "os.environ",
            {"PEPEPOW_POOL_CORE_STRATUM_WIRE_DIFFICULTY_SCALE": "65536"},
            clear=False,
        ):
            config = pool_core_config.load_config()

        self.assertEqual(config.stratum_wire_difficulty_scale, 65536.0)

    def test_load_config_reads_low_diff_share_full_log_every_n(self):
        with mock.patch.dict(
            "os.environ",
            {"PEPEPOW_POOL_CORE_LOW_DIFF_SHARE_FULL_LOG_EVERY_N": "10"},
            clear=False,
        ):
            config = pool_core_config.load_config()

        self.assertEqual(config.low_diff_share_full_log_every_n, 10)

    def test_load_config_allows_fixed_stratum_difficulty_of_point_zero_zero_one(self):
        with mock.patch.dict(
            "os.environ",
            {
                "PEPEPOW_POOL_CORE_STRATUM_VARDIFF_INITIAL_DIFFICULTY": "0.001",
                "PEPEPOW_POOL_CORE_STRATUM_VARDIFF_MIN_DIFFICULTY": "0.001",
            },
            clear=False,
        ):
            config = pool_core_config.load_config()

        self.assertEqual(config.stratum_vardiff_initial_difficulty, 0.001)
        self.assertEqual(config.stratum_vardiff_min_difficulty, 0.001)

    def test_load_config_allows_fixed_stratum_difficulty_of_point_zero_zero_zero_zero_zero_one_five(self):
        with mock.patch.dict(
            "os.environ",
            {
                "PEPEPOW_POOL_CORE_STRATUM_VARDIFF_INITIAL_DIFFICULTY": "0.0000015",
                "PEPEPOW_POOL_CORE_STRATUM_VARDIFF_MIN_DIFFICULTY": "0.0000015",
            },
            clear=False,
        ):
            config = pool_core_config.load_config()

        self.assertEqual(config.stratum_vardiff_initial_difficulty, 0.0000015)
        self.assertEqual(config.stratum_vardiff_min_difficulty, 0.0000015)

    def test_pepepow_header_hash_matches_known_chain_vector(self):
        header_hex = (
            "0040002038e31388c54124146478ff691985eecd02610db91efbc9cd7aabca4900000000"
            "07647f0508057dbf8c99ddaa87543c04e31dfe3f383e7386903d50c91728fabe830be169"
            "71e3021da96d9d33"
        )
        expected_hash = (
            "00000001fb895a82973fca52938848908d6a6cb3c0dfb93995dc61020ced0a6b"
        )
        share_hash = stratum_ingress._calculate_pepepow_share_hash(
            bytes.fromhex(header_hex)
        )
        self.assertEqual(share_hash.hex(), expected_hash)

    def test_format_prevhash_for_stratum_word_swaps_live_capture(self):
        canonical_prevhash = (
            "00000001aa59f20d1eb2b2c8407ef1dcb707927fb908704a1908006726cb42fa"
        )
        expected_wire_prevhash = (
            "010000000df259aac8b2b21edcf17e407f9207b74a7008b967000819fa42cb26"
        )

        self.assertEqual(
            stratum_protocol.format_prevhash_for_stratum(canonical_prevhash),
            expected_wire_prevhash,
        )

    def test_notify_notification_word_swaps_prevhash_only_on_wire(self):
        canonical_prevhash = (
            "00000001aa59f20d1eb2b2c8407ef1dcb707927fb908704a1908006726cb42fa"
        )
        notify_message = stratum_protocol.notify_notification(
            job_id="job-123",
            prevhash=canonical_prevhash,
            coinb1="aa",
            coinb2="bb",
            merkle_branch=["cc" * 32],
            version="20004000",
            nbits="1d0487ce",
            ntime="69ee38d8",
            clean_jobs=True,
        )

        self.assertEqual(notify_message["method"], "mining.notify")
        self.assertEqual(
            notify_message["params"][1],
            "010000000df259aac8b2b21edcf17e407f9207b74a7008b967000819fa42cb26",
        )
        self.assertEqual(canonical_prevhash, "00000001aa59f20d1eb2b2c8407ef1dcb707927fb908704a1908006726cb42fa")

    def test_notify_notification_rejects_invalid_prevhash(self):
        with self.assertRaisesRegex(ValueError, "prevhash must be 64-character hex"):
            stratum_protocol.notify_notification(
                job_id="job-123",
                prevhash="abcd",
                coinb1="aa",
                coinb2="bb",
                merkle_branch=[],
                version="20004000",
                nbits="1d0487ce",
                ntime="69ee38d8",
                clean_jobs=True,
            )

    def test_share_hash_threshold_summary_uses_canonical_hash_order(self):
        canonical_hash = bytes.fromhex(
            "00000001fb895a82973fca52938848908d6a6cb3c0dfb93995dc61020ced0a6b"
        )
        summary = stratum_ingress._build_share_hash_threshold_summary(
            share_hash=canonical_hash,
            block_target_int=int("0f" * 32, 16),
            share_target_int=int(canonical_hash.hex(), 16),
        )
        self.assertTrue(summary["meetsShareTarget"])

    def test_pepepow_share_target_uses_pool_diff1_baseline(self):
        self.assertEqual(
            stratum_ingress.STRATUM_DIFF1_TARGET,
            int(
                "0000ffff00000000000000000000000000000000000000000000000000000000",
                16,
            ),
        )

    def test_pepepow_share_target_from_representative_difficulties(self):
        cases = {
            0.1: "0009fff600000000000000000000000000000000000000000000000000000000",
            0.2: "0004fffb00000000000000000000000000000000000000000000000000000000",
            3.2: "00004fffb0000000000000000000000000000000000000000000000000000000",
        }

        for difficulty, expected_target in cases.items():
            with self.subTest(difficulty=difficulty):
                target = stratum_ingress._share_target_from_difficulty(difficulty)

                self.assertEqual(f"{target:064x}", expected_target)

    def test_manual_share_difficulty_password_parser_accepts_supported_token_forms(self):
        sd_200_effective = 200.0 / 65536.0
        cases = {
            "sd=200": sd_200_effective,
            "x,sd=200": sd_200_effective,
            "workerpass sd=200": sd_200_effective,
            "sd=262.144": 0.004,
        }

        for password, expected in cases.items():
            with self.subTest(password=password):
                self.assertAlmostEqual(
                    stratum_ingress._manual_share_difficulty_from_password(password),
                    expected,
                )

    def test_manual_share_difficulty_password_parser_ignores_invalid_values(self):
        for password in ("sd=", "sd=abc", "sd=0", "sd=-1", "sd=nan", "sd=inf"):
            with self.subTest(password=password):
                self.assertIsNone(
                    stratum_ingress._manual_share_difficulty_from_password(password)
                )

    def test_manual_share_difficulty_password_parser_clamps_safe_bounds(self):
        self.assertEqual(
            stratum_ingress._manual_share_difficulty_from_password("sd=0.00000001"),
            stratum_ingress.MANUAL_SHARE_DIFFICULTY_MIN,
        )
        self.assertEqual(
            stratum_ingress._manual_share_difficulty_from_password("sd=1000000000000"),
            stratum_ingress.MANUAL_SHARE_DIFFICULTY_MAX,
        )

    def test_share_hash_threshold_summary_keeps_pool_share_target_distinct(self):
        block_target_int = int("00ff" + "00" * 30, 16)
        share_target_int = int("000f" + "00" * 30, 16)
        share_hash = (share_target_int - 1).to_bytes(32, "big")

        summary = stratum_ingress._build_share_hash_threshold_summary(
            share_hash=share_hash,
            block_target_int=block_target_int,
            share_target_int=share_target_int,
        )

        self.assertNotEqual(summary["shareTargetUsed"], summary["blockTargetUsed"])
        self.assertEqual(summary["shareTargetUsed"], f"{share_target_int:064x}")
        self.assertEqual(summary["blockTargetUsed"], f"{block_target_int:064x}")
        self.assertTrue(summary["meetsShareTarget"])
        self.assertTrue(summary["meetsBlockTarget"])

    def test_assess_share_hash_uses_job_assigned_difficulty_for_previous_job(self):
        tmp_path = Path(tempfile.mkdtemp())
        config = self._make_config(tmp_path)
        service = StratumIngressService(config)
        state = stratum_ingress.new_connection_state()
        state.extranonce1 = "aabbccdd"
        state.current_difficulty = 2.0

        class _Job:
            source = "daemon-template"
            assigned_difficulty = 1.0
            target_context = {"target": "00" * 31 + "01"}
            authoritative_context = {}
            template_anchor = "anchor"
            version = "20000000"
            prevhash = "00" * 32
            nbits = "1d00ffff"
            ntime = "01020304"
            coinb1 = "01"
            coinb2 = "ff"
            merkle_branch = ()
            preimage_context = {"source": "template-derived"}

        # hash is below diff=1 target but above diff=2 target
        share_hash = (
            stratum_ingress._share_target_from_difficulty(1.0) - 1
        ).to_bytes(32, "big")
        self.assertGreater(
            int.from_bytes(share_hash, "big"),
            stratum_ingress._share_target_from_difficulty(2.0),
        )

        with mock.patch.object(
            stratum_ingress,
            "_build_share_header_preimage",
            return_value=stratum_ingress.ShareHeaderPreimage(
                status="preimage-ready",
                reject_reason=None,
                header=b"\x00" * 80,
            ),
        ), mock.patch.object(
            stratum_ingress,
            "_calculate_pepepow_share_hash",
            return_value=share_hash,
        ):
            assessment = service._assess_share_hash(
                ["wallet.rig", "job-1", "00000001", "01020304", "00000000"],
                state=state,
                cached_job=_Job(),
                target_context_check=stratum_ingress.TargetContextCheck(
                    status="candidate-possible",
                    reject_reason=None,
                    candidate_possible=True,
                ),
            )

        self.assertEqual(assessment.status, "share-hash-valid")
        self.assertEqual(assessment.diagnostic["shareDifficultyUsed"], 1.0)

    def test_daemon_template_share_hash_uses_pool_share_target_not_block_target(self):
        tmp_path = Path(tempfile.mkdtemp())
        config = self._make_config(tmp_path)
        service = StratumIngressService(config)
        state = stratum_ingress.new_connection_state()
        state.extranonce1 = "aabbccdd"
        state.current_difficulty = 51.2
        share_target_int = stratum_ingress._share_target_from_difficulty(51.2)
        self.assertIsNotNone(share_target_int)
        block_target_int = share_target_int // 4

        class _Job:
            source = "daemon-template"
            assigned_difficulty = 51.2
            target_context = {"target": f"{block_target_int:064x}"}
            authoritative_context = {}
            template_anchor = "anchor"
            version = "20000000"
            prevhash = "00" * 32
            nbits = "1d00ffff"
            ntime = "01020304"
            coinb1 = "01"
            coinb2 = "ff"
            merkle_branch = ()
            preimage_context = {"source": "template-derived"}

        self.assertNotEqual(share_target_int, block_target_int)
        share_hash = (share_target_int - 1).to_bytes(32, "big")

        with mock.patch.object(
            stratum_ingress,
            "_build_share_header_preimage",
            return_value=stratum_ingress.ShareHeaderPreimage(
                status="preimage-ready",
                reject_reason=None,
                header=b"\x00" * 80,
            ),
        ), mock.patch.object(
            stratum_ingress,
            "_calculate_pepepow_share_hash",
            return_value=share_hash,
        ):
            assessment = service._assess_share_hash(
                ["wallet.rig", "job-1", "00000001", "01020304", "00000000"],
                state=state,
                cached_job=_Job(),
                target_context_check=stratum_ingress.TargetContextCheck(
                    status="candidate-possible",
                    reject_reason=None,
                    candidate_possible=True,
                ),
            )

        self.assertEqual(assessment.status, "share-hash-valid")
        self.assertTrue(assessment.diagnostic["meetsShareTarget"])
        self.assertFalse(assessment.diagnostic["meetsBlockTarget"])
        self.assertEqual(
            assessment.diagnostic["shareTargetUsed"],
            f"{share_target_int:064x}",
        )
        self.assertEqual(
            assessment.diagnostic["blockTargetUsed"],
            f"{block_target_int:064x}",
        )

    def test_daemon_template_block_candidate_uses_block_target_separately(self):
        tmp_path = Path(tempfile.mkdtemp())
        config = self._make_config(tmp_path)
        service = StratumIngressService(config)
        state = stratum_ingress.new_connection_state()
        state.extranonce1 = "aabbccdd"

        class _Job:
            source = "daemon-template"
            assigned_difficulty = 32768.0
            target_context = {
                "target": "00000004248e0000000000000000000000000000000000000000000000000000"
            }
            authoritative_context = {}
            template_anchor = "anchor"
            job_id = "job-1"
            version = "20000000"
            prevhash = "00" * 32
            nbits = "1d00ffff"
            ntime = "01020304"
            coinb1 = "01"
            coinb2 = "ff"
            merkle_branch = ()
            preimage_context = {"source": "template-derived"}

        block_target_int = int(_Job.target_context["target"], 16)
        share_target_int = stratum_ingress._share_target_from_difficulty(
            _Job.assigned_difficulty
        )
        self.assertIsNotNone(share_target_int)
        self.assertLess(share_target_int, block_target_int)
        share_hash = (block_target_int - 1).to_bytes(32, "big")

        with mock.patch.object(
            stratum_ingress,
            "_build_share_header_preimage",
            return_value=stratum_ingress.ShareHeaderPreimage(
                status="preimage-ready",
                reject_reason=None,
                header=b"\x00" * 80,
            ),
        ), mock.patch.object(
            stratum_ingress,
            "_calculate_pepepow_share_hash",
            return_value=share_hash,
        ), mock.patch.object(
            service,
            "_append_candidate_evidence",
        ):
            assessment = service._assess_share_hash(
                ["wallet.rig", "job-1", "00000001", "01020304", "00000000"],
                state=state,
                cached_job=_Job(),
                target_context_check=stratum_ingress.TargetContextCheck(
                    status="candidate-possible",
                    reject_reason=None,
                    candidate_possible=True,
                ),
            )

        self.assertEqual(assessment.status, "block-candidate")
        self.assertFalse(assessment.diagnostic["meetsShareTarget"])
        self.assertTrue(assessment.diagnostic["meetsBlockTarget"])

    def test_candidate_evidence_fields_verification(self):
        tmp_path = Path(tempfile.mkdtemp())
        config = self._make_config(tmp_path)
        service = StratumIngressService(config)
        state = stratum_ingress.new_connection_state()
        state.extranonce1 = "aabbccdd"

        class _Job:
            source = "daemon-template"
            assigned_difficulty = 32768.0
            target_context = {
                "target": "00000004248e0000000000000000000000000000000000000000000000000000",
                "height": 123456,
                "curtime": 1713225600,
                "bits": "1d00ffff",
            }
            authoritative_context = {}
            template_anchor = "anchor"
            job_id = "job-1"
            version = "20000000"
            prevhash = "00000001aa59f20d1eb2b2c8407ef1dcb707927fb908704a1908006726cb42fa"
            nbits = "1d00ffff"
            ntime = "01020304"
            coinb1 = "01"
            coinb2 = "ff"
            merkle_branch = ()
            preimage_context = {"source": "template-derived"}

        block_target_int = int(_Job.target_context["target"], 16)
        share_hash = (block_target_int - 1).to_bytes(32, "big")

        with mock.patch.object(
            stratum_ingress,
            "_build_share_header_preimage",
            return_value=stratum_ingress.ShareHeaderPreimage(
                status="preimage-ready",
                reject_reason=None,
                header=b"\x00" * 80,
            ),
        ), mock.patch.object(
            stratum_ingress,
            "_calculate_pepepow_share_hash",
            return_value=share_hash,
        ), mock.patch.object(
            template_jobs.TemplateJobManager,
            "latest_template_prevhash",
            new_callable=mock.PropertyMock,
            return_value="00000001aa59f20d1eb2b2c8407ef1dcb707927fb908704a1908006726cb42fa",
        ):
            assessment = service._assess_share_hash(
                ["wallet.rig", "job-1", "00000001", "01020304", "00000000"],
                state=state,
                cached_job=_Job(),
                target_context_check=stratum_ingress.TargetContextCheck(
                    status="candidate-possible",
                    reject_reason=None,
                    candidate_possible=True,
                ),
            )

        self.assertEqual(assessment.status, "block-candidate")
        self.assertTrue(service._candidate_event_log_path.exists())
        lines = service._candidate_event_log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        payload = json.loads(lines[0])

        self.assertEqual(payload["meetsBlockTarget"], True)
        self.assertEqual(payload["blockTargetUsed"], _Job.target_context["target"])
        self.assertEqual(payload["localComputedHash"], share_hash.hex())
        self.assertEqual(payload["localComputedHashReversed"], share_hash[::-1].hex())
        self.assertEqual(payload["localComputedHashInt"], int.from_bytes(share_hash, "big"))
        self.assertEqual(payload["blockTargetInt"], block_target_int)
        self.assertEqual(payload["candidateComparisonOrder"], "canonical-big-endian-target-compare")
        self.assertEqual(payload["bits"], "1d00ffff")
        self.assertEqual(payload["nbits"], "1d00ffff")
        self.assertEqual(payload["targetContext"]["height"], 123456)
        self.assertEqual(payload["targetContext"]["curtime"], 1713225600)
        self.assertEqual(payload["candidatePrevhash"], _Job.prevhash)
        self.assertEqual(payload["latestTemplatePrevhash"], "00000001aa59f20d1eb2b2c8407ef1dcb707927fb908704a1908006726cb42fa")
        self.assertEqual(payload["prevhashMatchesLatestTemplate"], True)

    def test_candidate_followup_defaults(self):
        result = pool_core_daemon_rpc.candidate_followup_defaults()
        self.assertEqual(result["followupStatus"], "not-checked")
        self.assertIsNone(result["followupCheckedAt"])
        self.assertIsNone(result["followupObservedHeight"])
        self.assertIsNone(result["followupObservedBlockHash"])
        self.assertIsNone(result["followupNote"])

    def test_candidate_followup_check_found(self):
        result = pool_core_daemon_rpc.check_candidate_followup(
            "ab" * 32,
            rpc_client=FollowupFoundRpcClient(),
        )
        self.assertEqual(result["followupStatus"], "match-found")
        self.assertEqual(result["followupObservedHeight"], 123456)
        self.assertEqual(result["followupObservedBlockHash"], "ab" * 32)
        self.assertEqual(
            result["followupNote"], "candidate-block-hash-found-on-local-chain"
        )
        self.assertIsInstance(result["followupCheckedAt"], str)

    def test_candidate_followup_inactive_block_is_not_a_chain_match(self):
        result = pool_core_daemon_rpc.check_candidate_followup(
            "ab" * 32,
            rpc_client=FollowupInactiveRpcClient(),
        )
        self.assertEqual(result["followupStatus"], "no-match-found")
        self.assertEqual(result["followupNote"], "candidate-block-hash-not-active-chain")
        self.assertIsNone(result["followupObservedHeight"])

    def test_candidate_followup_check_not_found(self):
        result = pool_core_daemon_rpc.check_candidate_followup(
            "cd" * 32,
            rpc_client=FollowupNotFoundRpcClient(),
        )
        self.assertEqual(result["followupStatus"], "no-match-found")
        self.assertIsNone(result["followupObservedHeight"])
        self.assertIsNone(result["followupObservedBlockHash"])
        self.assertEqual(
            result["followupNote"], "candidate-block-hash-not-found-on-local-chain"
        )

    def test_candidate_followup_check_error(self):
        result = pool_core_daemon_rpc.check_candidate_followup(
            "ef" * 32,
            rpc_client=FollowupErrorRpcClient(),
        )
        self.assertEqual(result["followupStatus"], "check-error")
        self.assertIsNone(result["followupObservedHeight"])
        self.assertIsNone(result["followupObservedBlockHash"])
        self.assertIn("connection refused", result["followupNote"])

    def test_daemon_rpc_http_json_error_surfaces_as_response_error(self):
        client = pool_core_daemon_rpc.DaemonRpcClient(
            rpc_url="http://127.0.0.1:8834",
            rpc_user="user",
            rpc_password="pass",
            timeout_seconds=5,
        )
        http_error = urllib.error.HTTPError(
            url="http://127.0.0.1:8834",
            code=500,
            msg="Internal Server Error",
            hdrs=None,
            fp=io.BytesIO(
                b'{"result":null,"error":{"code":-5,"message":"Block not found"},"id":1}'
            ),
        )

        with mock.patch.object(
            pool_core_daemon_rpc.urllib.request,
            "urlopen",
            side_effect=http_error,
        ):
            with self.assertRaises(DaemonRpcResponseError) as ctx:
                client.get_block_header("ab" * 32)

        self.assertIn("Block not found", str(ctx.exception))

    def test_build_candidate_outcome_event_defaults_to_submitted(self):
        candidate_event = {
            "timestamp": "2026-04-18T06:30:00Z",
            "jobId": "job-0000000000000000",
            "candidateBlockHash": "aa" * 32,
            "candidatePrepStatus": "candidate-prepared-complete",
            "submitblockRealSubmitStatus": "submit-sent",
            "submitblockAttempted": True,
            "submitblockSent": True,
            "submitblockSubmittedAt": "2026-04-18T06:31:00Z",
            "submitblockDaemonResult": None,
            "submitblockDaemonError": None,
            "submitblockDaemonAcceptedLikely": True,
        }

        payload = pool_core_daemon_rpc.build_candidate_outcome_event(candidate_event)

        self.assertEqual(payload["candidateOutcomeStatus"], "submitted")
        self.assertEqual(payload["followupStatus"], "not-checked")
        self.assertEqual(payload["candidateBlockHash"], "aa" * 32)
        self.assertEqual(payload["submitblockRealSubmitStatus"], "submit-sent")
        self.assertTrue(payload["submitblockAttempted"])
        self.assertTrue(payload["submitblockSent"])
        self.assertEqual(payload["submitblockSubmittedAt"], "2026-04-18T06:31:00Z")
        self.assertIsNone(payload["submitblockDaemonResult"])
        self.assertIsNone(payload["submitblockDaemonError"])
        self.assertTrue(payload["submitblockDaemonAcceptedLikely"])

    def test_build_candidate_outcome_event_maps_recorded_followup_states(self):
        candidate_event = {
            "timestamp": "2026-04-18T06:30:00Z",
            "jobId": "job-0000000000000000",
            "candidateBlockHash": "aa" * 32,
            "candidatePrepStatus": "candidate-prepared-complete",
            "submitblockRealSubmitStatus": "submit-sent",
        }
        expected_states = {
            "match-found": "chain-match-found",
            "no-match-found": "chain-match-not-found",
            "check-error": "check-error",
        }

        for followup_status, expected_outcome_status in expected_states.items():
            with self.subTest(followup_status=followup_status):
                payload = pool_core_daemon_rpc.build_candidate_outcome_event(
                    candidate_event,
                    {
                        "followupStatus": followup_status,
                        "followupCheckedAt": "2026-04-18T06:32:00Z",
                        "followupObservedHeight": 123456,
                        "followupObservedBlockHash": "bb" * 32,
                        "followupNote": "test-note",
                    },
                )

                self.assertEqual(
                    payload["candidateOutcomeStatus"], expected_outcome_status
                )
                self.assertEqual(payload["followupStatus"], followup_status)

    def test_summarize_submitblock_daemon_response_classifies_null_and_reject_string(self):
        self.assertEqual(
            stratum_ingress._summarize_submitblock_daemon_response(None),
            {
                "daemon_result": None,
                "daemon_error": None,
                "daemon_accepted_likely": True,
            },
        )
        self.assertEqual(
            stratum_ingress._summarize_submitblock_daemon_response("duplicate"),
            {
                "daemon_result": "duplicate",
                "daemon_error": None,
                "daemon_accepted_likely": False,
            },
        )

    def test_extract_template_outputs_ignores_empty_object(self):
        outputs = template_jobs._extract_template_outputs(
            {
                "masternode": {},
                "foundation": [
                    {
                        "script": "76a9143ec00d0d0e9a538b564d0bae64e1076d7ddd286688ac",
                        "amount": 0,
                    }
                ],
            }
        )
        self.assertEqual(
            outputs,
            [
                {
                    "amount": 0,
                    "script": "76a9143ec00d0d0e9a538b564d0bae64e1076d7ddd286688ac",
                    "kind": "foundation",
                }
            ],
        )

    def test_template_coinbase_uses_configured_pool_reward_wallet(self):
        raw_template = SuccessfulTemplateRpcClient().get_block_template()
        _coinb1, _coinb2, _branch, preimage_context, authoritative_context = (
            template_jobs._build_template_preimage_material(
                raw_template,
                current_time=raw_template["curtime"],
                pool_reward_address="PKTwq3nHNxwcVgDX4QwVxQGX5DYjJB8nho",
            )
        )

        first_output = authoritative_context["outputSummaries"][0]
        coinb2_bytes = bytes.fromhex(_coinb2)
        script_length = coinb2_bytes[13]
        serialized_first_output_script = coinb2_bytes[14 : 14 + script_length].hex()

        self.assertEqual(first_output["kind"], "pool-miner-reward")
        self.assertEqual(first_output["address"], "PKTwq3nHNxwcVgDX4QwVxQGX5DYjJB8nho")
        self.assertEqual(
            first_output["scriptHex"],
            "76a914774b5900d43b25b51476d00967a45f1d5daa4e1088ac",
        )
        self.assertEqual(serialized_first_output_script, first_output["scriptHex"])
        self.assertNotEqual(serialized_first_output_script, "51")
        self.assertNotIn("504b547771336e484e", serialized_first_output_script)
        self.assertFalse(first_output["placeholderScript"])
        self.assertFalse(preimage_context["placeholderPayout"])
        self.assertEqual(
            preimage_context["poolRewardAddress"],
            "PKTwq3nHNxwcVgDX4QwVxQGX5DYjJB8nho",
        )

    def test_append_candidate_followup_event_records_match_found(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            followup_path = tmp_path / "candidate-followup-events.jsonl"
            outcome_path = tmp_path / "candidate-outcome-events.jsonl"
            candidate_event = {
                "timestamp": "2026-04-18T06:30:00Z",
                "jobId": "job-0000000000000001",
                "templateAnchor": "anchor-1",
                "wallet": "wallet1",
                "worker": "rig01",
                "candidateBlockHash": "ab" * 32,
                "candidatePrepStatus": "candidate-prepared-complete",
                "submitblockRealSubmitStatus": "submit-sent",
            }
            followup = pool_core_daemon_rpc.check_candidate_followup(
                candidate_event["candidateBlockHash"],
                rpc_client=FollowupFoundRpcClient(),
            )
            payload = pool_core_daemon_rpc.append_candidate_followup_event(
                followup_path,
                candidate_event,
                followup,
                outcome_path=outcome_path,
            )

            self.assertEqual(payload["followupStatus"], "match-found")
            lines = followup_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            recorded = json.loads(lines[0])
            self.assertEqual(recorded["candidateBlockHash"], "ab" * 32)
            self.assertEqual(recorded["followupStatus"], "match-found")
            self.assertEqual(recorded["followupObservedHeight"], 123456)
            self.assertEqual(recorded["followupObservedBlockHash"], "ab" * 32)
            outcome_recorded = json.loads(
                outcome_path.read_text(encoding="utf-8").splitlines()[0]
            )
            self.assertEqual(
                outcome_recorded["candidateOutcomeStatus"], "chain-match-found"
            )
            self.assertEqual(outcome_recorded["followupStatus"], "match-found")

    def test_append_candidate_followup_event_records_no_match_found(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            followup_path = tmp_path / "candidate-followup-events.jsonl"
            candidate_event = {
                "timestamp": "2026-04-18T06:30:00Z",
                "jobId": "job-0000000000000002",
                "candidateBlockHash": "cd" * 32,
                "candidatePrepStatus": "candidate-prepared-complete",
                "submitblockRealSubmitStatus": "submit-disabled-flag-off",
            }
            followup = pool_core_daemon_rpc.check_candidate_followup(
                candidate_event["candidateBlockHash"],
                rpc_client=FollowupNotFoundRpcClient(),
            )
            payload = pool_core_daemon_rpc.append_candidate_followup_event(
                followup_path,
                candidate_event,
                followup,
            )

            self.assertEqual(payload["followupStatus"], "no-match-found")
            recorded = json.loads(followup_path.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(recorded["followupStatus"], "no-match-found")
            self.assertIsNone(recorded["followupObservedHeight"])
            self.assertIsNone(recorded["followupObservedBlockHash"])
            self.assertEqual(
                recorded["followupNote"],
                "candidate-block-hash-not-found-on-local-chain",
            )

    def test_append_candidate_followup_event_records_check_error(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            followup_path = tmp_path / "candidate-followup-events.jsonl"
            candidate_event = {
                "timestamp": "2026-04-18T06:30:00Z",
                "jobId": "job-0000000000000003",
                "candidateBlockHash": "ef" * 32,
                "candidatePrepStatus": "candidate-prepared-complete",
                "submitblockRealSubmitStatus": "submit-error",
            }
            followup = pool_core_daemon_rpc.check_candidate_followup(
                candidate_event["candidateBlockHash"],
                rpc_client=FollowupErrorRpcClient(),
            )
            payload = pool_core_daemon_rpc.append_candidate_followup_event(
                followup_path,
                candidate_event,
                followup,
            )

            self.assertEqual(payload["followupStatus"], "check-error")
            recorded = json.loads(followup_path.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(recorded["followupStatus"], "check-error")
            self.assertIn("connection refused", recorded["followupNote"])

    async def test_authorize_pushes_synthetic_difficulty_and_notify(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(
                tmp_path,
                synthetic_job_interval_seconds=30.0,
                stratum_vardiff_initial_difficulty=0.001,
                stratum_vardiff_min_difficulty=0.001,
            )
            config = replace(config, hashrate_assumed_share_difficulty=0.05)
            service = StratumIngressService(config)
            await service.start()

            reader = writer = None
            try:
                reader, writer = await self._open_client(service)
                subscribe_response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 1,
                        "method": "mining.subscribe",
                        "params": ["test-miner/1.0"],
                    },
                )
                subscriptions = subscribe_response["result"][0]
                self.assertEqual(
                    [entry[0] for entry in subscriptions],
                    [
                        "mining.set_difficulty",
                        "mining.notify",
                    ],
                )
                self.assertEqual(len({entry[1] for entry in subscriptions}), 1)
                self.assertEqual(subscribe_response["result"][2], 4)

                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": [
                                "PEPEPOW1KnownWalletAddress000000.rig01",
                                "x",
                            ],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                authorize_response = await self._read_json(reader)
                difficulty_message = await self._read_json(reader)
                notify_message = await self._read_json(reader)

                self.assertTrue(authorize_response["result"])
                self.assertEqual(difficulty_message["method"], "mining.set_difficulty")
                self.assertEqual(
                    difficulty_message["params"],
                    [98.304],
                )
                self.assertEqual(notify_message["method"], "mining.notify")
                self.assertEqual(len(notify_message["params"]), 9)
                self.assertTrue(notify_message["params"][8])
                issued_job = service._job_manager.get_job(notify_message["params"][0])
                self.assertIsNotNone(issued_job)
                self.assertEqual(
                    issued_job.assigned_difficulty,
                    0.0015,
                )

                submit_response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            notify_message["params"][0],
                            notify_message["params"][7],
                        ),
                    },
                )
                self.assertTrue(submit_response["result"])

                await self._wait_for(
                    lambda: len(self._read_share_events(config.activity_log_path)) == 1
                )
                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "windowReplaySequenceFloor"
                        )
                        == 1
                    )
                )

                share_lines = config.activity_log_path.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(share_lines), 1)
                share_event = json.loads(share_lines[0])
                self.assertEqual(
                    share_event["wallet"], "PEPEPOW1KnownWalletAddress000000"
                )
                self.assertEqual(share_event["worker"], "rig01")
                self.assertEqual(share_event["jobId"], notify_message["params"][0])
                self.assertEqual(
                    share_event["difficulty"],
                    0.0015,
                )
                self.assertEqual(share_event["jobStatus"], "current")
                self.assertTrue(share_event["syntheticWork"])
                self.assertFalse(share_event["blockchainVerified"])
                self.assertEqual(
                    share_event["shareValidationMode"], "structural-skeleton"
                )
                snapshot = self._load_json(config.activity_snapshot_output_path)
                active_sessions = snapshot["activeSessions"]
                self.assertEqual(len(active_sessions), 1)
                session = next(iter(active_sessions.values()))
                self.assertEqual(
                    session["effectiveShareDifficulty"],
                    0.0015,
                )
                self.assertEqual(session["minerWireDifficulty"], 98.304)
                self.assertEqual(session["difficultyScale"], 65536.0)

                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "windowReplaySequenceFloor"
                        )
                        == 1
                    )
                )
                activity_snapshot = self._load_json(config.activity_snapshot_output_path)
                self.assertEqual(
                    activity_snapshot["meta"]["syntheticJobMode"],
                    "synthetic-stratum-v1",
                )
                self.assertEqual(
                    activity_snapshot["meta"]["shareValidationMode"],
                    "structural-skeleton",
                )
                self.assertEqual(
                    activity_snapshot["meta"]["windowReplaySequenceFloor"],
                    1,
                )
                self.assertEqual(activity_snapshot["pool"]["activeMiners"], 1)
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_authorize_manual_share_difficulty_from_password(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(tmp_path)
            service = StratumIngressService(config)
            await service.start()

            reader = writer = None
            try:
                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 1,
                        "method": "mining.subscribe",
                        "params": ["test-miner/1.0"],
                    },
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": [
                                "PEPEPOW1KnownWalletAddress000000.rig01",
                                "x,sd=200",
                            ],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                authorize_response = await self._read_json(reader)
                difficulty_message = await self._read_json(reader)
                notify_message = await self._read_json(reader)

                self.assertTrue(authorize_response["result"])
                self.assertEqual(difficulty_message["method"], "mining.set_difficulty")
                self.assertEqual(difficulty_message["params"], [200.0])
                issued_job = service._job_manager.get_job(notify_message["params"][0])
                self.assertIsNotNone(issued_job)
                self.assertAlmostEqual(
                    issued_job.assigned_difficulty,
                    200.0 / 65536.0,
                )

                submit_response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            notify_message["params"][0],
                            notify_message["params"][7],
                        ),
                    },
                )
                self.assertTrue(submit_response["result"])

                await self._wait_for(
                    lambda: len(self._read_share_events(config.activity_log_path)) == 1
                )
                share_event = json.loads(
                    self._read_share_events(config.activity_log_path)[0]
                )
                self.assertEqual(
                    share_event["wallet"], "PEPEPOW1KnownWalletAddress000000"
                )
                self.assertEqual(share_event["worker"], "rig01")
                self.assertAlmostEqual(share_event["difficulty"], 200.0 / 65536.0)

            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_authorize_invalid_manual_share_difficulty_keeps_default_fixed_diff(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(tmp_path)
            service = StratumIngressService(config)
            await service.start()

            reader = writer = None
            try:
                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 1,
                        "method": "mining.subscribe",
                        "params": ["test-miner/1.0"],
                    },
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": [
                                "PEPEPOW1KnownWalletAddress000000.rig01",
                                "workerpass sd=bad",
                            ],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                self.assertTrue((await self._read_json(reader))["result"])
                difficulty_message = await self._read_json(reader)
                notify_message = await self._read_json(reader)

                self.assertEqual(difficulty_message["params"], [98.304])
                issued_job = service._job_manager.get_job(notify_message["params"][0])
                self.assertIsNotNone(issued_job)
                self.assertEqual(issued_job.assigned_difficulty, 0.0015)

            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_authorize_starts_at_vardiff_initial_difficulty_when_enabled(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(
                tmp_path,
                stratum_vardiff_enabled=True,
                stratum_vardiff_initial_difficulty=0.1,
            )
            service = StratumIngressService(config)
            await service.start()

            reader = writer = None
            try:
                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 1,
                        "method": "mining.subscribe",
                        "params": ["test-miner/1.0"],
                    },
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": [
                                "PEPEPOW1KnownWalletAddress000000.rig01",
                                "x",
                            ],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()
                with self.assertLogs("pepepow.stratum_ingress", level="INFO") as captured:
                    self.assertTrue((await self._read_json(reader))["result"])
                    difficulty_message = await self._read_json(reader)
                self.assertEqual(difficulty_message["method"], "mining.set_difficulty")
                self.assertEqual(difficulty_message["params"], [6553.6])
                combined_logs = "\n".join(captured.output)
                self.assertIn("Difficulty sent: session=", combined_logs)
                self.assertIn("remote=", combined_logs)
                self.assertIn("wallet=PEPEPOW1KnownWalletAddress000000", combined_logs)
                self.assertIn("worker=rig01", combined_logs)
                self.assertIn("effectiveShareDifficulty=0.1", combined_logs)
                self.assertIn("minerWireDifficulty=6553.6", combined_logs)
                self.assertIn("difficultyScale=65536.0", combined_logs)
                self.assertIn("reason=authorize-fixed", combined_logs)
                self.assertIn("vardiffEnabled=True", combined_logs)
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    def test_vardiff_fast_share_session_retargets_upward(self):
        service = StratumIngressService(
            self._make_config(Path(tempfile.mkdtemp()), stratum_vardiff_enabled=True)
        )
        state = stratum_ingress.new_connection_state()
        state.authorized_wallet = "walletA"
        state.authorized_worker = "rigA"
        state.current_difficulty = 0.1
        stats = SessionStats()
        start = datetime(2026, 4, 22, tzinfo=timezone.utc)

        message = None
        with self.assertLogs("pepepow.stratum_ingress", level="INFO") as captured:
            for index, offset in enumerate(range(0, 65, 5), start=1):
                stats.accepted_share_count = index
                stats.first_share_at = start
                message = service._maybe_update_vardiff(
                    state=state,
                    session_stats=stats,
                    observed_at=start + timedelta(seconds=offset),
                    sample_for_vardiff=True,
                )

        self.assertEqual(state.current_difficulty, 0.2)
        self.assertEqual(message["method"], "mining.set_difficulty")
        self.assertEqual(message["params"], [13107.2])
        combined_logs = "\n".join(captured.output)
        self.assertIn("Vardiff retarget: session=", combined_logs)
        self.assertIn("Difficulty sent: session=", combined_logs)
        self.assertIn("remote=unknown", combined_logs)
        self.assertIn("wallet=walletA", combined_logs)
        self.assertIn("worker=rigA", combined_logs)
        self.assertIn("effectiveShareDifficulty=0.2", combined_logs)
        self.assertIn("minerWireDifficulty=13107.2", combined_logs)
        self.assertIn("reason=vardiff-retarget", combined_logs)
        self.assertIn("vardiffEnabled=True", combined_logs)

    def test_vardiff_very_fast_gpu_session_retargets_up_within_target_window(self):
        service = StratumIngressService(
            self._make_config(
                Path(tempfile.mkdtemp()),
                stratum_vardiff_enabled=True,
                stratum_vardiff_initial_difficulty=0.0015,
                stratum_vardiff_min_difficulty=0.0015,
            )
        )
        state = stratum_ingress.new_connection_state()
        state.authorized = True
        state.current_difficulty = 0.0015
        stats = SessionStats()
        start = datetime(2026, 4, 22, tzinfo=timezone.utc)
        stats.vardiff_authorized_at = start
        stats.vardiff_last_retarget_at = start

        message = None
        for offset in range(16):
            message = service._maybe_update_vardiff(
                state=state,
                session_stats=stats,
                observed_at=start + timedelta(seconds=offset),
                sample_for_vardiff=True,
            )

        self.assertEqual(state.current_difficulty, 0.006)
        self.assertEqual(message["params"], [393.216])

    def test_vardiff_slow_share_session_retargets_downward(self):
        service = StratumIngressService(
            self._make_config(Path(tempfile.mkdtemp()), stratum_vardiff_enabled=True)
        )
        state = stratum_ingress.new_connection_state()
        state.current_difficulty = 0.1
        stats = SessionStats()
        start = datetime(2026, 4, 22, tzinfo=timezone.utc)

        message = None
        for index, offset in enumerate((0, 30, 60, 90), start=1):
            stats.accepted_share_count = index
            stats.first_share_at = start
            message = service._maybe_update_vardiff(
                state=state,
                session_stats=stats,
                observed_at=start + timedelta(seconds=offset),
                sample_for_vardiff=True,
            )

        self.assertEqual(state.current_difficulty, 0.05)
        self.assertEqual(message["params"], [3276.8])

    def test_vardiff_does_not_retarget_before_minimum_window_conditions(self):
        service = StratumIngressService(
            self._make_config(Path(tempfile.mkdtemp()), stratum_vardiff_enabled=True)
        )
        state = stratum_ingress.new_connection_state()
        state.current_difficulty = 0.1
        stats = SessionStats()
        start = datetime(2026, 4, 22, tzinfo=timezone.utc)

        for index, offset in enumerate((0, 5, 10, 15), start=1):
            stats.accepted_share_count = index
            stats.first_share_at = start
            message = service._maybe_update_vardiff(
                state=state,
                session_stats=stats,
                observed_at=start + timedelta(seconds=offset),
                sample_for_vardiff=True,
            )
            self.assertIsNone(message)

        self.assertEqual(state.current_difficulty, 0.1)

    def test_vardiff_low_difficulty_share_samples_can_retarget_upward(self):
        service = StratumIngressService(
            self._make_config(Path(tempfile.mkdtemp()), stratum_vardiff_enabled=True)
        )
        state = stratum_ingress.new_connection_state()
        state.current_difficulty = 0.1
        stats = SessionStats()
        start = datetime(2026, 4, 22, tzinfo=timezone.utc)

        message = None
        for offset in range(0, 65, 5):
            message = service._maybe_update_vardiff(
                state=state,
                session_stats=stats,
                observed_at=start + timedelta(seconds=offset),
                sample_for_vardiff=True,
            )

        self.assertEqual(stats.vardiff_sample_count, 13)
        self.assertEqual(state.current_difficulty, 0.2)
        self.assertEqual(message["params"], [13107.2])

    def test_vardiff_no_share_downshifts_with_cooldown_and_respects_minimum(self):
        service = StratumIngressService(
            self._make_config(
                Path(tempfile.mkdtemp()),
                stratum_vardiff_enabled=True,
                stratum_vardiff_initial_difficulty=0.1,
                stratum_vardiff_min_difficulty=0.025,
            )
        )
        state = stratum_ingress.new_connection_state()
        state.authorized = True
        state.current_difficulty = 0.1
        stats = SessionStats()
        start = datetime(2026, 4, 22, tzinfo=timezone.utc)
        stats.vardiff_authorized_at = start
        stats.vardiff_last_retarget_at = start

        self.assertFalse(
            service._maybe_downshift_vardiff_without_shares(
                state=state, session_stats=stats, observed_at=start + timedelta(seconds=29)
            )
        )
        self.assertTrue(
            service._maybe_downshift_vardiff_without_shares(
                state=state, session_stats=stats, observed_at=start + timedelta(seconds=30)
            )
        )
        self.assertEqual(state.current_difficulty, 0.05)
        self.assertFalse(
            service._maybe_downshift_vardiff_without_shares(
                state=state, session_stats=stats, observed_at=start + timedelta(seconds=44)
            )
        )
        self.assertTrue(
            service._maybe_downshift_vardiff_without_shares(
                state=state, session_stats=stats, observed_at=start + timedelta(seconds=45)
            )
        )
        self.assertEqual(state.current_difficulty, 0.025)
        self.assertFalse(
            service._maybe_downshift_vardiff_without_shares(
                state=state, session_stats=stats, observed_at=start + timedelta(seconds=60)
            )
        )

    def test_vardiff_manual_share_difficulty_is_not_idle_downshifted(self):
        service = StratumIngressService(
            self._make_config(Path(tempfile.mkdtemp()), stratum_vardiff_enabled=True)
        )
        state = stratum_ingress.new_connection_state()
        state.authorized = True
        state.current_difficulty = 0.1
        setattr(state, "_manual_share_difficulty_override", True)
        stats = SessionStats()
        start = datetime(2026, 4, 22, tzinfo=timezone.utc)
        stats.vardiff_authorized_at = start
        stats.vardiff_last_retarget_at = start

        self.assertFalse(
            service._maybe_downshift_vardiff_without_shares(
                state=state, session_stats=stats, observed_at=start + timedelta(seconds=90)
            )
        )
        self.assertEqual(state.current_difficulty, 0.1)

    def test_vardiff_retarget_next_notify_carries_new_assigned_difficulty(self):
        service = StratumIngressService(
            self._make_config(Path(tempfile.mkdtemp()), stratum_vardiff_enabled=True)
        )
        state = stratum_ingress.new_connection_state()
        state.current_difficulty = 0.1
        stats = SessionStats()
        start = datetime(2026, 4, 22, tzinfo=timezone.utc)

        for offset in range(0, 65, 5):
            service._maybe_update_vardiff(
                state=state,
                session_stats=stats,
                observed_at=start + timedelta(seconds=offset),
                sample_for_vardiff=True,
            )

        self.assertEqual(state.current_difficulty, 0.2)
        notify_message = service._new_notify_message(state)
        job_id = notify_message["params"][0]
        issued_job = service._job_manager.get_job(job_id)
        self.assertIsNotNone(issued_job)
        self.assertEqual(issued_job.assigned_difficulty, 0.2)

    async def test_vardiff_no_share_downshift_sends_difficulty_and_new_job(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            config = self._make_config(
                Path(tmp_dir),
                stratum_vardiff_enabled=True,
                stratum_vardiff_initial_difficulty=0.1,
                stratum_vardiff_min_difficulty=0.025,
                stratum_vardiff_target_share_interval_seconds=1.0,
            )
            service = StratumIngressService(config)
            await service.start()
            reader = writer = None
            try:
                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()
                self.assertTrue((await self._read_json(reader))["result"])
                initial_difficulty = await self._read_json(reader)
                initial_notify = await self._read_json(reader)
                self.assertEqual(initial_difficulty["params"], [6553.6])
                self.assertEqual(initial_notify["method"], "mining.notify")

                lowered_difficulty = await asyncio.wait_for(
                    self._read_json(reader), timeout=3.5
                )
                lowered_notify = await asyncio.wait_for(
                    self._read_json(reader), timeout=1.0
                )
                self.assertEqual(lowered_difficulty["method"], "mining.set_difficulty")
                self.assertEqual(lowered_difficulty["params"], [3276.8])
                self.assertEqual(lowered_notify["method"], "mining.notify")
                job = service._job_manager.get_job(lowered_notify["params"][0])
                self.assertIsNotNone(job)
                self.assertEqual(job.assigned_difficulty, 0.05)
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_notify_refresh_batches_difficulty_and_job_against_idle_downshift(self):
        class BlockingDrainWriter:
            def __init__(self):
                self.messages = []
                self.first_drain_started = asyncio.Event()
                self.release_first_drain = asyncio.Event()
                self.drain_count = 0

            def write(self, data):
                self.messages.append(json.loads(data.decode("utf-8")))

            async def drain(self):
                self.drain_count += 1
                if self.drain_count == 1:
                    self.first_drain_started.set()
                    await self.release_first_drain.wait()

            def is_closing(self):
                return False

        service = StratumIngressService(
            self._make_config(Path(tempfile.mkdtemp()), stratum_vardiff_enabled=True)
        )
        service._job_manager = mock.Mock(latest_template_anchor="new-anchor")
        service._wait_for_notify_wake = mock.AsyncMock(
            side_effect=["template-change", "stop"]
        )
        service._current_difficulty_notification = mock.Mock(
            return_value={"method": "mining.set_difficulty", "params": [0.1]}
        )
        service._new_notify_message = mock.Mock(
            return_value={
                "method": "mining.notify",
                "params": ["template-job", "prev", "c1", "c2", [], "v", "b", "t", True],
            }
        )
        service._append_notify_evidence = mock.Mock()
        service._remember_notify_debug_context = mock.Mock()

        state = stratum_protocol.new_connection_state()
        state.authorized = True
        state.current_difficulty = 0.1
        state.last_notified_anchor = "old-anchor"
        writer = BlockingDrainWriter()
        send_lock = asyncio.Lock()

        notify_task = asyncio.create_task(
            service._notify_loop(
                state, writer, send_lock, "127.0.0.1", asyncio.Event()
            )
        )
        downshift_started = asyncio.Event()

        async def send_idle_downshift_pair():
            state.current_difficulty = 0.05
            downshift_started.set()
            await service._send_messages(
                writer,
                send_lock,
                [
                    {"method": "mining.set_difficulty", "params": [0.05]},
                    {"method": "mining.notify", "params": ["idle-job"]},
                ],
                state=state,
                remote_address="127.0.0.1",
            )

        downshift_task = None
        try:
            await asyncio.wait_for(writer.first_drain_started.wait(), timeout=1.0)
            downshift_task = asyncio.create_task(send_idle_downshift_pair())
            await asyncio.wait_for(downshift_started.wait(), timeout=1.0)
            self.assertFalse(downshift_task.done())

            writer.release_first_drain.set()
            await asyncio.wait_for(
                asyncio.gather(notify_task, downshift_task), timeout=1.0
            )
        finally:
            writer.release_first_drain.set()
            for task in (notify_task, downshift_task):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(
                *(task for task in (notify_task, downshift_task) if task is not None),
                return_exceptions=True,
            )

        self.assertEqual(
            [
                (message["method"], message["params"][0])
                for message in writer.messages
            ],
            [
                ("mining.set_difficulty", 0.1),
                ("mining.notify", "template-job"),
                ("mining.set_difficulty", 0.05),
                ("mining.notify", "idle-job"),
            ],
        )

    async def test_handle_client_batches_dispatch_notifications(self):
        class FakeReader:
            def __init__(self):
                self._read = False

            def at_eof(self):
                return self._read

            async def readline(self):
                self._read = True
                return b'{"id":1,"method":"mining.authorize"}\n'

        class FakeWriter:
            def get_extra_info(self, name):
                return ("127.0.0.1", 12345)

            def close(self):
                pass

            async def wait_closed(self):
                pass

        service = StratumIngressService(self._make_config(Path(tempfile.mkdtemp())))
        response = {"id": 1, "result": True, "error": None}
        notifications = [
            {"method": "mining.set_difficulty", "params": [6553.6]},
            {"method": "mining.notify", "params": ["job-1"]},
        ]
        service._dispatch_line = mock.AsyncMock(
            return_value=stratum_ingress.DispatchResult(
                response=response,
                notifications=notifications,
            )
        )
        service._send_message = mock.AsyncMock()
        service._send_messages = mock.AsyncMock()
        service._flush_reject_log_summary = mock.Mock()

        await service._handle_client(FakeReader(), FakeWriter())

        service._send_message.assert_awaited_once()
        self.assertIs(service._send_message.await_args.args[2], response)
        service._send_messages.assert_awaited_once()
        self.assertIs(service._send_messages.await_args.args[2], notifications)

    async def test_template_refresh_success_logs_template_fields(self):
        config = self._make_config(
            Path(tempfile.mkdtemp()),
            template_mode="daemon-template",
        )
        manager = template_jobs.TemplateJobManager(
            config,
            rpc_client=SuccessfulTemplateRpcClient(),
        )

        with self.assertLogs("pepepow.template_jobs", level="INFO") as cm:
            await manager._refresh_once()

        payload = self._extract_structured_log(
            cm.output,
            "template-refresh-success ",
        )
        self.assertEqual(payload["previousblockhash"], "1" * 64)
        self.assertEqual(payload["height"], 123456)
        self.assertEqual(payload["curtime"], 1713225600)
        self.assertEqual(payload["fetchStatus"], "ok")
        self.assertIn("templateAnchor", payload)
        self.assertIn("fetchedAt", payload)
        self.assertIn("rpcLatencyMs", payload)

    async def test_new_notify_message_logs_job_issued_from_template(self):
        config = self._make_config(Path(tempfile.mkdtemp()), template_mode="daemon-template")
        service = StratumIngressService(
            config,
            rpc_client=SuccessfulTemplateRpcClient(),
        )
        await service._job_manager._refresh_once()
        state = stratum_ingress.new_connection_state()

        with self.assertLogs("pepepow.stratum_ingress", level="INFO") as cm:
            notify_message = service._new_notify_message(state)

        payload = self._extract_structured_log(
            cm.output,
            "job-issued-from-template ",
        )
        self.assertEqual(payload["jobId"], notify_message["params"][0])
        self.assertEqual(payload["prevhash"], "1" * 64)
        self.assertEqual(payload["height"], 123456)
        self.assertEqual(payload["curtime"], 1713225600)
        self.assertEqual(payload["previousJobId"], None)
        self.assertEqual(payload["replacedCurrentJob"], False)
        self.assertIn("templateAnchor", payload)
        self.assertIn("jobCreatedAt", payload)

    async def test_real_submit_stale_prevhash_logs_guard_timing(self):
        config = self._make_config(
            Path(tempfile.mkdtemp()),
            template_mode="daemon-template",
            enable_real_submitblock=True,
        )
        service = StratumIngressService(
            config,
            rpc_client=SuccessfulTemplateRpcClient(best_block_hash="2" * 64),
        )
        await service._job_manager._refresh_once()
        state = stratum_ingress.new_connection_state()
        notify_message = service._new_notify_message(state)
        cached_job = service._job_manager.get_job(notify_message["params"][0])
        self.assertIsNotNone(cached_job)

        with self.assertLogs("pepepow.stratum_ingress", level="INFO") as cm:
            status = service._maybe_submit_prepared_candidate(
                cached_job,
                {
                    "candidatePrepStatus": "candidate-prepared-complete",
                    "submitblockDryRunReady": True,
                    "submitblockPayloadHex": "00",
                    "submitblockRpcMethod": "submitblock",
                },
            )

        self.assertEqual(
            status["submitblockRealSubmitStatus"],
            "submit-skipped-stale-prevblk",
        )
        payload = self._extract_structured_log(
            cm.output,
            "submitblock-prevhash-guard ",
        )
        self.assertEqual(payload["jobId"], cached_job.job_id)
        self.assertEqual(payload["templateAnchor"], cached_job.template_anchor)
        self.assertEqual(payload["candidatePrevhash"], "1" * 64)
        self.assertEqual(payload["daemonBestBlockHash"], "2" * 64)
        self.assertEqual(payload["guardStatus"], "submit-skipped-stale-prevblk")
        self.assertEqual(payload["guardComparedField"], "submitblockJobPrevhash")
        self.assertEqual(payload["guardComparedValue"], "1" * 64)
        self.assertEqual(payload["guardMatchedBestBlock"], False)
        self.assertIsNone(payload["payloadPrevhash"])
        self.assertIsNone(payload["headerPrevhash"])
        self.assertEqual(payload["realSubmitEnabled"], True)
        self.assertIn("checkedAt", payload)
        self.assertIn("daemonBestBlockObservedAt", payload)
        self.assertIn("bestBlockHashRpcLatencyMs", payload)

    async def test_notify_evidence_records_tip_rollover_latency_fields(self):
        config = self._make_config(
            Path(tempfile.mkdtemp()),
            template_mode="daemon-template",
        )
        service = StratumIngressService(
            config,
            rpc_client=SequencedTemplateRpcClient(["1" * 64, "2" * 64]),
        )
        state = stratum_ingress.new_connection_state()

        await service._job_manager._refresh_once()
        first_notify = service._new_notify_message(state)
        service._append_notify_evidence(
            state=state,
            remote_address="127.0.0.1:3333",
            payload=first_notify,
        )

        await service._job_manager._refresh_once()
        with self.assertLogs("pepepow.stratum_ingress", level="INFO") as cm:
            second_notify = service._new_notify_message(state)
        service._append_notify_evidence(
            state=state,
            remote_address="127.0.0.1:3333",
            payload=second_notify,
        )

        log_payload = self._extract_structured_log(cm.output, "job-issued-from-template ")
        self.assertTrue(log_payload["tipTemplateChanged"])
        self.assertEqual(log_payload["previousJobId"], first_notify["params"][0])
        self.assertEqual(log_payload["previousJobPrevhash"], "1" * 64)
        self.assertEqual(log_payload["prevhash"], "2" * 64)
        self.assertIn("templateObservedAt", log_payload)
        self.assertIn("tipToJobCreatedDeltaMs", log_payload)

        records = [
            json.loads(line)
            for line in self._read_notify_evidence_events(config)
        ]
        self.assertEqual(len(records), 2)
        first_record, second_record = records
        self.assertNotIn("tipTemplateChanged", first_record)
        self.assertTrue(second_record["tipTemplateChanged"])
        self.assertEqual(second_record["previousJobId"], first_notify["params"][0])
        self.assertEqual(second_record["previousJobPrevhash"], "1" * 64)
        self.assertEqual(second_record["templatePrevhash"], "2" * 64)
        self.assertEqual(second_record["jobId"], second_notify["params"][0])
        self.assertIn("jobCreatedAt", second_record)
        self.assertIn("templateObservedAt", second_record)
        self.assertIn("tipToJobCreatedDeltaMs", second_record)
        self.assertIn("tipToNotifySentDeltaMs", second_record)
        notify_probe = service._notify_probe_for_job(state, second_notify["params"][0])
        self.assertIsNotNone(notify_probe)
        self.assertGreaterEqual(second_record["tipToJobCreatedDeltaMs"], 0)
        self.assertGreaterEqual(second_record["tipToNotifySentDeltaMs"], 0)
        self.assertEqual(
            second_record["tipToNotifySentDeltaMs"],
            stratum_ingress._delta_ms(
                notify_probe.template_observed_at,
                notify_probe.notify_sent_at,
            ),
        )

    def test_submit_validation_uses_newly_issued_job_difficulty_after_vardiff(self):
        service = StratumIngressService(
            self._make_config(Path(tempfile.mkdtemp()), stratum_vardiff_enabled=True)
        )
        state = stratum_ingress.new_connection_state()
        state.extranonce1 = "aabbccdd"
        state.current_difficulty = 0.2
        notify_message = service._new_notify_message(state)
        job_id = notify_message["params"][0]
        cached_job = service._job_manager.get_job(job_id)
        self.assertIsNotNone(cached_job)
        target_context = dict(cached_job.target_context)
        target_context["target"] = "00" * 31 + "01"
        cached_job = replace(
            cached_job,
            source="daemon-template",
            target_context=target_context,
        )

        share_hash = (
            stratum_ingress._share_target_from_difficulty(0.2) - 1
        ).to_bytes(32, "big")

        with mock.patch.object(
            stratum_ingress,
            "_build_share_header_preimage",
            return_value=stratum_ingress.ShareHeaderPreimage(
                status="preimage-ready",
                reject_reason=None,
                header=b"\x00" * 80,
            ),
        ), mock.patch.object(
            stratum_ingress,
            "_calculate_pepepow_share_hash",
            return_value=share_hash,
        ):
            assessment = service._assess_share_hash(
                ["wallet.rig", job_id, "00000001", "01020304", "00000000"],
                state=state,
                cached_job=cached_job,
                target_context_check=stratum_ingress.TargetContextCheck(
                    status="candidate-possible",
                    reject_reason=None,
                    candidate_possible=True,
                ),
            )

        self.assertEqual(assessment.diagnostic["shareDifficultyUsed"], 0.2)
        self.assertTrue(assessment.diagnostic["meetsShareTarget"])

    def test_vardiff_sample_predicate_allows_only_clean_low_difficulty_shares(self):
        class _Job:
            pass

        clean_low_diff = SubmitAssessment(
            job_status="current",
            submit_job_id="job-1",
            cached_job=_Job(),
            accepted=False,
            reject_reason="low-difficulty-share",
            target_validation_status="context-valid",
            share_hash_validation_status="low-difficulty-share",
            share_hash_valid=False,
        )
        self.assertTrue(stratum_ingress._counts_as_vardiff_sample(clean_low_diff))

        excluded = [
            replace(clean_low_diff, job_status="malformed", reject_reason="malformed-submit"),
            replace(clean_low_diff, job_status="unknown", reject_reason="unknown-job"),
            replace(clean_low_diff, job_status="stale", reject_reason="stale-job"),
            replace(clean_low_diff, target_validation_status="context-mismatch"),
            replace(clean_low_diff, cached_job=None),
            replace(clean_low_diff, duplicate_submit=True),
        ]
        for assessment in excluded:
            with self.subTest(
                job_status=assessment.job_status,
                reject_reason=assessment.reject_reason,
                target_validation_status=assessment.target_validation_status,
            ):
                self.assertFalse(stratum_ingress._counts_as_vardiff_sample(assessment))

    async def test_real_submitblock_enabled_logs_startup_warning(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(
                tmp_path,
                enable_real_submitblock=True,
            )
            service = StratumIngressService(config)
            with self.assertLogs("pepepow.stratum_ingress", level="WARNING") as captured:
                await service.start()
            try:
                self.assertTrue(
                    any(
                        "REAL submitblock ENABLED via PEPEPOW_ENABLE_REAL_SUBMITBLOCK=true"
                        in entry
                        for entry in captured.output
                    )
                )
            finally:
                await service.stop()

    async def test_authorized_connection_receives_periodic_notify_refresh(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(
                tmp_path,
                synthetic_job_interval_seconds=1.0,
            )
            service = StratumIngressService(config)
            await service.start()

            reader = writer = None
            try:
                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                authorize_response = await self._read_json(reader)
                first_notify = None
                for _ in range(2):
                    message = await self._read_json(reader)
                    if message.get("method") == "mining.notify":
                        first_notify = message
                self.assertTrue(authorize_response["result"])
                self.assertIsNotNone(first_notify)

                periodic_difficulty = await asyncio.wait_for(
                    self._read_json(reader), timeout=2.5
                )
                periodic_notify = await asyncio.wait_for(
                    self._read_json(reader), timeout=2.5
                )
                self.assertEqual(periodic_difficulty["method"], "mining.set_difficulty")
                self.assertEqual(periodic_notify["method"], "mining.notify")
                self.assertEqual(
                    periodic_difficulty["params"],
                    [98.304],
                )
                self.assertNotEqual(periodic_notify["params"][0], first_notify["params"][0])
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_authorized_connection_receives_immediate_notify_on_template_rollover(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            rpc_client = MutableTemplateRpcClient()
            config = self._make_config(
                tmp_path,
                synthetic_job_interval_seconds=30.0,
                template_mode="daemon-template",
                template_fetch_interval_seconds=0.05,
            )
            service = StratumIngressService(config, rpc_client=rpc_client)
            await service.start()

            reader = writer = None
            try:
                await self._wait_for(
                    lambda: service._job_manager.latest_template_anchor is not None,
                    timeout=1.0,
                )
                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                first_notify = await self._read_json(reader)
                first_job = service._job_manager.get_job(first_notify["params"][0])
                self.assertIsNotNone(first_job)
                self.assertEqual(first_job.prevhash, "1" * 64)

                rollover_started_at = asyncio.get_running_loop().time()
                rpc_client.set_prevhash("2" * 64)

                second_difficulty = await asyncio.wait_for(
                    self._read_json(reader), timeout=1.0
                )
                second_notify = await asyncio.wait_for(
                    self._read_json(reader), timeout=1.0
                )
                rollover_elapsed = asyncio.get_running_loop().time() - rollover_started_at

                self.assertEqual(second_difficulty["method"], "mining.set_difficulty")
                self.assertEqual(second_notify["method"], "mining.notify")
                self.assertLess(rollover_elapsed, 1.0)
                self.assertLess(rollover_elapsed, config.synthetic_job_interval_seconds)

                second_job = service._job_manager.get_job(second_notify["params"][0])
                self.assertIsNotNone(second_job)
                self.assertEqual(second_job.prevhash, "2" * 64)
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    def test_template_rollover_stale_prevblk_candidate_handling(self):
        tmp_path = Path(tempfile.mkdtemp())
        rpc_client = MutableTemplateRpcClient(prevhash="1" * 64)
        config = self._make_config(
            tmp_path,
            template_mode="daemon-template",
            enable_real_submitblock=False,
        )
        service = StratumIngressService(config, rpc_client=rpc_client)
        state = stratum_ingress.new_connection_state()
        state.extranonce1 = "aabbccdd"
        state.current_difficulty = 1.0

        # Step 1: Initialize first template and issue first job
        asyncio.run(service._job_manager._refresh_once())
        job_1_notify = service._new_notify_message(state)
        job_id_1 = job_1_notify["params"][0]
        job_1 = service._job_manager.get_job(job_id_1)
        self.assertIsNotNone(job_1)
        self.assertEqual(job_1.prevhash, "1" * 64)
        self.assertFalse(service._job_manager.is_stale_job(job_id_1))

        # Check clean_jobs=true is sent
        self.assertTrue(job_1_notify["params"][8])

        # Step 2: Roll over to second template
        rpc_client.set_prevhash("2" * 64)
        asyncio.run(service._job_manager._refresh_once())

        # Check: old job is now classified as stale!
        self.assertTrue(service._job_manager.is_stale_job(job_id_1))
        job_status_1 = stratum_ingress._classify_submit_job_id(
            job_id_1,
            current_job_id=state.current_job_id,
            previous_job_id=state.previous_job_id,
            cached_job=job_1,
            is_stale_job=service._job_manager.is_stale_job(job_id_1),
        )
        self.assertEqual(job_status_1, "stale")

        # Step 3: Issue second job on new template
        job_2_notify = service._new_notify_message(state)
        job_id_2 = job_2_notify["params"][0]
        job_2 = service._job_manager.get_job(job_id_2)
        self.assertIsNotNone(job_2)
        self.assertEqual(job_2.prevhash, "2" * 64)
        self.assertFalse(service._job_manager.is_stale_job(job_id_2))

        # Check clean_jobs=true is sent on rollover job too
        self.assertTrue(job_2_notify["params"][8])

        # Step 4: Simulate a block-target share submit on the old stale job (job_id_1)
        block_target_int = int("0f" * 32, 16)
        share_hash = (block_target_int - 1).to_bytes(32, "big")
        
        with mock.patch.object(
            stratum_ingress,
            "_build_share_header_preimage",
            return_value=stratum_ingress.ShareHeaderPreimage(
                status="preimage-ready",
                reject_reason=None,
                header=b"\x00" * 80,
            ),
        ), mock.patch.object(
            stratum_ingress,
            "_calculate_pepepow_share_hash",
            return_value=share_hash,
        ):
            assessment = service._assess_submit(
                ["wallet.rig", job_id_1, "00000001", job_1.ntime, "00000000"],
                state=state,
                login="wallet.rig",
                observed_at=datetime.now(timezone.utc),
            )

        # It must be rejected as stale-job
        self.assertFalse(assessment.accepted)
        self.assertEqual(assessment.reject_reason, "stale-job")
        # But it must have candidate possible outcome tracked
        self.assertEqual(assessment.target_validation_status, "candidate-possible")
        self.assertTrue(assessment.candidate_possible)
        self.assertEqual(assessment.share_hash_diagnostic["meetsBlockTarget"], True)
        # Verify freshness status records stale-prevblk
        self.assertEqual(assessment.share_hash_diagnostic["candidate_freshness"], "stale-prevblk")
        self.assertEqual(assessment.share_hash_diagnostic["submitblockRealSubmitStatus"], "submit-skipped-stale-prevblk")

        # Step 5: Simulate a block-target share submit on the latest job (job_id_2)
        with mock.patch.object(
            stratum_ingress,
            "_build_share_header_preimage",
            return_value=stratum_ingress.ShareHeaderPreimage(
                status="preimage-ready",
                reject_reason=None,
                header=b"\x00" * 80,
            ),
        ), mock.patch.object(
            stratum_ingress,
            "_calculate_pepepow_share_hash",
            return_value=share_hash,
        ):
            assessment_2 = service._assess_submit(
                ["wallet.rig", job_id_2, "00000001", job_2.ntime, "00000000"],
                state=state,
                login="wallet.rig",
                observed_at=datetime.now(timezone.utc),
            )

        # It is accepted as valid share, and records candidate possible
        self.assertTrue(assessment_2.accepted)
        self.assertEqual(assessment_2.target_validation_status, "candidate-possible")
        self.assertTrue(assessment_2.candidate_possible)
        self.assertEqual(assessment_2.share_hash_diagnostic["meetsBlockTarget"], True)
        # Since real submit block is disabled, status should be submit-disabled-flag-off
        self.assertEqual(assessment_2.share_hash_diagnostic["submitblockRealSubmitStatus"], "submit-disabled-flag-off")
        # Freshness must be fresh
        self.assertEqual(assessment_2.share_hash_diagnostic["candidate_freshness"], "fresh")


    async def test_authorized_connection_does_not_wake_notify_loop_for_unchanged_template(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            rpc_client = MutableTemplateRpcClient()
            config = self._make_config(
                tmp_path,
                synthetic_job_interval_seconds=30.0,
                template_mode="daemon-template",
                template_fetch_interval_seconds=0.05,
            )
            service = StratumIngressService(config, rpc_client=rpc_client)
            await service.start()

            reader = writer = None
            try:
                await self._wait_for(
                    lambda: service._job_manager.latest_template_anchor is not None,
                    timeout=1.0,
                )
                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                await self._read_json(reader)

                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(self._read_json(reader), timeout=0.3)
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_legacy_clean_jobs_encoding_honors_toggle(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(
                tmp_path,
                stratum_notify_clean_jobs_legacy=True,
            )
            service = StratumIngressService(config)
            await service.start()

            reader = writer = None
            try:
                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)  # authorize response
                await self._read_json(reader)  # set_difficulty
                notify_message = await self._read_json(reader)

                self.assertEqual(notify_message["method"], "mining.notify")
                # When legacy toggle is ON, clean_jobs (params[8]) should be 1, not True
                self.assertIsInstance(notify_message["params"][8], int)
                self.assertEqual(notify_message["params"][8], 1)
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_daemon_template_mode_populates_job_cache_and_status(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(
                tmp_path,
                template_mode="daemon-template",
                template_fetch_interval_seconds=5.0,
            )
            service = StratumIngressService(
                config,
                rpc_client=SuccessfulTemplateRpcClient(),
            )
            await service.start()

            reader = writer = None
            try:
                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "templateFetchStatus"
                        )
                        == "ok"
                    )
                )

                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)
                job_id = notify_message["params"][0]
                cached_job = stratum_ingress._apply_daemon_template_coinbase_dialect(
                    service._job_manager.get_job(job_id)
                )
                assert cached_job is not None
                target_context = dict(cached_job.target_context)
                target_context["target"] = "0" * 63 + "1"
                service._job_manager._jobs[job_id] = replace(
                    cached_job,
                    target_context=target_context,
                )

                self.assertEqual(notify_message["method"], "mining.notify")
                self.assertEqual(notify_message["params"][1], "11111111" * 8)
                self.assertNotEqual(
                    notify_message["params"][2], stratum_ingress.SYNTHETIC_COINB1
                )
                self.assertNotEqual(
                    notify_message["params"][3], stratum_ingress.SYNTHETIC_COINB2
                )
                self.assertEqual(len(notify_message["params"][4]), 1)
                self.assertEqual(notify_message["params"][6], "1c0ffff0")
                self.assertEqual(notify_message["params"][7], "661dbf80")

                submit_response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            notify_message["params"][0],
                            notify_message["params"][7],
                        ),
                    },
                )
                self.assertIsNone(submit_response["result"])
                self.assertEqual(
                    submit_response["error"],
                    [23, "Low difficulty share", None],
                )

                await self._wait_for(
                    lambda: len(self._read_share_events(config.activity_log_path)) == 1
                )
                share_event = json.loads(self._read_share_events(config.activity_log_path)[0])
                self.assertFalse(share_event["accepted"])
                self.assertEqual(share_event["status"], "rejected")
                self.assertEqual(share_event["jobSource"], "daemon-template")
                self.assertFalse(share_event["syntheticWork"])
                self.assertIsNotNone(share_event["templateAnchor"])
                self.assertEqual(share_event["targetContext"]["bits"], "1c0ffff0")
                self.assertEqual(
                    share_event["preimageContext"]["source"], "template-derived"
                )
                self.assertEqual(
                    share_event["preimageContext"]["merkleBranchLength"], 1
                )
                self.assertEqual(
                    share_event["targetValidationStatus"], "context-valid"
                )
                self.assertFalse(share_event["candidatePossible"])
                self.assertEqual(
                    share_event["shareHashValidationStatus"], "low-difficulty-share"
                )
                self.assertFalse(share_event["shareHashValid"])
                self.assertFalse(share_event["countsAsAcceptedShare"])
                self.assertFalse(
                    share_event["shareHashDiagnostic"]["meetsShareTarget"]
                )
                self.assertFalse(
                    share_event["shareHashDiagnostic"]["meetsBlockTarget"]
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["blockTargetUsed"],
                    "0" * 63 + "1",
                )
                self.assertIsInstance(
                    share_event["shareHashDiagnostic"]["shareTargetUsed"], str
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["comparisonStage"],
                    "share-hash-compare",
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["reasonCode"],
                    "low-difficulty-share",
                )
                self.assertIsInstance(
                    share_event["shareHashDiagnostic"]["localComputedHash"], str
                )
                local_hash = share_event["shareHashDiagnostic"]["localComputedHash"]
                reversed_local_hash = bytes.fromhex(local_hash)[::-1].hex()
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["localComputedHashReversed"],
                    reversed_local_hash,
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["localComputedHashOrder"],
                    "canonical-big-endian-target-compare",
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["inputSummary"]["ntime"],
                    notify_message["params"][7],
                )
                # refinedReasonCode and related structural fields are only present for
                # structural mismatches (header80-mismatch). For low-difficulty-share,
                # we don't expect them.
                self.assertNotIn(
                    "refinedReasonCode", share_event["shareHashDiagnostic"]
                )
                self.assertNotIn(
                    "observedHeaderAvailable", share_event["shareHashDiagnostic"]
                )
                self.assertNotIn(
                    "header80ObservedHex", share_event["shareHashDiagnostic"]
                )
                self.assertNotIn(
                    "header80ExpectedHex", share_event["shareHashDiagnostic"]
                )
                self.assertIsInstance(
                    share_event["shareHashDiagnostic"]["localComputedHash"], str
                )
                self.assertNotIn(
                    "refinedMerkleReasonCode", share_event["shareHashDiagnostic"]
                )
                self.assertNotIn(
                    "merkleRootExpected", share_event["shareHashDiagnostic"]
                )
                # No heavy structural probe is expected for simple low-difficulty shares
                self.assertEqual(len(self._read_share_hash_probe_events(config)), 0)
                activity_snapshot = self._load_json(config.activity_snapshot_output_path)
                self.assertEqual(
                    activity_snapshot["meta"]["submitShareHashValidationCounts"][
                        "low-difficulty-share"
                    ],
                    1,
                )
                self.assertEqual(
                    activity_snapshot["jobs"]["active"][0]["preimageContext"][
                        "source"
                    ],
                    "template-derived",
                )
                await self._wait_for(
                    lambda: self._load_json(config.activity_snapshot_output_path)
                    .get("miners", {})
                    .get("PEPEPOW1KnownWalletAddress000000", {})
                    .get("summary", {})
                    .get("rejectedShares")
                    == 1
                )
                activity_snapshot = self._load_json(config.activity_snapshot_output_path)
                wallet_summary = activity_snapshot["miners"][
                    "PEPEPOW1KnownWalletAddress000000"
                ]["summary"]
                self.assertEqual(wallet_summary["acceptedShares"], 0)
                self.assertEqual(wallet_summary["rejectedShares"], 1)
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    def test_daemon_template_notify_context_matches_submit_time_reconstruction(self):
        raw_template = SuccessfulTemplateRpcClient().get_block_template()
        fetched_at = stratum_ingress.utc_now()
        snapshot = template_jobs._parse_block_template(
            raw_template,
            fetched_at=fetched_at,
        )
        job = template_jobs.JobRecord(
            job_id="job-0000000000000001",
            template_anchor=snapshot.template_anchor,
            assigned_difficulty=1e-08,
            target_context=snapshot.target_context,
            created_at=fetched_at,
            expires_at=fetched_at,
            stale_basis="test",
            source="daemon-template",
            prevhash=snapshot.prevhash,
            version=snapshot.version,
            nbits=snapshot.nbits,
            ntime=snapshot.ntime,
            coinb1=snapshot.coinb1,
            coinb2=snapshot.coinb2,
            merkle_branch=snapshot.merkle_branch,
            preimage_context=snapshot.preimage_context,
            authoritative_context=snapshot.authoritative_context,
        )

        extranonce1 = "aabbccdd"
        extranonce2 = "00000001"
        nonce = "11223344"
        preimage = stratum_ingress._build_share_header_preimage(
            job,
            extranonce1=extranonce1,
            extranonce2=extranonce2,
            ntime=job.ntime,
            nonce=nonce,
        )

        self.assertEqual(preimage.status, "preimage-ready")
        assert preimage.header is not None
        coinbase_hex = f"{job.coinb1}{extranonce1}{extranonce2}{job.coinb2}"
        coinbase_hash = stratum_ingress._double_sha256(bytes.fromhex(coinbase_hex))
        self.assertEqual(
            preimage.header[36:68],
            stratum_ingress._apply_merkle_branch(coinbase_hash, job.merkle_branch),
        )

        authoritative_reference = (
            stratum_ingress._build_independent_authoritative_header80_reference(
                job,
                extranonce1_hex=extranonce1,
                extranonce2_hex=extranonce2,
                ntime_hex=job.ntime,
                nonce_hex=nonce,
            )
        )
        self.assertIsNotNone(authoritative_reference)
        assert authoritative_reference is not None
        self.assertEqual(preimage.header.hex(), authoritative_reference["header80"].hex())
        self.assertEqual(
            stratum_ingress._calculate_pepepow_share_hash(preimage.header).hex(),
            authoritative_reference["shareHash"],
        )

    def test_pepew_tagged_coinbase_dialect_shapes_script_sig(self):
        raw_template = SuccessfulTemplateRpcClient().get_block_template()
        fetched_at = stratum_ingress.utc_now()
        snapshot = template_jobs._parse_block_template(
            raw_template,
            fetched_at=fetched_at,
        )
        job = template_jobs.JobRecord(
            job_id="job-0000000000000001",
            template_anchor=snapshot.template_anchor,
            assigned_difficulty=1e-08,
            target_context=snapshot.target_context,
            created_at=fetched_at,
            expires_at=fetched_at,
            stale_basis="test",
            source="daemon-template",
            prevhash=snapshot.prevhash,
            version=snapshot.version,
            nbits=snapshot.nbits,
            ntime=snapshot.ntime,
            coinb1=snapshot.coinb1,
            coinb2=snapshot.coinb2,
            merkle_branch=snapshot.merkle_branch,
            preimage_context=snapshot.preimage_context,
            authoritative_context=snapshot.authoritative_context,
        )

        job = stratum_ingress._apply_daemon_template_coinbase_dialect(job)

        extranonce1 = "aabbccdd"
        extranonce2 = "00000001"
        full_coinbase = bytes.fromhex(f"{job.coinb1}{extranonce1}{extranonce2}{job.coinb2}")
        coinb1_bytes = bytes.fromhex(job.coinb1)
        script_length_offset = stratum_ingress._script_length_varint_offset(coinb1_bytes)
        declared_script_length, script_start = stratum_ingress._decode_varint_at(
            full_coinbase, script_length_offset
        )
        assert declared_script_length is not None
        script_sig = full_coinbase[script_start : script_start + declared_script_length]
        self.assertGreaterEqual(declared_script_length, 32)
        self.assertEqual(declared_script_length, len(script_sig))
        self.assertIn(b"/PEPEPOW/", script_sig)
        self.assertIn(b"\x06PEPEW/", script_sig)
        self.assertTrue(bytes.fromhex(job.coinb2).startswith(b"/PEPEPOW/\xff\xff\xff\xff"))

    def test_pepew_tagged_coinbase_submit_reconstruction_uses_issued_bytes(self):
        raw_template = SuccessfulTemplateRpcClient().get_block_template()
        fetched_at = stratum_ingress.utc_now()
        snapshot = template_jobs._parse_block_template(
            raw_template,
            fetched_at=fetched_at,
        )
        job = template_jobs.JobRecord(
            job_id="job-0000000000000001",
            template_anchor=snapshot.template_anchor,
            assigned_difficulty=1e-08,
            target_context=snapshot.target_context,
            created_at=fetched_at,
            expires_at=fetched_at,
            stale_basis="test",
            source="daemon-template",
            prevhash=snapshot.prevhash,
            version=snapshot.version,
            nbits=snapshot.nbits,
            ntime=snapshot.ntime,
            coinb1=snapshot.coinb1,
            coinb2=snapshot.coinb2,
            merkle_branch=snapshot.merkle_branch,
            preimage_context=snapshot.preimage_context,
            authoritative_context=snapshot.authoritative_context,
        )
        job = stratum_ingress._apply_daemon_template_coinbase_dialect(job)

        extranonce1 = "aabbccdd"
        extranonce2 = "00000001"
        nonce = "11223344"
        preimage = stratum_ingress._build_share_header_preimage(
            job,
            extranonce1=extranonce1,
            extranonce2=extranonce2,
            ntime=job.ntime,
            nonce=nonce,
        )

        self.assertEqual("preimage-ready", preimage.status)
        assert preimage.header is not None
        issued_coinbase_hex = f"{job.coinb1}{extranonce1}{extranonce2}{job.coinb2}"
        issued_coinbase_hash = stratum_ingress._double_sha256(
            bytes.fromhex(issued_coinbase_hex)
        )
        self.assertEqual(
            preimage.header[36:68],
            stratum_ingress._apply_merkle_branch(issued_coinbase_hash, job.merkle_branch),
        )
        notify_digest = stratum_ingress._job_cache_digest(
            prevhash=stratum_protocol.format_prevhash_for_stratum(job.prevhash),
            coinb1=job.coinb1,
            coinb2=job.coinb2,
            merkle_branch=list(job.merkle_branch),
            version=job.version,
            nbits=job.nbits,
            ntime=job.ntime,
        )
        submit_digest = stratum_ingress._job_cache_digest(
            prevhash=stratum_protocol.format_prevhash_for_stratum(job.prevhash),
            coinb1=job.coinb1,
            coinb2=job.coinb2,
            merkle_branch=list(job.merkle_branch),
            version=job.version,
            nbits=job.nbits,
            ntime=job.ntime,
        )
        self.assertEqual(notify_digest, submit_digest)

        authoritative_reference = (
            stratum_ingress._build_independent_authoritative_header80_reference(
                job,
                extranonce1_hex=extranonce1,
                extranonce2_hex=extranonce2,
                ntime_hex=job.ntime,
                nonce_hex=nonce,
            )
        )
        self.assertIsNotNone(authoritative_reference)
        assert authoritative_reference is not None
        self.assertEqual(preimage.header.hex(), authoritative_reference["header80"].hex())

    def test_swap_prevhash_words_for_pepew_header_matches_reference_fixture(self):
        prevhash_raw = (
            "0000000024df37e3b378995b8dbebe2a43e918bbb678e4b388f51fe572d1910f"
        )
        self.assertEqual(
            stratum_ingress._swap_prevhash_words_for_pepew_header(prevhash_raw),
            "00000000e337df245b9978b32abebe8dbb18e943b3e478b6e51ff5880f91d172",
        )

    def test_swap_prevhash_words_for_pepew_header_rejects_non_32_byte_hex(self):
        with self.assertRaisesRegex(ValueError, "prevhash must be 64-character hex"):
            stratum_ingress._swap_prevhash_words_for_pepew_header("abcd")

    def test_daemon_template_preimage_prevhash_matches_reference_cpu_miner_fixture(self):
        job = type("FixtureJob", (), {})()
        job.version = "20004000"
        job.prevhash = (
            "0000000024df37e3b378995b8dbebe2a43e918bbb678e4b388f51fe572d1910f"
        )
        job.nbits = "1d02f8fc"
        job.ntime = "69fdb5d9"
        job.coinb1 = (
            "01000000010000000000000000000000000000000000000000000000000000000000000000"
            "ffffffff2103fc0f4404d9b5fd690650455045572f"
        )
        job.coinb2 = (
            "2f50455045504f572fffffffff038058b0b86d000000015180b9ad143b00000019"
            "76a91438e620c08839f0c964b193e1e283f3f4ecf1f0c088ac00ba1dd20500000019"
            "76a9146442e3eb21eca73b2237eb45eed1f25e83a0a88488ac00000000"
        )
        job.merkle_branch = []
        reference_header80 = (
            "004000200f91d172e51ff588b3e478b6bb18e9432abebe8d5b9978b3e337df24"
            "00000000225d252e70ccec9367447afec5a3dd480a43babf2ae84ebe5f4df4f1"
            "b2a03330d9b5fd69fcf8021d00001d3e"
        )

        preimage = stratum_ingress._build_share_header_preimage(
            job,
            extranonce1="78da73ab",
            extranonce2="00000000",
            ntime="69fdb5d9",
            nonce="3e1d0000",
            prevhash_header_hex=(
                "72d1910f88f51fe5b678e4b343e918bb8dbebe2ab378995b24df37e300000000"
            ),
        )

        self.assertEqual(preimage.status, "preimage-ready")
        assert preimage.header is not None
        self.assertEqual(preimage.header.hex(), reference_header80)

        fallback_preimage = stratum_ingress._build_share_header_preimage(
            job,
            extranonce1="78da73ab",
            extranonce2="00000000",
            ntime="69fdb5d9",
            nonce="3e1d0000",
        )
        self.assertEqual(fallback_preimage.status, "preimage-ready")
        assert fallback_preimage.header is not None
        self.assertEqual(fallback_preimage.header.hex(), reference_header80)

    async def test_daemon_template_share_event_exports_resolved_target_validation_status(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(
                tmp_path,
                template_mode="daemon-template",
                template_fetch_interval_seconds=5.0,
            )
            service = StratumIngressService(
                config,
                rpc_client=SuccessfulTemplateRpcClient(),
            )
            await service.start()

            reader = writer = None
            try:
                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "templateFetchStatus"
                        )
                        == "ok"
                    )
                )

                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)
                job_id = notify_message["params"][0]
                cached_job = stratum_ingress._apply_daemon_template_coinbase_dialect(
                    service._job_manager.get_job(job_id)
                )
                assert cached_job is not None
                target_context = dict(cached_job.target_context)
                target_context["target"] = "0" * 63 + "1"
                service._job_manager._jobs[job_id] = replace(
                    cached_job,
                    target_context=target_context,
                )

                submit_response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            notify_message["params"][0],
                            notify_message["params"][7],
                        ),
                    },
                )
                self.assertFalse(submit_response["result"])

                await self._wait_for(
                    lambda: len(self._read_share_events(config.activity_log_path)) == 1
                )
                share_event = json.loads(self._read_share_events(config.activity_log_path)[0])
                self.assertEqual(share_event["targetValidationStatus"], "context-valid")
                self.assertFalse(share_event["candidatePossible"])
                self.assertFalse(share_event["shareHashDiagnostic"]["meetsBlockTarget"])
                self.assertEqual(
                    share_event["candidatePossible"],
                    share_event["shareHashDiagnostic"]["meetsBlockTarget"],
                )
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_submit_with_share_hash_valid_is_classified_without_rejection(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            rpc_client = SuccessfulTemplateRpcClient()
            config = self._make_config(
                tmp_path,
                template_mode="daemon-template",
                template_fetch_interval_seconds=5.0,
            )
            service = StratumIngressService(
                config,
                rpc_client=rpc_client,
            )
            await service.start()

            reader = writer = None
            try:
                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "templateFetchStatus"
                        )
                        == "ok"
                    )
                )

                reader, writer = await self._open_client(service)
                subscribe_response = await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)
                job_id = notify_message["params"][0]
                cached_job = stratum_ingress._apply_daemon_template_coinbase_dialect(
                    service._job_manager.get_job(job_id)
                )
                assert cached_job is not None
                target_context = dict(cached_job.target_context)
                target_context["target"] = "f" * 64
                service._job_manager._jobs[job_id] = replace(
                    cached_job,
                    target_context=target_context,
                )

                submit_response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            job_id,
                            notify_message["params"][7],
                        ),
                    },
                )
                self.assertTrue(submit_response["result"])

                await self._wait_for(
                    lambda: len(self._read_share_events(config.activity_log_path)) == 1
                )
                share_event = json.loads(self._read_share_events(config.activity_log_path)[0])
                self.assertTrue(share_event["accepted"])
                self.assertEqual(share_event["status"], "accepted")
                self.assertEqual(
                    share_event["shareHashValidationStatus"], "block-candidate"
                )
                self.assertTrue(share_event["shareHashValid"])
                self.assertFalse(
                    share_event["shareHashDiagnostic"]["meetsShareTarget"]
                )
                self.assertTrue(
                    share_event["shareHashDiagnostic"]["meetsBlockTarget"]
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["candidatePrepStatus"],
                    "candidate-prepared-complete",
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["localComputedHashOrder"],
                    "canonical-big-endian-target-compare",
                )
                self.assertIsInstance(
                    share_event["shareHashDiagnostic"]["shareTargetUsed"], str
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["localComputedHashReversed"],
                    bytes.fromhex(
                        share_event["shareHashDiagnostic"]["localComputedHash"]
                    )[::-1].hex(),
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["blockTargetUsed"],
                    "f" * 64,
                )
                self.assertIsInstance(
                    share_event["shareHashDiagnostic"]["candidateArtifact"][
                        "candidateBlockHex"
                    ],
                    str,
                )
                self.assertTrue(
                    share_event["shareHashDiagnostic"]["candidateArtifact"][
                        "completeEnoughForFutureSubmitblock"
                    ]
                )
                self.assertTrue(
                    share_event["shareHashDiagnostic"]["submitblockDryRunReady"]
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["submitblockDryRunStatus"],
                    "dry-run-prepared-complete",
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["submitblockRpcMethod"],
                    "submitblock",
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["submitblockPayloadHex"],
                    share_event["shareHashDiagnostic"]["candidateArtifact"][
                        "candidateBlockHex"
                    ],
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["submitblockPayloadHash"],
                    share_event["shareHashDiagnostic"]["candidateArtifact"][
                        "candidateBlockHash"
                    ],
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["submitblockPayloadBytes"],
                    len(
                        bytes.fromhex(
                            share_event["shareHashDiagnostic"]["candidateArtifact"][
                                "candidateBlockHex"
                            ]
                        )
                    ),
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["submitblockRpcParams"],
                    [
                        share_event["shareHashDiagnostic"]["candidateArtifact"][
                            "candidateBlockHex"
                        ]
                    ],
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["missingData"],
                    [],
                )
                self.assertFalse(
                    share_event["shareHashDiagnostic"]["submitblockAttempted"]
                )
                self.assertFalse(
                    share_event["shareHashDiagnostic"]["submitblockSent"]
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["submitblockRealSubmitStatus"],
                    "submit-disabled-flag-off",
                )
                self.assertIsNone(
                    share_event["shareHashDiagnostic"]["submitblockSubmittedAt"]
                )
                self.assertIsNone(
                    share_event["shareHashDiagnostic"]["submitblockDaemonResult"]
                )
                self.assertIsNone(
                    share_event["shareHashDiagnostic"]["submitblockException"]
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["candidateArtifact"][
                        "nonCoinbaseTransactionCount"
                    ],
                    1,
                )
                self.assertEqual(rpc_client.submitblock_calls, [])
                await self._wait_for(
                    lambda: len(self._read_candidate_events(config)) == 1
                )
                candidate_event = json.loads(self._read_candidate_events(config)[0])
                self.assertEqual(candidate_event["jobId"], job_id)
                self.assertEqual(
                    candidate_event["wallet"], "PEPEPOW1KnownWalletAddress000000"
                )
                self.assertEqual(candidate_event["worker"], "rig01")
                self.assertEqual(
                    candidate_event["candidatePrepStatus"],
                    "candidate-prepared-complete",
                )
                self.assertTrue(candidate_event["submitblockDryRunReady"])
                self.assertEqual(
                    candidate_event["submitblockDryRunStatus"],
                    "dry-run-prepared-complete",
                )
                self.assertFalse(candidate_event["realSubmitblockEnabled"])
                self.assertFalse(candidate_event["submitblockAttempted"])
                self.assertFalse(candidate_event["submitblockSent"])
                self.assertEqual(
                    candidate_event["submitblockRealSubmitStatus"],
                    "submit-disabled-flag-off",
                )
                self.assertEqual(candidate_event["candidatePrevHash"], "1" * 64)
                self.assertIsInstance(candidate_event["templateAgeSeconds"], int)
                self.assertGreaterEqual(candidate_event["templateAgeSeconds"], 0)
                self.assertEqual(
                    candidate_event["submitblockPayloadHash"],
                    share_event["shareHashDiagnostic"]["submitblockPayloadHash"],
                )
                self.assertEqual(
                    candidate_event["submitblockPayloadBytes"],
                    share_event["shareHashDiagnostic"]["submitblockPayloadBytes"],
                )
                self.assertEqual(candidate_event["followupStatus"], "not-checked")
                self.assertIsNone(candidate_event["followupCheckedAt"])
                self.assertIsNone(candidate_event["followupObservedHeight"])
                self.assertIsNone(candidate_event["followupObservedBlockHash"])
                self.assertIsNone(candidate_event["followupNote"])
                await self._wait_for(
                    lambda: len(self._read_candidate_outcome_events(config)) == 1
                )
                candidate_outcome_event = json.loads(
                    self._read_candidate_outcome_events(config)[0]
                )
                self.assertEqual(
                    candidate_outcome_event["candidateBlockHash"],
                    candidate_event["candidateBlockHash"],
                )
                self.assertEqual(
                    candidate_outcome_event["submitblockRealSubmitStatus"],
                    "submit-disabled-flag-off",
                )
                self.assertEqual(
                    candidate_outcome_event["candidateOutcomeStatus"],
                    "submit-disabled",
                )
                self.assertEqual(
                    candidate_outcome_event["followupStatus"],
                    "not-checked",
                )
                await self._wait_for(
                    lambda: self._load_json(config.activity_snapshot_output_path)["meta"].get(
                        "realSubmitblockLastStatus"
                    )
                    == "submit-disabled-flag-off"
                )
                snapshot_meta = self._load_json(config.activity_snapshot_output_path)["meta"]
                self.assertEqual(snapshot_meta["submitHashValidCount"], 1)
                self.assertEqual(snapshot_meta["submitHashInvalidCount"], 0)
                self.assertFalse(snapshot_meta["realSubmitblockEnabled"])
                self.assertEqual(snapshot_meta["realSubmitblockSendBudget"], 1)
                self.assertEqual(snapshot_meta["realSubmitblockSendBudgetRemaining"], 1)
                self.assertEqual(snapshot_meta["realSubmitblockAttemptCount"], 0)
                self.assertEqual(snapshot_meta["realSubmitblockSentCount"], 0)
                self.assertEqual(
                    snapshot_meta["realSubmitblockLastStatus"],
                    "submit-disabled-flag-off",
                )
                await self._wait_for(
                    lambda: self._load_json(config.activity_snapshot_output_path)
                    .get("miners", {})
                    .get("PEPEPOW1KnownWalletAddress000000", {})
                    .get("summary", {})
                    .get("acceptedShares")
                    == 1
                )
                wallet_summary = self._load_json(config.activity_snapshot_output_path)[
                    "miners"
                ]["PEPEPOW1KnownWalletAddress000000"]["summary"]
                self.assertEqual(wallet_summary["acceptedShares"], 1)
                self.assertEqual(wallet_summary["rejectedShares"], 0)
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_submit_with_real_submit_enabled_calls_submitblock_once(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            rpc_client = SuccessfulTemplateRpcClient(
                allow_submitblock=True,
                submitblock_result="high-hash",
            )
            config = self._make_config(
                tmp_path,
                template_mode="daemon-template",
                template_fetch_interval_seconds=5.0,
                enable_real_submitblock=True,
            )
            service = StratumIngressService(
                config,
                rpc_client=rpc_client,
            )
            await service.start()

            reader = writer = None
            try:
                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "templateFetchStatus"
                        )
                        == "ok"
                    )
                )

                reader, writer = await self._open_client(service)
                subscribe_response = await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)
                job_id = notify_message["params"][0]
                cached_job = service._job_manager.get_job(job_id)
                assert cached_job is not None
                target_context = dict(cached_job.target_context)
                target_context["target"] = "f" * 64
                service._job_manager._jobs[job_id] = replace(
                    cached_job,
                    target_context=target_context,
                )

                submit_response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            job_id,
                            notify_message["params"][7],
                        ),
                    },
                )
                self.assertTrue(submit_response["result"])

                await self._wait_for(
                    lambda: len(self._read_share_events(config.activity_log_path)) == 1
                )
                share_event = json.loads(self._read_share_events(config.activity_log_path)[0])
                diag = share_event["shareHashDiagnostic"]
                self.assertEqual(
                    diag["candidatePrepStatus"],
                    "candidate-prepared-complete",
                )
                self.assertTrue(diag["submitblockDryRunReady"])
                self.assertTrue(diag["submitblockAttempted"])
                self.assertTrue(diag["submitblockSent"])
                self.assertEqual(diag["submitblockRealSubmitStatus"], "submit-sent")
                self.assertEqual(diag["submitblockRpcMethod"], "submitblock")
                self.assertEqual(diag["submitblockDaemonResult"], "high-hash")
                self.assertIsNone(diag["submitblockDaemonError"])
                self.assertFalse(diag["submitblockDaemonAcceptedLikely"])
                self.assertIsInstance(diag["submitblockSubmittedAt"], str)
                self.assertTrue(diag["submitblockPrevhashGuardEvaluated"])
                self.assertEqual(
                    diag["submitblockPrevhashGuardComparedField"],
                    "submitblockJobPrevhash",
                )
                self.assertEqual(
                    diag["submitblockPrevhashGuardComparedValue"],
                    "1" * 64,
                )
                self.assertTrue(diag["submitblockPrevhashGuardMatchedBestBlock"])
                self.assertTrue(
                    diag["candidatePrevHashMatchesDaemonBestAtSubmitDecision"]
                )
                self.assertEqual(diag["candidateFreshnessStatus"], "current-prevblk")
                self.assertTrue(diag["submitblockPrevhashGuardPayloadMatchedJob"])
                self.assertEqual(diag["submitblockJobPrevhash"], "1" * 64)
                self.assertEqual(
                    diag["submitblockPayloadPrevhashRaw"],
                    notify_message["params"][1],
                )
                self.assertEqual(
                    diag["submitblockPayloadPrevhash"],
                    "1" * 64,
                )
                self.assertEqual(
                    diag["submitblockHeaderPrevhashRaw"],
                    notify_message["params"][1],
                )
                self.assertEqual(
                    diag["submitblockHeaderPrevhash"],
                    "1" * 64,
                )
                self.assertEqual(
                    rpc_client.submitblock_calls,
                    [(diag["candidateArtifact"]["candidateBlockHex"],)],
                )
                await self._wait_for(
                    lambda: len(self._read_candidate_events(config)) == 1
                )
                candidate_event = json.loads(self._read_candidate_events(config)[0])
                self.assertTrue(candidate_event["realSubmitblockEnabled"])
                self.assertTrue(candidate_event["submitblockAttempted"])
                self.assertTrue(candidate_event["submitblockSent"])
                self.assertEqual(
                    candidate_event["submitblockRealSubmitStatus"], "submit-sent"
                )
                self.assertEqual(
                    candidate_event["submitblockDaemonResult"], "high-hash"
                )
                self.assertIsNone(candidate_event["submitblockDaemonError"])
                self.assertFalse(candidate_event["submitblockDaemonAcceptedLikely"])
                self.assertEqual(
                    candidate_event["submitblockCandidatePrevhash"],
                    "1" * 64,
                )
                self.assertEqual(candidate_event["submitblockJobPrevhash"], "1" * 64)
                self.assertEqual(
                    candidate_event["submitblockPayloadPrevhash"],
                    "1" * 64,
                )
                self.assertEqual(
                    candidate_event["submitblockHeaderPrevhash"],
                    "1" * 64,
                )
                self.assertEqual(
                    candidate_event["submitblockDaemonBestBlockHash"],
                    "1" * 64,
                )
                self.assertTrue(candidate_event["submitblockPrevhashGuardEvaluated"])
                self.assertEqual(
                    candidate_event["submitblockPrevhashGuardComparedField"],
                    "submitblockJobPrevhash",
                )
                self.assertEqual(
                    candidate_event["submitblockPrevhashGuardComparedValue"],
                    "1" * 64,
                )
                self.assertTrue(
                    candidate_event["submitblockPrevhashGuardMatchedBestBlock"]
                )
                self.assertTrue(
                    candidate_event[
                        "candidatePrevHashMatchesDaemonBestAtSubmitDecision"
                    ]
                )
                self.assertEqual(
                    candidate_event["candidateFreshnessStatus"],
                    "current-prevblk",
                )
                self.assertTrue(
                    candidate_event["submitblockPrevhashGuardPayloadMatchedJob"]
                )
                self.assertEqual(
                    candidate_event["submitblockPayloadHash"],
                    diag["submitblockPayloadHash"],
                )
                candidate_outcome_event = json.loads(
                    self._read_candidate_outcome_events(config)[0]
                )
                self.assertEqual(
                    candidate_outcome_event["submitblockDaemonResult"], "high-hash"
                )
                self.assertIsNone(candidate_outcome_event["submitblockDaemonError"])
                self.assertFalse(
                    candidate_outcome_event["submitblockDaemonAcceptedLikely"]
                )
                self.assertEqual(
                    candidate_outcome_event["submitblockCandidatePrevhash"],
                    "1" * 64,
                )
                self.assertEqual(
                    candidate_outcome_event["submitblockDaemonBestBlockHash"],
                    "1" * 64,
                )
                await self._wait_for(
                    lambda: self._load_json(config.activity_snapshot_output_path)["meta"].get(
                        "realSubmitblockSentCount"
                    )
                    == 1
                )
                snapshot_meta = self._load_json(config.activity_snapshot_output_path)["meta"]
                self.assertTrue(snapshot_meta["realSubmitblockEnabled"])
                self.assertEqual(snapshot_meta["realSubmitblockSendBudget"], 1)
                self.assertEqual(snapshot_meta["realSubmitblockSendBudgetRemaining"], 0)
                self.assertEqual(snapshot_meta["realSubmitblockAttemptCount"], 1)
                self.assertEqual(snapshot_meta["realSubmitblockSentCount"], 1)
                self.assertEqual(snapshot_meta["realSubmitblockErrorCount"], 0)
                self.assertEqual(
                    snapshot_meta["realSubmitblockLastStatus"],
                    "submit-sent",
                )
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_submit_with_real_submit_enabled_one_shot_budget_stops_second_send(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            rpc_client = SuccessfulTemplateRpcClient(
                allow_submitblock=True,
                submitblock_result="first-send-ok",
            )
            config = self._make_config(
                tmp_path,
                template_mode="daemon-template",
                template_fetch_interval_seconds=5.0,
                enable_real_submitblock=True,
                real_submitblock_max_sends=1,
            )
            service = StratumIngressService(
                config,
                rpc_client=rpc_client,
            )
            await service.start()

            reader = writer = None
            try:
                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "templateFetchStatus"
                        )
                        == "ok"
                    )
                )

                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)
                job_id = notify_message["params"][0]
                cached_job = service._job_manager.get_job(job_id)
                assert cached_job is not None
                target_context = dict(cached_job.target_context)
                target_context["target"] = "f" * 64
                service._job_manager._jobs[job_id] = replace(
                    cached_job,
                    target_context=target_context,
                )

                first_submit = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            job_id,
                            notify_message["params"][7],
                            extranonce2="00000001",
                            nonce="00000001",
                        ),
                    },
                )
                self.assertTrue(first_submit["result"])

                second_submit = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 4,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            job_id,
                            notify_message["params"][7],
                            extranonce2="00000002",
                            nonce="00000002",
                        ),
                    },
                )
                self.assertTrue(second_submit["result"])

                await self._wait_for(
                    lambda: len(self._read_share_events(config.activity_log_path)) == 2
                )
                share_events = [
                    json.loads(line)
                    for line in self._read_share_events(config.activity_log_path)
                ]
                first_diag = share_events[0]["shareHashDiagnostic"]
                second_diag = share_events[1]["shareHashDiagnostic"]
                self.assertEqual(first_diag["submitblockRealSubmitStatus"], "submit-sent")
                self.assertEqual(
                    second_diag["submitblockRealSubmitStatus"],
                    "submit-skipped-send-budget-exhausted",
                )
                self.assertFalse(second_diag["submitblockAttempted"])
                self.assertFalse(second_diag["submitblockSent"])
                self.assertEqual(len(rpc_client.submitblock_calls), 1)

                await self._wait_for(
                    lambda: self._load_json(config.activity_snapshot_output_path)["meta"].get(
                        "realSubmitblockLastStatus"
                    )
                    == "submit-skipped-send-budget-exhausted"
                )
                snapshot_meta = self._load_json(config.activity_snapshot_output_path)["meta"]
                self.assertEqual(snapshot_meta["realSubmitblockSendBudget"], 1)
                self.assertEqual(snapshot_meta["realSubmitblockSendBudgetRemaining"], 0)
                self.assertEqual(snapshot_meta["realSubmitblockAttemptCount"], 1)
                self.assertEqual(snapshot_meta["realSubmitblockSentCount"], 1)
                self.assertEqual(
                    snapshot_meta["realSubmitblockLastStatus"],
                    "submit-skipped-send-budget-exhausted",
                )
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_submit_with_stale_prevhash_skips_submitblock_and_preserves_budget(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            rpc_client = SuccessfulTemplateRpcClient(
                allow_submitblock=True,
                submitblock_result="should-not-send",
                best_block_hash="2" * 64,
            )
            config = self._make_config(
                tmp_path,
                template_mode="daemon-template",
                template_fetch_interval_seconds=5.0,
                enable_real_submitblock=True,
            )
            service = StratumIngressService(
                config,
                rpc_client=rpc_client,
            )
            await service.start()

            reader = writer = None
            try:
                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "templateFetchStatus"
                        )
                        == "ok"
                    )
                )

                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)
                job_id = notify_message["params"][0]
                cached_job = service._job_manager.get_job(job_id)
                assert cached_job is not None
                target_context = dict(cached_job.target_context)
                target_context["target"] = "f" * 64
                service._job_manager._jobs[job_id] = replace(
                    cached_job,
                    target_context=target_context,
                )

                submit_response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            job_id,
                            notify_message["params"][7],
                        ),
                    },
                )
                self.assertTrue(submit_response["result"])

                await self._wait_for(
                    lambda: len(self._read_share_events(config.activity_log_path)) == 1
                )
                share_event = json.loads(self._read_share_events(config.activity_log_path)[0])
                diag = share_event["shareHashDiagnostic"]
                self.assertFalse(diag["submitblockAttempted"])
                self.assertFalse(diag["submitblockSent"])
                self.assertEqual(
                    diag["submitblockRealSubmitStatus"],
                    "submit-skipped-stale-prevblk",
                )
                self.assertIsNone(diag["submitblockDaemonResult"])
                self.assertIsNone(diag["submitblockDaemonError"])
                self.assertFalse(diag["submitblockDaemonAcceptedLikely"])
                self.assertEqual(diag["submitblockCandidatePrevhash"], "1" * 64)
                self.assertEqual(diag["submitblockJobPrevhash"], "1" * 64)
                self.assertEqual(
                    diag["submitblockPayloadPrevhashRaw"],
                    notify_message["params"][1],
                )
                self.assertEqual(diag["submitblockPayloadPrevhash"], "1" * 64)
                self.assertEqual(
                    diag["submitblockHeaderPrevhashRaw"],
                    notify_message["params"][1],
                )
                self.assertEqual(diag["submitblockHeaderPrevhash"], "1" * 64)
                self.assertEqual(diag["submitblockDaemonBestBlockHash"], "2" * 64)
                self.assertEqual(diag["candidatePrevHash"], "1" * 64)
                self.assertEqual(
                    diag["daemonBestHashAtSubmitDecision"],
                    "2" * 64,
                )
                self.assertFalse(
                    diag["candidatePrevHashMatchesDaemonBestAtSubmitDecision"]
                )
                self.assertEqual(diag["candidateFreshnessStatus"], "stale-prevblk")
                self.assertIsInstance(diag["templateAgeSeconds"], int)
                self.assertGreaterEqual(diag["templateAgeSeconds"], 0)
                self.assertIsInstance(
                    diag["candidateAgeSecondsAtSubmitDecision"],
                    int,
                )
                self.assertGreaterEqual(
                    diag["candidateAgeSecondsAtSubmitDecision"],
                    0,
                )
                self.assertTrue(diag["submitblockPrevhashGuardEvaluated"])
                self.assertEqual(
                    diag["submitblockPrevhashGuardComparedField"],
                    "submitblockJobPrevhash",
                )
                self.assertEqual(
                    diag["submitblockPrevhashGuardComparedValue"],
                    "1" * 64,
                )
                self.assertFalse(diag["submitblockPrevhashGuardMatchedBestBlock"])
                self.assertTrue(diag["submitblockPrevhashGuardPayloadMatchedJob"])
                self.assertEqual(rpc_client.submitblock_calls, [])

                submit_evidence_path = config.activity_log_path.with_name(
                    "submit-evidence.jsonl"
                )
                await self._wait_for(lambda: submit_evidence_path.exists())
                submit_evidence_rows = [
                    json.loads(line)
                    for line in submit_evidence_path.read_text(
                        encoding="utf-8"
                    ).splitlines()
                    if line.strip()
                ]
                self.assertGreaterEqual(len(submit_evidence_rows), 1)
                latest_submit_evidence = submit_evidence_rows[-1]
                expected_candidate_hash = (
                    diag.get("candidateBlockHash")
                    or diag.get("submitblockPayloadHash")
                    or diag.get("localComputedHash")
                )
                self.assertEqual(
                    latest_submit_evidence["candidateBlockHash"],
                    expected_candidate_hash,
                )
                self.assertEqual(
                    latest_submit_evidence["candidateTimestamp"],
                    diag["candidatePreparedAt"],
                )
                self.assertTrue(latest_submit_evidence["realSubmitblockEnabled"])
                self.assertEqual(latest_submit_evidence["candidatePrevHash"], "1" * 64)
                self.assertEqual(
                    latest_submit_evidence["daemonBestHashAtSubmitDecision"],
                    "2" * 64,
                )
                self.assertFalse(
                    latest_submit_evidence[
                        "candidatePrevHashMatchesDaemonBestAtSubmitDecision"
                    ]
                )
                self.assertEqual(
                    latest_submit_evidence["candidateFreshnessStatus"],
                    "stale-prevblk",
                )
                self.assertIsInstance(latest_submit_evidence["templateAgeSeconds"], int)
                self.assertGreaterEqual(
                    latest_submit_evidence["templateAgeSeconds"],
                    0,
                )
                self.assertIsInstance(
                    latest_submit_evidence["candidateAgeSecondsAtSubmitDecision"],
                    int,
                )
                self.assertGreaterEqual(
                    latest_submit_evidence["candidateAgeSecondsAtSubmitDecision"],
                    0,
                )

                candidate_event = json.loads(self._read_candidate_events(config)[0])
                self.assertEqual(
                    candidate_event["submitblockRealSubmitStatus"],
                    "submit-skipped-stale-prevblk",
                )
                self.assertFalse(candidate_event["submitblockAttempted"])
                self.assertFalse(candidate_event["submitblockSent"])
                self.assertIsNone(candidate_event["submitblockDaemonResult"])
                self.assertIsNone(candidate_event["submitblockDaemonError"])
                self.assertFalse(candidate_event["submitblockDaemonAcceptedLikely"])
                self.assertEqual(candidate_event["submitblockCandidatePrevhash"], "1" * 64)
                self.assertEqual(candidate_event["submitblockJobPrevhash"], "1" * 64)
                self.assertEqual(
                    candidate_event["submitblockPayloadPrevhash"],
                    "1" * 64,
                )
                self.assertEqual(
                    candidate_event["daemonBestHashAtSubmitDecision"],
                    "2" * 64,
                )
                self.assertFalse(
                    candidate_event[
                        "candidatePrevHashMatchesDaemonBestAtSubmitDecision"
                    ]
                )
                self.assertEqual(
                    candidate_event["candidateFreshnessStatus"],
                    "stale-prevblk",
                )
                self.assertEqual(
                    candidate_event["submitblockDaemonBestBlockHash"],
                    "2" * 64,
                )
                self.assertTrue(candidate_event["submitblockPrevhashGuardEvaluated"])
                self.assertEqual(
                    candidate_event["submitblockPrevhashGuardComparedField"],
                    "submitblockJobPrevhash",
                )
                self.assertEqual(
                    candidate_event["submitblockPrevhashGuardComparedValue"],
                    "1" * 64,
                )
                self.assertFalse(
                    candidate_event["submitblockPrevhashGuardMatchedBestBlock"]
                )
                self.assertTrue(
                    candidate_event["submitblockPrevhashGuardPayloadMatchedJob"]
                )

                candidate_outcome_event = json.loads(
                    self._read_candidate_outcome_events(config)[0]
                )
                self.assertEqual(
                    candidate_outcome_event["submitblockRealSubmitStatus"],
                    "submit-skipped-stale-prevblk",
                )
                self.assertFalse(candidate_outcome_event["submitblockAttempted"])
                self.assertFalse(candidate_outcome_event["submitblockSent"])
                self.assertIsNone(candidate_outcome_event["submitblockDaemonResult"])
                self.assertIsNone(candidate_outcome_event["submitblockDaemonError"])
                self.assertFalse(
                    candidate_outcome_event["submitblockDaemonAcceptedLikely"]
                )
                self.assertEqual(
                    candidate_outcome_event["submitblockCandidatePrevhash"],
                    "1" * 64,
                )
                self.assertEqual(
                    candidate_outcome_event["submitblockDaemonBestBlockHash"],
                    "2" * 64,
                )

                await self._wait_for(
                    lambda: self._load_json(config.activity_snapshot_output_path)["meta"].get(
                        "realSubmitblockLastStatus"
                    )
                    == "submit-skipped-stale-prevblk"
                )
                snapshot_meta = self._load_json(config.activity_snapshot_output_path)["meta"]
                self.assertEqual(snapshot_meta["realSubmitblockSendBudget"], 1)
                self.assertEqual(snapshot_meta["realSubmitblockSendBudgetRemaining"], 1)
                self.assertEqual(snapshot_meta["realSubmitblockAttemptCount"], 0)
                self.assertEqual(snapshot_meta["realSubmitblockSentCount"], 0)
                self.assertEqual(snapshot_meta["realSubmitblockErrorCount"], 0)
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_submit_with_real_submit_enabled_records_submit_error_evidence(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            rpc_client = ErroringSubmitblockRpcClient(allow_submitblock=True)
            config = self._make_config(
                tmp_path,
                template_mode="daemon-template",
                template_fetch_interval_seconds=5.0,
                enable_real_submitblock=True,
            )
            service = StratumIngressService(
                config,
                rpc_client=rpc_client,
            )
            await service.start()

            reader = writer = None
            try:
                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "templateFetchStatus"
                        )
                        == "ok"
                    )
                )

                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)
                job_id = notify_message["params"][0]
                cached_job = service._job_manager.get_job(job_id)
                assert cached_job is not None
                target_context = dict(cached_job.target_context)
                target_context["target"] = "f" * 64
                service._job_manager._jobs[job_id] = replace(
                    cached_job,
                    target_context=target_context,
                )

                submit_response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            job_id,
                            notify_message["params"][7],
                        ),
                    },
                )
                self.assertTrue(submit_response["result"])

                await self._wait_for(
                    lambda: len(self._read_share_events(config.activity_log_path)) == 1
                )
                share_event = json.loads(self._read_share_events(config.activity_log_path)[0])
                diag = share_event["shareHashDiagnostic"]
                self.assertTrue(diag["submitblockAttempted"])
                self.assertFalse(diag["submitblockSent"])
                self.assertEqual(diag["submitblockRealSubmitStatus"], "submit-error")
                self.assertIsNone(diag["submitblockDaemonResult"])
                self.assertEqual(diag["submitblockDaemonError"], "submitblock failed")
                self.assertFalse(diag["submitblockDaemonAcceptedLikely"])
                self.assertEqual(diag["submitblockException"], "submitblock failed")
                self.assertTrue(diag["submitblockPrevhashGuardEvaluated"])
                self.assertEqual(
                    diag["submitblockPrevhashGuardComparedField"],
                    "submitblockJobPrevhash",
                )
                self.assertEqual(diag["submitblockJobPrevhash"], "1" * 64)
                self.assertEqual(
                    diag["submitblockPayloadPrevhashRaw"],
                    notify_message["params"][1],
                )
                self.assertEqual(diag["submitblockPayloadPrevhash"], "1" * 64)
                self.assertEqual(
                    diag["submitblockHeaderPrevhashRaw"],
                    notify_message["params"][1],
                )
                self.assertTrue(diag["submitblockPrevhashGuardMatchedBestBlock"])
                self.assertEqual(len(rpc_client.submitblock_calls), 1)

                await self._wait_for(
                    lambda: len(self._read_candidate_events(config)) == 1
                )
                candidate_event = json.loads(self._read_candidate_events(config)[0])
                self.assertTrue(candidate_event["submitblockAttempted"])
                self.assertFalse(candidate_event["submitblockSent"])
                self.assertEqual(
                    candidate_event["submitblockRealSubmitStatus"], "submit-error"
                )
                self.assertIsNone(candidate_event["submitblockDaemonResult"])
                self.assertEqual(
                    candidate_event["submitblockDaemonError"], "submitblock failed"
                )
                self.assertFalse(candidate_event["submitblockDaemonAcceptedLikely"])
                self.assertEqual(
                    candidate_event["submitblockException"], "submitblock failed"
                )
                self.assertTrue(candidate_event["submitblockPrevhashGuardEvaluated"])
                self.assertEqual(
                    candidate_event["submitblockPrevhashGuardComparedField"],
                    "submitblockJobPrevhash",
                )
                self.assertEqual(candidate_event["submitblockJobPrevhash"], "1" * 64)
                self.assertEqual(
                    candidate_event["submitblockPayloadPrevhash"],
                    "1" * 64,
                )
                self.assertTrue(
                    candidate_event["submitblockPrevhashGuardMatchedBestBlock"]
                )
                self.assertEqual(
                    candidate_event["submitblockPayloadHash"],
                    diag["submitblockPayloadHash"],
                )
                candidate_outcome_event = json.loads(
                    self._read_candidate_outcome_events(config)[0]
                )
                self.assertIsNone(candidate_outcome_event["submitblockDaemonResult"])
                self.assertEqual(
                    candidate_outcome_event["submitblockDaemonError"],
                    "submitblock failed",
                )
                self.assertFalse(
                    candidate_outcome_event["submitblockDaemonAcceptedLikely"]
                )

                await self._wait_for(
                    lambda: self._load_json(config.activity_snapshot_output_path)["meta"].get(
                        "realSubmitblockErrorCount"
                    )
                    == 1
                )
                snapshot_meta = self._load_json(config.activity_snapshot_output_path)["meta"]
                self.assertEqual(snapshot_meta["realSubmitblockAttemptCount"], 1)
                self.assertEqual(snapshot_meta["realSubmitblockSentCount"], 0)
                self.assertEqual(snapshot_meta["realSubmitblockErrorCount"], 1)
                self.assertEqual(snapshot_meta["realSubmitblockLastStatus"], "submit-error")
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_submit_with_real_submit_enabled_skips_incomplete_candidate(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            rpc_client = PartialTemplateRpcClient()
            config = self._make_config(
                tmp_path,
                template_mode="daemon-template",
                template_fetch_interval_seconds=5.0,
                enable_real_submitblock=True,
            )
            service = StratumIngressService(
                config,
                rpc_client=rpc_client,
            )
            await service.start()

            reader = writer = None
            try:
                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "templateFetchStatus"
                        )
                        == "ok"
                    )
                )

                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)
                job_id = notify_message["params"][0]
                cached_job = service._job_manager.get_job(job_id)
                assert cached_job is not None
                target_context = dict(cached_job.target_context)
                target_context["target"] = "f" * 64
                service._job_manager._jobs[job_id] = replace(
                    cached_job,
                    target_context=target_context,
                )

                submit_response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            job_id,
                            notify_message["params"][7],
                        ),
                    },
                )
                self.assertTrue(submit_response["result"])

                await self._wait_for(
                    lambda: len(self._read_share_events(config.activity_log_path)) == 1
                )
                share_event = json.loads(self._read_share_events(config.activity_log_path)[0])
                diag = share_event["shareHashDiagnostic"]
                self.assertEqual(
                    diag["candidatePrepStatus"],
                    "candidate-prepared-partial",
                )
                self.assertFalse(diag["submitblockDryRunReady"])
                self.assertEqual(
                    diag["submitblockDryRunStatus"],
                    "dry-run-prepared-partial",
                )
                self.assertFalse(diag["submitblockAttempted"])
                self.assertFalse(diag["submitblockSent"])
                self.assertEqual(
                    diag["submitblockRealSubmitStatus"],
                    "submit-skipped-incomplete-candidate",
                )
                self.assertIn("non-coinbase-transaction-data", diag["missingData"])
                self.assertEqual(rpc_client.submitblock_calls, [])
                await self._wait_for(
                    lambda: len(self._read_candidate_events(config)) == 1
                )
                candidate_event = json.loads(self._read_candidate_events(config)[0])
                self.assertEqual(
                    candidate_event["candidatePrepStatus"],
                    "candidate-prepared-partial",
                )
                self.assertFalse(candidate_event["submitblockDryRunReady"])
                self.assertFalse(candidate_event["submitblockAttempted"])
                self.assertFalse(candidate_event["submitblockSent"])
                self.assertEqual(
                    candidate_event["submitblockRealSubmitStatus"],
                    "submit-skipped-incomplete-candidate",
                )
                self.assertIn(
                    "non-coinbase-transaction-data", candidate_event["missingData"]
                )
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_daemon_template_failure_falls_back_without_breaking_submit(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(
                tmp_path,
                template_mode="daemon-template",
                template_fetch_interval_seconds=5.0,
            )
            service = StratumIngressService(
                config,
                rpc_client=FailingTemplateRpcClient(),
            )
            await service.start()

            reader = writer = None
            try:
                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "templateFetchStatus"
                        )
                        == "error"
                    )
                )

                reader, writer = await self._open_client(service)
                subscribe_response = await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)

                self.assertEqual(notify_message["method"], "mining.notify")
                self.assertEqual(notify_message["params"][1], "0" * 64)

                submit_response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            notify_message["params"][0],
                            notify_message["params"][7],
                        ),
                    },
                )
                self.assertTrue(submit_response["result"])

                await self._wait_for(
                    lambda: len(self._read_share_events(config.activity_log_path)) == 1
                )
                share_event = json.loads(self._read_share_events(config.activity_log_path)[0])
                self.assertEqual(share_event["jobSource"], "synthetic")
                self.assertTrue(share_event["syntheticWork"])

                activity_snapshot = self._load_json(config.activity_snapshot_output_path)
                self.assertEqual(
                    activity_snapshot["meta"]["templateModeEffective"],
                    "daemon-template-fallback-synthetic",
                )
                self.assertEqual(
                    activity_snapshot["meta"]["templateDaemonRpcStatus"],
                    "unreachable",
                )
                self.assertEqual(
                    activity_snapshot["meta"]["templateFetchStatus"],
                    "error",
                )
                self.assertGreaterEqual(activity_snapshot["meta"]["activeJobCount"], 1)
                self.assertEqual(
                    activity_snapshot["jobs"]["active"][0]["source"],
                    "synthetic",
                )
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_daemon_template_share_hash_uses_pool_difficulty_target(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = replace(
                self._make_config(
                    tmp_path,
                    template_mode="daemon-template",
                    template_fetch_interval_seconds=5.0,
                    stratum_vardiff_initial_difficulty=0.001,
                    stratum_vardiff_min_difficulty=0.001,
                ),
                hashrate_assumed_share_difficulty=0.00000001,
            )
            service = StratumIngressService(
                config,
                rpc_client=SuccessfulTemplateRpcClient(),
            )
            await service.start()

            reader = writer = None
            try:
                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "templateFetchStatus"
                        )
                        == "ok"
                    )
                )

                reader, writer = await self._open_client(service)
                subscribe_response = await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                difficulty_message = await self._read_json(reader)
                notify_message = await self._read_json(reader)
                self.assertEqual(difficulty_message["method"], "mining.set_difficulty")
                self.assertEqual(difficulty_message["params"], [98.304])

                job_id = notify_message["params"][0]
                cached_job = stratum_ingress._apply_daemon_template_coinbase_dialect(
                    service._job_manager.get_job(job_id)
                )
                assert cached_job is not None
                target_context = dict(cached_job.target_context)
                target_context["target"] = "0" * 63 + "1"
                service._job_manager._jobs[job_id] = replace(
                    cached_job,
                    target_context=target_context,
                )
                extranonce1 = subscribe_response["result"][1]
                extranonce2 = "00000001"
                share_target_int = stratum_ingress._share_target_from_difficulty(
                    0.0015
                )
                self.assertIsNotNone(share_target_int)
                submit_nonce = None
                for nonce_int in range(10000):
                    candidate_nonce = f"{nonce_int:08x}"
                    preimage = stratum_ingress._build_share_header_preimage(
                        cached_job,
                        extranonce1=extranonce1,
                        extranonce2=extranonce2,
                        ntime=notify_message["params"][7],
                        nonce=candidate_nonce,
                        prevhash_header_hex=notify_message["params"][1],
                    )
                    self.assertEqual(preimage.status, "preimage-ready")
                    assert preimage.header is not None
                    share_hash = stratum_ingress._calculate_pepepow_share_hash(
                        preimage.header
                    )
                    if (
                        int.from_bytes(share_hash, byteorder="big", signed=False)
                        <= share_target_int
                    ):
                        submit_nonce = candidate_nonce
                        break
                self.assertIsNotNone(submit_nonce)

                submit_response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            job_id,
                            notify_message["params"][7],
                            extranonce2=extranonce2,
                            nonce=submit_nonce,
                        ),
                    },
                )
                self.assertTrue(submit_response["result"])

                await self._wait_for(
                    lambda: len(self._read_share_events(config.activity_log_path)) == 1
                )
                share_event = json.loads(self._read_share_events(config.activity_log_path)[0])
                self.assertEqual(
                    share_event["shareHashValidationStatus"], "share-hash-valid"
                )
                self.assertTrue(share_event["shareHashValid"])
                self.assertTrue(
                    share_event["shareHashDiagnostic"]["meetsShareTarget"]
                )
                self.assertFalse(
                    share_event["shareHashDiagnostic"]["meetsBlockTarget"]
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["candidatePrepStatus"],
                    "candidate-not-triggered",
                )
                self.assertFalse(
                    share_event["shareHashDiagnostic"]["submitblockDryRunReady"]
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["submitblockDryRunStatus"],
                    "dry-run-not-triggered",
                )
                self.assertFalse(
                    share_event["shareHashDiagnostic"]["submitblockAttempted"]
                )
                self.assertFalse(
                    share_event["shareHashDiagnostic"]["submitblockSent"]
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["submitblockRealSubmitStatus"],
                    "submit-not-triggered",
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["blockTargetUsed"],
                    "0" * 63 + "1",
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["shareHashComparisonMode"],
                    "effective-pool-share-target-and-block-target",
                )
                local_hash = share_event["shareHashDiagnostic"]["localComputedHash"]
                reversed_local_hash = bytes.fromhex(local_hash)[::-1].hex()
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["localComputedHashReversed"],
                    reversed_local_hash,
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["localComputedHashOrder"],
                    "canonical-big-endian-target-compare",
                )
                self.assertFalse(self._candidate_event_log_path(config).exists())
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_activity_engine_uses_effective_difficulty_when_vardiff_disabled(self):
        # Regression test: engine.assumed_share_difficulty must be effective difficulty
        # so that the formula:
        #   hashrate = (shares/s) * effective_difficulty * 2^32
        # produces H/s.
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = replace(
                self._make_config(tmp_path),
                hashrate_assumed_share_difficulty=1e-08,
                estimated_hashrate_assumed_share_difficulty=1e-11,
                stratum_vardiff_enabled=False,
                stratum_vardiff_initial_difficulty=0.0015,
                stratum_wire_difficulty_scale=65536.0,
            )
            service = StratumIngressService(config)
            self.assertEqual(service._synthetic_difficulty(), 1e-08)
            # Should equal effective difficulty (0.0015) directly, not wire (98.304)
            self.assertAlmostEqual(service._engine.assumed_share_difficulty, 0.0015)

    async def test_activity_engine_uses_effective_difficulty_when_vardiff_enabled(self):
        # Regression test: engine.assumed_share_difficulty must be effective difficulty
        # even when vardiff is enabled.
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = replace(
                self._make_config(tmp_path),
                hashrate_assumed_share_difficulty=1e-08,
                estimated_hashrate_assumed_share_difficulty=1e-11,
                stratum_vardiff_enabled=True,
                stratum_wire_difficulty_scale=65536.0,
            )
            service = StratumIngressService(config)
            self.assertEqual(service._synthetic_difficulty(), 1e-08)
            # Should equal effective difficulty (1e-11) directly
            self.assertAlmostEqual(service._engine.assumed_share_difficulty, 1e-11)

    # ------------------------------------------------------------------
    # Focused hashrate estimator unit tests (non-async, pure math).
    # ------------------------------------------------------------------

    def test_hashrate_estimator_canonical_pepepow_net_sample(self):
        """16 accepted shares / 117.37s at effective difficulty 0.0015 = ~878 KH/s."""
        activity_engine = sys.modules["activity_engine"]
        result = activity_engine.estimate_hashrate_from_accepted_shares(
            accepted_shares=16,
            window_seconds=117.37,
            effective_difficulty=0.0015,
        )
        assert result is not None
        # 16 / 117.37 * 0.0015 * 2^32 = 878241.59 H/s
        self.assertAlmostEqual(result, 878241.59, delta=1.0)
        self.assertGreater(result, 877000)
        self.assertLess(result, 879000)

    def test_hashrate_estimator_baseline_example(self):
        """1 accepted share / 60s at effective difficulty 0.0015 = ~107,374 H/s."""
        activity_engine = sys.modules["activity_engine"]
        result = activity_engine.estimate_hashrate_from_accepted_shares(
            accepted_shares=1,
            window_seconds=60,
            effective_difficulty=0.0015,
        )
        assert result is not None
        # 1 / 60 * 0.0015 * 2^32 = 107374.18 H/s
        self.assertAlmostEqual(result, 107374.18, delta=1.0)

    def test_hashrate_estimator_current_old_low_baseline(self):
        """1 accepted share / 60s at effective difficulty 0.00025 = ~17,895 H/s."""
        activity_engine = sys.modules["activity_engine"]
        result = activity_engine.estimate_hashrate_from_accepted_shares(
            accepted_shares=1,
            window_seconds=60,
            effective_difficulty=0.00025,
        )
        assert result is not None
        # 1 / 60 * 0.00025 * 2^32 = 17895.69 H/s
        self.assertAlmostEqual(result, 17895.69, delta=1.0)

    def test_hashrate_estimator_does_not_use_wire_difficulty(self):
        """1 accepted share / 60s at wire difficulty 98.304 would be ~7.04 GH/s.

        This must NOT be the output of our estimator.
        """
        activity_engine = sys.modules["activity_engine"]
        result = activity_engine.estimate_hashrate_from_accepted_shares(
            accepted_shares=1,
            window_seconds=60,
            effective_difficulty=0.0015,  # NOT 98.304
        )
        assert result is not None
        # Should be ~107 KH/s, not ~7.04 GH/s
        self.assertLess(result, 1e6)
        self.assertAlmostEqual(result, 107374.18, delta=1.0)

    def test_hashrate_estimator_rejected_shares_not_included(self):
        """Rejected shares must NOT increase the estimated hashrate."""
        activity_engine = sys.modules["activity_engine"]
        eff_diff = 0.0015

        hashrate_1_accepted = activity_engine.estimate_hashrate_from_accepted_shares(
            accepted_shares=1,
            window_seconds=60,
            effective_difficulty=eff_diff,
        )
        hashrate_2_accepted = activity_engine.estimate_hashrate_from_accepted_shares(
            accepted_shares=2,
            window_seconds=60,
            effective_difficulty=eff_diff,
        )
        # Twice the accepted shares -> twice the hashrate
        self.assertAlmostEqual(hashrate_2_accepted, hashrate_1_accepted * 2, delta=1.0)

        # Zero accepted shares -> None
        hashrate_zero = activity_engine.estimate_hashrate_from_accepted_shares(
            accepted_shares=0,
            window_seconds=60,
            effective_difficulty=eff_diff,
        )
        self.assertIsNone(hashrate_zero)

    def test_hashrate_estimator_returns_none_for_zero_or_negative_inputs(self):
        """Guard: returns None when accepted_shares <= 0 or window_seconds <= 0."""
        activity_engine = sys.modules["activity_engine"]
        eff_diff = 0.0015
        self.assertIsNone(
            activity_engine.estimate_hashrate_from_accepted_shares(0, 60, eff_diff)
        )
        self.assertIsNone(
            activity_engine.estimate_hashrate_from_accepted_shares(1, 0, eff_diff)
        )
        self.assertIsNone(
            activity_engine.estimate_hashrate_from_accepted_shares(-1, 60, eff_diff)
        )

    def test_hashrate_estimator_activity_engine_window_uses_effective_difficulty(self):
        """ActivityEngine._hashrate_for_window must use effective difficulty."""
        activity_engine = sys.modules["activity_engine"]
        eff_diff = 0.0015
        engine = activity_engine.ActivityEngine(assumed_share_difficulty=eff_diff)
        result = engine._hashrate_for_window(eff_diff, 60)
        expected = (1 / 60) * eff_diff * float(2**32)
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result, expected, delta=1.0)
        self.assertAlmostEqual(result, 107374.18, delta=1.0)

    def test_hashrate_estimator_engine_per_share_difficulty_math_0015(self):
        """42 accepted shares in 300s at per-share effective diff 0.0015 -> ~902 KH/s."""
        activity_engine = sys.modules["activity_engine"]
        engine = activity_engine.ActivityEngine(assumed_share_difficulty=0.00025)
        
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        
        # Ingest 42 shares
        for i in range(42):
            event = activity_engine.ShareEvent(
                wallet="PL8s5WjXUGhHVSo743dwEXGtsifV5YpdcD",
                worker="default",
                occurred_at=now,
                accepted=True,
                difficulty=0.0015,
            )
            engine.ingest_event(event, update_lifetime=False)
            
        snapshot = engine.build_snapshot(now=now, activity_mode="testing", activity_data_source="testing", synthetic_job_mode="disabled", share_validation_mode="none")
        hashrate_5m = snapshot["pool"]["rolling"]["5m"]["hashrate"]
        expected = (42 / 300) * 0.0015 * (2**32)
        self.assertAlmostEqual(hashrate_5m, expected, delta=1.0)
        self.assertAlmostEqual(hashrate_5m, 901943.13, delta=1.0)

    def test_hashrate_estimator_engine_per_share_difficulty_math_00025(self):
        """42 accepted shares in 300s at per-share effective diff 0.00025 -> ~150 KH/s."""
        activity_engine = sys.modules["activity_engine"]
        engine = activity_engine.ActivityEngine(assumed_share_difficulty=0.0015)
        
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        
        # Ingest 42 shares
        for i in range(42):
            event = activity_engine.ShareEvent(
                wallet="PL8s5WjXUGhHVSo743dwEXGtsifV5YpdcD",
                worker="default",
                occurred_at=now,
                accepted=True,
                difficulty=0.00025,
            )
            engine.ingest_event(event, update_lifetime=False)
            
        snapshot = engine.build_snapshot(now=now, activity_mode="testing", activity_data_source="testing", synthetic_job_mode="disabled", share_validation_mode="none")
        hashrate_5m = snapshot["pool"]["rolling"]["5m"]["hashrate"]
        expected = (42 / 300) * 0.00025 * (2**32)
        self.assertAlmostEqual(hashrate_5m, expected, delta=1.0)
        self.assertAlmostEqual(hashrate_5m, 150323.86, delta=1.0)

    def test_hashrate_estimator_engine_mixed_difficulties(self):
        """Mixed difficulties should sum per-share work correctly."""
        activity_engine = sys.modules["activity_engine"]
        engine = activity_engine.ActivityEngine(assumed_share_difficulty=0.00025)
        
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        
        # 10 shares of diff 0.0015, 20 shares of diff 0.00025
        for i in range(10):
            event = activity_engine.ShareEvent(
                wallet="w1", worker="d1", occurred_at=now, accepted=True, difficulty=0.0015
            )
            engine.ingest_event(event, update_lifetime=False)
        for i in range(20):
            event = activity_engine.ShareEvent(
                wallet="w1", worker="d1", occurred_at=now, accepted=True, difficulty=0.00025
            )
            engine.ingest_event(event, update_lifetime=False)
            
        snapshot = engine.build_snapshot(now=now, activity_mode="testing", activity_data_source="testing", synthetic_job_mode="disabled", share_validation_mode="none")
        hashrate_5m = snapshot["pool"]["rolling"]["5m"]["hashrate"]
        expected_work = (10 * 0.0015) + (20 * 0.00025)
        expected_hashrate = (expected_work / 300) * (2**32)
        self.assertAlmostEqual(hashrate_5m, expected_hashrate, delta=1.0)

    def test_hashrate_estimator_engine_missing_difficulty_fallback(self):
        """Missing difficulty should fallback to assumedShareDifficulty."""
        activity_engine = sys.modules["activity_engine"]
        engine = activity_engine.ActivityEngine(assumed_share_difficulty=0.00025)
        
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        
        # Ingest 10 shares with difficulty=None
        for i in range(10):
            event = activity_engine.ShareEvent(
                wallet="w1", worker="d1", occurred_at=now, accepted=True, difficulty=None
            )
            engine.ingest_event(event, update_lifetime=False)
            
        snapshot = engine.build_snapshot(now=now, activity_mode="testing", activity_data_source="testing", synthetic_job_mode="disabled", share_validation_mode="none")
        hashrate_5m = snapshot["pool"]["rolling"]["5m"]["hashrate"]
        expected = (10 / 300) * 0.00025 * (2**32)
        self.assertAlmostEqual(hashrate_5m, expected, delta=1.0)

    def test_hashrate_estimator_engine_rejected_shares_exclusion(self):
        """Rejected shares should not contribute to hashrate or work."""
        activity_engine = sys.modules["activity_engine"]
        engine = activity_engine.ActivityEngine(assumed_share_difficulty=0.0015)
        
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        
        # Ingest 1 accepted share and 1 rejected share
        event_ok = activity_engine.ShareEvent(
            wallet="w1", worker="d1", occurred_at=now, accepted=True, difficulty=0.0015
        )
        event_rej = activity_engine.ShareEvent(
            wallet="w1", worker="d1", occurred_at=now, accepted=False, difficulty=0.0015
        )
        engine.ingest_event(event_ok, update_lifetime=False)
        engine.ingest_event(event_rej, update_lifetime=False)
        
        snapshot = engine.build_snapshot(now=now, activity_mode="testing", activity_data_source="testing", synthetic_job_mode="disabled", share_validation_mode="none")
        hashrate_5m = snapshot["pool"]["rolling"]["5m"]["hashrate"]
        expected = (1 / 300) * 0.0015 * (2**32)
        self.assertAlmostEqual(hashrate_5m, expected, delta=1.0)

    # ------------------------------------------------------------------

    async def test_notify_debug_capture_default_limit_zero_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(
                tmp_path,
                template_mode="daemon-template",
                template_fetch_interval_seconds=5.0,
                notify_debug_capture_limit=0,
            )
            service = StratumIngressService(
                config,
                rpc_client=SuccessfulTemplateRpcClient(),
            )
            await service.start()

            reader = writer = None
            try:
                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "templateFetchStatus"
                        )
                        == "ok"
                    )
                )

                reader, writer = await self._open_client(service)
                subscribe_response = await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)
                self.assertEqual(notify_message["method"], "mining.notify")

                submit_response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            notify_message["params"][0],
                            notify_message["params"][7],
                            extranonce2="00000001",
                            nonce="00000000",
                        ),
                    },
                )
                self.assertIn("result", submit_response)
                await self._wait_for(
                    lambda: len(self._read_share_events(config.activity_log_path)) == 1
                )
                self.assertFalse(self._notify_debug_capture_path(config).exists())
                self.assertEqual(
                    subscribe_response["result"][2],
                    4,
                )
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_notify_debug_capture_is_bounded_and_matches_wire_notify(self):
        class NotifyCaptureTemplateRpcClient(SuccessfulTemplateRpcClient):
            def get_block_template(self) -> dict[str, object]:
                payload = super().get_block_template()
                payload["previousblockhash"] = (
                    "00000001aa59f20d1eb2b2c8407ef1dcb707927fb908704a1908006726cb42fa"
                )
                return payload

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(
                tmp_path,
                template_mode="daemon-template",
                template_fetch_interval_seconds=5.0,
                notify_debug_capture_limit=1,
            )
            service = StratumIngressService(
                config,
                rpc_client=NotifyCaptureTemplateRpcClient(),
            )
            await service.start()

            reader = writer = None
            try:
                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "templateFetchStatus"
                        )
                        == "ok"
                    )
                )

                reader, writer = await self._open_client(service)
                subscribe_response = await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                difficulty_message = await self._read_json(reader)
                notify_message = await self._read_json(reader)
                self.assertEqual(difficulty_message["method"], "mining.set_difficulty")
                self.assertEqual(notify_message["method"], "mining.notify")
                await self._wait_for(
                    lambda: len(self._read_notify_debug_capture_events(config)) == 1
                )
                capture_record = json.loads(
                    self._read_notify_debug_capture_events(config)[0]
                )
                self.assertEqual(capture_record["event"], "notify")
                self.assertEqual(capture_record["notifyParams"], notify_message["params"])
                self.assertEqual(capture_record["jobId"], notify_message["params"][0])
                self.assertEqual(
                    capture_record["canonicalPrevhash"],
                    "00000001aa59f20d1eb2b2c8407ef1dcb707927fb908704a1908006726cb42fa",
                )
                self.assertEqual(
                    capture_record["wireNotifyPrevhash"],
                    "26cb42fa19080067b908704ab707927f407ef1dc1eb2b2c8aa59f20d00000001",
                )

                first_submit = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            notify_message["params"][0],
                            notify_message["params"][7],
                            extranonce2="00000001",
                            nonce="00000000",
                        ),
                    },
                )
                second_submit = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 4,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            notify_message["params"][0],
                            notify_message["params"][7],
                            extranonce2="00000001",
                            nonce="00000001",
                        ),
                    },
                )
                self.assertIsNotNone(first_submit)
                self.assertIsNotNone(second_submit)

                await self._wait_for(
                    lambda: len(self._read_share_events(config.activity_log_path)) == 2
                )
                self.assertEqual(
                    len(self._read_notify_debug_capture_events(config)),
                    1,
                )
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_submit_with_missing_target_context_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(
                tmp_path,
                template_mode="daemon-template",
                template_fetch_interval_seconds=5.0,
            )
            service = StratumIngressService(
                config,
                rpc_client=SuccessfulTemplateRpcClient(),
            )
            await service.start()

            reader = writer = None
            try:
                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "templateFetchStatus"
                        )
                        == "ok"
                    )
                )

                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)
                job_id = notify_message["params"][0]
                cached_job = service._job_manager.get_job(job_id)
                assert cached_job is not None
                service._job_manager._jobs[job_id] = replace(
                    cached_job,
                    target_context={},
                )

                response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            job_id,
                            notify_message["params"][7],
                        ),
                    },
                )
                self.assertFalse(response["result"])

                await self._wait_for(
                    lambda: self._read_share_events(config.activity_log_path)
                )
                share_event = json.loads(
                    self._read_share_events(config.activity_log_path)[0]
                )
                self.assertEqual(
                    share_event["rejectReason"], "target-context-missing"
                )
                self.assertEqual(
                    share_event["targetValidationStatus"], "target-context-missing"
                )
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_submit_with_mismatched_target_context_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(
                tmp_path,
                template_mode="daemon-template",
                template_fetch_interval_seconds=5.0,
            )
            service = StratumIngressService(
                config,
                rpc_client=SuccessfulTemplateRpcClient(),
            )
            await service.start()

            reader = writer = None
            try:
                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "templateFetchStatus"
                        )
                        == "ok"
                    )
                )

                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)

                response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            notify_message["params"][0],
                            "00000000",
                        ),
                    },
                )
                self.assertFalse(response["result"])

                await self._wait_for(
                    lambda: self._read_share_events(config.activity_log_path)
                )
                share_event = json.loads(
                    self._read_share_events(config.activity_log_path)[0]
                )
                self.assertEqual(
                    share_event["rejectReason"], "target-context-mismatch"
                )
                self.assertEqual(
                    share_event["targetValidationStatus"], "target-context-mismatch"
                )
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_submit_with_preimage_missing_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(
                tmp_path,
                template_mode="daemon-template",
                template_fetch_interval_seconds=5.0,
            )
            service = StratumIngressService(
                config,
                rpc_client=SuccessfulTemplateRpcClient(),
            )
            await service.start()

            reader = writer = None
            try:
                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "templateFetchStatus"
                        )
                        == "ok"
                    )
                )

                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)
                job_id = notify_message["params"][0]
                cached_job = service._job_manager.get_job(job_id)
                assert cached_job is not None
                service._job_manager._jobs[job_id] = replace(
                    cached_job,
                    prevhash=None,
                )

                response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            job_id,
                            notify_message["params"][7],
                        ),
                    },
                )
                self.assertFalse(response["result"])

                await self._wait_for(
                    lambda: self._read_share_events(config.activity_log_path)
                )
                share_event = json.loads(
                    self._read_share_events(config.activity_log_path)[0]
                )
                self.assertEqual(share_event["rejectReason"], "preimage-missing")
                self.assertEqual(
                    share_event["shareHashValidationStatus"], "preimage-missing"
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["comparisonStage"],
                    "template-context",
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["reasonCode"],
                    "template-context-mismatch",
                )
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_submit_with_preimage_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(
                tmp_path,
                template_mode="daemon-template",
                template_fetch_interval_seconds=5.0,
            )
            service = StratumIngressService(
                config,
                rpc_client=SuccessfulTemplateRpcClient(),
            )
            await service.start()

            reader = writer = None
            try:
                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "templateFetchStatus"
                        )
                        == "ok"
                    )
                )

                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)
                issued_ntime = int(notify_message["params"][7], 16)
                mismatched_ntime = f"{issued_ntime + 1:08x}"

                response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            notify_message["params"][0],
                            mismatched_ntime,
                        ),
                    },
                )
                self.assertFalse(response["result"])

                await self._wait_for(
                    lambda: self._read_share_events(config.activity_log_path)
                )
                share_event = json.loads(
                    self._read_share_events(config.activity_log_path)[0]
                )
                self.assertEqual(share_event["rejectReason"], "preimage-mismatch")
                self.assertEqual(
                    share_event["shareHashValidationStatus"], "preimage-mismatch"
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["comparisonStage"],
                    "ntime-normalization",
                )
                self.assertEqual(
                    share_event["shareHashDiagnostic"]["reasonCode"],
                    "ntime-normalization-mismatch",
                )
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_extranonce_subscribe_is_a_noop_success(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(tmp_path)
            service = StratumIngressService(config)
            await service.start()

            reader = writer = None
            try:
                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                extranonce_response = await self._rpc_call(
                    reader,
                    writer,
                    {"id": 2, "method": "mining.extranonce.subscribe", "params": []},
                )
                self.assertTrue(extranonce_response["result"])
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_submit_with_previous_job_id_is_tagged_previous(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(
                tmp_path,
                synthetic_job_interval_seconds=1.0,
            )
            service = StratumIngressService(config)
            await service.start()

            reader = writer = None
            try:
                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                first_notify = await self._read_json(reader)
                second_difficulty = await asyncio.wait_for(
                    self._read_json(reader), timeout=2.5
                )
                second_notify = await asyncio.wait_for(self._read_json(reader), timeout=2.5)

                self.assertEqual(first_notify["method"], "mining.notify")
                self.assertEqual(second_difficulty["method"], "mining.set_difficulty")
                self.assertEqual(second_notify["method"], "mining.notify")
                self.assertEqual(
                    second_difficulty["params"],
                    [98.304],
                )

                response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            first_notify["params"][0],
                            first_notify["params"][7],
                        ),
                    },
                )
                self.assertTrue(response["result"])

                await self._wait_for(
                    lambda: self._read_share_events(config.activity_log_path)
                )
                share_event = json.loads(
                    self._read_share_events(config.activity_log_path)[0]
                )
                self.assertEqual(share_event["jobStatus"], "previous")
                self.assertEqual(share_event["jobId"], first_notify["params"][0])
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_submit_with_malformed_params_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(tmp_path)
            service = StratumIngressService(config)
            await service.start()

            reader = writer = None
            try:
                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                await self._read_json(reader)

                response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "", "extra"],
                    },
                )
                self.assertFalse(response["result"])

                await self._wait_for(
                    lambda: self._read_share_events(config.activity_log_path)
                )
                share_event = json.loads(
                    self._read_share_events(config.activity_log_path)[0]
                )
                self.assertEqual(share_event["jobStatus"], "malformed")
                self.assertEqual(share_event["status"], "rejected")
                self.assertEqual(share_event["rejectReason"], "malformed-submit")
                self.assertIsNone(share_event["jobId"])
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_submit_with_wrong_extranonce2_width_is_rejected_as_malformed(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(tmp_path)
            service = StratumIngressService(config)
            await service.start()

            reader = writer = None
            try:
                subscribe_response = None
                reader, writer = await self._open_client(service)
                subscribe_response = await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)

                self.assertEqual(subscribe_response["result"][2], 4)

                response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            notify_message["params"][0],
                            notify_message["params"][7],
                            extranonce2="000001",
                        ),
                    },
                )
                self.assertFalse(response["result"])

                await self._wait_for(
                    lambda: self._read_share_events(config.activity_log_path)
                )
                share_event = json.loads(
                    self._read_share_events(config.activity_log_path)[0]
                )
                self.assertEqual(share_event["jobStatus"], "malformed")
                self.assertEqual(share_event["rejectReason"], "malformed-submit")
                self.assertEqual(
                    share_event["rejectDetail"],
                    "submit extranonce2 must be 8-char hex",
                )
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_submit_with_non_hex_nonce_is_rejected_as_malformed(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(tmp_path)
            service = StratumIngressService(config)
            await service.start()

            reader = writer = None
            try:
                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)

                response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            notify_message["params"][0],
                            notify_message["params"][7],
                            nonce="zzzzzzzz",
                        ),
                    },
                )
                self.assertFalse(response["result"])

                await self._wait_for(
                    lambda: self._read_share_events(config.activity_log_path)
                )
                share_event = json.loads(
                    self._read_share_events(config.activity_log_path)[0]
                )
                self.assertEqual(share_event["jobStatus"], "malformed")
                self.assertEqual(share_event["rejectReason"], "malformed-submit")
                self.assertEqual(
                    share_event["rejectDetail"],
                    "submit nonce must be 8-char hex",
                )
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_submit_with_unknown_job_id_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(tmp_path)
            service = StratumIngressService(config)
            await service.start()

            reader = writer = None
            try:
                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                await self._read_json(reader)

                response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": [
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            "job-not-known-here",
                            "00000000",
                            "661dc000",
                            "00000000",
                        ],
                    },
                )
                self.assertFalse(response["result"])

                await self._wait_for(
                    lambda: self._read_share_events(config.activity_log_path)
                )
                share_event = json.loads(
                    self._read_share_events(config.activity_log_path)[0]
                )
                self.assertEqual(share_event["jobStatus"], "unknown")
                self.assertEqual(share_event["status"], "rejected")
                self.assertEqual(share_event["rejectReason"], "unknown-job")
                self.assertEqual(share_event["jobId"], "job-not-known-here")
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_restart_like_unknown_job_id_gets_backlog_detail(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(tmp_path)
            service = StratumIngressService(config)
            await service.start()

            reader = writer = None
            try:
                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)

                self.assertEqual(notify_message["method"], "mining.notify")

                response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": [
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            "job-0000000000000010",
                            "00000000",
                            "661dc000",
                            "00000000",
                        ],
                    },
                )
                self.assertFalse(response["result"])

                await self._wait_for(
                    lambda: self._read_share_events(config.activity_log_path)
                )
                share_event = json.loads(
                    self._read_share_events(config.activity_log_path)[0]
                )
                self.assertEqual(share_event["jobStatus"], "unknown")
                self.assertEqual(share_event["rejectReason"], "unknown-job")
                self.assertEqual(
                    share_event["rejectDetail"],
                    "job id not present in active or retired cache; possible restart backlog from prior ingress process",
                )
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_submit_with_stale_job_id_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(
                tmp_path,
                synthetic_job_interval_seconds=30.0,
                template_job_ttl_seconds=1,
            )
            service = StratumIngressService(config)
            await service.start()

            reader = writer = None
            try:
                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)
                await asyncio.sleep(1.2)

                response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            notify_message["params"][0],
                            notify_message["params"][7],
                        ),
                    },
                )
                self.assertFalse(response["result"])

                await self._wait_for(
                    lambda: self._read_share_events(config.activity_log_path)
                )
                share_event = json.loads(
                    self._read_share_events(config.activity_log_path)[0]
                )
                self.assertEqual(share_event["jobStatus"], "stale")
                self.assertEqual(share_event["rejectReason"], "stale-job")
                self.assertEqual(share_event["status"], "rejected")
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_duplicate_submit_is_rejected_within_bounded_window(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(tmp_path)
            service = StratumIngressService(config)
            await service.start()

            reader = writer = None
            try:
                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)

                submit_params = self._submit_params(
                    "PEPEPOW1KnownWalletAddress000000.rig01",
                    notify_message["params"][0],
                    notify_message["params"][7],
                )
                first_response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": submit_params,
                    },
                )
                duplicate_response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 4,
                        "method": "mining.submit",
                        "params": submit_params,
                    },
                )

                self.assertTrue(first_response["result"])
                self.assertFalse(duplicate_response["result"])

                await self._wait_for(
                    lambda: len(self._read_share_events(config.activity_log_path)) == 2
                )
                share_events = [
                    json.loads(line)
                    for line in self._read_share_events(config.activity_log_path)
                ]
                self.assertEqual(share_events[0]["status"], "accepted")
                self.assertEqual(share_events[1]["status"], "rejected")
                self.assertEqual(
                    share_events[1]["rejectReason"], "duplicate-submit"
                )
                self.assertTrue(share_events[1]["duplicateSubmit"])
                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "submitHashInvalidCount"
                        )
                        == 1
                    )
                )
                activity_snapshot = self._load_json(config.activity_snapshot_output_path)
                self.assertEqual(
                    activity_snapshot["meta"]["submitHashValidCount"], 1
                )
                self.assertEqual(
                    activity_snapshot["meta"]["submitHashInvalidCount"], 1
                )
                self.assertEqual(
                    activity_snapshot["meta"]["submitRejectReasonCounts"][
                        "duplicate-submit"
                    ],
                    1,
                )
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_repeated_unknown_reject_logs_are_summarized(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(tmp_path)
            service = StratumIngressService(config)
            session_stats = SessionStats()
            assessment = SubmitAssessment(
                job_status="unknown",
                submit_job_id="job-0000000000000010",
                cached_job=None,
                accepted=False,
                reject_reason="unknown-job",
                detail="job id not present in active or retired cache; possible restart backlog from prior ingress process",
            )

            with self.assertLogs("pepepow.stratum_ingress", level="WARNING") as captured:
                service._log_submit_outcome(
                    session_id="session-1",
                    remote_address="127.0.0.1:9999",
                    share_count=1,
                    submit_job_id=assessment.submit_job_id,
                    current_job_id="job-0000000000000003",
                    previous_job_id="job-0000000000000002",
                    assessment=assessment,
                    session_stats=session_stats,
                )
                service._log_submit_outcome(
                    session_id="session-1",
                    remote_address="127.0.0.1:9999",
                    share_count=2,
                    submit_job_id=assessment.submit_job_id,
                    current_job_id="job-0000000000000003",
                    previous_job_id="job-0000000000000002",
                    assessment=assessment,
                    session_stats=session_stats,
                )
                service._flush_reject_log_summary(
                    session_id="session-1",
                    remote_address="127.0.0.1:9999",
                    session_stats=session_stats,
                )

            self.assertEqual(len(captured.records), 2)
            self.assertIn("Submit rejected:", captured.output[0])
            self.assertIn("Submit rejected repeatedly:", captured.output[1])
            self.assertIn("suppressedCount=1", captured.output[1])

    async def test_stop_closes_active_client_after_notify_loop_started(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(
                tmp_path,
                synthetic_job_interval_seconds=1.0,
            )
            service = StratumIngressService(config)
            await service.start()

            reader = writer = None
            try:
                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                await self._read_json(reader)

                await asyncio.wait_for(service.stop(), timeout=2.0)
                self.assertEqual(await asyncio.wait_for(reader.readline(), timeout=2.0), b"")
                writer.close()
                await writer.wait_closed()
                writer = None
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_rotation_and_restart_recovery_preserve_activity(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(
                tmp_path,
                activity_log_rotate_bytes=900,
                activity_log_retention_files=4,
            )

            pre_snapshot = await self._run_share_session(config, share_count=24)
            rotated_logs = sorted(tmp_path.glob("shares.*-*.jsonl"))
            self.assertGreaterEqual(len(rotated_logs), 1)
            self.assertTrue(
                all(
                    re.fullmatch(r"shares\.\d{20}-\d{20}\.jsonl", path.name)
                    for path in rotated_logs
                )
            )

            restart_service = StratumIngressService(config)
            await restart_service.start()
            try:
                post_snapshot = self._load_json(config.activity_snapshot_output_path)
            finally:
                await restart_service.stop()

            self.assertEqual(
                pre_snapshot["miners"]["PEPEPOW1KnownWalletAddress000000"]["summary"][
                    "acceptedShares"
                ],
                post_snapshot["miners"]["PEPEPOW1KnownWalletAddress000000"]["summary"][
                    "acceptedShares"
                ],
            )
            self.assertEqual(
                pre_snapshot["pool"]["rolling"]["15m"]["shareCount"],
                post_snapshot["pool"]["rolling"]["15m"]["shareCount"],
            )
            self.assertEqual(pre_snapshot["meta"]["warningCount"], 0)
            self.assertEqual(post_snapshot["meta"]["warningCount"], 0)

    async def test_share_log_recreated_after_external_unlink(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(tmp_path)
            service = StratumIngressService(config)
            await service.start()

            reader = writer = None
            try:
                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)
                self.assertEqual(notify_message["method"], "mining.notify")

                first_response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            notify_message["params"][0],
                            notify_message["params"][7],
                            extranonce2="00000003",
                            nonce="00000004",
                        ),
                    },
                )
                self.assertTrue(first_response["result"])
                await self._wait_for(
                    lambda: len(self._read_share_events(config.activity_log_path)) == 1
                )

                config.activity_log_path.unlink()

                second_response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 4,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            notify_message["params"][0],
                            notify_message["params"][7],
                            extranonce2="00000004",
                            nonce="00000005",
                        ),
                    },
                )
                self.assertTrue(second_response["result"])
                await self._wait_for(
                    lambda: len(self._read_share_events(config.activity_log_path)) == 1
                )

                share_event = json.loads(self._read_share_events(config.activity_log_path)[0])
                self.assertEqual(share_event["sequence"], 2)

                await self._wait_for(
                    lambda: self._load_json(config.activity_snapshot_output_path)["pool"][
                        "activeMiners"
                    ]
                    == 1
                )
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_replay_window_boundary_warns_when_retention_truncates_tail(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(
                tmp_path,
                activity_log_rotate_bytes=200,
                activity_log_retention_files=1,
            )

            pre_snapshot = await self._run_share_session(
                config,
                share_count=60,
                submit_pause_seconds=0.02,
            )
            self.assertEqual(pre_snapshot["meta"]["warningCount"], 0)
            rotated_logs = list(tmp_path.glob("shares.*-*.jsonl"))
            self.assertEqual(len(rotated_logs), 1)

            restart_service = StratumIngressService(config)
            await restart_service.start()
            try:
                post_snapshot = self._load_json(config.activity_snapshot_output_path)
            finally:
                await restart_service.stop()

            self.assertGreater(post_snapshot["meta"]["warningCount"], 0)
            self.assertEqual(
                pre_snapshot["miners"]["PEPEPOW1KnownWalletAddress000000"]["summary"][
                    "acceptedShares"
                ],
                post_snapshot["miners"]["PEPEPOW1KnownWalletAddress000000"]["summary"][
                    "acceptedShares"
                ],
            )
            self.assertLess(
                post_snapshot["pool"]["rolling"]["15m"]["shareCount"],
                pre_snapshot["pool"]["rolling"]["15m"]["shareCount"],
            )

    async def _run_share_session(
        self,
        config: PoolCoreConfig,
        *,
        share_count: int,
        submit_pause_seconds: float = 0.0,
    ) -> dict:
        service = StratumIngressService(config)
        await service.start()

        reader = writer = None
        try:
            reader, writer = await self._open_client(service)
            await self._rpc_call(
                reader,
                writer,
                {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
            )
            writer.write(
                json.dumps(
                    {
                        "id": 2,
                        "method": "mining.authorize",
                        "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                    }
                ).encode("utf-8")
                + b"\n"
            )
            await writer.drain()

            await self._read_json(reader)
            await self._read_json(reader)
            notify_message = await self._read_json(reader)
            self.assertEqual(notify_message["method"], "mining.notify")

            for request_id in range(3, 3 + share_count):
                response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": request_id,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            notify_message["params"][0],
                            notify_message["params"][7],
                            extranonce2=f"{request_id:08x}",
                            nonce=f"{(request_id + 1):08x}",
                        ),
                    },
                )
                self.assertTrue(response["result"])
                if submit_pause_seconds > 0:
                    await asyncio.sleep(submit_pause_seconds)

            writer.close()
            await writer.wait_closed()
            writer = None
            await service.stop()
            return self._load_json(config.activity_snapshot_output_path)
        finally:
            if writer is not None:
                writer.close()
                await writer.wait_closed()

    async def _open_client(self, service: StratumIngressService):
        assert service._server is not None
        host, port = service._server.sockets[0].getsockname()[:2]
        return await asyncio.open_connection(host, port)

    async def _rpc_call(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        payload: dict[str, object],
    ) -> dict:
        writer.write(json.dumps(payload).encode("utf-8") + b"\n")
        await writer.drain()
        request_id = payload["id"]

        while True:
            response = await self._read_json(reader)
            if response.get("id") == request_id:
                return response

    async def _read_json(self, reader: asyncio.StreamReader) -> dict:
        return json.loads((await reader.readline()).decode("utf-8"))

    def _submit_params(
        self,
        login: str,
        job_id: str,
        ntime: str,
        *,
        extranonce2: str = "00000001",
        nonce: str = "00000001",
    ) -> list[str]:
        return [login, job_id, extranonce2, ntime, nonce]

    async def _wait_for(self, predicate, timeout: float = 3.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if predicate():
                return
            await asyncio.sleep(0.05)
        self.fail("Timed out waiting for predicate")

    def _load_json(self, path: Path) -> dict:
        return json.loads(path.read_text(encoding="utf-8"))

    def _read_share_events(self, path: Path) -> list[str]:
        if not path.exists():
            return []
        return path.read_text(encoding="utf-8").splitlines()

    def _candidate_event_log_path(self, config: PoolCoreConfig) -> Path:
        return config.activity_log_path.with_name("candidate-events.jsonl")

    def _read_candidate_events(self, config: PoolCoreConfig) -> list[str]:
        path = self._candidate_event_log_path(config)
        if not path.exists():
            return []
        return path.read_text(encoding="utf-8").splitlines()

    def _candidate_outcome_event_log_path(self, config: PoolCoreConfig) -> Path:
        return config.activity_log_path.with_name("candidate-outcome-events.jsonl")

    def _read_candidate_outcome_events(self, config: PoolCoreConfig) -> list[str]:
        path = self._candidate_outcome_event_log_path(config)
        if not path.exists():
            return []
        return path.read_text(encoding="utf-8").splitlines()

    def _share_hash_probe_log_path(self, config: PoolCoreConfig) -> Path:
        return config.activity_log_path.with_name("share-hash-probe.jsonl")

    def _read_share_hash_probe_events(self, config: PoolCoreConfig) -> list[str]:
        path = self._share_hash_probe_log_path(config)
        if not path.exists():
            return []
        return path.read_text(encoding="utf-8").splitlines()

    def _notify_debug_capture_path(self, config: PoolCoreConfig) -> Path:
        return config.activity_log_path.with_name("notify-debug-capture.jsonl")

    def _read_notify_debug_capture_events(self, config: PoolCoreConfig) -> list[str]:
        path = self._notify_debug_capture_path(config)
        if not path.exists():
            return []
        return path.read_text(encoding="utf-8").splitlines()

    def _notify_evidence_path(self, config: PoolCoreConfig) -> Path:
        return config.activity_log_path.with_name("notify-evidence.jsonl")

    def _read_notify_evidence_events(self, config: PoolCoreConfig) -> list[str]:
        path = self._notify_evidence_path(config)
        if not path.exists():
            return []
        return path.read_text(encoding="utf-8").splitlines()

    def _make_config(
        self,
        tmp_path: Path,
        *,
        synthetic_job_interval_seconds: float = 30.0,
        template_mode: str = "synthetic",
        template_fetch_interval_seconds: float = 15.0,
        template_job_ttl_seconds: int = 180,
        enable_real_submitblock: bool = False,
        real_submitblock_max_sends: int = 1,
        activity_log_rotate_bytes: int = 32 * 1024 * 1024,
        activity_log_retention_files: int = 8,
        notify_debug_capture_limit: int = 0,
        low_diff_share_full_log_every_n: int = 1,
        stratum_notify_clean_jobs_legacy: bool = False,
        stratum_wire_difficulty_scale: float = 65536.0,
        stratum_vardiff_enabled: bool = False,
        stratum_vardiff_initial_difficulty: float = 0.1,
        stratum_vardiff_min_difficulty: float = 0.01,
        stratum_vardiff_max_difficulty: float = 64.0,
        stratum_vardiff_target_share_interval_seconds: float = 15.0,
    ) -> PoolCoreConfig:
        return PoolCoreConfig(
            coin_name="PEPEPOW",
            algorithm="hoohashv110-pepew",
            fee_percent=1.0,
            min_payout=10.0,
            stratum_host="pool.example.com",
            stratum_port=3333,
            stratum_tls=False,
            stratum_bind_host="127.0.0.1",
            stratum_bind_port=0,
            rpc_url="http://127.0.0.1:8834",
            rpc_user="",
            rpc_password="",
            rpc_timeout_seconds=1.0,
            snapshot_output_path=tmp_path / "runtime.json",
            activity_snapshot_output_path=tmp_path / "activity-snapshot.json",
            snapshot_interval_seconds=60,
            activity_snapshot_interval_seconds=0.1,
            rpc_cache_ttl_seconds=1,
            recent_blocks_limit=1,
            stale_after_seconds=180,
            producer_name="test",
            activity_log_path=tmp_path / "shares.jsonl",
            activity_window_seconds=900,
            activity_mode="testing-local-ingest",
            stratum_queue_maxsize=1000,
            hashrate_assumed_share_difficulty=1.0,
            estimated_hashrate_assumed_share_difficulty=1.0,
            synthetic_job_interval_seconds=synthetic_job_interval_seconds,
            template_mode=template_mode,
            template_fetch_interval_seconds=template_fetch_interval_seconds,
            template_job_ttl_seconds=template_job_ttl_seconds,
            template_job_cache_size=64,
            enable_real_submitblock=enable_real_submitblock,
            real_submitblock_max_sends=real_submitblock_max_sends,
            activity_log_rotate_bytes=activity_log_rotate_bytes,
            activity_log_retention_files=activity_log_retention_files,
            low_diff_share_full_log_every_n=low_diff_share_full_log_every_n,
            notify_debug_capture_limit=notify_debug_capture_limit,
            stratum_notify_clean_jobs_legacy=stratum_notify_clean_jobs_legacy,
            stratum_wire_difficulty_scale=stratum_wire_difficulty_scale,
            stratum_vardiff_enabled=stratum_vardiff_enabled,
            stratum_vardiff_initial_difficulty=stratum_vardiff_initial_difficulty,
            stratum_vardiff_min_difficulty=stratum_vardiff_min_difficulty,
            stratum_vardiff_max_difficulty=stratum_vardiff_max_difficulty,
            stratum_vardiff_target_share_interval_seconds=stratum_vardiff_target_share_interval_seconds,
            stratum_vardiff_retarget_interval_seconds=60.0,
            stratum_vardiff_min_shares=4,
            stratum_vardiff_fast_share_interval_seconds=8.0,
            stratum_vardiff_slow_share_interval_seconds=25.0,
        )

    def _extract_structured_log(
        self,
        output: list[str],
        prefix: str,
    ) -> dict[str, object]:
        for line in output:
            if prefix in line:
                return json.loads(line.split(prefix, 1)[1])
    def test_build_submitblock_header_serializes_prevhash_as_expected_by_daemon(self):
        canonical_prev = "0000000339a4cb7f57737832f35842faabb07b0081623f169e87cd0f57767a51"
        expected_serialized = bytes.fromhex(canonical_prev)[::-1].hex()
        header = bytes.fromhex("00400020" + expected_serialized + "34" * 32 + "11223344" + "55667788" + "aabbccdd")
        res = stratum_ingress._build_submitblock_header(
            header,
            submitblock_prevhash_hex=None,
            job_prevhash_hex=None
        )
        self.assertEqual(res[4:36].hex(), expected_serialized)
        
        extracted_canonical = stratum_ingress._extract_header_prevhash_canonical_hex(res.hex())
        self.assertEqual(extracted_canonical, canonical_prev)

        display_prevhash = "0000000339a4cb7f57737832f35842faabb07b0081623f169e87cd0f57767a51"
        expected_nomp = "030000007fcba43932787357fa4258f3007bb0ab163f62810fcd879e517a7657"
        nomp_swapped = stratum_ingress._swap_prevhash_words_for_pepew_header(display_prevhash)
        self.assertEqual(nomp_swapped, expected_nomp)

    async def test_full_path_candidate_identity_and_hashing(self):
        class AsymmetricTemplateRpcClient(SuccessfulTemplateRpcClient):
            def get_block_template(self) -> dict[str, object]:
                tpl = super().get_block_template()
                tpl["previousblockhash"] = self._best_block_hash
                return tpl

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            rpc_client = AsymmetricTemplateRpcClient(
                allow_submitblock=True,
                submitblock_result="high-hash",
                best_block_hash="0000000339a4cb7f57737832f35842faabb07b0081623f169e87cd0f57767a51",
            )
            config = self._make_config(
                tmp_path,
                template_mode="daemon-template",
                template_fetch_interval_seconds=5.0,
                enable_real_submitblock=True,
            )
            service = StratumIngressService(
                config,
                rpc_client=rpc_client,
            )
            await service.start()

            reader = writer = None
            try:
                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "templateFetchStatus"
                        )
                        == "ok"
                    )
                )

                reader, writer = await self._open_client(service)
                subscribe_response = await self._rpc_call(
                    reader,
                    writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)
                await self._read_json(reader)
                notify_message = await self._read_json(reader)
                job_id = notify_message["params"][0]
                cached_job = service._job_manager.get_job(job_id)
                assert cached_job is not None

                expected_nomp_prevhash = "57767a519e87cd0f81623f16abb07b00f35842fa5773783239a4cb7f00000003"
                self.assertEqual(notify_message["params"][1], expected_nomp_prevhash)

                target_context = dict(cached_job.target_context)
                target_context["target"] = "f" * 64
                service._job_manager._jobs[job_id] = replace(
                    cached_job,
                    target_context=target_context,
                )

                submit_response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            job_id,
                            notify_message["params"][7],
                        ),
                    },
                )
                self.assertTrue(submit_response["result"])

                await self._wait_for(
                    lambda: len(self._read_share_events(config.activity_log_path)) == 1
                )
                share_event = json.loads(self._read_share_events(config.activity_log_path)[0])
                diag = share_event["shareHashDiagnostic"]
                artifact = diag.get("candidateArtifact") or {}
                c_hdr_hex = artifact.get("candidateBlockHeaderHex")
                sub_hdr_hex = artifact.get("submitblockHeaderHex")
                c_block_hex = artifact.get("candidateBlockHex")

                self.assertEqual(sub_hdr_hex, c_hdr_hex)
                self.assertEqual(sub_hdr_hex, c_block_hex[:160])

                from pepepow_pow import hoohash_v110, blake3_hash
                header_bytes = bytes.fromhex(c_hdr_hex)
                masked_header = header_bytes[:76] + (b"\x00" * 4)
                nonce = int.from_bytes(header_bytes[76:80], byteorder="little")
                expected_hash = hoohash_v110(blake3_hash(masked_header), blake3_hash(header_bytes), nonce)[::-1].hex()

                self.assertEqual(diag["submitblockPayloadHash"], expected_hash)

                expected_unswapped_prevhash = "0000000339a4cb7f57737832f35842faabb07b0081623f169e87cd0f57767a51"
                expected_serialized_prevhash = bytes.fromhex(expected_unswapped_prevhash)[::-1].hex()
                self.assertEqual(sub_hdr_hex[8:72], expected_serialized_prevhash)

                self.assertEqual(
                    diag["submitblockHeaderPrevhashCanonical"],
                    expected_unswapped_prevhash,
                )
                self.assertEqual(
                    diag["submitblockHeaderPrevhashRaw"],
                    expected_serialized_prevhash,
                )
                self.assertTrue(
                    diag["submitblockPrevhashGuardPayloadMatchedJob"]
                )

                await self._wait_for(
                    lambda: len(self._read_candidate_events(config)) == 1
                )
                candidate_event = json.loads(self._read_candidate_events(config)[0])
                self.assertEqual(
                    candidate_event["submitblockHeaderPrevhashCanonical"],
                    expected_unswapped_prevhash,
                )
                self.assertEqual(
                    candidate_event["submitblockHeaderPrevhashRaw"],
                    expected_serialized_prevhash,
                )
                self.assertTrue(
                    candidate_event["submitblockPrevhashGuardPayloadMatchedJob"]
                )

            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_pre_rpc_stale_prevblk_guard_skips_submit_without_consuming_budget(self):
        """B-classification fix: guard passes, but daemon tip advances before the
        immediate pre-RPC get_best_block_hash() call.  submitblock must NOT be
        called and the send budget must NOT be decremented."""

        CANDIDATE_PREVHASH = "a" * 64   # what the candidate was built on
        GUARD_BEST_HASH    = CANDIDATE_PREVHASH   # guard sees a matching tip ...
        NEW_BEST_HASH      = "b" * 64             # ... then tip advances before RPC

        class TipAdvancingRpcClient(SuccessfulTemplateRpcClient):
            """First get_best_block_hash() -> guard hash (matches candidate).
            Second get_best_block_hash() -> new tip (race window triggered)."""
            def __init__(self) -> None:
                super().__init__(
                    allow_submitblock=False,     # must NOT be called
                    best_block_hash=GUARD_BEST_HASH,
                )
                self._call_count = 0

            def get_block_template(self) -> dict[str, object]:
                tpl = super().get_block_template()
                tpl["previousblockhash"] = CANDIDATE_PREVHASH
                return tpl

            def get_best_block_hash(self) -> str:
                self._call_count += 1
                if self._call_count == 1:
                    return GUARD_BEST_HASH   # guard check passes
                return NEW_BEST_HASH          # pre-RPC recheck: tip changed

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            rpc_client = TipAdvancingRpcClient()
            config = self._make_config(
                tmp_path,
                template_mode="daemon-template",
                template_fetch_interval_seconds=5.0,
                enable_real_submitblock=True,
                real_submitblock_max_sends=1,
            )
            service = StratumIngressService(config, rpc_client=rpc_client)
            await service.start()

            reader = writer = None
            try:
                # Wait for template to be fetched
                await self._wait_for(
                    lambda: (
                        config.activity_snapshot_output_path.exists()
                        and self._load_json(config.activity_snapshot_output_path)["meta"].get(
                            "templateFetchStatus"
                        ) == "ok"
                    )
                )

                reader, writer = await self._open_client(service)
                await self._rpc_call(
                    reader, writer,
                    {"id": 1, "method": "mining.subscribe", "params": ["test-miner/1.0"]},
                )
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": ["PEPEPOW1KnownWalletAddress000000.rig01", "x"],
                        }
                    ).encode("utf-8") + b"\n"
                )
                await writer.drain()

                await self._read_json(reader)   # authorize response
                await self._read_json(reader)   # difficulty notification
                notify_message = await self._read_json(reader)
                job_id = notify_message["params"][0]

                # Patch the job target so the share looks like a block candidate
                cached_job = service._job_manager.get_job(job_id)
                assert cached_job is not None
                target_context = dict(cached_job.target_context)
                target_context["target"] = "f" * 64
                service._job_manager._jobs[job_id] = replace(
                    cached_job, target_context=target_context
                )

                submit_response = await self._rpc_call(
                    reader, writer,
                    {
                        "id": 3,
                        "method": "mining.submit",
                        "params": self._submit_params(
                            "PEPEPOW1KnownWalletAddress000000.rig01",
                            job_id,
                            notify_message["params"][7],
                        ),
                    },
                )
                # Stratum layer still accepts the submit
                self.assertTrue(submit_response["result"])

                # Wait for share event
                await self._wait_for(
                    lambda: len(self._read_share_events(config.activity_log_path)) == 1
                )
                share_event = json.loads(self._read_share_events(config.activity_log_path)[0])
                diag = share_event["shareHashDiagnostic"]

                # 1. submitblock must NOT have been called
                self.assertEqual(rpc_client.submitblock_calls, [],
                                 "submitblock must not be called when pre-RPC tip changed")

                # 2. status must be stale-prevblk skipped
                self.assertEqual(
                    diag["submitblockRealSubmitStatus"],
                    "submit-skipped-stale-prevblk",
                )
                self.assertFalse(diag["submitblockAttempted"])
                self.assertFalse(diag["submitblockSent"])

                # 3. send budget NOT consumed
                counts = service._submit_validation_counts
                self.assertEqual(counts["realSubmitblockSentCount"], 0,
                                 "send budget must not be consumed on pre-RPC stale skip")
                self.assertEqual(counts["realSubmitblockSendBudgetRemaining"], 1,
                                 "budget remaining must stay at 1")

                # 4. candidate event records stale-prevblk
                await self._wait_for(
                    lambda: len(self._read_candidate_events(config)) == 1
                )
                candidate_event = json.loads(self._read_candidate_events(config)[0])
                self.assertEqual(
                    candidate_event["submitblockRealSubmitStatus"],
                    "submit-skipped-stale-prevblk",
                )
                self.assertFalse(candidate_event["submitblockAttempted"])
                self.assertFalse(candidate_event["submitblockSent"])

                # 5. exactly two get_best_block_hash calls: guard + pre-RPC recheck
                self.assertEqual(rpc_client._call_count, 2,
                                 "expected exactly two get_best_block_hash calls: guard + pre-RPC")

            finally:
                if writer is not None:
                    writer.close()
                await service.stop()


    def test_submitblock_header_version_consistency(self):
        class DummyJob:
            version = "20004000"
            prevhash = "1" * 64
            nbits = "1c0ffff0"
            ntime = "65c31693"
            coinb1 = "01000000"
            coinb2 = "00000000"
            merkle_branch = ()
            assigned_difficulty = 1.0

        cached_job = DummyJob()
        # Build the share validation header
        preimage = stratum_ingress._build_share_header_preimage(
            cached_job,
            extranonce1="00000000",
            extranonce2="00000000",
            ntime="65c31693",
            nonce="00000000",
            version_source_order=False,
        )
        self.assertEqual(preimage.status, "preimage-ready")
        self.assertIsNotNone(preimage.header)
        share_val_header = preimage.header
        
        # Verify the version of the share-validation header starts with 00400020 (reversing "20004000")
        self.assertTrue(share_val_header.hex().startswith("00400020"))
        
        # Build submitblock header
        submit_prev = "33" * 32
        job_prev = "1" * 32
        submitblock_header = stratum_ingress._build_submitblock_header(
            share_val_header,
            submitblock_prevhash_hex=submit_prev,
            job_prevhash_hex=job_prev
        )
        # Verify submitblock header starts with 00400020
        self.assertTrue(submitblock_header.hex().startswith("00400020"))
        
        # Assert they use the same authoritative version source
        self.assertEqual(share_val_header[:4], submitblock_header[:4])

    def test_candidate_block_merkle_root_correctness(self):
        raw_template = SuccessfulTemplateRpcClient().get_block_template()
        fetched_at = stratum_ingress.utc_now()
        snapshot = template_jobs._parse_block_template(
            raw_template,
            fetched_at=fetched_at,
        )
        job = template_jobs.JobRecord(
            job_id="job-abc",
            template_anchor=snapshot.template_anchor,
            assigned_difficulty=1.0,
            target_context=snapshot.target_context,
            created_at=fetched_at,
            expires_at=fetched_at + timedelta(seconds=60),
            stale_basis="test",
            source="daemon-template",
            prevhash=snapshot.prevhash,
            version=snapshot.version,
            nbits=snapshot.nbits,
            ntime=snapshot.ntime,
            coinb1=snapshot.coinb1,
            coinb2=snapshot.coinb2,
            merkle_branch=snapshot.merkle_branch,
            preimage_context=snapshot.preimage_context,
            authoritative_context=snapshot.authoritative_context,
        )
        
        extranonce1 = "00000001"
        extranonce2 = "0000000000000002"
        ntime = job.ntime
        nonce = "00000003"
        
        preimage = stratum_ingress._build_share_header_preimage(
            job,
            extranonce1=extranonce1,
            extranonce2=extranonce2,
            ntime=ntime,
            nonce=nonce,
        )
        self.assertEqual(preimage.status, "preimage-ready")
        self.assertIsNotNone(preimage.header)
        
        artifact_dict = stratum_ingress._prepare_candidate_artifact(
            job,
            header=preimage.header,
            share_hash=b"\x00"*32,
            extranonce1_hex=extranonce1,
            extranonce2_hex=extranonce2,
            ntime_hex=ntime,
            nonce_hex=nonce,
            block_target_hex="0f"*32,
        )
        self.assertEqual(artifact_dict["candidatePrepStatus"], "candidate-prepared-complete")
        artifact = artifact_dict["candidateArtifact"]
        
        candidate_block_hex = artifact["candidateBlockHex"]
        header_hex = candidate_block_hex[:160]
        header_bytes = bytes.fromhex(header_hex)
        header_merkle_root = header_bytes[36:68]
        
        coinbase_hex = artifact["coinbaseTransactionHex"]
        tx_hexes = [coinbase_hex] + list(job.authoritative_context["transactionDataHexes"])
        
        import hashlib
        layer = []
        for tx_hex in tx_hexes:
            tx_bytes = bytes.fromhex(tx_hex)
            tx_hash = hashlib.sha256(hashlib.sha256(tx_bytes).digest()).digest()
            layer.append(tx_hash)
        
        while len(layer) > 1:
            if len(layer) % 2 == 1:
                layer.append(layer[-1])
            layer = [
                hashlib.sha256(hashlib.sha256(layer[i] + layer[i+1]).digest()).digest()
                for i in range(0, len(layer), 2)
            ]
        
        self.assertEqual(layer[0].hex(), header_merkle_root.hex())

    async def test_fixed_difficulty_live_baseline_behavior(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            config = self._make_config(
                tmp_path,
                stratum_vardiff_enabled=False,
                stratum_vardiff_initial_difficulty=0.0015,
            )
            service = StratumIngressService(config)
            await service.start()

            reader = writer = None
            try:
                reader, writer = await self._open_client(service)
                subscribe_response = await self._rpc_call(
                    reader,
                    writer,
                    {
                        "id": 1,
                        "method": "mining.subscribe",
                        "params": ["test-miner/1.0"],
                    },
                )

                # Authorize the miner
                writer.write(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "mining.authorize",
                            "params": [
                                "PEPEPOW1KnownWalletAddress000000.rig01",
                                "x",
                            ],
                        }
                    ).encode("utf-8")
                    + b"\n"
                )
                await writer.drain()

                # Read all responses in order
                auth_resp = await self._read_json(reader)
                self.assertTrue(auth_resp["result"])

                # Verification 1 & 2: first mining.set_difficulty uses 98.304 and is sent before mining.notify
                diff_msg = await self._read_json(reader)
                self.assertEqual(diff_msg["method"], "mining.set_difficulty")
                self.assertEqual(diff_msg["params"], [98.304])

                notify_msg = await self._read_json(reader)
                self.assertEqual(notify_msg["method"], "mining.notify")

                # Verification 3: later job refresh / template change does not send difficulty or reset to 0.1
                if service._job_manager._latest_template is not None:
                    from dataclasses import replace
                    new_temp = replace(
                        service._job_manager._latest_template,
                        template_anchor="new-anchor-1234",
                        prevhash="0" * 63 + "1",
                    )
                    service._job_manager._latest_template = new_temp

                # wake loop
                for event in service._template_wake_events.values():
                    event.set()

                # Wait for next difficulty and notify messages. The difficulty must still be 98.304 (never reset to 0.1).
                next_diff_msg = await self._read_json(reader)
                self.assertEqual(next_diff_msg["method"], "mining.set_difficulty")
                self.assertEqual(next_diff_msg["params"], [98.304])

                next_msg = await self._read_json(reader)
                self.assertEqual(next_msg["method"], "mining.notify")

            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                await service.stop()

    async def test_candidate_detection_and_recording_rules(self):
        """Verify the candidate detection and recording rules:
        - accepted pool share below share target but above block target => accepted, no candidate
        - accepted pool share below block target => candidate event is recorded
        - candidate recording works even when real submit is disabled
        - stale-prevblk submit skip happens after candidate has already been recorded, not before candidate classification
        """
        import tempfile
        from pathlib import Path
        
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            rpc_client = SuccessfulTemplateRpcClient(
                allow_submitblock=True,
                submitblock_result=None,
                best_block_hash="1" * 64,
            )
            config = self._make_config(
                tmp_path,
                template_mode="daemon-template",
                template_fetch_interval_seconds=5.0,
                enable_real_submitblock=False,
            )
            service = StratumIngressService(
                config,
                rpc_client=rpc_client,
            )
            await service.start()
            
            state = stratum_ingress.new_connection_state()
            state.extranonce1 = "00000001"
            state.authorized = True
            state.authorized_wallet = "PEPEPOW1KnownWalletAddress000000"
            state.authorized_worker = "rig01"
            state.current_difficulty = 1.0
            
            job = service._job_manager.issue_job("job-test", assigned_difficulty=1.0)
            job.target_context["target"] = None
            
            # CASE 1: accepted pool share below share target but above block target => accepted, no candidate
            share_hash_above_block = bytes.fromhex("00000fff" + "00" * 28)
            
            with mock.patch.object(
                stratum_ingress,
                "_build_share_header_preimage",
                return_value=stratum_ingress.ShareHeaderPreimage(
                    status="preimage-ready",
                    reject_reason=None,
                    header=b"\x00" * 80,
                ),
            ), mock.patch.object(
                stratum_ingress,
                "_calculate_pepepow_share_hash",
                return_value=share_hash_above_block,
            ):
                assessment = service._assess_submit(
                    ["PEPEPOW1KnownWalletAddress000000.rig01", "job-test", "00000002", job.ntime, "00000003"],
                    state=state,
                    login="PEPEPOW1KnownWalletAddress000000.rig01",
                    observed_at=stratum_ingress.utc_now(),
                )
            
            self.assertTrue(assessment.accepted)
            self.assertEqual(assessment.share_hash_validation_status, "share-hash-valid")
            self.assertFalse(assessment.candidate_possible)
            self.assertEqual(len(self._read_candidate_events(config)), 0)
            
            # CASE 2 & 3: accepted pool share below block target => candidate event is recorded even when real submit is disabled
            share_hash_below_block = bytes.fromhex("00000000" + "00" * 28)
            
            with mock.patch.object(
                stratum_ingress,
                "_build_share_header_preimage",
                return_value=stratum_ingress.ShareHeaderPreimage(
                    status="preimage-ready",
                    reject_reason=None,
                    header=b"\x00" * 80,
                ),
            ), mock.patch.object(
                stratum_ingress,
                "_calculate_pepepow_share_hash",
                return_value=share_hash_below_block,
            ):
                assessment = service._assess_submit(
                    ["PEPEPOW1KnownWalletAddress000000.rig01", "job-test", "00000003", job.ntime, "00000003"],
                    state=state,
                    login="PEPEPOW1KnownWalletAddress000000.rig01",
                    observed_at=stratum_ingress.utc_now(),
                )
            
            self.assertTrue(assessment.accepted)
            self.assertEqual(assessment.share_hash_validation_status, "block-candidate")
            self.assertTrue(assessment.candidate_possible)
            candidate_events = self._read_candidate_events(config)
            self.assertEqual(len(candidate_events), 1)
            event = json.loads(candidate_events[0])
            self.assertEqual(event["submitblockRealSubmitStatus"], "submit-disabled-flag-off")
            
            # CASE 4: stale-prevblk submit skip happens after candidate has already been recorded, not before candidate classification
            config_real = self._make_config(
                tmp_path / "real",
                template_mode="daemon-template",
                template_fetch_interval_seconds=5.0,
                enable_real_submitblock=True,
            )
            service_real = StratumIngressService(
                config_real,
                rpc_client=SuccessfulTemplateRpcClient(
                    allow_submitblock=True,
                    submitblock_result=None,
                    best_block_hash="2" * 64,
                ),
            )
            await service_real.start()
            # Wait for latest template to be populated to avoid race condition
            for _ in range(100):
                if service_real._job_manager.latest_template_prevhash is not None:
                    break
                await asyncio.sleep(0.01)
            
            job_stale = service_real._job_manager.issue_job("job-stale", assigned_difficulty=1.0)
            job_stale.target_context["target"] = None
            
            with mock.patch.object(
                stratum_ingress,
                "_build_share_header_preimage",
                return_value=stratum_ingress.ShareHeaderPreimage(
                    status="preimage-ready",
                    reject_reason=None,
                    header=b"\x00" * 80,
                ),
            ), mock.patch.object(
                stratum_ingress,
                "_calculate_pepepow_share_hash",
                return_value=share_hash_below_block,
            ):
                assessment = service_real._assess_submit(
                    ["PEPEPOW1KnownWalletAddress000000.rig01", "job-stale", "00000002", job_stale.ntime, "00000003"],
                    state=state,
                    login="PEPEPOW1KnownWalletAddress000000.rig01",
                    observed_at=stratum_ingress.utc_now(),
                )
            
            self.assertTrue(assessment.accepted)
            self.assertEqual(assessment.share_hash_validation_status, "block-candidate")
            self.assertTrue(assessment.candidate_possible)
            candidate_events_real = self._read_candidate_events(config_real)
            self.assertEqual(len(candidate_events_real), 1)
            event_real = json.loads(candidate_events_real[0])
            self.assertEqual(event_real["submitblockRealSubmitStatus"], "submit-skipped-stale-prevblk")
            self.assertEqual(event_real["candidateFreshnessStatus"], "stale-prevblk")
            
            await service.stop()
            await service_real.stop()


if __name__ == "__main__":
    unittest.main()



class RejectEvidenceArtifactTests(unittest.TestCase):
    """Unit tests for _append_submit_evidence new reject-evidence fields."""

    def _make_state(self, *, clean_jobs_legacy=False):
        from stratum_protocol import ConnectionState
        state = ConnectionState(session_id="sid-test", extranonce1="aabbccdd")
        state.authorized_wallet = "wallet1"
        state.authorized_worker = "rig01"
        state.clean_jobs_legacy = clean_jobs_legacy
        state.current_difficulty = 1.0
        return state

    def _make_daemon_job(self, *, source="daemon-template"):
        class _Job:
            pass
        job = _Job()
        job.source = source
        job.version = "20000000"
        job.prevhash = "a" * 64
        job.nbits = "1d00ffff"
        job.ntime = "01020304"
        job.coinb1 = "01"
        job.coinb2 = "ff"
        job.merkle_branch = ()
        job.target_context = {
            "bits": "1d00ffff",
            "version": "20000000",
            "curtime": 0x01020304,
            "target": "00000000ffff" + "00" * 26,
        }
        job.preimage_context = {"source": "template-derived"}
        job.template_anchor = "anchor-abc"
        job.authoritative_context = None
        return job

    def _make_rejected_assessment(self, job):
        return SubmitAssessment(
            job_status="current",
            submit_job_id="job-0011223344556677",
            cached_job=job,
            accepted=False,
            reject_reason="low-difficulty-share",
            detail="local share hash exceeded effective share target",
            share_hash_validation_status="share-hash-invalid",
            share_hash_valid=False,
            share_hash_diagnostic={
                "comparisonStage": "share-hash-compare",
                "reasonCode": "header80-mismatch",
                "refinedReasonCode": "ntime-mismatch",
                "header80Hex": "aa" * 80,
                "localComputedHash": "bb" * 32,
                "shareTargetUsed": "cc" * 32,
                "meetsShareTarget": False,
                "meetsBlockTarget": False,
                "header80VariantTargetMatches": {
                    "versionSourceOrder": False,
                    "ntimeSourceOrder": True,
                    "allFieldsSourceOrder": False,
                },
            },
        )

    def test_non_candidate_reject_does_not_write_submit_evidence(self):
        """Ordinary rejected shares do not create unbounded evidence artifacts."""
        from datetime import datetime, timezone
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            evidence_path = tmp_path / "submit-evidence.jsonl"

            service = StratumIngressService.__new__(StratumIngressService)
            service._submit_evidence_path = evidence_path

            job = self._make_daemon_job()
            state = self._make_state(clean_jobs_legacy=True)
            assessment = self._make_rejected_assessment(job)
            params = ["wallet1.rig01", "job-0011223344556677", "00000001", "01020304", "aabbccdd"]
            observed_at = datetime(2026, 4, 19, 11, 0, 0, tzinfo=timezone.utc)

            service._append_submit_evidence(assessment, state, "1.2.3.4:5678", params, observed_at)

            self.assertFalse(evidence_path.exists())

    def test_reject_evidence_skipped_for_synthetic_source(self):
        """No record is written for synthetic-source jobs."""
        from datetime import datetime, timezone
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            evidence_path = tmp_path / "submit-evidence.jsonl"

            service = StratumIngressService.__new__(StratumIngressService)
            service._submit_evidence_path = evidence_path

            job = self._make_daemon_job(source="synthetic")
            state = self._make_state()
            assessment = self._make_rejected_assessment(job)
            params = ["wallet1.rig01", "job-0011223344556677", "00000001", "01020304", "aabbccdd"]
            observed_at = datetime(2026, 4, 19, 11, 0, 0, tzinfo=timezone.utc)

            service._append_submit_evidence(assessment, state, "1.2.3.4:5678", params, observed_at)

            self.assertFalse(evidence_path.exists())

    def test_reject_evidence_persists_submitblock_daemon_fields(self):
        """submit evidence keeps direct submitblock daemon outcomes for bounded ops lookup."""
        from datetime import datetime, timezone
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            evidence_path = tmp_path / "submit-evidence.jsonl"

            service = StratumIngressService.__new__(StratumIngressService)
            service._submit_evidence_path = evidence_path

            job = self._make_daemon_job()
            state = self._make_state()
            assessment = self._make_rejected_assessment(job)
            assessment.share_hash_diagnostic.update(
                {
                    "realSubmitblockEnabled": True,
                    "candidatePreparedAt": "2026-05-11T12:46:40Z",
                    "submitblockDryRunReady": True,
                    "submitblockDryRunStatus": "dry-run-prepared-complete",
                    "submitblockRpcMethod": "submitblock",
                    "submitblockPayloadHash": "11" * 32,
                    "submitblockPayloadBytes": 243,
                    "submitblockRpcParamsShape": "[candidateBlockHex]",
                    "submitblockAttempted": True,
                    "submitblockSent": True,
                    "submitblockRealSubmitStatus": "submit-sent",
                    "submitblockSubmittedAt": "2026-05-11T12:46:46Z",
                    "submitblockDaemonResult": "high-hash",
                    "submitblockDaemonError": None,
                    "submitblockDaemonAcceptedLikely": False,
                    "submitblockCandidatePrevhash": "33" * 32,
                    "submitblockJobPrevhash": "33" * 32,
                    "submitblockPayloadPrevhashRaw": "44" * 32,
                    "submitblockPayloadPrevhash": "55" * 32,
                    "submitblockHeaderPrevhashRaw": "66" * 32,
                    "submitblockHeaderPrevhash": "77" * 32,
                    "submitblockDaemonBestBlockHash": "33" * 32,
                    "submitblockPrevhashGuardEvaluated": True,
                    "submitblockPrevhashGuardComparedField": "submitblockJobPrevhash",
                    "submitblockPrevhashGuardComparedValue": "33" * 32,
                    "submitblockPrevhashGuardMatchedBestBlock": True,
                    "submitblockPrevhashGuardPayloadMatchedJob": False,
                    "submitblockException": None,
                    "candidateBlockHash": "11" * 32,
                    "candidatePrevHash": "33" * 32,
                    "daemonBestHashAtSubmitDecision": "33" * 32,
                    "templateAgeSeconds": 8,
                    "candidateAgeSecondsAtSubmitDecision": 0,
                }
            )
            params = ["wallet1.rig01", "job-0011223344556677", "00000001", "01020304", "aabbccdd"]
            observed_at = datetime(2026, 4, 19, 11, 0, 0, tzinfo=timezone.utc)

            service._append_submit_evidence(assessment, state, "1.2.3.4:5678", params, observed_at)

            records = [json.loads(line) for line in evidence_path.read_text().splitlines() if line.strip()]
            self.assertEqual(len(records), 1)
            rec = records[0]
            self.assertTrue(rec["realSubmitblockEnabled"])
            self.assertEqual(rec["candidateTimestamp"], "2026-05-11T12:46:40Z")
            self.assertEqual(rec["candidateBlockHash"], "11" * 32)
            self.assertTrue(rec["submitblockAttempted"])
            self.assertTrue(rec["submitblockSent"])
            self.assertEqual(rec["submitblockRealSubmitStatus"], "submit-sent")
            self.assertEqual(rec["submitblockSubmittedAt"], "2026-05-11T12:46:46Z")
            self.assertEqual(rec["submitblockDaemonResult"], "high-hash")
            self.assertNotIn("submitblockDaemonError", rec)
            self.assertFalse(rec["submitblockDaemonAcceptedLikely"])
            self.assertEqual(rec["submitblockCandidatePrevhash"], "33" * 32)
            self.assertEqual(rec["submitblockJobPrevhash"], "33" * 32)
            self.assertEqual(rec["submitblockPayloadPrevhashRaw"], "44" * 32)
            self.assertEqual(rec["submitblockPayloadPrevhash"], "55" * 32)
            self.assertEqual(rec["submitblockHeaderPrevhashRaw"], "66" * 32)
            self.assertEqual(rec["submitblockHeaderPrevhash"], "77" * 32)
            self.assertEqual(rec["submitblockDaemonBestBlockHash"], "33" * 32)
            self.assertEqual(rec["submitblockPrevhashGuardEvaluated"], True)
            self.assertEqual(
                rec["submitblockPrevhashGuardComparedField"],
                "submitblockJobPrevhash",
            )
            self.assertEqual(rec["submitblockPrevhashGuardComparedValue"], "33" * 32)
            self.assertEqual(rec["submitblockPrevhashGuardMatchedBestBlock"], True)
            self.assertEqual(rec["submitblockPrevhashGuardPayloadMatchedJob"], False)
            self.assertEqual(rec["candidatePrevHash"], "33" * 32)
            self.assertEqual(rec["daemonBestHashAtSubmitDecision"], "33" * 32)
            self.assertTrue(rec["candidatePrevHashMatchesDaemonBestAtSubmitDecision"])
            self.assertEqual(rec["candidateFreshnessStatus"], "current-prevblk")
            self.assertEqual(rec["templateAgeSeconds"], 8)
            self.assertEqual(rec["candidateAgeSecondsAtSubmitDecision"], 0)
            self.assertNotIn("submitblockException", rec)


    def test_non_candidate_reject_with_clean_jobs_legacy_false_is_not_recorded(self):
        """The evidence filter applies regardless of the legacy clean-jobs flag."""
        from datetime import datetime, timezone
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            evidence_path = tmp_path / "submit-evidence.jsonl"

            service = StratumIngressService.__new__(StratumIngressService)
            service._submit_evidence_path = evidence_path

            job = self._make_daemon_job()
            state = self._make_state(clean_jobs_legacy=False)
            assessment = self._make_rejected_assessment(job)
            params = ["wallet1.rig01", "job-0011223344556677", "00000001", "01020304", "aabbccdd"]
            observed_at = datetime(2026, 4, 19, 11, 0, 0, tzinfo=timezone.utc)

            service._append_submit_evidence(assessment, state, "1.2.3.4:5678", params, observed_at)

            self.assertFalse(evidence_path.exists())

    def test_non_candidate_reject_without_variant_diagnostic_is_not_recorded(self):
        """Ordinary validation rejects do not bypass the evidence filter."""
        from datetime import datetime, timezone
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            evidence_path = tmp_path / "submit-evidence.jsonl"

            service = StratumIngressService.__new__(StratumIngressService)
            service._submit_evidence_path = evidence_path

            job = self._make_daemon_job()
            state = self._make_state()
            assessment = SubmitAssessment(
                job_status="current",
                submit_job_id="job-0011223344556677",
                cached_job=job,
                accepted=False,
                reject_reason="preimage-missing",
                detail="header preimage is missing extranonce1",
                share_hash_validation_status="preimage-missing",
                share_hash_valid=None,
                share_hash_diagnostic={
                    "comparisonStage": "preimage-validation",
                    "reasonCode": "preimage-missing",
                },
            )
            params = ["wallet1.rig01", "job-0011223344556677", "00000001", "01020304", "aabbccdd"]
            observed_at = datetime(2026, 4, 19, 11, 0, 0, tzinfo=timezone.utc)

            service._append_submit_evidence(assessment, state, "1.2.3.4:5678", params, observed_at)

            self.assertFalse(evidence_path.exists())


class LowDifficultyShareLogThrottleTests(unittest.TestCase):
    def _make_service(self, *, low_diff_share_full_log_every_n: int) -> StratumIngressService:
        tmp_path = Path(tempfile.mkdtemp())
        config = StratumIngressTests()._make_config(
            tmp_path,
            low_diff_share_full_log_every_n=low_diff_share_full_log_every_n,
        )
        return StratumIngressService(config)

    def _make_state(self):
        state = stratum_protocol.ConnectionState(session_id="sid-1", extranonce1="aabbccdd")
        state.authorized_wallet = "wallet1"
        state.authorized_worker = "rig01"
        state.current_difficulty = 1.0
        state.clean_jobs_legacy = False
        return state

    def _make_job(self):
        class _Job:
            pass

        job = _Job()
        job.source = "daemon-template"
        job.template_anchor = "anchor-1"
        job.assigned_difficulty = 0.25
        job.target_context = {"bits": "1d00ffff"}
        job.preimage_context = {"source": "template-derived"}
        return job

    def _make_assessment(
        self,
        *,
        accepted: bool,
        reject_reason: str | None,
        share_hash_validation_status: str | None,
    ) -> SubmitAssessment:
        diagnostic = {
            "comparisonStage": "share-hash-compare",
            "reasonCode": reject_reason or "pool-share",
            "localComputedHash": "11" * 32,
            "shareTargetUsed": "22" * 32,
            "blockTargetUsed": "33" * 32,
            "meetsShareTarget": accepted,
            "meetsBlockTarget": False,
        }
        return SubmitAssessment(
            job_status="current",
            submit_job_id="job-1",
            cached_job=self._make_job(),
            accepted=accepted,
            reject_reason=reject_reason,
            detail="detail-text" if reject_reason is not None else None,
            duplicate_submit=False,
            target_validation_status="context-valid",
            candidate_possible=False,
            share_hash_validation_status=share_hash_validation_status,
            share_hash_valid=accepted,
            share_hash_diagnostic=diagnostic,
        )

    def _build_payload(self, service: StratumIngressService, assessment: SubmitAssessment, *, sequence: int) -> dict[str, object]:
        state = self._make_state()
        return service._build_share_event_payload(
            assessment=assessment,
            state=state,
            cached_job=assessment.cached_job,
            wallet="wallet1",
            worker="rig01",
            login="wallet1.rig01",
            observed_at=datetime(2026, 4, 29, 12, 0, 0, tzinfo=timezone.utc),
            remote_address="127.0.0.1:1111",
            sequence=sequence,
            submit_job_id=assessment.submit_job_id,
            submit_params=["wallet1.rig01", "job-1", "00000001", "01020304", "aabbccdd"],
            accepted_submit=assessment.accepted,
            accepted_share=assessment.counts_as_accepted_share,
            share_event_candidate_possible=assessment.candidate_possible,
        )

    def test_accepted_share_still_writes_full_event(self):
        service = self._make_service(low_diff_share_full_log_every_n=10)
        payload = self._build_payload(
            service,
            self._make_assessment(
                accepted=True,
                reject_reason=None,
                share_hash_validation_status="share-hash-valid",
            ),
            sequence=1,
        )

        self.assertIn("submit", payload)
        self.assertIn("shareHashDiagnostic", payload)
        self.assertIn("targetContext", payload)
        self.assertIn("preimageContext", payload)
        self.assertNotIn("lowDifficultyShareLogSampled", payload)
        self.assertEqual(payload["difficulty"], 0.25)

    def test_non_low_difficulty_rejection_still_writes_full_event(self):
        service = self._make_service(low_diff_share_full_log_every_n=10)
        payload = self._build_payload(
            service,
            self._make_assessment(
                accepted=False,
                reject_reason="target-context-mismatch",
                share_hash_validation_status="preimage-mismatch",
            ),
            sequence=1,
        )

        self.assertIn("submit", payload)
        self.assertIn("shareHashDiagnostic", payload)
        self.assertIn("targetContext", payload)
        self.assertNotIn("lowDifficultyShareLogSampled", payload)

    def test_low_difficulty_share_respects_every_n_throttle(self):
        service = self._make_service(low_diff_share_full_log_every_n=3)
        assessment = self._make_assessment(
            accepted=False,
            reject_reason="low-difficulty-share",
            share_hash_validation_status="low-difficulty-share",
        )

        first = self._build_payload(service, assessment, sequence=1)
        second = self._build_payload(service, assessment, sequence=2)
        third = self._build_payload(service, assessment, sequence=3)

        self.assertNotIn("submit", first)
        self.assertNotIn("shareHashDiagnostic", first)
        self.assertEqual(first["rejectReason"], "low-difficulty-share")
        self.assertNotIn("submit", second)
        self.assertIn("submit", third)
        self.assertIn("shareHashDiagnostic", third)
        self.assertEqual(third["lowDifficultyShareLogSampled"], True)
        self.assertEqual(third["lowDifficultyShareSkippedSinceLastSample"], 2)

    def test_low_difficulty_share_counters_remain_accurate(self):
        service = self._make_service(low_diff_share_full_log_every_n=20)
        assessment = self._make_assessment(
            accepted=False,
            reject_reason="low-difficulty-share",
            share_hash_validation_status="low-difficulty-share",
        )

        for _ in range(3):
            service._record_submit_validation(assessment)

        self.assertEqual(service._submit_validation_counts["rejected"], 3)
        self.assertEqual(
            service._submit_validation_counts["rejectReasonCounts"]["low-difficulty-share"],
            3,
        )
        self.assertEqual(
            service._submit_validation_counts["shareHashValidationCounts"]["low-difficulty-share"],
            3,
        )
    def test_stale_and_budget_exhausted_skips_tracked(self):
        """Skip counts and last candidate freshness are tracked in submit_validation_counts."""
        service = StratumIngressService.__new__(StratumIngressService)
        service._submit_validation_counts = {
            "realSubmitblockAttemptCount": 0,
            "realSubmitblockSentCount": 0,
            "realSubmitblockErrorCount": 0,
            "realSubmitblockStalePrevblkSkipCount": 0,
            "realSubmitblockBudgetExhaustedSkipCount": 0,
            "realSubmitblockLastCandidateFreshness": None,
            "realSubmitblockSendBudgetRemaining": 1,
            "realSubmitblockLastStatus": "never-attempted",
            "realSubmitblockLastAttemptAt": None,
            "realSubmitblockLastError": None,
        }
        class DummyConfig:
            real_submitblock_max_sends = 1
        service._config = DummyConfig()

        # Record a stale skip
        payload_stale = {
            "submitblockRealSubmitStatus": "submit-skipped-stale-prevblk",
            "candidateFreshnessStatus": "stale-prevblk",
            "submitblockSubmittedAt": "2026-05-26T12:00:00Z",
        }
        service._record_submitblock_status(payload_stale)
        self.assertEqual(service._submit_validation_counts["realSubmitblockStalePrevblkSkipCount"], 1)
        self.assertEqual(service._submit_validation_counts["realSubmitblockLastCandidateFreshness"], "stale-prevblk")

        # Record a budget-exhausted skip
        payload_exhausted = {
            "submitblockRealSubmitStatus": "submit-skipped-send-budget-exhausted",
            "candidateFreshnessStatus": "current-prevblk",
            "submitblockSubmittedAt": "2026-05-26T12:05:00Z",
        }
        service._record_submitblock_status(payload_exhausted)
        self.assertEqual(service._submit_validation_counts["realSubmitblockBudgetExhaustedSkipCount"], 1)
        self.assertEqual(service._submit_validation_counts["realSubmitblockLastCandidateFreshness"], "current-prevblk")

    def test_target_computation_and_comparison(self):
        """Verify that target computed from nBits=1d037912 matches blockTarget and compares correctly."""
        nbits = 0x1d037912
        exponent = nbits >> 24
        mantissa = nbits & 0xffffff
        if exponent <= 3:
            computed_target = mantissa >> (8 * (3 - exponent))
        else:
            computed_target = mantissa << (8 * (exponent - 3))
        
        expected_target_hex = "0000000379120000000000000000000000000000000000000000000000000000"
        computed_target_hex = f"{computed_target:064x}"
        self.assertEqual(computed_target_hex, expected_target_hex)

        candidate_hash_hex = "00000002e37d152f579355c47a5f0317226b7e823f9415865da43195c5b41ef7"
        candidate_hash_int = int(candidate_hash_hex, 16)
        
        self.assertTrue(candidate_hash_int <= computed_target)

    def test_daemon_consistent_header_hash_regression(self):
        """Verify that the previously submitted candidate header computes to the daemon-consistent hash."""
        # 80-byte header reconstructed from the exact candidate block hex
        header_hex = (
            "00400020"  # version
            "0000000339a4cb7f57737832f35842faabb07b0081623f169e87cd0f57767a51"  # prevhash (unswapped in header)
            "6a15970ee6561da7c048c62d53db2d9ef74f618c5dea65fcb8d50497b835b519"  # merkleRoot
            "e6c9156a"  # ntime
            "4f86051d"  # nbits
            "c316937a"  # nonce
        )
        header_bytes = bytes.fromhex(header_hex)
        computed_hash_bytes = stratum_ingress._calculate_pepepow_share_hash(header_bytes)
        computed_hash_hex = computed_hash_bytes.hex()
        
        expected_daemon_hash = "00000002e37d152f579355c47a5f0317226b7e823f9415865da43195c5b41ef7"
        self.assertEqual(computed_hash_hex, expected_daemon_hash)

    def test_candidate_meets_block_target_decision(self):
        """Verify that a candidate hash of e85bcf6c... does not meet the block target 00000005864f..."""
        daemon_hash = "e85bcf6cdf70b203dc4f59393636e6ae98cf4bec8c0b36975b757e5ad4ac425a"
        target_hex = "00000005864f0000000000000000000000000000000000000000000000000000"
        
        daemon_hash_int = int(daemon_hash, 16)
        target_int = int(target_hex, 16)
        
        meets_block_target = daemon_hash_int <= target_int
        self.assertFalse(meets_block_target)
