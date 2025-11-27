from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    QUIZ_SECRET: str
    HOST_EMAIL: str

    class Config:
        env_file = ".env"

settings = Settings()
