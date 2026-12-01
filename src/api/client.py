from typing import Any


class CareerApplicationClient:
    """Клієнт, який виконує один завершений сценарій: створення -> підготовка -> подання -> читання."""

    def __init__(self, http_client: Any) -> None:
        self._http = http_client

    def run_full_submission_flow(
        self,
        application_id: str,
        candidate_id: str,
        vacancy_id: str,
        score: int,
        cover_letter: str,
    ) -> dict:
        created = self._http.post(
            "/applications",
            json={
                "application_id": application_id,
                "candidate_id": candidate_id,
                "vacancy_id": vacancy_id,
                "score": score,
            },
        )
        created.raise_for_status()

        prepared = self._http.post(
            f"/applications/{application_id}/transitions",
            json={"action": "prepare", "cover_letter": cover_letter},
        )
        prepared.raise_for_status()

        submitted = self._http.post(
            f"/applications/{application_id}/transitions",
            json={"action": "submit"},
        )
        submitted.raise_for_status()

        fetched = self._http.get(f"/applications/{application_id}")
        fetched.raise_for_status()
        return fetched.json()