import pytest
import desktop.splitpane as mod

CASES = [
    ("spl_ratio_space", (1,)),
    ("spl_min_clamp", (1,)),
    ("spl_reset_ratio", (1,)),
    ("spl_save_throttle", (1,)),
    ("spl_frame_merge", (1,)),
    ("spl_restore_check", (1,)),
    ("load_splitpane", (1,)),
    ("build_splitpane", (1,)),
    ("render_splitpane", (1,)),
    ("validate_splitpane", (1,)),
    ("metrics_splitpane", (1,)),
    ("audit_splitpane", (1,)),
    ("fallback_splitpane", (1,)),
    ("determinism_splitpane", (1,)),
    ("replay_splitpane", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
