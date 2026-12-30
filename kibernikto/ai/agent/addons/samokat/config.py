from pydantic_settings import BaseSettings, SettingsConfigDict


class SamokatSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='AGENT_SAMOKAT_')
    ENABLED: bool = False
    MODEL_NAME: str | None = None


SAMOKAT_SETTINGS = SamokatSettings()
