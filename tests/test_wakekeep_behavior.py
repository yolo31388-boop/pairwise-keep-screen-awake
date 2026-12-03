"""屏幕常亮六项修复的仓库内行为测试（在 15 个契约用例之外补充真实断言）。

运行：python -m pytest -q

这些用例既验证 ``fn(1)`` 确定性演示证据，也直接驱动核心引擎与自定义
场景，对应题目给出的七条修复要求：
常亮按引用计数 / 恢复按前台重申请 / 设置按实时生效 /
释放按页面退出 / 打断按状态回查 / 申请按幂等。
"""

import json

import pytest

import mobile.wakekeep as mod


ENTRIES = [
    "ksa_refcount", "ksa_foreground_reacquire", "ksa_setting_live",
    "ksa_release_on_exit", "ksa_interrupt_check", "ksa_idempotent",
    "load_wakekeep", "build_wakekeep", "render_wakekeep",
    "validate_wakekeep", "metrics_wakekeep", "audit_wakekeep",
    "fallback_wakekeep", "determinism_wakekeep", "replay_wakekeep",
]


# ---------------------------------------------------------------- 契约健壮性

@pytest.mark.parametrize("name", ENTRIES)
def test_all_entries_demo_return_ok_dict(name):
    result = getattr(mod, name)(1)
    assert isinstance(result, dict)
    assert result.get("ok") is True


@pytest.mark.parametrize("name", ENTRIES)
def test_all_entries_tolerate_empty_none_and_garbage(name):
    fn = getattr(mod, name)
    assert isinstance(fn(), dict)
    assert isinstance(fn(None), dict)
    assert isinstance(fn({"x": [None, 1, object()], "value": object()}), dict)


# ---------------------------------------------------------------- 1. 引用计数

def test_refcount_canonical_paths_and_legacy_misrelease():
    r = mod.ksa_refcount(1)
    assert r["ok"] is True and r["fix_verified"] is True
    fx = r["fixed"]
    assert fx["refcount_path"] == [1, 2, 3, 2, 1, 0]
    assert fx["hold_path"] == [True, True, True, True, True, False]
    assert fx["peak_refcount"] == 3
    assert fx["system_acquire_calls"] == 1
    assert fx["system_release_calls"] == 1
    assert fx["hold_survived_partial_exits"] is True
    assert fx["final_refcount"] == 0 and fx["final_system_held"] is False

    leg = r["legacy"]
    assert leg["acquire_system_true_calls"] == 3
    assert leg["premature_global_releases"] == 2
    assert leg["wrongly_darkened_owners"] == ["page-b", "page-c"]
    assert leg["first_exit"]["released_owner"] == "page-a"
    assert leg["first_exit"]["system_held"] is False
    assert leg["first_exit"]["remaining_owners"] == ["page-b", "page-c"]


def test_refcount_custom_page_count_and_pages():
    r = mod.ksa_refcount({"page_count": 2})
    assert r["ok"] and r["fix_verified"] is True
    assert r["fixed"]["refcount_path"] == [1, 2, 1, 0]
    assert r["fixed"]["hold_path"] == [True, True, True, False]
    assert r["legacy"]["wrongly_darkened_owners"] == ["page-b"]

    r2 = mod.ksa_refcount({"pages": ["x", "y", "z", "w"]})
    assert r2["fix_verified"] is True
    assert r2["fixed"]["refcount_path"] == [1, 2, 3, 4, 3, 2, 1, 0]
    assert r2["legacy"]["wrongly_darkened_owners"] == ["y", "z", "w"]


# ---------------------------------------------------------------- 2. 前台重申请

def test_foreground_reacquire_each_cycle():
    r = mod.ksa_foreground_reacquire(1)
    assert r["ok"] is True and r["fix_verified"] is True
    fx = r["fixed"]
    assert fx["cycles"] == 2
    assert fx["reacquire_count"] == 2
    assert fx["system_acquire_calls"] == 3
    assert fx["platform_forced_releases"] == 2
    assert fx["reacquire_on_each_return"] is True
    assert [c["after_background_system_held"] for c in fx["cycle_log"]] == [False, False]
    assert [c["after_foreground_system_held"] for c in fx["cycle_log"]] == [True, True]

    assert r["idle_cycle_probe"]["no_owner_reacquired"] is True
    assert r["idle_cycle_probe"]["system_held"] is False

    leg = r["legacy"]
    assert leg["reacquire_calls"] == 0
    assert leg["stale_app_flag_awake"] is True
    assert leg["actual_system_held_after_return"] is False
    assert leg["screen_times_out_on_return"] is True


def test_foreground_reacquire_custom_cycles():
    r = mod.ksa_foreground_reacquire({"cycles": 3})
    assert r["ok"] and r["fix_verified"] is True
    assert r["fixed"]["reacquire_count"] == 3
    assert r["fixed"]["system_acquire_calls"] == 4


# ---------------------------------------------------------------- 3. 设置实时

def test_setting_live_off_immediate_release_and_on_reacquire():
    r = mod.ksa_setting_live(1)
    assert r["ok"] is True and r["fix_verified"] is True
    log = r["fixed"]["toggle_log"]
    assert [e["step"] for e in log] == ["setting-off", "setting-on"]
    off, on = log
    assert off["requested"] is False
    assert off["enabled_after"] is False and off["refcount"] == 2
    assert off["system_held_after"] is False
    assert off["reconcile_action"] == "release" and off["live_effect"] is True
    assert on["requested"] is True
    assert on["enabled_after"] is True and on["refcount"] == 2
    assert on["system_held_after"] is True
    assert on["reconcile_action"] == "acquire" and on["live_effect"] is True

    fx = r["fixed"]
    assert fx["refs_preserved_across_toggle"] is True
    assert fx["setting_toggles"] == 2
    assert fx["setting_live_releases"] == 1
    assert fx["setting_live_reacquisitions"] == 1

    leg = r["legacy"]
    assert leg["running_flag_still_awake"] is True
    assert leg["system_held_after_off"] is True
    assert leg["effective_immediately"] is False
    assert leg["restart_required"] is True
    assert leg["takes_effect_after_restart_only"] is True
    assert leg["restarted_process_system_true_calls"] == 0


def test_setting_live_custom_owners_and_start_disabled():
    r = mod.ksa_setting_live({"owner_count": 3})
    assert r["fix_verified"] is True
    assert r["fixed"]["final_refcount"] == 3
    assert r["fixed"]["toggle_log"][0]["refcount"] == 3

    r2 = mod.ksa_setting_live({"enabled": False})
    assert r2["ok"] and r2["fix_verified"] is True
    assert r2["fixed"]["initial_enabled"] is False
    assert r2["fixed"]["on_immediate_acquire"] is True
    assert r2["fixed"]["final_enabled"] is True
    assert r2["fixed"]["final_system_held"] is True


# ---------------------------------------------------------------- 4. 页面退出 / PiP 释放

def test_release_on_exit_pip_leak_contrast():
    r = mod.ksa_release_on_exit(1)
    assert r["ok"] is True and r["fix_verified"] is True
    fx = r["fixed"]
    assert fx["video_active_seconds"] == 600
    assert fx["active_hold_seconds"] == 600.0
    assert fx["leaked_seconds_after_session"] == 0.0
    assert fx["released_on_pip_close"] is True
    assert fx["system_held_after_close"] is False
    assert fx["refcount_after_close"] == 0
    assert fx["pip_owners_after_close"] == []

    binding = fx["token_binding"]
    assert binding["remaining_owners"] == ["reader-a"]
    assert binding["refcount"] == 1
    assert binding["system_held"] is True
    assert binding["reader_still_awake"] is True

    leg = r["legacy"]
    assert leg["active_hold_seconds"] == 600.0
    assert leg["leaked_seconds_after_session"] == 3600.0
    assert leg["system_flag_still_held_after_close"] is True
    assert leg["estimated_extra_energy_mah"] == 180.0


def test_release_on_exit_custom_timing_energy():
    r = mod.ksa_release_on_exit({"video_duration_s": 120, "leak_window_s": 600})
    assert r["ok"] and r["fix_verified"] is True
    assert r["fixed"]["active_hold_seconds"] == 120.0
    assert r["fixed"]["leaked_seconds_after_session"] == 0.0
    assert r["legacy"]["leaked_seconds_after_session"] == 600.0
    assert r["legacy"]["estimated_extra_energy_mah"] == 30.0


# ---------------------------------------------------------------- 5. 打断回查

def test_interrupt_check_call_and_alarm_recover():
    r = mod.ksa_interrupt_check(1)
    assert r["ok"] is True and r["fix_verified"] is True
    fx = r["fixed"]
    assert fx["kinds"] == ["call", "alarm"]
    assert fx["interrupt_count"] == 2
    assert fx["interrupt_reacquire_count"] == 2
    assert fx["state_rechecks"] == 3
    assert fx["all_recovered"] is True
    assert fx["each_drift_detected"] is True

    records = fx["records"]
    assert [c["kind"] for c in records] == ["call", "alarm"]
    for rec in records:
        assert rec["held_after_begin"] is False
        assert rec["drift_detected_at_recheck"] is True
        assert rec["reconcile_action"] == "acquire"
        assert rec["recovered"] is True
        assert rec["held_after_end"] is True

    drift = fx["silent_drift_probe"]
    assert drift["system_loss_simulated"] is True
    assert drift["drift_detected"] is True
    assert drift["repair_action"] == "acquire"
    assert drift["repaired"] is True

    leg = r["legacy"]
    assert leg["reacquire_calls"] == 0
    assert leg["stale_app_flag_awake"] is True
    assert leg["actual_held_after_resume"] is False
    assert leg["reader_screen_times_out"] is True


def test_interrupt_check_custom_kinds():
    r = mod.ksa_interrupt_check({"interrupts": ["call", "alarm", "notification"]})
    assert r["ok"] and r["fix_verified"] is True
    assert r["fixed"]["interrupt_reacquire_count"] == 3
    assert r["fixed"]["state_rechecks"] == 4
    assert all(c["held_after_end"] for c in r["fixed"]["records"])


# ---------------------------------------------------------------- 6. 幂等

def test_idempotent_default_tally():
    r = mod.ksa_idempotent(1)
    assert r["ok"] is True and r["fix_verified"] is True
    f = r["fixed"]
    assert f["acquire_refcount_path"] == [1, 1, 1, 1, 1, 2, 2]
    assert f["release_refcount_path"] == [1, 1, 1, 0, 0]
    assert f["acquire_calls"] == 7
    assert f["new_refs"] == 2
    assert f["acquire_idempotent_hits"] == 5
    assert f["release_calls"] == 5
    assert f["refs_released"] == 2
    assert f["release_idempotent_ignored"] == 3
    assert f["system_acquire_calls"] == 1
    assert f["system_release_calls"] == 1
    assert f["same_token_coalesced"] is True
    assert f["token_dedup_owner"] == "video"
    assert f["final_refcount"] == 0
    assert f["final_system_held"] is False

    leg = r["legacy"]
    assert leg["acquire_calls"] == 7
    assert leg["system_set_true_calls"] == 7
    assert leg["no_dedup"] is True
    assert leg["first_release_kills_other_holds"] is True
    assert leg["darkened_owners"] == ["video"]


def test_idempotent_custom_repeat():
    r = mod.ksa_idempotent({"repeat": 2})
    assert r["ok"] and r["fix_verified"] is True
    f = r["fixed"]
    assert f["acquire_calls"] == 5
    assert f["new_refs"] == 2
    assert f["acquire_idempotent_hits"] == 3
    assert f["acquire_refcount_path"] == [1, 1, 1, 2, 2]
    assert f["release_idempotent_ignored"] == 3


# ---------------------------------------------------------------- 生命周期流水线

def test_load_demo_and_json_file(tmp_path):
    ld = mod.load_wakekeep(1)
    assert ld["ok"] is True and ld["loaded"] is True
    assert ld["source"] == "builtin-demo"
    assert ld["page_count"] == 4
    assert ld["event_count"] == 24
    assert len(ld["event_plan"]) == 24
    assert [p["owner"] for p in ld["pages"]] == [
        "reader-a", "reader-b", "video", "reader-c"]
    assert ld["config"]["reacquire_on_foreground"] is True

    feed = tmp_path / "wakefeed.json"
    feed.write_text(json.dumps({
        "enabled": True,
        "pages": [{"owner": "p1", "reason": "read"}, {"owner": "p2"}],
        "events": [{"type": "app_start"},
                   {"type": "page_enter", "owner": "p1"},
                   {"type": "page_exit", "owner": "p1"}],
    }), encoding="utf-8")
    loaded = mod.load_wakekeep({"path": str(feed)})
    assert loaded["ok"] is True
    assert loaded["page_count"] == 2 and loaded["event_count"] == 3
    assert [p["owner"] for p in loaded["pages"]] == ["p1", "p2"]
    assert loaded["event_plan"] == ["app_start", "page_enter", "page_exit"]

    missing = mod.load_wakekeep({"path": str(tmp_path / "nope.json")})
    assert missing["ok"] is False and isinstance(missing["error"], str)


def test_build_pipeline_all_six_requirements():
    b = mod.build_wakekeep(1)
    assert b["ok"] is True and b["pipeline_ok"] is True
    assert b["all_requirements_met"] is True
    assert b["summary"]["requirements_met"] == 6
    assert b["summary"]["requirements_total"] == 6
    assert b["summary"]["canonical_events"] == 24
    assert b["summary"]["canonical_transitions"] == 24
    assert all(c["met"] for c in b["canonical_checks"])
    assert {r["id"] for r in b["requirements"]} == set(mod.REQUIREMENT_IDS)


def test_render_produces_24_frames_through_idle_end():
    r = mod.render_wakekeep(1)
    assert r["ok"] is True
    assert r["frame_count"] == 24
    assert len(r["frames"]) == 24
    assert r["awake_frame_count"] == 14
    assert r["final_view"]["refcount"] == 0
    assert r["final_view"]["wake_held"] is False
    assert r["final_view"]["screen_state"] == "idle"
    assert "held" in r["screen_states"]
    assert {"background", "setting-off", "interrupted", "idle"} <= set(r["screen_states"])
    held_frames = [f for f in r["frames"] if f["view"]["screen_state"] == "held"]
    assert held_frames and all(f["view"]["wake_held"] for f in held_frames)


def test_validate_defaults_and_bad_configs():
    v = mod.validate_wakekeep(1)
    assert v["ok"] is True and v["valid_config"] is True
    assert v["checks_passed"] == v["checks_total"] == 7
    assert v["bad_config_rejected"] is True
    assert v["bad_probe_count"] == 10
    assert len(v["bad_config_issues"]) >= 9

    bad = mod.validate_wakekeep({"enabled": 0, "max_owners": -1})
    assert bad["ok"] is False
    assert bad["valid_config"] is False
    assert bad["issues"]

    good = mod.validate_wakekeep({"enabled": False, "max_owners": 8})
    assert good["ok"] is True and good["valid_config"] is True
    assert good["checks_passed"] == good["checks_total"] == 7


def test_metrics_counters_consistent():
    m = mod.metrics_wakekeep(1)
    assert m["ok"] is True and m["all_requirements_met"] is True
    assert m["requirements_met"] == 6 and m["requirements_total"] == 6
    c = m["counters"]
    assert c["events_total"] == 24 and c["transitions_total"] == 24
    assert c["acquire_calls"] == 5 and c["acquire_new_refs"] == 4
    assert c["acquire_idempotent_hits"] == 1
    assert c["release_calls"] == 6 and c["refs_released"] == 4
    assert c["release_idempotent_ignored"] == 2
    assert c["system_acquire_calls"] == 6 and c["system_release_calls"] == 3
    assert c["platform_forced_release"] == 3
    assert c["foreground_reacquisitions"] == 1
    assert c["setting_toggles"] == 2
    assert c["setting_live_releases"] == 1
    assert c["setting_live_reacquisitions"] == 1
    assert c["interrupt_reacquisitions"] == 2 and c["state_rechecks"] == 3
    assert c["pip_enters"] == 1 and c["pip_exits"] == 1
    assert c["peak_refcount"] == 3
    assert c["final_refcount"] == 0 and c["final_system_held"] == 0
    assert c["legacy_multi_page_wrong_darkened"] == 2
    assert c["legacy_pip_leaked_seconds"] == 3600.0
    assert c["legacy_pip_extra_energy_mah"] == 180.0
    assert c["legacy_foreground_reacquire_calls"] == 0
    assert c["legacy_setting_restart_only"] == 1
    assert c["legacy_interrupt_reacquire_calls"] == 0
    assert c["legacy_idempotent_system_true_calls"] == 7


def test_audit_eight_stages_all_ok():
    a = mod.audit_wakekeep(1)
    assert a["ok"] is True and a["passed"] is True
    assert a["all_stages_ran"] is True and a["stage_count"] == 8
    assert a["violations"] == []
    assert [e["stage"] for e in a["events"]] == [
        "load", "build", "refcount", "foreground_reacquire",
        "setting_live", "release_on_exit", "interrupt_check", "idempotent"]
    assert all(e["status"] == "ok" for e in a["events"])


def test_fallback_probes_and_structured_error_state():
    f = mod.fallback_wakekeep(1)
    assert f["ok"] is True
    assert f["all_safe"] is True
    assert f["all_errors_structured"] is True
    assert f["probes_ok"] == f["probes_total"] == 15
    assert f["raised_probes"] == []
    assert f["structured_errors"] == []

    e = mod.fallback_wakekeep({"error": "常亮服务初始化失败"})
    assert e["ok"] is True
    assert e["fallback_state"]["wake_held"] is False
    assert e["fallback_state"]["degraded_to_system_timeout"] is True
    assert e["fallback_state"]["reconcile_retry_available"] is True
    assert e["fallback_state"]["retry_action"] == "reconcile"
    assert e["structured_error"]["recoverable"] is True
    assert e["structured_error"]["action"] == "reconcile"


def test_determinism_hashes_identical_across_runs():
    d = mod.determinism_wakekeep(1)
    assert d["ok"] is True
    assert d["deterministic"] is True and d["identical"] is True
    assert d["hashes"][0] == d["hashes"][1]
    assert len(d["hash"]) == 64
    assert mod.determinism_wakekeep(1)["hash"] == d["hash"]


def test_replay_canonical_script_and_custom_script():
    r = mod.replay_wakekeep(1)
    assert r["ok"] is True
    assert r["events"] == 24 and r["transitions"] == 24
    assert r["canonical"] is True
    assert r["all_requirements_met"] is True
    assert len(r["transition_records"]) == 24
    assert r["final"]["refcount"] == 0
    assert r["final"]["system_held"] is False
    assert all(c["met"] for c in r["requirement_checks"])

    custom = [
        {"type": "app_start"},
        {"type": "page_enter", "owner": "x"},
        {"type": "page_exit", "owner": "x"},
    ]
    cr = mod.replay_wakekeep(custom)
    assert cr["events"] == 3 and cr["transitions"] == 3
    assert cr["canonical"] is False
    assert cr["final"]["refcount"] == 0
    assert cr["final"]["owners"] == []
    assert cr["final"]["system_held"] is False


# ---------------------------------------------------------------- 引擎直接不变量

def test_manager_reference_count_and_idempotent_release_invariants():
    m = mod.WakeKeepManager()
    a1 = m.acquire("a", reason="read")
    assert a1["idempotent"] is False and m.refcount() == 1
    assert m.system_held is True and m.stats["system_acquire_calls"] == 1
    a2 = m.acquire("a", reason="read")
    assert a2["idempotent"] is True and m.refcount() == 1
    assert m.stats["acquire_idempotent_hits"] == 1

    m.acquire("b", reason="video", token="b-1")
    assert m.refcount() == 2 and m.stats["system_acquire_calls"] == 1
    dup = m.acquire("other", token="b-1")
    assert dup["idempotent"] is True and m.refcount() == 2
    assert dup["ref"]["owner"] == "b"

    assert m.release("a")["removed"] is True
    assert m.refcount() == 1 and m.system_held is True  # b 仍在
    assert m.release("a")["removed"] is False
    assert m.release("ghost-token")["removed"] is False
    assert m.release("b-1")["removed"] is True
    assert m.refcount() == 0 and m.system_held is False
    assert m.stats["system_release_calls"] == 1
    assert m.stats["release_idempotent_ignored"] == 2


def test_manager_foreground_setting_interrupt_reconcile():
    m = mod.WakeKeepManager()
    m.acquire("reader")
    bg = m.on_background()
    assert bg["system_held"] is False and m.system_held is False
    assert m.stats["platform_forced_release"] == 1

    fg = m.on_foreground()
    assert fg["reacquired"] is True and m.system_held is True
    assert m.stats["foreground_reacquisitions"] == 1

    off = m.set_enabled(False)
    assert off["system_held"] is False and off["refcount"] == 1
    assert m.stats["setting_live_releases"] == 1
    on = m.set_enabled(True)
    assert on["system_held"] is True
    assert m.stats["setting_live_reacquisitions"] == 1

    m.interrupt_begin("call")
    assert m.system_held is False
    end = m.recheck_after_interrupt("call")
    assert end["drift_detected"] is True
    assert end["recovered"] is True and m.system_held is True
    assert m.stats["interrupt_reacquisitions"] == 1

    # 静默丢标志 -> state_check 对账修复
    assert m.simulate_system_loss("x") is True
    chk = m.state_check()
    assert chk["drift_detected"] is True and chk["reconcile"]["action"] == "acquire"
    assert m.system_held is True


def test_manager_pip_close_releases_video_only():
    m = mod.WakeKeepManager()
    m.acquire("reader-a")
    m.acquire("video", pip=True)
    m.enter_pip("video")
    out = m.pip_close("video")
    assert out["release"]["removed"] is True
    assert m.owner_ids() == ["reader-a"]
    assert m.system_held is True
    assert m.pip_owners == []


def test_legacy_model_reproduces_each_bug():
    # 多页面 + 无幂等
    leg = mod.LegacyWakeKeep()
    leg.enter_owner("a")
    leg.enter_owner("b")
    leg.acquire("a")
    leg.acquire("b")
    assert leg.system_set_true_calls == 2
    leg.release("a")
    assert leg.system_held is False
    assert leg.darkened_owners == ["b"]

    # 设置不实时 + 前台不重申请 + 打断不回查
    leg2 = mod.LegacyWakeKeep()
    leg2.acquire("a")
    change = leg2.on_setting_changed(False)
    assert change["effective_immediately"] is False
    assert leg2.awake is True and leg2.system_held is True
    leg2.on_background()
    leg2.on_foreground()
    assert leg2.foreground_reacquire_calls == 0 and leg2.system_held is False
    leg2.on_interrupt_begin("call")
    end = leg2.on_interrupt_end("call")
    assert end["reacquired"] is False and leg2.system_held is False

    # PiP 关闭漏释放 -> 标志持续持有（耗电泄漏）
    leg3 = mod.LegacyWakeKeep()
    leg3.acquire("video")
    leg3.tick(300)
    leg3.enter_pip("video")
    leg3.tick(300)
    leg3.pip_close("video")
    assert leg3.system_held is True
    assert leg3.pip_close_release_calls == 0
    leg3.tick(3600)  # 会话结束后空闲 1 小时，标志仍持有 -> 4200s
    assert leg3.held_seconds == 4200.0
