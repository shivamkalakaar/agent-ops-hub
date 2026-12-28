"""Offline tests for the shared pieces every agent relies on: budget caps, dashboard overrides, JSON retries, the eval gate."""
from datetime import datetime, timezone

import pytest

from core import budget, llm, settings
from core.db import connect
from agents.market_intel.roster import AGENT, PROMPTS, SPECIALISTS

NOW = datetime.now(timezone.utc).isoformat(timespec="minutes")


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_MODE", "fake")
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "t.db"))
    for var in ("DATABASE_URL", "LANGFUSE_PUBLIC_KEY"):
        monkeypatch.delenv(var, raising=False)


def test_dashboard_overrides_are_validated():
    with connect() as db:
        db.execute("insert into prompt_versions (id, agent, specialist, version, body, note, created_at)"
                   " values ('pv1',%s,'editor',2,'CUSTOM EDITOR PROMPT {{AUTHOR}}','test',%s)", (AGENT, NOW))
        for sp, enabled, model, cap, pv in [("fact_checker", False, None, None, None), ("writer", False, "evil/model", 99, None),
                                            ("editor", True, "qwen/qwen3.7-flash", 0, "pv1")]:
            db.execute("insert into agent_settings (agent, specialist, enabled, model, max_calls, prompt_version_id, updated_at)"
                       " values (%s,%s,%s,%s,%s,%s,%s)", (AGENT, sp, enabled, model, cap, pv, NOW))
        cfg = settings.load(db, AGENT, SPECIALISTS, PROMPTS)
        assert cfg["writer"].enabled and cfg["writer"].model is None and cfg["writer"].max_calls == 5  # required; bad model; clamped
        assert not cfg["fact_checker"].enabled and cfg["editor"].model == "qwen/qwen3.7-flash" and cfg["editor"].max_calls == 1
        assert cfg["editor"].prompt.startswith("CUSTOM EDITOR") and cfg["editor"].prompt_version == "v2"
        rows = db.all("select specialist, default_model, allowed_models from agent_registry")
        assert {r["specialist"] for r in rows} == {s.name for s in SPECIALISTS}
        assert all(r["default_model"] and "qwen/qwen3.7-flash" in r["allowed_models"] for r in rows)
        assert db.one("select count(*) as n from prompt_versions where version=1")["n"] >= 6  # seeded from files


def test_unparseable_json_retries_on_the_fallback_model(monkeypatch):
    models = []

    def call(ctx, tier, node, system, user, *, model=None):
        models.append(model)
        return "" if len(models) == 1 else '{"claims": []}'
    monkeypatch.setattr(llm, "call", call)
    assert llm.call_json(None, "verify", "fact_checker", "s", "u") == {"claims": []}
    assert models == [None, "qwen/qwen3.7-flash"]  # the verify tier's first fallback


def test_monthly_cap_override_applies_only_to_its_month():
    cfg = {"monthly_cap_usd": 6.0, "monthly_cap_overrides": {"2026-10": 10.0}}
    assert budget.monthly_cap(cfg, datetime(2026, 10, 21, tzinfo=timezone.utc)) == 10.0
    assert budget.monthly_cap(cfg, datetime(2026, 11, 1, tzinfo=timezone.utc)) == 6.0
    assert budget.monthly_cap({"monthly_cap_usd": 6.0}, datetime(2026, 10, 21, tzinfo=timezone.utc)) == 6.0


def test_daily_cap_override_applies_only_to_its_date():
    cfg = {"daily_cap_usd": 3.0, "daily_cap_overrides": {"2026-10-23": 7.0}}
    assert budget.daily_cap(cfg, datetime(2026, 10, 23, 23, 59, tzinfo=timezone.utc)) == 7.0
    assert budget.daily_cap(cfg, datetime(2026, 10, 24, tzinfo=timezone.utc)) == 3.0
    assert budget.daily_cap({"daily_cap_usd": 3.0}, datetime(2026, 10, 23, tzinfo=timezone.utc)) == 3.0


def test_eval_gate_guardrail_rate(tmp_path):
    from evals import run_evals
    s = {"mean": 4.2, "humanizer_mean": 4.3, "guardrail_pass_rate": 2 / 3}
    assert run_evals.gate(s, tmp_path / "b.json", False, 1 / 2) == 0
    assert run_evals.gate(s, tmp_path / "b.json", False) == 1  # the default: no post may break a guardrail
