import os

from sqlalchemy import create_engine
from app.compose_database import database_url
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


# Database configuration
class Settings(BaseSettings):

    DATABASE_URL: str = Field(repr=False)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )


role = os.getenv("CAS_DB_ROLE")
settings = Settings(DATABASE_URL=database_url(role).render_as_string(hide_password=False)) if role else Settings()


# Create SQLAlchemy engine
engine = create_engine(
    settings.DATABASE_URL,
    pool_pre_ping=True,
    hide_parameters=True,
)


# Base class for database models
class Base(DeclarativeBase):
    pass


# Database session factory
SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    autocommit=False,
    expire_on_commit=False
)


# Database session dependency
def get_db():

    db = SessionLocal()

    try:
        yield db

    finally:
        db.close()


