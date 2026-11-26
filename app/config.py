from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', extra='ignore')

    mongodb_uri: str = 'mongodb://localhost:27017'
    mongodb_database: str = 'dairy_farm_db'
    jwt_secret: str = 'development-only-change-before-deploy'
    frontend_url: str = 'http://localhost:5173'
    environment: str = 'development'
    cookie_samesite: str = 'lax'
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    email_from: str | None = None

    @property
    def frontend_origins(self) -> list[str]:
        return [origin.strip() for origin in self.frontend_url.split(",") if origin.strip()]

    @model_validator(mode='after')
    def validate_production_secrets(self):
        if self.environment == 'production' and self.jwt_secret == 'development-only-change-before-deploy':
            raise ValueError('JWT_SECRET must be set to a unique secret in production')
        if self.cookie_samesite.lower() not in {'lax', 'strict', 'none'}:
            raise ValueError('COOKIE_SAMESITE must be lax, strict, or none')
        if self.environment == 'production' and self.cookie_samesite.lower() == 'none':
            # Cross-site cookies require Secure; set Secure through the cookie helper.
            pass
        return self


settings = Settings()
