import aiohttp
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.internal.chaptarr.client import ChaptarrError, start_chaptarr_download
from app.internal.chaptarr.config import chaptarr_config
from app.internal.models import Audiobook
from app.internal.query import background_start_query
from app.internal.ranking.quality import quality_config
from tests import mock_services
from tests.constants import ASIN, MANUAL_ID
from tests.http import as_dict, json_object


def test_chaptarr_settings_roundtrip(
    admin_client: TestClient, chaptarr: mock_services.MockServer
) -> None:
    response = admin_client.get("/api/settings/chaptarr")
    assert response.status_code == 200
    settings = json_object(response)
    assert settings["base_url"] == f"{chaptarr.base_url}/chaptarr"
    assert settings["connected"] is True

    response = admin_client.put(
        "/api/settings/chaptarr/base-url", json={"base_url": "http://chaptarr:8789"}
    )
    assert response.status_code == 204
    response = admin_client.put(
        "/api/settings/chaptarr/api-key", json={"api_key": "new-key"}
    )
    assert response.status_code == 204

    settings = json_object(admin_client.get("/api/settings/chaptarr"))
    assert settings["base_url"] == "http://chaptarr:8789"
    assert settings["api_key"] == "new-key"


def test_auto_download_hands_off_to_chaptarr(
    admin_client: TestClient,
    chaptarr: mock_services.MockServer,
    db: Session,
) -> None:
    quality_config.set_auto_download(db, True)

    response = admin_client.post(f"/api/requests/{ASIN}/auto-download")
    assert response.status_code == 204

    lookup_requests = chaptarr.requests_to("/chaptarr/api/v1/book/lookup")
    assert lookup_requests[0]["query"]["term"] == f"az:{ASIN}"
    assert lookup_requests[0]["query"]["mediaType"] == "audiobook"

    added = chaptarr.state["chaptarr_added"]
    assert len(added) == 1
    body = added[0]
    assert body["mediaType"] == "audiobook"
    assert body["monitored"] is True
    assert body["addOptions"] == {
        "addType": "automatic",
        "searchForNewBook": True,
    }
    author = as_dict(body["author"])
    assert author["audiobookRootFolderPath"] == "/audiobooks"
    assert author["audiobookQualityProfileId"] == 1
    assert author["audiobookMetadataProfileId"] == 1

    db.expire_all()
    book = db.get(Audiobook, ASIN)
    assert book is not None
    assert book.fulfilled is True

    # Chaptarr owns the download; Prowlarr must not be queried.
    assert not chaptarr.requests_to("/chaptarr/api/v1/search")


def test_chaptarr_lookup_miss_keeps_book_unfulfilled(
    admin_client: TestClient,
    chaptarr: mock_services.MockServer,
    db: Session,
) -> None:
    chaptarr.state["chaptarr_lookup"] = []
    quality_config.set_auto_download(db, True)

    response = admin_client.post(f"/api/requests/{ASIN}/auto-download")
    assert response.status_code == 500
    assert "no match for ASIN" in str(json_object(response)["detail"])
    assert chaptarr.state["chaptarr_added"] == []

    db.expire_all()
    book = db.get(Audiobook, ASIN)
    assert book is not None
    assert book.fulfilled is False


def test_auto_download_uses_prowlarr_when_selected(
    admin_client: TestClient,
    chaptarr: mock_services.MockServer,
    prowlarr: mock_services.MockServer,
    db: Session,
) -> None:
    assert prowlarr.base_url
    quality_config.set_auto_download(db, True)
    assert (
        admin_client.put(
            "/api/settings/prowlarr/backend", json={"backend": "prowlarr"}
        ).status_code
        == 204
    )

    response = admin_client.post(f"/api/requests/{ASIN}/auto-download")
    assert response.status_code == 204

    searches = prowlarr.requests_to("/prowlarr/api/v1/search")
    assert any(request["method"] == "POST" for request in searches)
    db.expire_all()
    book = db.get(Audiobook, ASIN)
    assert book is not None
    assert book.fulfilled is True

    assert chaptarr.state["chaptarr_added"] == []
    assert not chaptarr.requests_to("/chaptarr/api/v1/book/lookup")


@pytest.mark.anyio
async def test_chaptarr_transport_error_is_wrapped(db: Session) -> None:
    chaptarr_config.set_base_url(db, "http://127.0.0.1:1")
    chaptarr_config.set_api_key(db, "key")
    book = db.get(Audiobook, ASIN)
    assert book is not None

    async with aiohttp.ClientSession() as client_session:
        with pytest.raises(ChaptarrError):
            await start_chaptarr_download(db, client_session, book)

    assert book.fulfilled is False


def test_chaptarr_credential_forms(
    admin_client: TestClient, chaptarr: mock_services.MockServer
) -> None:
    assert chaptarr.base_url

    response = admin_client.put(
        "/settings/chaptarr/hx-base-url", data={"base_url": "http://chaptarr:9999"}
    )
    assert response.status_code == 204
    response = admin_client.put(
        "/settings/chaptarr/hx-api-key", data={"api_key": "form-key"}
    )
    assert response.status_code == 204

    settings = json_object(admin_client.get("/api/settings/chaptarr"))
    assert settings["base_url"] == "http://chaptarr:9999"
    assert settings["api_key"] == "form-key"


def test_chaptarr_hides_sources(
    admin_client: TestClient, chaptarr: mock_services.MockServer
) -> None:
    assert chaptarr.base_url
    wishlist = admin_client.get("/wishlist")
    assert wishlist.status_code == 200
    assert "/wishlist/sources/" not in wishlist.text

    manual = admin_client.get("/wishlist/manual")
    assert manual.status_code == 200
    assert "/wishlist/sources/" not in manual.text

    fulfilled = admin_client.get("/wishlist/fulfilled")
    assert fulfilled.status_code == 200
    assert "/wishlist/sources/" not in fulfilled.text

    redirect = admin_client.get(f"/wishlist/sources/{ASIN}", follow_redirects=False)
    assert redirect.status_code == 302
    assert redirect.headers["location"].endswith("/wishlist")

    source_post = admin_client.post(
        f"/wishlist/sources/{ASIN}",
        data={"guid": "mock-guid-1", "indexer_id": "1"},
        follow_redirects=False,
    )
    assert source_post.status_code == 302
    assert source_post.headers["location"].endswith("/wishlist")

    assert admin_client.get(f"/api/requests/{ASIN}/sources").status_code == 400
    assert admin_client.post(f"/api/requests/{ASIN}/refresh").status_code == 400
    assert (
        admin_client.post(
            f"/api/requests/{ASIN}/download",
            json={"guid": "mock-guid-1", "indexer_id": 1},
        ).status_code
        == 400
    )
    assert (
        admin_client.post(f"/api/requests/{MANUAL_ID}/auto-download").status_code == 400
    )


def test_prowlarr_shows_sources(
    admin_client: TestClient, prowlarr: mock_services.MockServer
) -> None:
    assert prowlarr.base_url
    wishlist = admin_client.get("/wishlist")
    assert wishlist.status_code == 200
    assert "/wishlist/sources/" in wishlist.text

    manual = admin_client.get("/wishlist/manual")
    assert manual.status_code == 200
    assert "/wishlist/sources/" in manual.text

    fulfilled = admin_client.get("/wishlist/fulfilled")
    assert fulfilled.status_code == 200
    assert "/wishlist/sources/" in fulfilled.text


def test_chaptarr_settings_page(
    admin_client: TestClient, chaptarr: mock_services.MockServer
) -> None:
    assert chaptarr.base_url
    response = admin_client.get("/settings/prowlarr")
    assert response.status_code == 200
    assert 'id="chaptarr-api-key"' in response.text
    assert 'id="prowlarr-api-key"' not in response.text

    switched = admin_client.put(
        "/settings/prowlarr/hx-backend", data={"backend": "prowlarr"}
    )
    assert switched.status_code == 204

    response = admin_client.get("/settings/prowlarr")
    assert response.status_code == 200
    assert 'id="prowlarr-api-key"' in response.text
    assert 'id="chaptarr-api-key"' not in response.text


@pytest.mark.anyio
async def test_background_chaptarr_failure_is_logged_not_raised(
    chaptarr: mock_services.MockServer, db: Session
) -> None:
    """A raise after the response started aborts the ASGI request context."""
    chaptarr.state["chaptarr_lookup"] = []
    quality_config.set_auto_download(db, True)

    await background_start_query(ASIN, auto_download=True)

    db.expire_all()
    book = db.get(Audiobook, ASIN)
    assert book is not None
    assert book.fulfilled is False


def _german_lookup(chaptarr: mock_services.MockServer) -> None:
    lookup = as_dict(chaptarr.state["chaptarr_lookup"][0])
    lookup["editions"] = [
        {"foreignEditionId": "az:B00OTHER", "asin": "B00OTHER", "language": "eng"},
        {"foreignEditionId": f"az:{ASIN}", "asins": [ASIN], "language": "deu"},
    ]


def test_language_folder_routes_request(
    admin_client: TestClient,
    chaptarr: mock_services.MockServer,
    db: Session,
) -> None:
    _german_lookup(chaptarr)
    quality_config.set_auto_download(db, True)
    response = admin_client.put(
        "/api/settings/chaptarr/language-folders",
        json={"language_folders": {"DE": "/audiobooks_de/"}},
    )
    assert response.status_code == 204
    settings = json_object(admin_client.get("/api/settings/chaptarr"))
    assert settings["language_folders"] == {"german": "/audiobooks_de/"}

    response = admin_client.post(f"/api/requests/{ASIN}/auto-download")
    assert response.status_code == 204

    author = as_dict(chaptarr.state["chaptarr_added"][0]["author"])
    assert author["audiobookRootFolderPath"] == "/audiobooks_de"
    assert author["audiobookQualityProfileId"] == 2


def test_language_without_folder_uses_default(
    admin_client: TestClient,
    chaptarr: mock_services.MockServer,
    db: Session,
) -> None:
    _german_lookup(chaptarr)
    quality_config.set_auto_download(db, True)
    # a mapping for another language, and one to a folder Chaptarr does not have
    chaptarr_config.set_language_folders(db, {"french": "/audiobooks_fr"})
    response = admin_client.post(f"/api/requests/{ASIN}/auto-download")
    assert response.status_code == 204
    author = as_dict(chaptarr.state["chaptarr_added"][0]["author"])
    assert author["audiobookRootFolderPath"] == "/audiobooks"

    chaptarr.state["chaptarr_added"].clear()
    book = db.get(Audiobook, ASIN)
    assert book is not None
    book.fulfilled = False
    db.add(book)
    db.commit()
    chaptarr_config.set_language_folders(db, {"german": "/does/not/exist"})
    response = admin_client.post(f"/api/requests/{ASIN}/auto-download")
    assert response.status_code == 204
    author = as_dict(chaptarr.state["chaptarr_added"][0]["author"])
    assert author["audiobookRootFolderPath"] == "/audiobooks"


def _two_instances(db: Session, chaptarr: mock_services.MockServer) -> None:
    from app.internal.chaptarr.config import ChaptarrInstance

    chaptarr_config.set_extra_instances(
        db,
        [
            ChaptarrInstance(
                language="de",
                base_url=f"{chaptarr.base_url}/chaptarr-de",
                api_key="mock-api-key",
            )
        ],
    )
    lookup = as_dict(chaptarr.state["chaptarr_lookup"][0])
    lookup["editions"] = [
        {"foreignEditionId": f"az:{ASIN}", "asin": ASIN, "language": "eng"},
        {"foreignEditionId": "az:B00EBOOK", "language": "deu", "isEbook": True},
        {"foreignEditionId": "hc:edition:7", "language": "deu", "format": "audiobook"},
        {
            "foreignEditionId": "az:B00GERMAN",
            "asin": "B00GERMAN",
            "language": "deu",
            "format": "audiobook",
        },
    ]


def _monitored(body: dict[str, object]) -> list[str]:
    editions = body["editions"]
    assert isinstance(editions, list)
    return [
        str(as_dict(e)["foreignEditionId"])  # pyright: ignore[reportUnknownArgumentType]
        for e in editions  # pyright: ignore[reportUnknownVariableType]
        if as_dict(e).get("monitored")  # pyright: ignore[reportUnknownArgumentType]
    ]


def test_request_in_both_languages(
    admin_client: TestClient,
    chaptarr: mock_services.MockServer,
    db: Session,
) -> None:
    _two_instances(db, chaptarr)
    quality_config.set_auto_download(db, True)

    options = json_object(admin_client.get("/api/requests/options"))
    assert options["languages"] == ["english", "german"]
    assert options["quality_profiles"] == ["Audiobook", "High"]

    response = admin_client.post(
        f"/api/requests/{ASIN}",
        params={"languages": ["english", "de"], "quality_profile": "High"},
    )
    assert response.status_code == 200, response.text

    assert len(chaptarr.requests_to("/chaptarr/api/v1/book")) == 1
    assert len(chaptarr.requests_to("/chaptarr-de/api/v1/book")) == 1
    english, german = chaptarr.state["chaptarr_added"]
    assert _monitored(english) == [f"az:{ASIN}"]
    assert _monitored(german) == ["az:B00GERMAN"]
    assert as_dict(german["author"])["audiobookQualityProfileId"] == 2

    db.expire_all()
    book = db.get(Audiobook, ASIN)
    assert book is not None
    assert book.fulfilled is True


def test_request_without_choice_follows_edition_language(
    admin_client: TestClient,
    chaptarr: mock_services.MockServer,
    db: Session,
) -> None:
    _two_instances(db, chaptarr)
    lookup = as_dict(chaptarr.state["chaptarr_lookup"][0])
    editions = lookup["editions"]
    assert isinstance(editions, list)
    as_dict(editions[0])["language"] = "deu"  # pyright: ignore[reportUnknownArgumentType]
    quality_config.set_auto_download(db, True)

    response = admin_client.post(f"/api/requests/{ASIN}")
    assert response.status_code == 200, response.text
    assert not chaptarr.requests_to("/chaptarr/api/v1/book")
    assert len(chaptarr.requests_to("/chaptarr-de/api/v1/book")) == 1
    assert _monitored(chaptarr.state["chaptarr_added"][0]) == [f"az:{ASIN}"]


def test_request_language_without_edition_or_instance(
    admin_client: TestClient,
    chaptarr: mock_services.MockServer,
    db: Session,
) -> None:
    _two_instances(db, chaptarr)
    quality_config.set_auto_download(db, True)

    response = admin_client.post(
        f"/api/requests/{ASIN}", params={"languages": ["french"]}
    )
    assert response.status_code == 400

    # the work has no German audiobook edition: English is still added
    lookup = as_dict(chaptarr.state["chaptarr_lookup"][0])
    lookup["editions"] = [
        {"foreignEditionId": f"az:{ASIN}", "asin": ASIN, "language": "eng"}
    ]
    response = admin_client.post(
        f"/api/requests/{ASIN}", params={"languages": ["english,german"]}
    )
    assert response.status_code == 200, response.text
    assert len(chaptarr.requests_to("/chaptarr/api/v1/book")) == 1
    assert not chaptarr.requests_to("/chaptarr-de/api/v1/book")


def test_request_menu_on_book_card(
    admin_client: TestClient,
    chaptarr: mock_services.MockServer,
    db: Session,
) -> None:
    # one server and two profiles: the quality choice alone is offered
    response = admin_client.post(f"/request/hx-options/{ASIN}", data={"region": "us"})
    assert response.status_code == 200, response.text
    assert 'name="quality_profile"' in response.text
    assert 'name="languages"' not in response.text
    assert chaptarr.state["chaptarr_added"] == []

    _two_instances(db, chaptarr)
    quality_config.set_auto_download(db, True)
    response = admin_client.post(f"/request/hx-options/{ASIN}", data={"region": "us"})
    assert 'name="languages"' in response.text
    assert "english,german" in response.text

    response = admin_client.post(
        f"/request/hx-add/{ASIN}",
        data={"region": "us", "languages": "german", "quality_profile": ""},
    )
    assert response.status_code == 200, response.text
    assert 'name="languages"' not in response.text
    assert not chaptarr.requests_to("/chaptarr/api/v1/book")
    assert len(chaptarr.requests_to("/chaptarr-de/api/v1/book")) == 1


def test_menu_marks_languages_without_edition(
    admin_client: TestClient,
    chaptarr: mock_services.MockServer,
    db: Session,
) -> None:
    _two_instances(db, chaptarr)
    lookup = as_dict(chaptarr.state["chaptarr_lookup"][0])
    lookup["editions"] = [
        {"foreignEditionId": f"az:{ASIN}", "asin": ASIN, "language": "eng"}
    ]
    options = json_object(
        admin_client.get("/api/requests/options", params={"asin": ASIN})
    )
    assert options["unavailable"] == {"german": "no audiobook edition known"}

    response = admin_client.post(f"/request/hx-options/{ASIN}", data={"region": "us"})
    assert "German\n" in response.text or "German" in response.text
    assert "no audiobook edition known" in response.text
    assert "english,german" not in response.text
