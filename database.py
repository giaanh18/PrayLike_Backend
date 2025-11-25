import uuid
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
    with engine.begin() as connection:
        inspector = inspect(connection)
        post_columns = {column['name']
                        for column in inspector.get_columns('create_post')}
        if 'category' not in post_columns:
            connection.execute(
                text("ALTER TABLE create_post ADD COLUMN category VARCHAR(100)"))
        if 'title' not in post_columns:
            connection.execute(
                text("ALTER TABLE create_post ADD COLUMN title VARCHAR(255)"))
        if 'privacy' not in post_columns:
            connection.execute(
                text("ALTER TABLE create_post ADD COLUMN privacy VARCHAR(20) NOT NULL DEFAULT 'public'"))
        table_names = inspector.get_table_names()
        if 'user_profile' in table_names:
            profile_columns = {column['name']
                               for column in inspector.get_columns('user_profile')}
            if 'tribe' not in profile_columns:
                connection.execute(
                    text("ALTER TABLE user_profile ADD COLUMN tribe INTEGER"))
            indexes = inspector.get_indexes('user_profile')
            has_unique_user_id = any(
                index.get('unique') and index.get(
                    'column_names') == ['user_id']
                for index in indexes
            )
            if not has_unique_user_id:
                connection.execute(
                    text("CREATE UNIQUE INDEX IF NOT EXISTS uq_user_profile_user_id ON user_profile (user_id)"))
        if 'create_post' in table_names:
            missing_comment_docids = connection.execute(
                text("SELECT sn FROM create_post WHERE event = 'comment' AND (docid IS NULL OR docid = '')")
            ).fetchall()
            for row in missing_comment_docids:
                connection.execute(
                    text("UPDATE create_post SET docid = :docid WHERE sn = :sn"),
                    {"docid": str(uuid.uuid4()), "sn": row[0]}
                )
