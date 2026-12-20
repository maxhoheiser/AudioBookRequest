import json
from typing import Literal

from pydantic import BaseModel, TypeAdapter, ValidationError
from sqlmodel import Session

from app.util.cache import StringConfigCache


class ChaptarrMisconfigured(ValueError):
    pass


ChaptarrConfigKey = Literal[
    "chaptarr_base_url",
    "chaptarr_api_key",
    "chaptarr_language_folders",
    "chaptarr_default_language",
    "chaptarr_instances",
]

# Chaptarr reports edition languages as ISO 639-2 codes ("deu"), Audible as
# names ("german"). Both spellings are folded onto one key.
_LANGUAGE_ALIASES: dict[str, str] = {
    "en": "english",
    "eng": "english",
    "de": "german",
    "deu": "german",
    "ger": "german",
    "deutsch": "german",
    "fr": "french",
    "fra": "french",
    "fre": "french",
    "es": "spanish",
    "spa": "spanish",
    "it": "italian",
    "ita": "italian",
    "nl": "dutch",
    "nld": "dutch",
    "dut": "dutch",
    "ja": "japanese",
    "jpn": "japanese",
    "pt": "portuguese",
    "por": "portuguese",
}


def normalize_language(language: str) -> str:
    key = language.strip().lower()
    return _LANGUAGE_ALIASES.get(key, key)


class ChaptarrInstance(BaseModel):
    """One Chaptarr server. Chaptarr keeps a single copy and a single folder
    per author, so a library in several languages uses one server each."""

    language: str
    base_url: str
    api_key: str


class ChaptarrConfig(StringConfigCache[ChaptarrConfigKey]):
    def is_valid(self, session: Session) -> bool:
        return (
            self.get_base_url(session) is not None
            and self.get_api_key(session) is not None
        )

    def raise_if_invalid(self, session: Session):
        if not self.get_base_url(session):
            raise ChaptarrMisconfigured("Chaptarr base url not set")
        if not self.get_api_key(session):
            raise ChaptarrMisconfigured("Chaptarr API key not set")

    def get_base_url(self, session: Session) -> str | None:
        path = self.get(session, "chaptarr_base_url")
        if path:
            return path.rstrip("/")
        return None

    def set_base_url(self, session: Session, base_url: str):
        self.set(session, "chaptarr_base_url", base_url)

    def get_api_key(self, session: Session) -> str | None:
        return self.get(session, "chaptarr_api_key")

    def set_api_key(self, session: Session, api_key: str):
        self.set(session, "chaptarr_api_key", api_key)

    def get_language_folders(self, session: Session) -> dict[str, str]:
        """Maps a (normalized) book language to a Chaptarr root folder path."""
        raw = self.get(session, "chaptarr_language_folders")
        if not raw:
            return {}
        try:
            value: object = json.loads(raw)  # pyright: ignore[reportAny]
        except ValueError:
            return {}
        if not isinstance(value, dict):
            return {}
        folders: dict[str, str] = {}
        for language, path in value.items():  # pyright: ignore[reportUnknownVariableType]
            if isinstance(language, str) and isinstance(path, str) and path.strip():
                folders[normalize_language(language)] = path.strip()
        return folders

    def set_language_folders(self, session: Session, folders: dict[str, str]):
        cleaned = {
            normalize_language(language): path.strip()
            for language, path in folders.items()
            if language.strip() and path.strip()
        }
        self.set(session, "chaptarr_language_folders", json.dumps(cleaned))

    def get_default_language(self, session: Session) -> str:
        """Language served by the main instance (base url / api key)."""
        return normalize_language(
            self.get(session, "chaptarr_default_language") or "english"
        )

    def set_default_language(self, session: Session, language: str):
        self.set(session, "chaptarr_default_language", normalize_language(language))

    def get_extra_instances(self, session: Session) -> list[ChaptarrInstance]:
        raw = self.get(session, "chaptarr_instances")
        if not raw:
            return []
        try:
            instances = _Instances.validate_json(raw)
        except ValidationError:
            return []
        return [
            ChaptarrInstance(
                language=normalize_language(i.language),
                base_url=i.base_url.rstrip("/"),
                api_key=i.api_key,
            )
            for i in instances
            if i.language.strip() and i.base_url.strip() and i.api_key.strip()
        ]

    def set_extra_instances(self, session: Session, instances: list[ChaptarrInstance]):
        self.set(
            session,
            "chaptarr_instances",
            _Instances.dump_json(instances).decode(),
        )

    def get_instances(self, session: Session) -> list[ChaptarrInstance]:
        """All configured instances, the main one first, one per language."""
        instances: list[ChaptarrInstance] = []
        base_url = self.get_base_url(session)
        api_key = self.get_api_key(session)
        if base_url and api_key:
            instances.append(
                ChaptarrInstance(
                    language=self.get_default_language(session),
                    base_url=base_url,
                    api_key=api_key,
                )
            )
        for instance in self.get_extra_instances(session):
            if all(instance.language != i.language for i in instances):
                instances.append(instance)
        return instances


_Instances = TypeAdapter(list[ChaptarrInstance])

chaptarr_config = ChaptarrConfig()
