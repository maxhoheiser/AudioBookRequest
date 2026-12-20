import asyncio
import posixpath
from typing import ClassVar

from aiohttp import ClientResponse, ClientSession
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError
from sqlmodel import Session

from app.internal.chaptarr.config import (
    ChaptarrInstance,
    chaptarr_config,
    normalize_language,
)
from app.internal.models import Audiobook, AudiobookRequest, EventEnum
from app.internal.notifications import send_all_notifications
from app.util.connection import USER_AGENT
from app.util.log import logger


class ChaptarrError(Exception):
    message: str
    status: int | None

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


class _ChaptarrModel(BaseModel):
    # lookup results are echoed back on add, so unknown fields must survive.
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="allow")


class ChaptarrAuthor(_ChaptarrModel):
    id: int = 0
    foreignAuthorId: str | None = None
    authorName: str | None = None
    monitored: bool = False
    audiobookMonitored: bool | None = None
    audiobookRootFolderPath: str | None = None
    audiobookQualityProfileId: int | None = None
    audiobookMetadataProfileId: int | None = None


class ChaptarrEdition(_ChaptarrModel):
    asin: str | None = None
    asins: list[str] | None = None
    language: str | None = None
    format: str | None = None
    isEbook: bool | None = None
    monitored: bool | None = None


class ChaptarrBook(_ChaptarrModel):
    id: int = 0
    title: str | None = None
    foreignBookId: str | None = None
    foreignEditionId: str | None = None
    asin: str | None = None
    audibleASIN: str | None = None
    mediaType: str | None = None
    monitored: bool = False
    audiobookMonitored: bool | None = None
    author: ChaptarrAuthor | None = None
    editions: list[ChaptarrEdition] | None = None
    addOptions: dict[str, object] | None = None


class ChaptarrRootFolder(_ChaptarrModel):
    path: str
    isEffectiveDefaultAudiobook: bool = False
    audiobookQualityProfileId: int | None = None
    audiobookMetadataProfileId: int | None = None


class _ChaptarrProfile(BaseModel):
    id: int
    name: str | None = None
    profileType: str | int | None = None


_Lookup = TypeAdapter(list[ChaptarrBook])
_RootFolders = TypeAdapter(list[ChaptarrRootFolder])
_Profiles = TypeAdapter(list[_ChaptarrProfile])


def _headers(instance: ChaptarrInstance) -> dict[str, str]:
    return {"X-Api-Key": instance.api_key, "User-Agent": USER_AGENT}


def _url(instance: ChaptarrInstance, path: str) -> str:
    return posixpath.join(instance.base_url, path)


def _main_instance(session: Session) -> ChaptarrInstance:
    instances = chaptarr_config.get_instances(session)
    if not instances:
        raise ChaptarrError("Chaptarr is not configured")
    return instances[0]


async def _error_message(response: ClientResponse, status: int) -> str:
    body = await response.text()
    if body.strip():
        return f"{status}: {body.strip()[:300]}"
    return f"status {status}"


async def _instance_connected(
    instance: ChaptarrInstance, client_session: ClientSession
) -> bool:
    try:
        async with client_session.get(
            _url(instance, "api/v1/system/status"), headers=_headers(instance)
        ) as response:
            return response.ok
    except Exception as e:
        logger.debug("Chaptarr: status check failed", error=str(e))
        return False


async def chaptarr_connected(session: Session, client_session: ClientSession) -> bool:
    if not chaptarr_config.is_valid(session):
        return False
    return await _instance_connected(_main_instance(session), client_session)


async def chaptarr_instances_connected(
    session: Session, client_session: ClientSession
) -> dict[str, bool]:
    """Connection state of every configured instance, keyed by its language."""
    return {
        instance.language: await _instance_connected(instance, client_session)
        for instance in chaptarr_config.get_instances(session)
    }


async def chaptarr_quality_profiles(
    session: Session, client_session: ClientSession
) -> list[str]:
    """Names of the audiobook quality profiles, over all instances.

    A profile is chosen by name, since each instance numbers its own."""
    names: list[str] = []
    for instance in chaptarr_config.get_instances(session):
        try:
            profiles = await _profiles(instance, client_session, "qualityprofile")
        except Exception as e:
            logger.debug("Chaptarr: failed to list quality profiles", error=str(e))
            continue
        for profile in profiles:
            if (
                _is_audiobook_profile(profile)
                and profile.name
                and profile.name not in names
            ):
                names.append(profile.name)
    return names


async def chaptarr_language_problems(
    session: Session, client_session: ClientSession, asin: str
) -> dict[str, str]:
    """For a book, the languages it cannot be requested in, with the reason."""

    async def check(instance: ChaptarrInstance) -> str | None:
        try:
            book = await _lookup_book(instance, client_session, asin, retries=0)
        except ChaptarrError as e:
            if e.status == 202:
                return "metadata not ready, try again in a minute"
            return "not found in Chaptarr"
        except Exception:
            return "Chaptarr not reachable"
        if not _select_edition(book, asin, instance.language):
            return "no audiobook edition known"
        return None

    instances = chaptarr_config.get_instances(session)
    results = await asyncio.gather(*[check(i) for i in instances])
    return {i.language: r for i, r in zip(instances, results, strict=True) if r}


def _is_audiobook_profile(profile: _ChaptarrProfile) -> bool:
    # Chaptarr tags profiles with "audiobook" / "ebook"; Readarr has no tag.
    return profile.profileType in (None, "audiobook", 1)


def _book_language(book: ChaptarrBook, asin: str) -> str | None:
    """Language of the requested edition, as a normalized name ("german")."""
    editions = book.editions or []
    wanted = asin.upper()
    for edition in editions:
        asins = {a.upper() for a in [edition.asin, *(edition.asins or [])] if a}
        if wanted in asins and edition.language:
            return normalize_language(edition.language)
    languages = {normalize_language(e.language) for e in editions if e.language}
    if len(languages) == 1:
        return languages.pop()
    return None


def _is_audio_edition(edition: ChaptarrEdition) -> bool:
    if edition.isEbook:
        return False
    return edition.format in (None, "audiobook")


def _select_edition(book: ChaptarrBook, asin: str, language: str) -> bool:
    """Marks the audiobook edition to fetch: the requested one if it is in
    the wanted language, otherwise another edition of the work in that
    language. Returns False if the work has no edition in that language."""
    editions = book.editions or []
    wanted = asin.upper()

    def has_asin(edition: ChaptarrEdition) -> bool:
        asins = {a.upper() for a in [edition.asin, *(edition.asins or [])] if a}
        return wanted in asins

    in_language = [
        e
        for e in editions
        if _is_audio_edition(e)
        and e.language
        and normalize_language(e.language) == language
    ]
    if not in_language:
        return False
    # prefer the exact edition, then one that Audible knows (has an ASIN)
    in_language.sort(key=lambda e: (not has_asin(e), not e.asin))
    selected = in_language[0]
    for edition in editions:
        edition.monitored = edition is selected
    return True


async def _get_root_folder(
    session: Session,
    client_session: ClientSession,
    instance: ChaptarrInstance,
    language: str | None = None,
) -> ChaptarrRootFolder:
    async with client_session.get(
        _url(instance, "api/v1/rootfolder"),
        headers=_headers(instance),
        params={"mediaType": "audiobook"},
    ) as response:
        if not response.ok:
            raise ChaptarrError(
                await _error_message(response, response.status), response.status
            )
        folders = _RootFolders.validate_python(await response.json())

    if not folders:
        raise ChaptarrError(
            "Chaptarr has no audiobook root folder; add one in Chaptarr first"
        )
    if language:
        wanted_path = chaptarr_config.get_language_folders(session).get(language)
        if wanted_path:
            for folder in folders:
                if folder.path.rstrip("/") == wanted_path.rstrip("/"):
                    return folder
            logger.warning(
                "Chaptarr: language folder is not an audiobook root folder, using the default",
                language=language,
                path=wanted_path,
            )
    for folder in folders:
        if folder.isEffectiveDefaultAudiobook:
            return folder
    return folders[0]


async def _profiles(
    instance: ChaptarrInstance, client_session: ClientSession, path: str
) -> list[_ChaptarrProfile]:
    async with client_session.get(
        _url(instance, f"api/v1/{path}"), headers=_headers(instance)
    ) as response:
        if not response.ok:
            raise ChaptarrError(
                await _error_message(response, response.status), response.status
            )
        return _Profiles.validate_python(await response.json())


async def _first_profile_id(
    instance: ChaptarrInstance, client_session: ClientSession, path: str
) -> int | None:
    profiles = await _profiles(instance, client_session, path)
    return profiles[0].id if profiles else None


# Chaptarr answers 202 / 503 "not ready" while its metadata server resolves
# an ASIN it has not seen before; that usually takes some seconds.
_LOOKUP_RETRIES = 5
_LOOKUP_RETRY_SECONDS = 6.0


async def _lookup_book(
    instance: ChaptarrInstance,
    client_session: ClientSession,
    asin: str,
    retries: int = _LOOKUP_RETRIES,
) -> ChaptarrBook:
    for attempt in range(retries + 1):
        try:
            return await _lookup_book_once(instance, client_session, asin)
        except ChaptarrError as e:
            if e.status != 202 or attempt == retries:
                raise
            await asyncio.sleep(_LOOKUP_RETRY_SECONDS)
    raise ChaptarrError("Chaptarr lookup failed")


async def _lookup_book_once(
    instance: ChaptarrInstance, client_session: ClientSession, asin: str
) -> ChaptarrBook:
    async with client_session.get(
        _url(instance, "api/v1/book/lookup"),
        headers=_headers(instance),
        params={"term": f"az:{asin}", "mediaType": "audiobook"},
    ) as response:
        if response.status == 202 or (
            response.status == 503 and "not ready" in (await response.text())
        ):
            raise ChaptarrError(
                "Chaptarr is still resolving this book, try again later", 202
            )
        if not response.ok:
            raise ChaptarrError(
                await _error_message(response, response.status), response.status
            )
        try:
            books = _Lookup.validate_python(await response.json())
        except ValidationError as e:
            raise ChaptarrError(f"Unexpected Chaptarr lookup response: {e}") from e

    if not books:
        raise ChaptarrError(f"Chaptarr has no match for ASIN {asin}")

    for book in books:
        if asin.upper() in {
            candidate.upper()
            for candidate in (book.asin, book.audibleASIN)
            if candidate
        }:
            return book
    return books[0]


async def _add_book_by_asin(
    session: Session,
    client_session: ClientSession,
    instance: ChaptarrInstance,
    asin: str,
    book: ChaptarrBook,
    select_language: str | None = None,
    quality_profile: str | None = None,
) -> None:
    """Adds `book` (a lookup result of `instance`) to that instance.

    `select_language` picks the edition in that language; it is only given
    when the user chose languages or several instances are configured."""
    language = select_language or _book_language(book, asin)
    if select_language and not _select_edition(book, asin, select_language):
        raise ChaptarrError(
            f"Chaptarr knows no {select_language} audiobook edition of this book"
        )
    root_folder = await _get_root_folder(session, client_session, instance, language)

    quality_profile_id: int | None = None
    if quality_profile:
        profiles = await _profiles(instance, client_session, "qualityprofile")
        for profile in profiles:
            if _is_audiobook_profile(profile) and profile.name == quality_profile:
                quality_profile_id = profile.id
                break
        if quality_profile_id is None:
            logger.warning(
                "Chaptarr: quality profile not found, using the folder's default",
                quality_profile=quality_profile,
                language=instance.language,
            )
    if quality_profile_id is None:
        quality_profile_id = (
            root_folder.audiobookQualityProfileId
            or await _first_profile_id(instance, client_session, "qualityprofile")
        )
    if quality_profile_id is None:
        raise ChaptarrError("Chaptarr has no quality profile configured")

    metadata_profile_id = root_folder.audiobookMetadataProfileId or (
        await _first_profile_id(instance, client_session, "metadataprofile")
    )

    author = book.author or ChaptarrAuthor()
    author.monitored = True
    author.audiobookMonitored = True
    author.audiobookRootFolderPath = root_folder.path
    author.audiobookQualityProfileId = quality_profile_id
    author.audiobookMetadataProfileId = metadata_profile_id

    book.author = author
    book.mediaType = "audiobook"
    book.monitored = True
    book.audiobookMonitored = True
    book.addOptions = {**(book.addOptions or {}), "searchForNewBook": True}

    async with client_session.post(
        _url(instance, "api/v1/book"),
        headers=_headers(instance),
        params={"mediaType": "audiobook"},
        json=book.model_dump(mode="json", exclude_none=True),
    ) as response:
        if response.ok or response.status == 202:
            logger.info(
                "Chaptarr: book added",
                asin=asin,
                status=response.status,
                language=language,
                instance=instance.language,
                root_folder=root_folder.path,
            )
            return
        raise ChaptarrError(
            await _error_message(response, response.status), response.status
        )


def requested_options(book: Audiobook) -> tuple[list[str], str | None]:
    """Languages and quality profile asked for in the requests of a book."""
    languages: list[str] = []
    quality_profile: str | None = None
    requests: list[AudiobookRequest] = list(book.requests or [])
    for request in sorted(requests, key=lambda r: r.updated_at):
        for language in (request.languages or "").split(","):
            if language.strip():
                normalized = normalize_language(language)
                if normalized not in languages:
                    languages.append(normalized)
        if request.quality_profile:
            quality_profile = request.quality_profile
    return languages, quality_profile


async def _hand_over(
    session: Session, client_session: ClientSession, book: Audiobook
) -> list[str]:
    """Adds the book to every instance it is wanted in. Returns the languages
    that failed, as messages; raises if nothing could be added."""
    instances = chaptarr_config.get_instances(session)
    if not instances:
        raise ChaptarrError("Chaptarr is not configured")
    by_language = {i.language: i for i in instances}
    languages, quality_profile = requested_options(book)
    main = instances[0]

    if not languages:
        if len(instances) == 1:
            # one server and no choice made: the server decides the edition
            looked_up = await _lookup_book(main, client_session, book.asin)
            await _add_book_by_asin(
                session,
                client_session,
                main,
                book.asin,
                looked_up,
                quality_profile=quality_profile,
            )
            return []
        # several servers: the language of the requested edition decides
        looked_up = await _lookup_book(main, client_session, book.asin)
        detected = _book_language(looked_up, book.asin)
        languages = [detected if detected in by_language else main.language]

    failures: list[str] = []
    added = 0
    for language in languages:
        instance = by_language.get(language)
        if instance is None:
            failures.append(f"{language}: no Chaptarr instance for this language")
            continue
        try:
            looked_up = await _lookup_book(instance, client_session, book.asin)
            await _add_book_by_asin(
                session,
                client_session,
                instance,
                book.asin,
                looked_up,
                select_language=language,
                quality_profile=quality_profile,
            )
            added += 1
        except ChaptarrError as e:
            failures.append(f"{language}: {e.message}")
    if added == 0:
        raise ChaptarrError("; ".join(failures))
    return failures


async def start_chaptarr_download(
    session: Session, client_session: ClientSession, book: Audiobook
) -> None:
    """Hand a book request to Chaptarr, which handles search, download and import."""
    try:
        failures = await _hand_over(session, client_session, book)
    except Exception as exc:
        # Transport errors, bad JSON and response validation all need to reach
        # the failure notification too, not just intentional ChaptarrErrors.
        e = exc if isinstance(exc, ChaptarrError) else ChaptarrError(str(exc))
        logger.error("Chaptarr: failed to add book", asin=book.asin, error=e.message)
        try:
            await send_all_notifications(
                EventEnum.on_failed_fulfillment,
                book.asin,
                {
                    "errorStatus": str(e.status) if e.status else "chaptarr",
                    "errorReason": e.message,
                },
            )
        except Exception:
            logger.error("Chaptarr: failed to send fulfillment failure notification")
        raise e from exc

    if failures:
        logger.warning(
            "Chaptarr: book added, but not in every requested language",
            asin=book.asin,
            failures=failures,
        )
        try:
            await send_all_notifications(
                EventEnum.on_failed_fulfillment,
                book.asin,
                {"errorStatus": "chaptarr", "errorReason": "; ".join(failures)},
            )
        except Exception:
            logger.error("Chaptarr: failed to send fulfillment failure notification")

    book.fulfilled = True
    session.add(book)
    session.commit()
    await send_all_notifications(
        EventEnum.on_fulfilled,
        book.asin,
        {"indexerName": "Chaptarr"},
    )
