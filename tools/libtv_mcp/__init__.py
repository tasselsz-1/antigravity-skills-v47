"""LibTV CLI / MCP Python 3.11 standard-library toolkit."""

from __future__ import annotations

from .cli_transport import (
    CLIResult,
    LibTVTransport,
    SingleFlightLock,
    default_libtv_dir,
    detect_cli_error,
    find_libtv_binary,
    parse_json_output,
)
from .episode_parser import (
    CharacterProfile,
    DialogueLine,
    EpisodeBundle,
    EpisodeSegmentPlan,
    MixedSlot,
    ShotSpec,
    build_character_registry,
    discover_episode_paths,
    get_segment_plan,
    list_episode_segments,
    parse_episode,
)
from .errors import (
    AuthError,
    CLICallError,
    DownloadError,
    EpisodeParseError,
    InsufficientCreditsError,
    LibTVError,
    SchemaValidationError,
    SingleFlightLockError,
)
from .libtv_client import LibTVClient
from .request_resolver import (
    DEFAULT_LEDGER_FILENAME,
    LEGACY_RUNNER_LEDGER_FILENAME,
    ResolvedGenerationRequest,
    SubmissionLedger,
    classify_remote_node_status,
    compute_request_fingerprint,
    finalize_resolved_fingerprint,
    infer_ledger_root_from_out_file,
    merge_image_request_settings,
    merge_video_request_settings,
    reconcile_before_submit,
    resolve_default_ledger_path,
    resolve_generation_request,
    resolve_isolated_out_file,
    resolve_ledger_lock_path,
    verify_legacy_resume,
)
from .v47_adapter import (
    V47_MANIFEST_FILENAME,
    VALID_V47_CHANNELS,
    get_v47_segment_plan,
    is_seedance_segment_dict,
    parse_v47_delivery_manifest,
    resolve_v47_paths,
)
from .schema_engine import (
    MediaFileInfo,
    ModelCatalogEntry,
    SchemaRegistry,
    ValidationResult,
    inspect_media_file,
    normalize_mode_type,
    normalize_setting_value,
    summarize_model_schema,
    validate_and_normalize_params,
    validate_or_raise,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    # errors
    "LibTVError",
    "AuthError",
    "CLICallError",
    "DownloadError",
    "EpisodeParseError",
    "InsufficientCreditsError",
    "SchemaValidationError",
    "SingleFlightLockError",
    # cli_transport
    "CLIResult",
    "LibTVTransport",
    "SingleFlightLock",
    "default_libtv_dir",
    "detect_cli_error",
    "find_libtv_binary",
    "parse_json_output",
    # schema_engine
    "MediaFileInfo",
    "ModelCatalogEntry",
    "SchemaRegistry",
    "ValidationResult",
    "inspect_media_file",
    "normalize_mode_type",
    "normalize_setting_value",
    "summarize_model_schema",
    "validate_and_normalize_params",
    "validate_or_raise",
    # episode_parser
    "CharacterProfile",
    "DialogueLine",
    "EpisodeBundle",
    "EpisodeSegmentPlan",
    "MixedSlot",
    "ShotSpec",
    "build_character_registry",
    "discover_episode_paths",
    "get_segment_plan",
    "list_episode_segments",
    "parse_episode",
    # libtv_client
    "LibTVClient",
    # request_resolver
    "DEFAULT_LEDGER_FILENAME",
    "LEGACY_RUNNER_LEDGER_FILENAME",
    "ResolvedGenerationRequest",
    "SubmissionLedger",
    "classify_remote_node_status",
    "compute_request_fingerprint",
    "finalize_resolved_fingerprint",
    "infer_ledger_root_from_out_file",
    "merge_image_request_settings",
    "merge_video_request_settings",
    "reconcile_before_submit",
    "resolve_default_ledger_path",
    "resolve_generation_request",
    "resolve_isolated_out_file",
    "resolve_ledger_lock_path",
    "verify_legacy_resume",
    # v47_adapter
    "V47_MANIFEST_FILENAME",
    "VALID_V47_CHANNELS",
    "is_seedance_segment_dict",
    "resolve_v47_paths",
    "parse_v47_delivery_manifest",
    "get_v47_segment_plan",
]
