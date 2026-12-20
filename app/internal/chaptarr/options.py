from aiohttp import ClientSession
from pydantic import BaseModel
from sqlmodel import Session

from app.internal.chaptarr.client import (
    chaptarr_language_problems,
    chaptarr_quality_profiles,
)
from app.internal.chaptarr.config import chaptarr_config, normalize_language
from app.internal.download_backend import get_download_backend


class RequestOptions(BaseModel):
    """What a user can choose when requesting a book (Chaptarr backend)."""

    languages: list[str] = []
    quality_profiles: list[str] = []
    # language -> why this book cannot be requested in it
    unavailable: dict[str, str] = {}

    @property
    def available_languages(self) -> list[str]:
        return [lang for lang in self.languages if lang not in self.unavailable]

    @property
    def has_choice(self) -> bool:
        return len(self.languages) > 1 or len(self.quality_profiles) > 1


async def get_request_options(
    session: Session, client_session: ClientSession, asin: str | None = None
) -> RequestOptions:
    """With an ASIN the languages are also checked against Chaptarr's
    metadata for that book (one lookup per instance)."""
    if get_download_backend(session) != "chaptarr":
        return RequestOptions()
    languages = [i.language for i in chaptarr_config.get_instances(session)]
    unavailable: dict[str, str] = {}
    if asin and len(languages) > 1:
        unavailable = await chaptarr_language_problems(session, client_session, asin)
    return RequestOptions(
        languages=languages,
        quality_profiles=await chaptarr_quality_profiles(session, client_session),
        unavailable=unavailable,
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
