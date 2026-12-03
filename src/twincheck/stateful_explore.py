"""Compatibility façade for the stateful HTTP exploration module."""
from .explore.variants import (
 SequenceVariant, _canonical, _sha256_text, _strings, _variables_used,
 _has_valid_capture_order, _valid_variant, _leaf_values, _set_nested,
 _path_pointer, _alternatives, _variant_sequence, _same_steps_digest,
 _has_direct_dependency, generate_sequence_variants,
)
from .explore.shrinker import (
 _target_failure, _preserves_target_failure, _minimize_steps, _value_cost,
 _shrink_candidates, _walk_value_differences, _minimize_values,
)
from .explore.feedback import _variant_mutation_features, _safe_display_pointer
from .explore.scheduler import _generate_adaptive_variants, _select_next_variant
from .explore.runner import run_http_sequence_exploration
__all__ = ["SequenceVariant", "generate_sequence_variants", "run_http_sequence_exploration"]
