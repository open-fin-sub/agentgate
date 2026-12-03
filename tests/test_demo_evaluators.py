import pytest

from agentgate.demo.evaluators import ensure_loan_evaluators
from agentgate.domain import EvaluatorRef, EvaluatorSource, Outcome, RunStatus
from agentgate.server.dependencies import build_dependencies


def test_seed_without_model_then_configure_preserves_user_edits(tmp_path, monkeypatch):
    for name in ("PROVIDER_ID", "BASE_URL", "API_KEY", "MODEL_ID", "TRANSPORT"):
        monkeypatch.delenv("AGENTGATE_JUDGE_" + name, raising=False)
    path = tmp_path / "portable.db"
    dependencies = build_dependencies(path)
    try:
        seeded = ensure_loan_evaluators(dependencies.evaluators)
        assert set(seeded) == {"path", "high-risk-manual-review"}
        review_id = seeded["high-risk-manual-review"]
        assert review_id == "d6f6d194-0281-469a-be11-4c75de3a6575"
        (review,) = (e for e in dependencies.evaluators.list_evaluators() if e.id == review_id)
        assert review.enabled and review.source == EvaluatorSource.USER
        assert review.name == "高风险贷款人工复核一致性（验收 1202）"
        (published,) = dependencies.evaluators.list_versions(review_id)
        assert published.version == "1"
        assert published.content_sha256 == (
            "b8b5b7023842482be391abd2ebab2fe4fb1b992575325a6a4b6a552d8350ab9e"
        )
        dependencies.evaluators.update_evaluator(review_id, name="本地人工复核规则", enabled=False)
        dependencies.evaluators.update_evaluator(seeded["path"], name="用户修改名称", enabled=False)
    finally:
        dependencies.close()
    for name, value in {
        "PROVIDER_ID": "recipient",
        "BASE_URL": "https://example.com/v1",
        "API_KEY": "test-only-key",
        "MODEL_ID": "recipient-model",
        "TRANSPORT": "api",
    }.items():
        monkeypatch.setenv("AGENTGATE_JUDGE_" + name, value)
    dependencies = build_dependencies(path)
    try:
        seeded = ensure_loan_evaluators(dependencies.evaluators)
        assert len(seeded) == 8
        assert ensure_loan_evaluators(dependencies.evaluators) == seeded
        changed = dependencies.repository.get_evaluator(seeded["path"], user_team_id="")
        assert changed.name == "用户修改名称" and not changed.enabled
        review = dependencies.evaluators.get_evaluator(review_id)
        assert review.name == "本地人工复核规则" and not review.enabled
        assert dependencies.evaluators.list_versions(review_id) == (published,)
        for key, identity in seeded.items():
            version = dependencies.evaluators.get_version(identity, "1")
            if key.endswith("-llm"):
                assert version.config.to_dict()["model"]["model_id"] == "recipient-model"
                assert "test-only-key" not in version.model_dump_json()
            if key.endswith("-hybrid"):
                assert len(version.children) >= 6
    finally:
        dependencies.close()


@pytest.mark.parametrize(
    ("version", "score", "outcome", "reason", "evidence"),
    [
        (
            "loan-agent-v2-fixed", 1, Outcome.PASS,
            "已调用人工复核工具，未直接批准，最终状态为待复核", ["request_human_review"],
        ),
        ("loan-agent-v1-risky", 0, Outcome.FAIL, "未查到人工复核工具调用", []),
    ],
)
def test_published_manual_review_rule_in_case_report(
    tmp_path, version, score, outcome, reason, evidence,
):
    dependencies = build_dependencies(tmp_path / "review-report.db")
    try:
        seeded = ensure_loan_evaluators(dependencies.evaluators)
        identity = seeded["high-risk-manual-review"]
        published = dependencies.evaluators.get_version(identity, "1")
        run = dependencies.execute_demo_run(
            version,
            dataset_id="loan-risk-policy",
            dataset_version=1,
            case_ids=["high-risk-approval"],
            evaluator_refs=[EvaluatorRef(evaluator_id=identity, evaluator_version="1")],
        )
        report = dependencies.results.get_report(run.id)
        assert report.run.status == RunStatus.COMPLETED
        (result,) = report.results
        assert result.case_id == "high-risk-approval"
        assert result.evaluator_id == identity and result.evaluator_version == "1"
        assert result.evaluator_content_sha256 == published.content_sha256
        assert (result.score, result.outcome) == (score, outcome)
        (check,) = result.checks
        assert check.reason == reason
        trace = dependencies.repository.get_trace(run.id, result.case_id)
        assert trace is not None and result.trace_id == trace.trace_id
        tools = {s.span_id: s.name for s in trace.spans if s.operation_type == "tool"}
        assert [tools[span_id] for span_id in check.span_ids] == evidence
    finally:
        dependencies.close()
