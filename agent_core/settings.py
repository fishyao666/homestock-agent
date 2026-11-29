from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration, driven by environment variables with ``AGENT_`` prefix.

    Examples:
        AGENT_LLM_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
        AGENT_LLM_API_KEY=sk-...
        AGENT_LLM_MODEL=qwen-plus
    """

    model_config = SettingsConfigDict(env_prefix="AGENT_", env_file=".env", extra="ignore")

    # OpenAI-compatible endpoint (DeepSeek by default; Qwen/OpenAI/Ollama/vLLM also work).
    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_api_key: str = ""
    llm_model: str = "deepseek-chat"
    llm_provider: str = "deepseek"
    llm_timeout: float = 60.0

    db_path: str = "agent.db"
    max_steps: int = 6

    # OpenTelemetry (no-op unless a provider is configured)
    otel_enabled: bool = False
    otel_exporter: str = "console"          # console | otlp-http | none
    otel_service_name: str = "agent-core"
    otel_endpoint: str = "http://localhost:4318/v1/traces"
    otel_sample_ratio: float = 1.0


settings = Settings()
