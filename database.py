from sqlalchemy import create_engine, inspect, text
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker

DATABASE_URL = "sqlite:///./posts.db"

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False}
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def create_tables():
    Base.metadata.create_all(bind=engine)

    # Ensure legacy databases pick up new nullable columns without manual migrations.
    with engine.connect() as connection:
        inspector = inspect(connection)
        columns = {column['name'] for column in inspector.get_columns('create_post')}
        if 'category' not in columns:
            connection.execute(text("ALTER TABLE create_post ADD COLUMN category VARCHAR(100)"))
