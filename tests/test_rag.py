from unittest.mock import MagicMock, Mock, patch
from types import SimpleNamespace
import json

from groq import APIConnectionError, APIStatusError, GroqError
import httpx
import pytest

from app.gateway.groq import GatewayError, complete
from app.orchestrator.rag import Candidate, GroundingCheck, draft_from_evidence
from app.orchestrator.rag import RagResult

PASSAGE = {
    "source_id": "KB-CARE-001", "title": "Washing a sleeping bag",
    "text": "Use a front-loading machine and dry on low heat.",
    "version": "test-version", "audience": "public",
}


def candidate(**changes):
    return Candidate.model_validate({
        "answerable": True, "draft": "Use a front-loading machine and dry on low heat.",
        "citations": [{"source_id": "KB-CARE-001", "quote": "Use a front-loading machine"}],
        "reason": "Supported by supplied passage", **changes,
    })


def test_grounded_draft_is_for_human_review_only():
    generate = Mock(side_effect=[
        (candidate(), {"tokens_total": 50}),
        (GroundingCheck(supported=True, reason="Supported"), {"tokens_total": 30}),
    ])
    result = draft_from_evidence("How do I wash it?", [PASSAGE], generate)
    assert result.route == "human_review"
    assert result.citations[0]["version"] == "test-version"
    assert len(result.calls) == 2
    assert generate.call_count == 2


def test_no_public_evidence_skips_model():
    generate = Mock()
    for passages in ([], [{**PASSAGE, "audience": "internal"}]):
        result = draft_from_evidence("Question", passages, generate)
        assert result.route == "escalate_to_human"
        assert result.draft is None
    generate.assert_not_called()


@pytest.mark.parametrize("draft,reason", [
    (candidate(answerable=False, draft="", citations=[]), "insufficient_evidence_or_human_required"),
    (candidate(citations=[]), "missing_draft_or_citations"),
    (candidate(citations=[{"source_id": "invented", "quote": "Use a front-loading machine"}]), "unknown_citation_source"),
    (candidate(citations=[{"source_id": "KB-CARE-001", "quote": "Invented supporting quote"}]), "citation_quote_mismatch"),
    (candidate(draft="It will definitely be fine."), "forbidden_promise"),
])
def test_rejected_draft_never_reaches_reviewer(draft, reason):
    generate = Mock(return_value=(draft, {}))
    result = draft_from_evidence("Question", [PASSAGE], generate)
    assert result.route == "escalate_to_human"
    assert result.draft is None
    assert result.reason == reason
    generate.assert_called_once()


def test_valid_quote_does_not_override_failed_grounding():
    generate = Mock(side_effect=[
        (candidate(draft="Your refund is approved."), {}),
        (GroundingCheck(supported=False, reason="Unsupported financial claim"), {}),
    ])
    result = draft_from_evidence("Question", [PASSAGE], generate)
    assert result.draft is None
    assert result.reason == "grounding_check_failed"


@pytest.mark.parametrize("debug", [False, True])
def test_debug_explains_grounding_rejection_without_exposing_result_draft(debug, capsys):
    draft = candidate(draft="Your refund is approved.")
    check = GroundingCheck(supported=False, reason="Unsupported financial claim")
    generate = Mock(side_effect=[(draft, {}), (check, {})])
    result = draft_from_evidence("Question", [PASSAGE], generate, debug=debug)
    assert result.route == "escalate_to_human"
    assert result.draft is None
    assert result.citations == []
    assert result.reason == "grounding_check_failed"
    assert generate.call_count == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    if debug:
        assert "DEBUG candidate (unapproved):" in captured.err
        assert draft.draft in captured.err
        assert "KB-CARE-001" in captured.err
        assert "Use a front-loading machine" in captured.err
        assert "DEBUG grounding check:" in captured.err
        assert check.reason in captured.err
        assert '"supported": false' in captured.err
    else:
        assert captured.err == ""


def test_debug_shows_bad_citation_before_rejection(capsys):
    draft = candidate(citations=[{
        "source_id": "KB-CARE-001", "quote": "Invented supporting quote",
    }])
    generate = Mock(return_value=(draft, {}))
    result = draft_from_evidence("Question", [PASSAGE], generate, debug=True)
    assert result.reason == "citation_quote_mismatch"
    assert result.draft is None
    generate.assert_called_once()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Invented supporting quote" in captured.err
    assert "DEBUG grounding check:" not in captured.err


def test_provider_failure_escalates_without_retry():
    generate = Mock(side_effect=GatewayError("provider_error_429"))
    result = draft_from_evidence("Question", [PASSAGE], generate)
    assert result.route == "escalate_to_human"
    assert result.draft is None
    generate.assert_called_once()


def test_gateway_validates_output_and_does_not_expose_provider_messages(monkeypatch):
    monkeypatch.setenv("GROQ_MODEL", "test-model")
    with patch("app.gateway.groq.Groq") as factory:
        client = factory.return_value.__enter__.return_value
        message = SimpleNamespace(content='{"supported":true,"reason":"Supported"}')
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=message)],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )
        output, usage = complete("Check", {"question": "Synthetic question"}, GroundingCheck)
        assert output.supported is True
        assert usage["model"] == "test-model"
        assert (usage["tokens_in"], usage["tokens_out"], usage["tokens_total"]) == (10, 5, 15)
        factory.assert_called_once_with(timeout=30.0, max_retries=0)
        request = client.chat.completions.create.call_args.kwargs
        assert request["model"] == "test-model"
        assert request["max_completion_tokens"] == 2048
        assert request["messages"] == [
            {"role": "system", "content": "Check"},
            {"role": "user", "content": json.dumps({"question": "Synthetic question"})},
        ]
        assert request["response_format"]["json_schema"]["schema"] == GroundingCheck.model_json_schema()
        message.content = '{"supported":"not-a-bool"}'
        with pytest.raises(GatewayError, match="provider_or_output_failure"):
            complete("Check", {}, GroundingCheck)
        client.chat.completions.create.side_effect = APIStatusError(
            "private provider details",
            response=httpx.Response(429, request=httpx.Request("POST", "https://api.groq.com")),
            body={"error": {"message": "private provider details"}},
        )
        with pytest.raises(GatewayError) as caught:
            complete("Check", {}, GroundingCheck)
        assert str(caught.value) == "provider_error_429"


def test_gateway_requires_model_before_creating_client(monkeypatch):
    monkeypatch.delenv("GROQ_MODEL", raising=False)
    with patch("app.gateway.groq.Groq") as factory:
        with pytest.raises(GatewayError, match="missing_model_configuration"):
            complete("Check", {}, GroundingCheck)
        factory.assert_not_called()


@pytest.mark.parametrize("error", [
    APIConnectionError(request=httpx.Request("POST", "https://api.groq.com")),
    GroqError("private configuration details"),
])
def test_gateway_sanitizes_connection_and_configuration_errors(monkeypatch, error):
    monkeypatch.setenv("GROQ_MODEL", "test-model")
    with patch("app.gateway.groq.Groq", side_effect=error):
        with pytest.raises(GatewayError) as caught:
            complete("Check", {}, GroundingCheck)
        assert str(caught.value) == "provider_or_output_failure"


def test_live_report_does_not_count_provider_failure_as_correct_abstention(tmp_path, monkeypatch):
    from evals import run_rag

    (tmp_path / "results").mkdir()
    (tmp_path / "rag_cases.json").write_text(json.dumps([{
        "id": "unknown", "question": "Unknown policy?",
        "expected_route": "escalate_to_human", "expected_source": None,
    }]))
    monkeypatch.setattr(run_rag, "__file__", str(tmp_path / "run_rag.py"))
    monkeypatch.setenv("DATABASE_URL", "test-database")
    monkeypatch.setattr(run_rag, "Embedder", Mock())
    monkeypatch.setattr(run_rag.psycopg, "connect", MagicMock())
    monkeypatch.setattr(run_rag, "search_kb", Mock(return_value=[PASSAGE]))
    monkeypatch.setattr(run_rag, "draft_from_evidence", Mock(
        return_value=RagResult(reason="provider_error_503")
    ))
    report, passed = run_rag.run()
    assert passed is False
    assert json.loads(report.read_text())["passed"] == 0
