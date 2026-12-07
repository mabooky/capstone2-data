"""v5 스크립트가 곡 DB(PostgreSQL)에 접속할 때 쓰는 공통 모듈입니다. 접속 주소는 저장소 루트의 .env에서 읽습니다.

테이블 정의는 v5/schema.sql 한 곳에만 있으며, v5의 업로드 스크립트는 이 모듈로 연결을 만들고 create_tables로 테이블을 만듭니다.
"""

import os
from pathlib import Path
from urllib.parse import urlparse

import psycopg

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"  # 저장소 루트의 .env
SCHEMA_FILE = Path(__file__).resolve().parent / "schema.sql"


def load_env_file(path: Path = ENV_FILE) -> None:
    """`.env`의 KEY=VALUE 줄을 환경변수로 읽습니다. 이미 설정된 환경변수는 덮어쓰지 않습니다."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def _connection_options() -> tuple[str, str]:
    """접속 주소와 sslmode를 정합니다. 로컬 DB가 아니면 SSL로 접속하며, DATABASE_SSL=false로 끌 수 있습니다."""
    load_env_file()
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("DATABASE_URL 환경변수가 필요합니다. .env를 확인해 주십시오.")
    is_local = urlparse(url).hostname in ("localhost", "127.0.0.1", "::1")
    sslmode = "disable" if is_local or os.environ.get("DATABASE_SSL") == "false" else "require"
    return url, sslmode


def connect() -> psycopg.Connection:
    """DATABASE_URL로 접속합니다."""
    url, sslmode = _connection_options()
    return psycopg.connect(url, sslmode=sslmode, connect_timeout=30)


async def connect_async() -> psycopg.AsyncConnection:
    """DATABASE_URL로 비동기 접속합니다. 문장마다 바로 커밋하는 연결입니다."""
    url, sslmode = _connection_options()
    return await psycopg.AsyncConnection.connect(url, sslmode=sslmode, connect_timeout=30, autocommit=True)


def create_tables(cursor: psycopg.Cursor) -> None:
    """schema.sql을 실행해 없는 테이블을 만듭니다. 모든 문장이 IF NOT EXISTS이므로 이미 있는 테이블은 그대로 둡니다."""
    cursor.execute(SCHEMA_FILE.read_text(encoding="utf-8"))
