"""Configuration: global settings from .env + per-company settings from company.yaml."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(REPO_ROOT / ".env")  # früh, damit NIGHTSHIFT_COMPANIES_DIR auch aus .env wirkt
# Projekte liegen im Repo (lokal) oder auf einem eigenen Volume (Server: NIGHTSHIFT_COMPANIES_DIR=/data/companies).
COMPANIES_DIR = Path(os.environ.get("NIGHTSHIFT_COMPANIES_DIR") or REPO_ROOT / "companies")
PROMPTS_DIR = REPO_ROOT / "prompts"
TEMPLATE_DIR = REPO_ROOT / "companies" / "_template"

# Rückfall, wenn das Claude-Abo sein Limit erreicht: Kimi über Moonshots Anthropic-kompatiblen Zugang
KIMI_ANTHROPIC_BASE_URL = "https://api.moonshot.ai/anthropic"
KIMI_FALLBACK_MODEL = "kimi-k3.1-pro"


@dataclass
class Settings:
    """Global settings, loaded once from the repo-root .env file."""

    anthropic_api_key: str = ""
    claude_oauth_token: str = ""
    kimi_api_token: str = ""
    kimi_base_url: str = "https://api.moonshot.cn/v1"
    kimi_anthropic_base_url: str = KIMI_ANTHROPIC_BASE_URL
    fallback_model: str = KIMI_FALLBACK_MODEL
    # Ausführer „openrouter“: das Agent SDK spricht die Anthropic-Schnittstelle von OpenRouter (beliebiges Modell, z. B. Kimi)
    openrouter_api_key: str = ""
    openrouter_model: str = ""
    harness: str = "claude-agent-sdk"
    model: str = "claude-sonnet-4-5"
    owner_email: str = ""

    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    smtp_user: str = ""
    smtp_password: str = ""
    imap_host: str = "imap.gmail.com"
    imap_user: str = ""
    imap_password: str = ""

    x_api_key: str = ""
    x_api_secret: str = ""
    x_access_token: str = ""
    x_access_token_secret: str = ""

    github_token: str = ""
    github_user: str = ""

    run_at: str = "02:00"
    allow_paid_models: bool = False

    def abo_env(self) -> dict:
        """Das SDK erbt die Umgebung. Ein vorhandener API-Schlüssel darf OAuth nicht überstimmen."""
        if self.allow_paid_models:
            return {}
        return {**{k: "" for k in MODEL_API_ENV}, "CLAUDE_CODE_OAUTH_TOKEN": self.claude_oauth_token,
                "ANTHROPIC_BASE_URL": "https://api.anthropic.com"}

    @property
    def subscription(self) -> bool:
        """Claude-Abo (OAuth-Token) ohne API-Schlüssel: Kosten sind nur ein Gegenwert, kein Geld."""
        return bool(self.claude_oauth_token and (not self.allow_paid_models or not self.anthropic_api_key))

    @property
    def fallback_ready(self) -> bool:
        """Kimi-Schlüssel da: bei erreichtem Claude-Limit läuft die Nacht über Kimi weiter."""
        return bool(self.allow_paid_models and self.kimi_api_token and self.fallback_model)

    def fallback_env(self) -> dict:
        """Umgebung für den Agent-SDK-Prozess, die ihn statt an Claude an Kimi (Moonshot) schickt."""
        m = self.fallback_model
        return {"ANTHROPIC_BASE_URL": self.kimi_anthropic_base_url, "ANTHROPIC_AUTH_TOKEN": self.kimi_api_token,
                "ANTHROPIC_API_KEY": "", "CLAUDE_CODE_OAUTH_TOKEN": "",
                "ANTHROPIC_MODEL": m, "ANTHROPIC_DEFAULT_OPUS_MODEL": m, "ANTHROPIC_DEFAULT_SONNET_MODEL": m,
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": m, "CLAUDE_CODE_SUBAGENT_MODEL": m}

    @property
    def openrouter_ready(self) -> bool:
        return bool(self.allow_paid_models and self.openrouter_api_key)

    def openrouter_env(self, model: str) -> dict:
        """Umgebung für den Agent-SDK-Prozess über OpenRouter (https://openrouter.ai/api, Anthropic-Format)."""
        return {"ANTHROPIC_BASE_URL": "https://openrouter.ai/api", "ANTHROPIC_AUTH_TOKEN": self.openrouter_api_key,
                "ANTHROPIC_API_KEY": "", "CLAUDE_CODE_OAUTH_TOKEN": "",
                "ANTHROPIC_MODEL": model, "ANTHROPIC_DEFAULT_OPUS_MODEL": model, "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": model, "CLAUDE_CODE_SUBAGENT_MODEL": model}

    @property
    def has_model_auth(self) -> bool:
        if self.subscription or (self.allow_paid_models and (self.anthropic_api_key or self.fallback_ready)):
            return True
        from . import kimi_cli
        return kimi_cli.ready()[0]

    @property
    def email_configured(self) -> bool:
        return bool(self.smtp_user and self.smtp_password)

    @property
    def imap_configured(self) -> bool:
        return bool(self.imap_user and self.imap_password)

    @property
    def x_configured(self) -> bool:
        return all([self.x_api_key, self.x_api_secret,
                    self.x_access_token, self.x_access_token_secret])

    @property
    def github_configured(self) -> bool:
        return bool(self.github_token)


# Schlüssel enthalten nie Leerraum; beim Kopieren aus einem umgebrochenen Terminal rutschen aber Zeilenumbrüche hinein
MODEL_API_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "KIMI_API_TOKEN",
                 "KIMI_API_KEY", "KIMI_BASE_URL", "KIMI_CODE_API_KEY", "KIMI_CODE_BASE_URL",
                 "MOONSHOT_API_KEY", "MOONSHOT_BASE_URL", "OPENROUTER_API_KEY", "OPENROUTER_BASE_URL",
                 "OPENAI_API_KEY", "OPENAI_BASE_URL", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
                 "CLAUDE_CODE_USE_FOUNDRY")
SECRET_KEYS = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "KIMI_API_TOKEN", "ZANDER_TOKEN", "GITHUB_TOKEN",
               "OPENROUTER_API_KEY")


def clean_secrets() -> None:
    """Leerraum aus Schlüsseln in os.environ entfernen (auch für den Agent-SDK-Prozess, der sie direkt liest)."""
    for key in SECRET_KEYS:
        value = os.environ.get(key)
        if value and "".join(value.split()) != value:
            os.environ[key] = "".join(value.split())
            print(f"[warn] {key} enthielt Leerzeichen oder Zeilenumbrüche; entfernt")


def load_settings() -> Settings:
    load_dotenv(REPO_ROOT / ".env")
    clean_secrets()
    e = os.environ.get
    return Settings(
        allow_paid_models=(e("NIGHTSHIFT_ALLOW_PAID_MODELS") == "1"
                           and not e("ZANDER_URL") and not e("ZANDER_TOKEN")),
        anthropic_api_key=e("ANTHROPIC_API_KEY", ""),
        claude_oauth_token=e("CLAUDE_CODE_OAUTH_TOKEN", ""),
        kimi_api_token=e("KIMI_API_TOKEN", ""),
        kimi_base_url=e("KIMI_BASE_URL", "https://api.moonshot.cn/v1"),
        kimi_anthropic_base_url=e("KIMI_ANTHROPIC_BASE_URL", KIMI_ANTHROPIC_BASE_URL),
        fallback_model=e("NIGHTSHIFT_FALLBACK_MODEL", KIMI_FALLBACK_MODEL),
        openrouter_api_key=e("OPENROUTER_API_KEY", ""),
        openrouter_model=e("NIGHTSHIFT_OPENROUTER_MODEL", ""),
        harness=e("NIGHTSHIFT_HARNESS", "claude-agent-sdk"),
        model=e("NIGHTSHIFT_MODEL", "claude-sonnet-4-5"),
        owner_email=e("OWNER_EMAIL", ""),
        smtp_host=e("SMTP_HOST", "smtp.gmail.com"),
        smtp_port=int(e("SMTP_PORT", "465")),
        smtp_user=e("SMTP_USER", ""),
        smtp_password=e("SMTP_PASSWORD", ""),
        imap_host=e("IMAP_HOST", "imap.gmail.com"),
        imap_user=e("IMAP_USER", "") or e("SMTP_USER", ""),
        imap_password=e("IMAP_PASSWORD", "") or e("SMTP_PASSWORD", ""),
        x_api_key=e("X_API_KEY", ""),
        x_api_secret=e("X_API_SECRET", ""),
        x_access_token=e("X_ACCESS_TOKEN", ""),
        x_access_token_secret=e("X_ACCESS_TOKEN_SECRET", ""),
        github_token=e("GITHUB_TOKEN", ""),
        github_user=e("GITHUB_USER", ""),
        run_at=e("NIGHTSHIFT_RUN_AT", "02:00"),
    )


@dataclass
class ChannelConfig:
    enabled: bool = False
    daily_cap: int = 0


@dataclass
class Company:
    """One business, backed by a directory under companies/."""

    slug: str
    path: Path
    name: str = ""
    mission: str = ""
    owner_email: str = ""
    model: str = ""                    # empty → global default
    max_turns: int = 150
    monthly_budget_usd: float = 50.0
    autonomy: str = "full"             # "full" | "draft"
    mode: str = "firma"                # "firma" (Geschäft) | "interesse" (eigenes Projekt, kein Vertrieb)
    cold_outreach: bool = False
    kpis: list[str] = field(default_factory=list)
    skills: str | list[str] = "all"
    email: ChannelConfig = field(default_factory=ChannelConfig)
    twitter: ChannelConfig = field(default_factory=ChannelConfig)
    github: bool = False

    # Derived paths
    @property
    def workspace(self) -> Path:
        return self.path / "workspace"

    @property
    def memory(self) -> Path:
        return self.path / "memory"

    @property
    def journal(self) -> Path:
        return self.path / "journal"

    @property
    def outbox(self) -> Path:
        return self.path / "outbox"

    @property
    def overrides_file(self) -> Path:
        return self.path / "prompt_overrides" / "OVERRIDES.md"

    @property
    def paused(self) -> bool:
        return (self.path / "PAUSED").exists()


def load_company(path: Path) -> Company:
    """Load a company from its directory (must contain company.yaml)."""
    cfg_file = path / "company.yaml"
    if not cfg_file.exists():
        raise FileNotFoundError(f"{cfg_file} not found — not a company directory")
    raw = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}

    channels = raw.get("channels", {}) or {}
    em = channels.get("email", {}) or {}
    tw = channels.get("twitter", {}) or {}
    gh = channels.get("github", {}) or {}

    return Company(
        slug=path.name,
        path=path,
        name=raw.get("name", path.name),
        mission=raw.get("mission", "").strip(),
        owner_email=raw.get("owner_email", ""),
        model=raw.get("model", "") or "",
        max_turns=int(raw.get("max_turns", 150)),
        monthly_budget_usd=float(raw.get("monthly_budget_usd", 50)),
        autonomy=raw.get("autonomy", "full"),
        mode="interesse" if str(raw.get("mode", "firma")).strip().lower() == "interesse" else "firma",
        cold_outreach=bool(raw.get("cold_outreach", False)),
        kpis=list(raw.get("kpis", []) or []),
        skills=raw.get("skills", "all") or "all",
        email=ChannelConfig(
            enabled=bool(em.get("enabled", False)),
            daily_cap=int(em.get("daily_send_cap", 20)),
        ),
        twitter=ChannelConfig(
            enabled=bool(tw.get("enabled", False)),
            daily_cap=int(tw.get("daily_post_cap", 8)),
        ),
        github=bool(gh.get("enabled", False)) if isinstance(gh, dict) else bool(gh),
    )


def list_companies() -> list[Path]:
    """All company directories (skips the template and hidden dirs)."""
    if not COMPANIES_DIR.exists():
        return []
    return sorted(
        p for p in COMPANIES_DIR.iterdir()
        if p.is_dir() and not p.name.startswith(("_", ".")) and (p / "company.yaml").exists()
    )
