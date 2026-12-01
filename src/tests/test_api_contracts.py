import json
from pathlib import Path
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.client import CareerApplicationClient


EXPECTATION_PATH = Path("contracts/application_consumer_expectation.json")


def _assert_matches_expectation(payload: dict, expected: dict) -> None:
    type_map = {"str": str, "int": int}
    for field_name, expected_type_name in expected["required_fields"].items():
        assert field_name in payload, f"Відсутнє обов'язкове поле: {field_name}"
        assert isinstance(payload[field_name], type_map[expected_type_name]), (
            f"Невірний тип поля {field_name}: очікувався {expected_type_name}, отримано {type(payload[field_name]).__name__}"
        )
    assert payload["status"] == expected["expected_status_value"]


def test_full_client_scenario_success() -> None:
    client_http = TestClient(create_app())
    bot_client = CareerApplicationClient(client_http)

    result = bot_client.run_full_submission_flow(
        application_id="app-101",
        candidate_id="cand-1",
        vacancy_id="vac-42",
        score=85,
        cover_letter="Готовий до співбесіди.",
    )
    assert result["status"] == "SUBMITTED"
    assert result["application_id"] == "app-101"


def test_invalid_input_422_not_found_404_and_forbidden_transition_409() -> None:
    client_http = TestClient(create_app())

    # Некоректні дані (score поза межами 0..100)
    bad_input = client_http.post(
        "/applications",
        json={"application_id": "app-bad", "candidate_id": "cand-1", "vacancy_id": "vac-1", "score": 150},
    )
    assert bad_input.status_code == 422

    # Відсутній ресурс
    missing = client_http.get("/applications/non-existent-id")
    assert missing.status_code == 404

    # Заборонений перехід (submit одразу з DRAFT без prepare)
    client_http.post(
        "/applications",
        json={"application_id": "app-202", "candidate_id": "cand-1", "vacancy_id": "vac-2", "score": 80},
    )
    forbidden = client_http.post("/applications/app-202/transitions", json={"action": "submit"})
    assert forbidden.status_code == 409


def test_consumer_expectation_on_mock_and_real_provider() -> None:
    expectation = json.loads(EXPECTATION_PATH.read_text(encoding="utf-8"))["interaction"]["expected_response"]

    # 1. Окремо перевіряємо очікування клієнта на тестовій (mock) відповіді
    mock_response_body = {
        "application_id": "app-101",
        "candidate_id": "cand-1",
        "vacancy_id": "vac-42",
        "score": 85,
        "status": "SUBMITTED",
        "cover_letter": "Готовий до співбесіди.",
    }
    _assert_matches_expectation(mock_response_body, expectation)

    # 2. Перевіряємо відповідність реального провайдера тим самим очікуванням
    client_http = TestClient(create_app())
    bot_client = CareerApplicationClient(client_http)
    bot_client.run_full_submission_flow(
        application_id="app-101",
        candidate_id="cand-1",
        vacancy_id="vac-42",
        score=85,
        cover_letter="Готовий до співбесіди.",
    )
    provider_resp = client_http.get(expectation["expected_status_value"] and "/applications/app-101")
    assert provider_resp.status_code == expectation["status"]
    _assert_matches_expectation(provider_resp.json(), expectation)