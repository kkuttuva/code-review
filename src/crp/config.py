"""Central settings. Every service reads only what it owns; provider keys
exist ONLY in the gateway process (governance: design doc §7)."""
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CRP_", env_file=".env",
                                      extra="ignore")

    database_url: str = "postgresql://crp:crp@localhost:5432/crp"
    blobstore_path: str = "./blobstore"          # Drop 1 local FS; S3 in Drop 3
    github_webhook_secret: str = "dev-secret"
    github_api_base: str = "http://localhost:8090"  # mock in dev
    github_app_id: str = "dev-app-id"               # GitHub App id
    github_app_installation_id: str = "dev-installation-id"
    github_app_private_key_path: str = "./secrets/github-app.pem"  # secret (§7)
    gateway_url: str = "http://localhost:8002"
    # Gateway routing/caps (non-secret). The provider API key is NEVER here —
    # the Anthropic SDK reads ANTHROPIC_API_KEY from the gateway's env (§7).
    gateway_provider: str = "mock"               # "mock" (dev) | "anthropic"
    gateway_subagent_model: str = "claude-opus-4-8"
    gateway_judge_model: str = "claude-opus-4-8"
    gateway_per_repo_concurrency: int = 4
    gateway_max_tokens: int = 8000
    gateway_provider_timeout: int = 100          # per-call deadline (s)
    debounce_seconds: int = 20
    lease_seconds: int = 180
    max_attempts: int = 3
    review_deadline_seconds: int = 110
    subagent_timeout_seconds: int = 45
    hard_reap_seconds: int = 600
    line_comment_cap: int = 15
    skill_max_bytes: int = 8192                  # user-skill size cap (§3.6)


settings = Settings()
