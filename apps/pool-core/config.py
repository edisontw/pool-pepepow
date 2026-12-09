from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


MIN_HASHRATE_ASSUMED_SHARE_DIFFICULTY = 0.001
DEFAULT_STRATUM_VARDIFF_INITIAL_DIFFICULTY = 0.1
DEFAULT_STRATUM_VARDIFF_MIN_DIFFICULTY = 0.0000015
DEFAULT_STRATUM_VARDIFF_MAX_DIFFICULTY = 64.0
DEFAULT_STRATUM_WIRE_DIFFICULTY_SCALE = 65536.0
DEFAULT_POOL_REWARD_ADDRESS = "PKTwq3nHNxwcVgDX4QwVxQGX5DYjJB8nho"


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class PoolCoreConfig:
    coin_name: str
    algorithm: str
    fee_percent: float
    min_payout: float
    stratum_host: str
    stratum_port: int
    stratum_tls: bool
    stratum_bind_host: str
    stratum_bind_port: int
    rpc_url: str
    rpc_user: str
    rpc_password: str
    rpc_timeout_seconds: float
    snapshot_output_path: Path
    activity_snapshot_output_path: Path
    snapshot_interval_seconds: int
    activity_snapshot_interval_seconds: float
    rpc_cache_ttl_seconds: int
    recent_blocks_limit: int
    stale_after_seconds: int
    producer_name: str
    activity_log_path: Path
    activity_window_seconds: int
    activity_mode: str
    stratum_queue_maxsize: int
    hashrate_assumed_share_difficulty: float
    estimated_hashrate_assumed_share_difficulty: float
    synthetic_job_interval_seconds: float
    template_mode: str
    template_fetch_interval_seconds: float
    template_job_ttl_seconds: int
    template_job_cache_size: int
    enable_real_submitblock: bool
    real_submitblock_max_sends: int
    activity_log_rotate_bytes: int
    activity_log_retention_files: int
    low_diff_share_full_log_every_n: int
    notify_debug_capture_limit: int
    stratum_notify_clean_jobs_legacy: bool
    stratum_wire_difficulty_scale: float
    stratum_vardiff_enabled: bool
    stratum_vardiff_initial_difficulty: float
    stratum_vardiff_min_difficulty: float
    stratum_vardiff_max_difficulty: float
    stratum_vardiff_target_share_interval_seconds: float
    stratum_vardiff_retarget_interval_seconds: float
    stratum_vardiff_min_shares: int
    stratum_vardiff_fast_share_interval_seconds: float
    stratum_vardiff_slow_share_interval_seconds: float
    pool_reward_address: str = DEFAULT_POOL_REWARD_ADDRESS
    pepepow_header_version_source_order_enabled: bool = False
    mining_mode: str = "pool"


def load_config() -> PoolCoreConfig:
    default_snapshot_path = Path("/var/lib/pepepow-pool/pool-snapshot.json")
    default_activity_log_path = Path("/var/lib/pepepow-pool/share-events.jsonl")
    default_activity_snapshot_path = Path("/var/lib/pepepow-pool/activity-snapshot.json")
    rpc_host = os.getenv("PEPEPOWD_RPC_HOST", "127.0.0.1")
    rpc_port = int(os.getenv("PEPEPOWD_RPC_PORT", "8834"))
    stratum_port = int(os.getenv("PEPEPOW_POOL_CORE_STRATUM_PORT", "3333"))
    mining_mode = os.getenv("PEPEPOW_POOL_CORE_MINING_MODE", "pool").strip().lower()
    if mining_mode not in {"pool", "solo"}:
        raise ValueError(
            f"Invalid PEPEPOW_POOL_CORE_MINING_MODE: '{mining_mode}'. Allowed values: 'pool', 'solo'."
        )
    hashrate_assumed_share_difficulty = max(
        MIN_HASHRATE_ASSUMED_SHARE_DIFFICULTY,
        float(
            os.getenv(
                "PEPEPOW_POOL_CORE_HASHRATE_ASSUMED_SHARE_DIFFICULTY",
                str(MIN_HASHRATE_ASSUMED_SHARE_DIFFICULTY),
            )
        ),
    )

    return PoolCoreConfig(
        mining_mode=mining_mode,
        coin_name=os.getenv("PEPEPOW_POOL_CORE_COIN_NAME", "PEPEPOW"),
        algorithm=os.getenv(
            "PEPEPOW_POOL_CORE_ALGORITHM", "hoohashv110-pepew"
        ),
        fee_percent=float(os.getenv("PEPEPOW_POOL_CORE_FEE_PERCENT", "1.0")),
        min_payout=float(
            os.getenv("PEPEPOW_POOL_CORE_MIN_PAYOUT", "10.0")
        ),
        stratum_host=os.getenv(
            "PEPEPOW_POOL_CORE_STRATUM_HOST", "pool.example.com"
        ),
        stratum_port=stratum_port,
        stratum_tls=_env_bool("PEPEPOW_POOL_CORE_STRATUM_TLS", False),
        stratum_bind_host=os.getenv(
            "PEPEPOW_POOL_CORE_STRATUM_BIND_HOST", "0.0.0.0"
        ),
        stratum_bind_port=int(
            os.getenv(
                "PEPEPOW_POOL_CORE_STRATUM_BIND_PORT", str(stratum_port)
            )
        ),
        rpc_url=os.getenv(
            "PEPEPOWD_RPC_URL", f"http://{rpc_host}:{rpc_port}"
        ),
        rpc_user=os.getenv("PEPEPOWD_RPC_USER", ""),
        rpc_password=os.getenv("PEPEPOWD_RPC_PASSWORD", ""),
        rpc_timeout_seconds=max(
            1.0, float(os.getenv("PEPEPOWD_RPC_TIMEOUT_SECONDS", "5"))
        ),
        snapshot_output_path=Path(
            os.getenv(
                "PEPEPOW_POOL_CORE_SNAPSHOT_OUTPUT",
                str(default_snapshot_path),
            )
        ).expanduser(),
        activity_snapshot_output_path=Path(
            os.getenv(
                "PEPEPOW_POOL_CORE_ACTIVITY_SNAPSHOT_OUTPUT",
                str(default_activity_snapshot_path),
            )
        ).expanduser(),
        snapshot_interval_seconds=max(
            10, int(os.getenv("PEPEPOW_POOL_CORE_INTERVAL_SECONDS", "60"))
        ),
        activity_snapshot_interval_seconds=max(
            0.25,
            float(
                os.getenv(
                    "PEPEPOW_POOL_CORE_ACTIVITY_SNAPSHOT_INTERVAL_SECONDS",
                    "1",
                )
            ),
        ),
        rpc_cache_ttl_seconds=max(
            1, int(os.getenv("PEPEPOW_POOL_CORE_RPC_CACHE_TTL_SECONDS", "5"))
        ),
        recent_blocks_limit=max(
            1, int(os.getenv("PEPEPOW_POOL_CORE_RECENT_BLOCKS_LIMIT", "10"))
        ),
        stale_after_seconds=max(
            60, int(os.getenv("PEPEPOW_POOL_CORE_STALE_AFTER_SECONDS", "180"))
        ),
        producer_name=os.getenv(
            "PEPEPOW_POOL_CORE_PRODUCER_NAME", "pepepow-pool-core"
        ),
        activity_log_path=Path(
            os.getenv(
                "PEPEPOW_POOL_CORE_ACTIVITY_LOG_PATH",
                str(default_activity_log_path),
            )
        ).expanduser(),
        activity_window_seconds=max(
            60, int(os.getenv("PEPEPOW_POOL_CORE_ACTIVITY_WINDOW_SECONDS", "900"))
        ),
        activity_mode=os.getenv(
            "PEPEPOW_POOL_CORE_ACTIVITY_MODE", "testing-local-ingest"
        ),
        stratum_queue_maxsize=max(
            100, int(os.getenv("PEPEPOW_POOL_CORE_STRATUM_QUEUE_MAXSIZE", "50000"))
        ),
        hashrate_assumed_share_difficulty=hashrate_assumed_share_difficulty,
        estimated_hashrate_assumed_share_difficulty=float(
            os.getenv(
                "PEPEPOW_POOL_CORE_ESTIMATED_HASHRATE_ASSUMED_SHARE_DIFFICULTY",
                str(hashrate_assumed_share_difficulty),
            )
        ),
        synthetic_job_interval_seconds=max(
            1.0,
            float(
                os.getenv(
                    "PEPEPOW_POOL_CORE_SYNTHETIC_JOB_INTERVAL_SECONDS",
                    "30",
                )
            ),
        ),
        template_mode=os.getenv(
            "PEPEPOW_POOL_CORE_TEMPLATE_MODE", "synthetic"
        ).strip()
        or "synthetic",
        template_fetch_interval_seconds=max(
            5.0,
            float(
                os.getenv(
                    "PEPEPOW_POOL_CORE_TEMPLATE_FETCH_INTERVAL_SECONDS",
                    "15",
                )
            ),
        ),
        template_job_ttl_seconds=max(
            30,
            int(
                os.getenv(
                    "PEPEPOW_POOL_CORE_TEMPLATE_JOB_TTL_SECONDS",
                    "180",
                )
            ),
        ),
        template_job_cache_size=max(
            4,
            int(
                os.getenv(
                    "PEPEPOW_POOL_CORE_TEMPLATE_JOB_CACHE_SIZE",
                    "64",
                )
            ),
        ),
        enable_real_submitblock=_env_bool(
            "PEPEPOW_ENABLE_REAL_SUBMITBLOCK",
            False,
        ),
        real_submitblock_max_sends=max(
            0,
            int(os.getenv("PEPEPOW_REAL_SUBMITBLOCK_MAX_SENDS", "1")),
        ),
        activity_log_rotate_bytes=max(
            1048576,
            int(
                os.getenv(
                    "PEPEPOW_POOL_CORE_ACTIVITY_LOG_ROTATE_BYTES",
                    str(32 * 1024 * 1024),
                )
            ),
        ),
        activity_log_retention_files=max(
            1,
            int(
                os.getenv(
                    "PEPEPOW_POOL_CORE_ACTIVITY_LOG_RETENTION_FILES",
                    "8",
                )
            ),
        ),
        low_diff_share_full_log_every_n=max(
            1,
            int(
                os.getenv(
                    "PEPEPOW_POOL_CORE_LOW_DIFF_SHARE_FULL_LOG_EVERY_N",
                    "1",
                )
            ),
        ),
        notify_debug_capture_limit=max(
            0,
            int(
                os.getenv(
                    "PEPEPOW_POOL_CORE_NOTIFY_DEBUG_CAPTURE_LIMIT",
                    "0",
                )
            ),
        ),
        stratum_notify_clean_jobs_legacy=_env_bool(
            "PEPEPOW_STRATUM_NOTIFY_CLEAN_JOBS_LEGACY", False
        ),
        stratum_wire_difficulty_scale=max(
            1.0,
            float(
                os.getenv(
                    "PEPEPOW_POOL_CORE_STRATUM_WIRE_DIFFICULTY_SCALE",
                    str(DEFAULT_STRATUM_WIRE_DIFFICULTY_SCALE),
                )
            ),
        ),
        stratum_vardiff_enabled=_env_bool(
            "PEPEPOW_POOL_CORE_STRATUM_VARDIFF_ENABLED", mining_mode == "pool"
        ),
        stratum_vardiff_initial_difficulty=max(
            DEFAULT_STRATUM_VARDIFF_MIN_DIFFICULTY,
            float(
                os.getenv(
                    "PEPEPOW_POOL_CORE_STRATUM_VARDIFF_INITIAL_DIFFICULTY",
                    str(DEFAULT_STRATUM_VARDIFF_INITIAL_DIFFICULTY),
                )
            ),
        ),
        stratum_vardiff_min_difficulty=max(
            DEFAULT_STRATUM_VARDIFF_MIN_DIFFICULTY,
            float(
                os.getenv(
                    "PEPEPOW_POOL_CORE_STRATUM_VARDIFF_MIN_DIFFICULTY",
                    str(DEFAULT_STRATUM_VARDIFF_MIN_DIFFICULTY),
                )
            ),
        ),
        stratum_vardiff_max_difficulty=max(
            DEFAULT_STRATUM_VARDIFF_MIN_DIFFICULTY,
            float(
                os.getenv(
                    "PEPEPOW_POOL_CORE_STRATUM_VARDIFF_MAX_DIFFICULTY",
                    str(DEFAULT_STRATUM_VARDIFF_MAX_DIFFICULTY),
                )
            ),
        ),
        stratum_vardiff_target_share_interval_seconds=max(
            1.0,
            float(
                os.getenv(
                    "PEPEPOW_POOL_CORE_STRATUM_VARDIFF_TARGET_SHARE_INTERVAL_SECONDS",
                    "15",
                )
            ),
        ),
        stratum_vardiff_retarget_interval_seconds=max(
            1.0,
            float(
                os.getenv(
                    "PEPEPOW_POOL_CORE_STRATUM_VARDIFF_RETARGET_INTERVAL_SECONDS",
                    "60",
                )
            ),
        ),
        stratum_vardiff_min_shares=max(
            1,
            int(os.getenv("PEPEPOW_POOL_CORE_STRATUM_VARDIFF_MIN_SHARES", "4")),
        ),
        stratum_vardiff_fast_share_interval_seconds=max(
            0.1,
            float(
                os.getenv(
                    "PEPEPOW_POOL_CORE_STRATUM_VARDIFF_FAST_SHARE_INTERVAL_SECONDS",
                    "8",
                )
            ),
        ),
        stratum_vardiff_slow_share_interval_seconds=max(
            0.1,
            float(
                os.getenv(
                    "PEPEPOW_POOL_CORE_STRATUM_VARDIFF_SLOW_SHARE_INTERVAL_SECONDS",
                    "25",
                )
            ),
        ),
        pool_reward_address=os.getenv(
            "PEPEPOW_POOL_CORE_REWARD_ADDRESS", DEFAULT_POOL_REWARD_ADDRESS
        ).strip(),
        pepepow_header_version_source_order_enabled=_env_bool(
            "PEPEPOW_HEADER_VERSION_SOURCE_ORDER_ENABLED", False
        ),
    )
