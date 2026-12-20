from fastapi.testclient import TestClient
from sqlmodel import Session

from app.internal.audiobookshelf.config import abs_config
from tests import mock_services
from tests.http import json_object
from tests.mock_services import DEFAULT_SEARCH_TERM


def test_audiobookshelf_unconfigured(admin_client: TestClient) -> None:
    assert admin_client.get("/api/settings/audiobookshelf").status_code == 200
    tested = admin_client.get("/api/settings/audiobookshelf/test-connection")
    assert tested.status_code == 400, tested.text


def test_extra_libraries_are_searched(
    admin_client: TestClient, abs_service: mock_services.MockServer, db: Session
) -> None:
    response = admin_client.put(
        "/api/settings/audiobookshelf/extra-libraries",
        json={"library_ids": ["lib-2", "lib-1", " "]},
    )
    assert response.status_code == 204
    settings = json_object(admin_client.get("/api/settings/audiobookshelf"))
    assert settings["abs_extra_library_ids"] == ["lib-2", "lib-1"]
    assert abs_config.get_all_library_ids(db) == ["lib-1", "lib-2"]

    response = admin_client.get("/api/search", params={"q": DEFAULT_SEARCH_TERM})
    assert response.status_code == 200, response.text
    assert abs_service.requests_to("/abs/api/libraries/lib-1/search")
    assert abs_service.requests_to("/abs/api/libraries/lib-2/search")
