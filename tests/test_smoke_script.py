"""Offline checks for the real-API smoke command, with no model test adapter."""
from dataclasses import replace

import pytest

from scripts import smoke_deepseek as smoke


def test_parse_bounded_options():
    args = smoke.parse_args([
        "--question", "比较虚构公司经营情况", "--max-steps", "8",
        "--timeout", "120", "--call-timeout", "30", "--retries", "1",
        "--output", "/tmp/example-smoke",
    ])
    assert args.max_steps == 8 and args.timeout == 120
    assert args.call_timeout == 30 and args.retries == 1
    assert str(args.output) == "/tmp/example-smoke"


@pytest.mark.parametrize("option,value", [
    ("--max-steps", "0"), ("--max-steps", "49"),
    ("--timeout", "901"), ("--timeout", "nan"),
    ("--call-timeout", "inf"), ("--retries", "6"), ("--question", "短"),
])
def test_parse_rejects_unbounded_options(option, value):
    with pytest.raises(SystemExit) as exc:
        smoke.parse_args([option, value])
    assert exc.value.code == 2


def test_missing_credentials_fails_before_job(env, monkeypatch, tmp_path, capsys):
    missing = replace(env, model_api_key="", model_api_base="", model_name="")
    monkeypatch.setattr(smoke, "load_isolated_settings", lambda directory, args: missing)

    def forbidden_run(*args, **kwargs):
        pytest.fail("Missing credentials must not start a real model request")

    monkeypatch.setattr(smoke, "run_smoke", forbidden_run)
    output = tmp_path / "output"
    assert smoke.main(["--output", str(output)]) == 2
    assert "缺少真实模型配置" in capsys.readouterr().err
    assert not output.exists()


def test_only_deepseek_config_is_accepted(env):
    configured = replace(env, model_api_key="secret-test-key", model_name="deepseek-chat",
                         model_provider="openai_compatible",
                         model_api_base="https://api.deepseek.com/v1")
    smoke.validate_config(configured)
    smoke.validate_config(replace(configured, model_provider="deepseek",
                                  model_api_base="https://configured-provider.example/v1"))
    with pytest.raises(smoke.SmokeConfigError):
        smoke.validate_config(replace(
            configured, model_api_base="https://api.deepseek.com.attacker.example/v1"))


def test_safe_event_export_discards_errors_and_reasoning():
    result = smoke._safe_events([{
        "id": 1, "phase": "model", "name": "chat", "level": "error",
        "message": "HTTP body including secret", "detail_json":
        '{"usage":{"prompt_tokens":7},"trace":"secret",'
        '"reasoning_content":"private thoughts","raw_body":"secret"}',
    }])
    assert result[0]["detail"] == {"usage": {"prompt_tokens": 7}}
    assert "secret" not in str(result) and "private thoughts" not in str(result)
    assert smoke._failure_summary({"status": "failed", "error":
                                   "HTTP 401: secret body"}) == {
        "category": "model_http_error", "http_status": 401,
    }


def test_success_status_alone_does_not_pass_smoke():
    result = smoke.validate_result({"status": "succeeded"}, {}, {
        "all_citations_verified": True,
        "citations": {"total": 0},
        "calculations": {"total": 0, "ok": 0, "missing": 0},
    }, [], [])
    assert result["passed"] is False
    assert result["checks"]["job_succeeded"] is True
    assert result["checks"]["citation_verification_passed"] is False
    assert result["checks"]["reported_calculations_verified"] is False


def test_existing_output_refused_before_job(env, monkeypatch, tmp_path, capsys):
    configured = replace(env, model_api_key="secret-test-key", model_name="deepseek-chat",
                         model_provider="deepseek", model_api_base="https://api.deepseek.com/v1")
    monkeypatch.setattr(smoke, "load_isolated_settings", lambda directory, args: configured)

    def forbidden_run(*args, **kwargs):
        pytest.fail("Existing output must not start a real model request")

    monkeypatch.setattr(smoke, "run_smoke", forbidden_run)
    output = tmp_path / "output"
    output.mkdir()
    (output / "report.json").write_text("old report", encoding="utf-8")
    assert smoke.main(["--output", str(output)]) == 2
    assert "已有 smoke 产物" in capsys.readouterr().err
    assert (output / "report.json").read_text(encoding="utf-8") == "old report"
