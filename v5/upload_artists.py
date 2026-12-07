"""data/artists.jsonl의 아티스트를 DB의 artists_v5 테이블에 올립니다.

    python v5/upload_artists.py [--input 파일] [--yes]

- 접속 주소는 저장소 루트 .env의 DATABASE_URL입니다. 비밀번호는 출력하지 않습니다.
- --yes를 지정하지 않으면 DB에 접속하지 않고, 올릴 내용을 미리 보여 주기만 합니다.
- --yes를 지정하면 artists_v5 테이블이 없을 때 schema.sql로 만들고, 아티스트를 모두 올립니다. 이미 있는 아티스트는 새 값으로 고칩니다.
  테이블 생성과 적재는 하나의 트랜잭션이므로, 실패하면 아무것도 반영되지 않습니다.
- 이 스크립트가 데이터를 쓰는 테이블은 artists_v5뿐입니다. 다른 테이블의 데이터는 읽지도, 바꾸지도 않습니다.
- 아티스트 한 명에서 artists_v5의 한 행을 만듭니다. 프로필 사진은 가로 640, 320, 160픽셀 이미지의 URL을 각각 담으며 없으면 NULL입니다.
  artists.jsonl의 인기곡(top_tracks)은 올리지 않습니다.
- 올리기 전에 모든 아티스트의 값을 검사하며, 테이블의 제약을 어기는 아티스트가 하나라도 있으면 아무것도 올리지 않고 알려 줍니다.
- 테이블 정의는 schema.sql이 기준입니다. 테이블을 만들 때 schema.sql 전체를 실행하므로, 없는 곡, 앨범, 아티스트 테이블이 모두 빈 채로 만들어집니다.
"""

import argparse
import json
import os
import re
from pathlib import Path
from urllib.parse import urlparse

import db

DEFAULT_INPUT = Path(__file__).resolve().parent / "data" / "artists.jsonl"
SPOTIFY_ID_PATTERN = re.compile(r"[0-9A-Za-z]{22}")
IMAGE_COLUMNS = ["image_url_640", "image_url_320", "image_url_160"]

COLUMNS = ["id", "name", *IMAGE_COLUMNS, "monthly_listeners"]
UPSERT = (
    f"INSERT INTO artists_v5 ({', '.join(COLUMNS)}) VALUES ({', '.join(['%s'] * len(COLUMNS))}) "
    f"ON CONFLICT (id) DO UPDATE SET {', '.join(f'{c} = EXCLUDED.{c}' for c in COLUMNS[1:])}"
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="아티스트를 DB의 artists_v5 테이블에 올립니다.")
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT, help="아티스트 JSONL 파일")
    parser.add_argument("--yes", action="store_true", help="DB에 실제로 올립니다. 없으면 미리 보기만 합니다.")
    args = parser.parse_args()

    if not args.input.is_file():
        parser.error(f"입력 파일이 없습니다: {args.input}")
    return args


def to_row(artist: dict) -> tuple:
    """아티스트 응답 하나를 artists_v5의 한 행으로 바꿉니다. COLUMNS와 같은 순서입니다."""
    return (
        artist["id"],
        artist["name"],
        *(artist.get(column) for column in IMAGE_COLUMNS),
        artist.get("monthly_listeners"),
    )


def find_problem(row: tuple) -> str | None:
    """테이블의 제약을 어기는 값이 있으면 이유를 돌려줍니다."""
    row_id, name = row[:2]
    monthly_listeners = row[-1]
    if not SPOTIFY_ID_PATTERN.fullmatch(row_id):
        return f"아티스트 ID 형식이 올바르지 않습니다: {row_id!r}"
    if not name.strip():
        return "아티스트 이름이 비어 있습니다."
    if monthly_listeners is not None and (not isinstance(monthly_listeners, int) or monthly_listeners < 0):
        return f"월간 청취자 수가 올바르지 않습니다: {monthly_listeners!r}"
    return None


def read_rows(path: Path) -> list[tuple]:
    """아티스트 JSONL을 읽어 행으로 바꿉니다. 같은 아티스트가 여러 번 나오면 마지막 줄을 씁니다."""
    rows: dict[str, tuple] = {}
    unreadable = duplicates = 0
    problems: list[str] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        try:
            row = to_row(json.loads(line)["artist"])
        except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
            unreadable += 1
            continue
        problem = find_problem(row)
        if problem:
            problems.append(f"{number}번째 줄({row[0]}): {problem}")
            continue
        duplicates += row[0] in rows
        rows[row[0]] = row

    print(f"{path.name}: 아티스트 {len(rows):,}명 (읽을 수 없는 줄 {unreadable:,}개, 중복 아티스트 {duplicates:,}명)")
    if problems:
        print(f"올릴 수 없는 아티스트가 {len(problems):,}명 있어 중단합니다. 앞의 10개:")
        for problem in problems[:10]:
            print(f"  {problem}")
        raise SystemExit(1)
    if unreadable:
        raise SystemExit("읽을 수 없는 줄이 있어 중단합니다. 입력 파일을 확인해 주십시오.")
    return list(rows.values())


def describe_target() -> str:
    """접속 대상을 비밀번호 없이 설명합니다."""
    db.load_env_file()
    url = os.environ.get("DATABASE_URL")
    if not url:
        return "DATABASE_URL이 설정되어 있지 않습니다."
    parsed = urlparse(url)
    return f"호스트 {parsed.hostname}, 포트 {parsed.port or '기본'}, DB {parsed.path.lstrip('/')}"


def main() -> None:
    args = parse_args()
    rows = read_rows(args.input)
    column = {name: [row[i] for row in rows] for i, name in enumerate(COLUMNS)}
    print(", ".join(f"{name} 없는 아티스트 {column[name].count(None):,}명" for name in [*IMAGE_COLUMNS, "monthly_listeners"]))
    print(f"접속 대상: {describe_target()}")

    if not args.yes:
        print("\n미리 보기입니다. 앞의 3개 행:")
        for row in rows[:3]:
            print(f"  {row}")
        print("\nDB에는 접속하지 않았습니다. 실제로 올리려면 --yes를 붙여 다시 실행하십시오.")
        return

    with db.connect() as connection:
        with connection.cursor() as cursor:
            db.create_tables(cursor)
            cursor.execute("SELECT count(*) FROM artists_v5")
            before = cursor.fetchone()[0]
            cursor.executemany(UPSERT, rows)
            cursor.execute("SELECT count(*) FROM artists_v5")
            after = cursor.fetchone()[0]
    print(f"\n올렸습니다. artists_v5: {before:,}행 -> {after:,}행 (새로 들어간 아티스트 {after - before:,}명, 나머지 {len(rows) - (after - before):,}명은 이미 있어 값을 고쳤습니다.)")


if __name__ == "__main__":
    main()
