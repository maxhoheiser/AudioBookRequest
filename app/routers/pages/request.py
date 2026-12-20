from typing import Annotated

from aiohttp import ClientSession
from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Security
from sqlmodel import Session, select

from app.internal.audible.single import get_single_book
from app.internal.audible.types import audible_region_type, get_region_from_settings
from app.internal.auth.authentication import ABRAuth, DetailedUser
from app.internal.chaptarr.options import RequestOptions, get_request_options
from app.internal.models import Audiobook, AudiobookRequest, AudiobookWithRequests
from app.internal.ranking.quality import quality_config
from app.routers.api.requests import create_request
from app.util.censor import censor
from app.util.connection import get_connection
from app.util.db import get_session
from app.util.log import logger
from app.util.templates import catalog_response
from app.util.toast import ToastException

router = APIRouter(prefix="/request")


@router.post("/hx-add/{asin}")
async def add_request(
    asin: str,
    session: Annotated[Session, Depends(get_session)],
    client_session: Annotated[ClientSession, Depends(get_connection)],
    background_task: BackgroundTasks,
    user: Annotated[DetailedUser, Security(ABRAuth())],
    region: Annotated[audible_region_type | None, Form()] = None,
    languages: Annotated[str | None, Form()] = None,
    quality_profile: Annotated[str | None, Form()] = None,
):
    try:
        book = await create_request(
            asin_or_uuid=asin,
            session=session,
            client_session=client_session,
            background_task=background_task,
            user=user,
            region=region,
            languages=[languages] if languages else None,
            quality_profile=quality_profile,
        )
    except HTTPException as e:
        logger.warning(
            e.detail,
            username=censor(user.username),
            asin=asin,
        )
        raise ToastException(e.detail) from e

    resolved_region = region or get_region_from_settings()

    return catalog_response(
        "BookCard",
        book_with_requests=book,
        auto_start_download=quality_config.get_auto_download(session),
        region=resolved_region,
        user=user,
    )


@router.post("/hx-options/{asin}")
async def request_options(
    asin: str,
    session: Annotated[Session, Depends(get_session)],
    client_session: Annotated[ClientSession, Depends(get_connection)],
    background_task: BackgroundTasks,
    user: Annotated[DetailedUser, Security(ABRAuth())],
    region: Annotated[audible_region_type | None, Form()] = None,
):
    """First click on the request button. With something to choose (several
    languages or quality profiles) the card comes back with the choice shown;
    otherwise the request is made at once."""
    options: RequestOptions = await get_request_options(session, client_session, asin)
    if not options.has_choice:
        return await add_request(
            asin=asin,
            session=session,
            client_session=client_session,
            background_task=background_task,
            user=user,
            region=region,
        )

    resolved_region = region or get_region_from_settings()
    book = session.get(Audiobook, asin)
    if not book:
        try:
            book = await get_single_book(
                client_session, asin=asin, audible_region=resolved_region
            )
            session.add(book)
            session.commit()
            session.refresh(book)
        except Exception as e:
            raise ToastException("Book not found") from e
    requests = session.exec(
        select(AudiobookRequest).where(AudiobookRequest.asin == asin)
    ).all()

    return catalog_response(
        "BookCard",
        book_with_requests=AudiobookWithRequests(
            book=book, requests=list(requests), username=user.username
        ),
        auto_start_download=quality_config.get_auto_download(session),
        region=resolved_region,
        user=user,
        request_options=options,
    )
