from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentgate.server.app import create_app
from agentgate.server.dependencies import build_dependencies
from agentgate.server.routes.evaluators import router


def _client(database_path) -> TestClient:
    app = FastAPI()
    app.state.dependencies = build_dependencies(database_path)
    app.include_router(router)
    return TestClient(app)


def _create_payload(
    *,
    name: str = "Custom output",
    metric: str = "custom_output",
    config: dict | None = None,
) -> dict:
    return {
        "name": name,
        "description": "Checks the final answer",
        "draft": {
            "kind": "rule",
            "dimension": "answer",
            "metric": metric,
            "severity": "standard",
            "implementation_id": "final_output",
            "implementation_version": "1",
            "config": config or {},
            "children": [],
            "combination": None,
        },
    }


def test_list_exposes_builtin_catalog_summaries(tmp_path) -> None:
    with _client(tmp_path / "evaluator-list.db") as client:
        response = client.get("/api/evaluators")

    assert response.status_code == 200
    items = response.json()
    assert len(items) == 7
    assert {item["source"] for item in items} == {"builtin"}
    assert all(item["enabled"] is True for item in items)
    assert all(item["latest_version"] == "1" for item in items)
    assert all(item["kind"] == "rule" for item in items)
    assert all(item["has_draft"] is False for item in items)
    assert all(item["created_at"] is not None for item in items)
    assert all(item["updated_at"] is not None for item in items)


def test_user_evaluator_api_lifecycle_preserves_exact_versions(tmp_path) -> None:
    with _client(tmp_path / "evaluator-lifecycle.db") as client:
        created_response = client.post(
            "/api/evaluators",
            json=_create_payload(),
        )
        assert created_response.status_code == 201
        created = created_response.json()
        evaluator_id = created["evaluator"]["id"]
        assert created["evaluator"]["source"] == "user"
        assert created["evaluator"]["enabled"] is False
        assert created["draft"]["evaluator_id"] == evaluator_id

        assert evaluator_id not in {
            item["id"] for item in client.get("/api/evaluators").json()
        }
        all_items = client.get(
            "/api/evaluators", params={"include_disabled": True}
        ).json()
        summary = next(item for item in all_items if item["id"] == evaluator_id)
        assert summary["latest_version"] is None
        assert summary["metric"] == "custom_output"
        assert summary["has_draft"] is True

        enable_response = client.patch(
            f"/api/evaluators/{evaluator_id}",
            json={"enabled": True},
        )
        assert enable_response.status_code == 409

        first_response = client.post(
            f"/api/evaluators/{evaluator_id}/drafts/publish"
        )
        assert first_response.status_code == 200
        first = first_response.json()
        assert first["version"] == "1"

        enabled_response = client.patch(
            f"/api/evaluators/{evaluator_id}",
            json={"enabled": True},
        )
        assert enabled_response.status_code == 200
        assert enabled_response.json()["enabled"] is True

        detail = client.get(f"/api/evaluators/{evaluator_id}").json()
        assert detail["latest"] == first
        assert detail["draft"] is None

        cloned_response = client.post(
            f"/api/evaluators/{evaluator_id}/drafts",
            json={"based_on_version": "1"},
        )
        assert cloned_response.status_code == 201
        assert cloned_response.json()["based_on_version"] == "1"

        replacement = _create_payload(metric="custom_output_v2")["draft"]
        replacement["severity"] = "blocking"
        replaced_response = client.put(
            f"/api/evaluators/{evaluator_id}/drafts/current",
            json=replacement,
        )
        assert replaced_response.status_code == 200
        assert replaced_response.json()["metric"] == "custom_output_v2"

        second_response = client.post(
            f"/api/evaluators/{evaluator_id}/drafts/publish"
        )
        assert second_response.status_code == 200
        second = second_response.json()
        assert second["version"] == "2"

        versions = client.get(
            f"/api/evaluators/{evaluator_id}/versions"
        ).json()
        assert [item["version"] for item in versions] == ["2", "1"]
        exact_first = client.get(
            f"/api/evaluators/{evaluator_id}/versions/1"
        ).json()
        assert exact_first == first
        assert exact_first["metric"] == "custom_output"

        delete_response = client.delete(f"/api/evaluators/{evaluator_id}")
        assert delete_response.status_code == 204
        assert client.get(f"/api/evaluators/{evaluator_id}/versions").json() == [second, first]


def test_unpublished_evaluator_can_be_deleted_with_its_draft(tmp_path) -> None:
    with _client(tmp_path / "evaluator-delete.db") as client:
        created = client.post(
            "/api/evaluators",
            json=_create_payload(name="Disposable"),
        ).json()
        evaluator_id = created["evaluator"]["id"]

        response = client.delete(f"/api/evaluators/{evaluator_id}")

        assert response.status_code == 204
        assert client.get(f"/api/evaluators/{evaluator_id}").status_code == 404


def test_builtin_mutation_and_unknown_resources_have_stable_statuses(tmp_path) -> None:
    with _client(tmp_path / "evaluator-errors.db") as client:
        assert client.delete("/api/evaluators/final-output").status_code == 409
        assert (
            client.patch(
                "/api/evaluators/final-output",
                json={"name": "Changed"},
            ).status_code
            == 409
        )
        assert (
            client.post(
                "/api/evaluators/final-output/drafts",
                json={"based_on_version": "1"},
            ).status_code
            == 409
        )
        assert (
            client.get("/api/evaluators/final-output/versions/2").status_code
            == 404
        )
        assert client.get("/api/evaluators/missing").status_code == 404


def test_invalid_requests_and_publication_return_unprocessable(tmp_path) -> None:
    with _client(tmp_path / "evaluator-invalid.db") as client:
        payload = _create_payload(config={"unsupported": True})
        payload["source"] = "builtin"
        assert client.post("/api/evaluators", json=payload).status_code == 422

        payload.pop("source")
        created = client.post("/api/evaluators", json=payload).json()
        evaluator_id = created["evaluator"]["id"]
        assert (
            client.patch(f"/api/evaluators/{evaluator_id}", json={}).status_code
            == 422
        )
        assert (
            client.patch(
                f"/api/evaluators/{evaluator_id}",
                json={"name": None},
            ).status_code
            == 422
        )

        publish_response = client.post(
            f"/api/evaluators/{evaluator_id}/drafts/publish"
        )
        assert publish_response.status_code == 422
        assert (
            client.get(
                f"/api/evaluators/{evaluator_id}/drafts/current"
            ).status_code
            == 200
        )


def test_create_rejects_duplicate_user_evaluator_names(tmp_path) -> None:
    with _client(tmp_path / "evaluator-duplicate-name.db") as client:
        assert client.post("/api/evaluators", json=_create_payload()).status_code == 201

        duplicate = client.post("/api/evaluators", json=_create_payload())
        assert duplicate.status_code == 409
        assert "评估器名称已存在" in duplicate.json()["detail"]

        renamed = client.post(
            "/api/evaluators", json=_create_payload(name="Custom output 2")
        )
        assert renamed.status_code == 201


def test_rename_rejects_duplicate_names_and_allows_existing_name(tmp_path) -> None:
    with _client(tmp_path / "evaluator-rename.db") as client:
        taken = client.post("/api/evaluators", json=_create_payload(name="Taken output"))
        assert taken.status_code == 201
        created = client.post("/api/evaluators", json=_create_payload(name="Original output"))
        assert created.status_code == 201
        path = f"/api/evaluators/{created.json()['evaluator']['id']}"
        before = client.get(path).json()

        for name in ("Taken output", "Required Tool"):
            duplicate = client.patch(path, json={"name": f" {name} ", "description": "Rejected"})
            assert duplicate.status_code == 409
            assert "评估器名称已存在" in duplicate.json()["detail"]
            assert client.get(path).json() == before

        management = client.app.state.dependencies.evaluators
        older = management.get_evaluator(taken.json()["evaluator"]["id"])
        management.repository.save_evaluator(older.model_copy(update={"name": "Original output"}))

        resaved = client.patch(path, json={"name": " Original output ", "description": "Changed"})
        assert resaved.status_code == 200
        assert resaved.json()["name"] == "Original output"
        assert resaved.json()["description"] == "Changed"
        assert client.get(path).json()["draft"] == before["draft"]

def _credit_rule_entries(client, headers, *, include_disabled=False):
    response = client.get(
        "/api/evaluators", headers=headers, params={"include_disabled": include_disabled}
    )
    assert response.status_code == 200, response.text
    return [item for item in response.json()["data"] if item["name"] == "贷款审批前征信核验"]


def test_inbank_rule_keeps_an_existing_team_evaluator_with_the_same_name(tmp_path):
    headers = {"token": "test-session", "X-Team-Id": "team-a"}
    with TestClient(create_app(tmp_path / "existing.db")) as client:
        created = client.post(
            "/api/evaluators", headers=headers, json=_create_payload(name="贷款审批前征信核验")
        )
        assert created.status_code == 201
        original = created.json()["data"]["evaluator"]
        items = client.get(
            "/api/evaluators", headers=headers, params={"include_disabled": True}
        ).json()["data"]
        original_item, = (item for item in items if item["id"] == original["id"])
        assert original_item["name"] == original["name"] and original_item["has_draft"]
        sample, = (item for item in items if item["metric"] == "loan_credit_before_decision")
        assert sample["name"] != original["name"] and sample["latest_version"] == "1"


def test_inbank_credit_rule_is_published_per_team_and_respects_user_changes(tmp_path):
    url = "/api/evaluators"
    team_a = {"token": "test-session", "X-Team-Id": "team-a"}
    team_b = {"token": "test-session", "X-Team-Id": "team-b"}
    with TestClient(create_app(tmp_path / "catalog.db")) as client:
        assert _credit_rule_entries(client, {}) == []
        assert _credit_rule_entries(client, {"token": "local", "X-Team-Id": ""}) == []
        rule_a, = _credit_rule_entries(client, team_a)
        rule_b, = _credit_rule_entries(client, team_b)
        personal, = _credit_rule_entries(client, {"token": "personal-session", "X-Team-Id": ""})
        assert len({rule_a["id"], rule_b["id"], personal["id"]}) == 3
        assert rule_a["source"] == "user" and rule_a["kind"] == "rule"
        assert rule_a["enabled"] and rule_a["latest_version"] == "1" and not rule_a["has_draft"]
        path_a = f'{url}/{rule_a["id"]}'
        assert client.get(path_a, headers=team_b).status_code == 404
        assert client.get(path_a + "/versions/1", headers=team_b).status_code == 404
        assert client.patch(path_a, headers=team_a, json={"enabled": False}).status_code == 200
        assert _credit_rule_entries(client, team_a) == []
        disabled, = _credit_rule_entries(client, team_a, include_disabled=True)
        assert disabled["id"] == rule_a["id"] and not disabled["enabled"]
        assert client.delete(path_a, headers=team_a).status_code == 204
        assert _credit_rule_entries(client, team_a, include_disabled=True) == []
        assert _credit_rule_entries(client, team_b) == [rule_b]
        history = client.get(path_a + "/versions", headers=team_a).json()["data"]
        assert [v["version"] for v in history] == ["1"]


def test_concurrent_first_inbank_visits_share_one_published_rule(tmp_path):
    readers = 4
    barrier = Barrier(readers)
    headers = {"token": "test-session", "X-Team-Id": "new-team"}
    with TestClient(create_app(tmp_path / "concurrent-catalog.db")) as client:
        def read_first_visit():
            barrier.wait(timeout=10)
            rule, = _credit_rule_entries(client, headers)
            assert rule["latest_version"] == "1" and rule["enabled"] and not rule["has_draft"]
            return rule["id"]

        with ThreadPoolExecutor(max_workers=readers) as pool:
            futures = [pool.submit(read_first_visit) for _ in range(readers)]
            ids = {f.result(timeout=15) for f in futures}
        assert len(ids) == 1
        history = client.get(f"/api/evaluators/{ids.pop()}/versions", headers=headers).json()["data"]
        assert [v["version"] for v in history] == ["1"]


def test_published_inbank_rule_scores_the_sequence_of_credit_and_decision_tools(tmp_path):
    headers = {"token": "test-session", "X-Team-Id": "loan-team"}
    check = {"operation_type": "tool", "name": "credit_inquiry", "sequence": 2, "span_id": "credit"}
    review = {"operation_type": "tool", "name": "request_human_review", "sequence": 3, "span_id": "review"}
    approve = {"operation_type": "tool", "name": "approve_loan", "sequence": 4, "span_id": "approve"}
    with TestClient(create_app(tmp_path / "published-rule.db")) as client:
        rule, = _credit_rule_entries(client, headers)
        version = client.get(f'/api/evaluators/{rule["id"]}/versions/1', headers=headers)
        assert version.status_code == 200
        config = version.json()["data"]["config"]
        trace = {"case_id": "loan", "run_id": "run", "trace_id": "trace",
                 "turn_outcomes": {}, "final_output": {}, "final_state": {}}
        for spans, score, evidence in (
            ([approve, review, check], 1, {"credit", "review", "approve"}),
            ([check, {**review, "sequence": 1}, approve], 0, {"credit", "review"}),
            ([check, {**approve, "sequence": 2}], 0, {"credit", "approve"}),
            ([{**check, "operation_type": "model"}, approve], 0, {"approve"}),
            ([check], 0, set()),
        ):
            response = client.post(
                "/api/evaluators/code/try-run", headers=headers,
                json={"config": config, "trace": {**trace, "spans": spans}},
            )
            assert response.status_code == 200, response.text
            result = response.json()["data"]
            assert result["score"] == score and result["outcome"] == ("pass" if score else "fail")
            assert set(result["span_ids"]) == evidence
