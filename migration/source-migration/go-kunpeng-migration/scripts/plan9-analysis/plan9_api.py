"""提供给外部 Python 调用方的 L0–L3 分析、证据复核和查询接口。"""

from analyzer_common import ANALYSIS_ASSETS_DIR, ensure_import_paths

ensure_import_paths()

API_VERSION = 2

# 工具只公开分析能力。目标契约、代码生成及其证据策略由调用方维护。
import analysis_report as evidence
import asset_audit
import asset_gaps
import brief
import plan9_frame
import plan9_loop_opt
import plan9_patterns
import plan9_regions
import plan9_whole
import run
from analysis_report import (
    boundary, external_uses, file_digest, operation_levels, value_consumers, vector_liveness, vector_proof,
)
from cpg import graph_for_analysis
from go_signature import compare_go_signatures, is_identifier, parse_go_signature
from plan9_asset_graph import build_declarations, impact, unconsumed
from plan9_frame import (
    SCOPE_MODES, abi0_move_effect, classify_function_scope, has_disallowed_calls,
    is_builtin_memmove_only, is_hw_probe_function, is_x86_system_primitive,
)
from plan9_loop_opt import analyze_optimization
from plan9_feature_query import feature_query_evidence
from plan9_isa import COUNTER_READS, CPU_QUERIES, VECTOR_SEGMENTS
from plan9_regions import symbol_returns
from plan9_source_disposition import (
    VerificationError, compare_evidence, evidence_for_symbol, verify_dispositions, verify_file_probes,
    verify_query_sources,
)
from prepare import PreparationError, classify_constraints
from run import build_context, recorded_digests, verify_asm_peers, verify_package_files, verify_replay_sources
