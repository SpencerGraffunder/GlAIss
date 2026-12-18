"""Issue #8: crashed engine units — status + auto-reload decision.

The decision function is pure on purpose: the monitor's poll feeds it real
rows/state, the tests feed it rows directly. The systemd probe itself
(`collectors.unit_active_states`) only reports ActiveState.
"""
import time

from glaiss_app.collectors import unit_active_states  # noqa: F401 (import contract)
from glaiss_app.monitor import crash_autoload_decision

NOW = 1_800_000_000.0


def _row(name, unit=None, crashed=False, on_demand=True, allowed=True):
    return {"name": name, "unit": unit or f"{name.lower().replace(' ', '-')}.service",
            "crashed": crashed, "on_demand": on_demand, "allowed_now": allowed}


def test_crashed_last_model_autoreloads():
    models = [_row("Qwen 4.0 35B", crashed=True)]
    got = crash_autoload_decision(models, ["Qwen 4.0 35B"], None, NOW, None, set())
    assert got == "Qwen 4.0 35B"


def test_explicit_unload_hold_suppresses():
    models = [_row("Qwen 4.0 35B", crashed=True)]
    manual = {"mode": "manual", "updated_by": "glaiss:unload",
              "suppress_backstops_until": NOW + 3600}
    assert crash_autoload_decision(models, ["Qwen 4.0 35B"], manual, NOW, None, set()) is None


def test_expired_unload_hold_no_longer_suppresses():
    models = [_row("Qwen 4.0 35B", crashed=True)]
    manual = {"mode": "manual", "updated_by": "glaiss:unload",
              "suppress_backstops_until": NOW - 1}
    got = crash_autoload_decision(models, ["Qwen 4.0 35B"], manual, NOW, None, set())
    assert got == "Qwen 4.0 35B"


def test_manual_state_from_something_other_than_unload_does_not_suppress():
    # A manual LOCK (or manual-mode load) must not block crash recovery —
    # only the Unload button's hold represents "stay down".
    models = [_row("Qwen 4.0 35B", crashed=True)]
    manual = {"mode": "manual", "updated_by": "glaiss:lock",
              "suppress_backstops_until": NOW + 3600}
    got = crash_autoload_decision(models, ["Qwen 4.0 35B"], manual, NOW, None, set())
    assert got == "Qwen 4.0 35B"


def test_model_gating_wins():
    models = [_row("Qwen 4.0 35B", crashed=True, on_demand=False)]
    assert crash_autoload_decision(models, ["Qwen 4.0 35B"], None, NOW, None, set()) is None
    models = [_row("Qwen 4.0 35B", crashed=True, allowed=False)]
    assert crash_autoload_decision(models, ["Qwen 4.0 35B"], None, NOW, None, set()) is None


def test_active_control_job_blocks_a_second_load():
    models = [_row("Qwen 4.0 35B", crashed=True)]
    assert crash_autoload_decision(models, ["Qwen 4.0 35B"], None, NOW,
                                   None, {"Qwen 4.0 35B"}) is None


def test_cooldown_stops_a_crash_loop_from_being_hammered():
    models = [_row("Qwen 4.0 35B", crashed=True)]
    tried = {"unit": models[0]["unit"], "at": NOW - 30}
    assert crash_autoload_decision(models, ["Qwen 4.0 35B"], None, NOW, tried,
                                   set()) is None
    tried_old = {"unit": models[0]["unit"], "at": NOW - 3600}
    assert crash_autoload_decision(models, ["Qwen 4.0 35B"], None, NOW, tried_old,
                                   set()) == "Qwen 4.0 35B"


def test_only_the_most_recently_loaded_crash_recovers():
    # The box served Qwen; a long-parked DeepSeek crashed on its own boot.
    # The Qwen row is fine, so NOTHING is auto-loaded — the crashed row just
    # wears its badge.
    models = [_row("Qwen 4.0 35B"), _row("DeepSeek V4.1", crashed=True)]
    assert crash_autoload_decision(models, ["Qwen 4.0 35B", "DeepSeek V4.1"],
                                   None, NOW, None, set()) is None
    # ...and when the SERVED model itself crashed, it comes back.
    models = [_row("Qwen 4.0 35B", crashed=True), _row("DeepSeek V4.1")]
    assert crash_autoload_decision(models, ["Qwen 4.0 35B", "DeepSeek V4.1"],
                                   None, NOW, None, set()) == "Qwen 4.0 35B"


def test_candidate_preference_lock_then_last_model():
    models = [_row("Qwen 4.0 35B", crashed=True), _row("GLM 4.6", crashed=True)]
    # current_loaded unknown (None), lock names GLM, last-model names Qwen:
    # GLM is the more recent INTENT, so it wins.
    got = crash_autoload_decision(models, [None, "GLM 4.6", "Qwen 4.0 35B"],
                                  None, NOW, None, set())
    assert got == "GLM 4.6"


def test_name_matching_ignores_case():
    models = [_row("Qwen 4.0 35B A3B", crashed=True)]
    got = crash_autoload_decision(models, ["qwen 4.0 35b a3b"], None, NOW, None, set())
    assert got == "Qwen 4.0 35B A3B"


def test_live_box_crash_probe_shape():
    # unit_active_states maps each unit to ActiveState; unknown units never
    # raise, they come back 'unknown' (the crashed flag is only 'failed').
    import asyncio
    got = asyncio.run(unit_active_states(["nonexistent-glaiss-unit.service", ""]))
    assert got.get("nonexistent-glaiss-unit.service") in ("unknown", "inactive", None) or \
        "nonexistent-glaiss-unit.service" not in got


def test_monitor_wires_the_crash_pass():
    """The decision function is only half; the poll must actually run it."""
    from pathlib import Path
    mon = (Path(__file__).resolve().parent / "glaiss_app" / "monitor.py").read_text()
    assert "unit_active_states" in mon, "the poll probes unit ActiveState"
    assert 'row["crashed"]' in mon, "rows carry the crashed flag"
    assert "crash_autoload_decision(" in mon, "the poll runs the decision"
    assert "await self.control.load(_target)" in mon, "the decision actually loads"
    assert '"crash_autoload": self.crash_autoload_last' in mon, \
        "the last decision is visible in the snapshot (debuggable)"
