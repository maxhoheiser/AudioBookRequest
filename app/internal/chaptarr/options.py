from aiohttp import ClientSession
from pydantic import BaseModel
from sqlmodel import Session

from app.internal.chaptarr.client import chaptarr_quality_profiles
from app.internal.chaptarr.config import chaptarr_config, normalize_language
from app.internal.download_backend import get_download_backend


class RequestOptions(BaseModel):
    """What a user can choose when requesting a book (Chaptarr backend)."""

    languages: list[str] = []
    quality_profiles: list[str] = []

    @property
    def has_choice(self) -> bool:
        return len(self.languages) > 1 or len(self.quality_profiles) > 1


async def get_request_options(
    session: Session, client_session: ClientSession
) -> RequestOptions:
    if get_download_backend(session) != "chaptarr":
        return RequestOptions()
    return RequestOptions(
        languages=[i.language for i in chaptarr_config.get_instances(session)],
        quality_profiles=await chaptarr_quality_profiles(session, client_session),
    )


def clean_languages(session: Session, languages: list[str] | None) -> str | None:
    """Validates a language choice and returns it in the stored form."""
    if not languages:
        return None
    available = [i.language for i in chaptarr_config.get_instances(session)]
    chosen: list[str] = []
    for entry in languages:
        for language in entry.split(","):
            if not language.strip():
                continue
            normalized = normalize_language(language)
            if normalized not in available:
                raise ValueError(f"No Chaptarr instance for language '{language}'")
            if normalized not in chosen:
                chosen.append(normalized)
    return ",".join(chosen) or None
