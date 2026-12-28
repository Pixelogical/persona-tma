"""Central configuration for PersonaBot.

Every value can be overridden through environment variables, a
`backend/.env` file, or secrets in the gitignored `backend/.env.local`
(see `backend/.env.example`).
"""
from pathlib import Path
from typing import List, Optional

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent


class Settings(BaseSettings):
    # Local overrides (secrets, optional features) live in backend/.env.local,
    # which is gitignored and loaded after the tracked .env.
    model_config = SettingsConfigDict(
        env_file=(BASE_DIR / ".env", BASE_DIR / ".env.local"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ---------------- Telegram ----------------
    bot_token: str = "8816880964:AAGLxPGLM-3K-CJ0TqRZ5EIcPW-4jd3C54A"
    api_id: int = 0
    api_hash: str = ""

    use_proxy: bool = False
    proxy_url: str = ""

    # Only ingest audio from this chat when set (e.g. -1001234567890).
    # Group ids are matched tolerant of the supergroup form:
    # -3784999585 and -1003784999585 are treated as the SAME group.
    persona_chat_id: Optional[int] = -3816100121
    # How to decide which chat songs come from:
    #   0 = match by PERSONA_CHAT_ID (default)
    #   1 = match by GROUP_NAME (chat title, case/whitespace insensitive)
    search_type: int = 0
    group_name: str = "Persona"
    # Permanent invite link for private groups, used to build message links
    chat_link_template: str = ""
    webapp_url: str = "https://tma.pixelhs.ir"

    # ---------------- Database ----------------
    database_url: str = "sqlite:///./data/persona.db"

    # ---------------- Server ----------------
    host: str = "0.0.0.0"
    port: int = 8080
    cors_origins: str = "*"

    secret_key: str = "change-me-please"
    allow_dev_login: bool = True
    disable_polling: bool = False

    # ---------------- Playback ----------------
    play_song_interval: float = 1.5
    play_max_songs: int = 50
    play_intro: bool = True

    # ---------------- Daily digest (00:00 Tehran) ----------------
    summary_enabled: bool = True
    # group to post in; falls back to PERSONA_CHAT_ID when unset
    summary_chat_id: Optional[int] = None
    summary_top_count: int = 5
    # comma-separated usernames allowed to run /summary (private reply only)
    summary_admin_usernames: str = "pixelhs"

    # ---------------- Login nudge ----------------
    # DM sent ONLY to these recipients (resolved from the users table by
    # username, or use LOGIN_PING_USER_ID directly) whenever someone opens
    # the Mini App. Never derived from the requester.
    login_ping_enabled: bool = True
    login_ping_usernames: str = "pixelhs"
    login_ping_user_id: Optional[int] = None
    # minimum seconds between two nudges for the same user (the Mini App
    # silently re-authenticates a few times per open — this collapses them)
    login_ping_debounce_sec: int = 10

    # ---------------- last.fm ----------------
    # track.getinfo needs only the API key (the shared secret is kept here
    # for future write methods). Registered to: pixelhs / app "persona".
    lastfm_enabled: bool = True
    lastfm_api_key: str = "63b36d947fd8fcb048a6dbd0f7b0dbf6"
    lastfm_shared_secret: str = "6e6b238ca67ead1ff281d5c92f4aa259"

    # ---------------- Read-only group commands ----------------
    # Messages in an allowlisted group whose FIRST word is "persona" or
    # "پرسونا" are interpreted by an OpenAI-compatible LLM. The feature is
    # opt-in and fails closed: an empty chat allowlist disables it.
    group_commands_enabled: bool = False
    group_commands_chat_ids: str = ""
    group_commands_llm_base_url: str = "https://api.fardai.com/openai/v1"
    group_commands_llm_api_key: str = ""
    group_commands_llm_model: str = "deepseek/deepseek-v4.1-flash-1214"
    group_commands_llm_timeout: float = 10.0
    group_commands_user_cooldown_sec: float = 5.0
    group_commands_max_input_chars: int = 500
    group_commands_max_concurrent: int = 3

    @field_validator("persona_chat_id", mode="before")
    @classmethod
    def _blank_chat_id_is_none(cls, v):
        # a blank PERSONA_CHAT_ID= in .env must mean "disabled", not a crash
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @field_validator("search_type", mode="before")
    @classmethod
    def _blank_search_type_is_zero(cls, v):
        if isinstance(v, str) and not v.strip():
            return 0
        return v

    @property
    def proxy(self) -> Optional[str]:
        if self.use_proxy and self.proxy_url:
            return self.proxy_url
        return None

    @property
    def cors_origin_list(self) -> List[str]:
        if self.cors_origins.strip() == "*":
            return ["*"]
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


settings = Settings()
