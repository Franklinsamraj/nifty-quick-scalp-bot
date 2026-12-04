"""The 15m-adaptive trail is the N2 / Sensex ST default; saved 3m / 5m rules switch to it once."""
from quick_scalp_live.deployments import param_specs
from quick_scalp_live.nifty_st_worker import ADAPTIVE_MIGRATION_KEY, migrate_to_adaptive_exit
from quick_scalp_live.store import StateStore

ADAPTIVE = "INDEX_ST_ADAPTIVE_15M"


def rule(store, sid, mode):
    return (store.load_runtime_settings(mode, sid + "_CONTROLS") or {}).get("exit_rule")


def test_saved_three_and_five_minute_rules_switch_once(tmp_path):
    store = StateStore(tmp_path / "s.sqlite3")
    rows = {("NIFTY_INDEX_CONSENSUS", "live"): "INDEX_ST_5M", ("NIFTY_INDEX_CONSENSUS", "paper"): "INDEX_ST_3M",
            ("NIFTY_N21_INDEX_CONSENSUS", "paper"): "HELD_ST_1M", ("SENSEX_ST21_INDEX_CONSENSUS", "live"): "INDEX_ST_3M",
            ("SENSEX_INDEX_CONSENSUS", "live"): "INDEX_ST_3M"}
    for (sid, mode), value in rows.items():
        store.save_runtime_settings(mode, {"exit_rule": value, "entry_lots": 2}, strategy_id=sid + "_CONTROLS")
    store.save_runtime_settings("system", {"next": 3, "items": [
        {"id": "SENSEX_ST21_INDEX_CONSENSUS", "type": "ST_SENSEX", "status": "active", "params": {"exit_rule": "INDEX_ST_3M"}},
        {"id": "NIFTY_N22_INDEX_CONSENSUS", "type": "N2", "status": "retired", "params": {"exit_rule": "INDEX_ST_3M"}},
        {"id": "NIFTY_QS3_EXISTING", "type": "QS_NIFTY", "status": "active", "params": {}}]}, strategy_id="DEPLOYMENTS")
    changed = migrate_to_adaptive_exit(store)
    assert sorted(changed) == ["NIFTY_INDEX_CONSENSUS live INDEX_ST_5M", "NIFTY_INDEX_CONSENSUS paper INDEX_ST_3M",
                               "SENSEX_ST21_INDEX_CONSENSUS live INDEX_ST_3M"]
    assert rule(store, "NIFTY_INDEX_CONSENSUS", "live") == ADAPTIVE == rule(store, "SENSEX_ST21_INDEX_CONSENSUS", "live")
    assert rule(store, "NIFTY_N21_INDEX_CONSENSUS", "paper") == "HELD_ST_1M"          # not an index 3m / 5m rule
    assert rule(store, "SENSEX_INDEX_CONSENSUS", "live") == "INDEX_ST_3M"             # old S2: no adaptive rule
    assert (store.load_runtime_settings("live", "NIFTY_INDEX_CONSENSUS_CONTROLS") or {})["entry_lots"] == 2
    items = store.load_runtime_settings("system", "DEPLOYMENTS")["items"]
    assert [i["params"].get("exit_rule") for i in items] == [ADAPTIVE, "INDEX_ST_3M", None]
    assert store.load_runtime_settings("system", "MIGRATIONS")[ADAPTIVE_MIGRATION_KEY]["changed"]
    # once only: a later explicit 3m choice is kept across restarts
    store.save_runtime_settings("live", {"exit_rule": "INDEX_ST_3M"}, strategy_id="NIFTY_INDEX_CONSENSUS_CONTROLS")
    assert migrate_to_adaptive_exit(store) == []
    assert rule(store, "NIFTY_INDEX_CONSENSUS", "live") == "INDEX_ST_3M"


def test_new_deployments_default_to_the_adaptive_trail():
    specs = param_specs()
    for kind in ("N2", "ST_SENSEX"):
        exit_spec = next(s for s in specs[kind] if s["key"] == "exit_rule")
        assert exit_spec["default"] == ADAPTIVE
