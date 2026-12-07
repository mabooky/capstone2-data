"""data/albums.jsonl과 data/tracks.jsonl을 합쳐, 재생할 수 있고 오디오 분석에 성공한 곡을 DB의 tracks_v5 테이블에 올립니다.

    python v5/upload_tracks.py [--albums 파일] [--tracks 파일] [--yes]

- 접속 주소는 저장소 루트 .env의 DATABASE_URL입니다. 비밀번호는 출력하지 않습니다.
- --yes를 지정하지 않으면 DB에 접속하지 않고, 올릴 내용을 미리 보여 주기만 합니다.
- --yes를 지정하면 tracks_v5 테이블이 없을 때 schema.sql로 만들고, 곡을 모두 올립니다. 이미 있는 곡은 새 값으로 고칩니다.
  테이블 생성과 적재는 하나의 트랜잭션이므로, 실패하면 아무것도 반영되지 않습니다.
- 이 스크립트가 데이터를 쓰는 테이블은 tracks_v5뿐입니다. albums_v5는 곡의 album_id가 가리키는 앨범이 있는지 읽기만 하며,
  다른 테이블의 데이터는 읽지도, 바꾸지도 않습니다. 앨범이 먼저 올라가 있어야 하므로 upload_albums.py를 먼저 실행해 주십시오.
- 곡 정보는 두 파일에서 나누어 가져옵니다.
  - albums.jsonl의 수록곡: 제목, 아티스트, 재생 시간, 재생 수, 앨범, 64픽셀 커버.
    수록곡의 아티스트는 id가 비어 있으므로 uri(spotify:artist:ID)에서 ID를 읽고, play_count가 없는 곡은 0으로 적습니다.
  - tracks.jsonl: 재생할 수 있는지(playable), preview_url, 오디오 특징 9개.
    tracks.jsonl의 곡 정보는 일부(embed 응답으로 대신 받은 곡)에서 앨범, 아티스트 ID, 재생 수가 빠져 있어 쓰지 않습니다.
- tracks.jsonl에서 playable이 true이고 오디오 특징이 있는 곡만 올립니다. tracks.jsonl에 없는 곡(곡 정보 조회에 실패한 곡)도 올리지 않습니다.
- 오디오 특징 중 valence와 energy는 서비스가 쓰는 감정 좌표 valence, arousal로 바꿉니다. 0~1 값을 2x - 1로 [-1, 1] 범위로 옮기고,
  부동소수점 잡음을 없애려고 소수 넷째 자리에서 반올림합니다. ReccoBeats 값은 소수 넷째 자리까지라 반올림으로 잃는 정보는 없습니다.
  나머지 7개는 ReccoBeats 응답 그대로 올립니다.
- 올리기 전에 모든 곡의 값을 검사하며, 테이블의 제약을 어기는 곡이 하나라도 있으면 아무것도 올리지 않고 알려 줍니다.
  --yes일 때는 곡의 album_id가 albums_v5에 모두 있는지도 올리기 전에 확인합니다.
- 테이블 정의는 schema.sql이 기준입니다. 테이블을 만들 때 schema.sql 전체를 실행하므로, 없는 곡, 앨범, 아티스트 테이블이 모두 빈 채로 만들어집니다.
"""

import argparse
import json
import math
import os
import re
from pathlib import Path
from urllib.parse import urlparse

import db

DATA_DIR = Path(__file__).resolve().parent / "data"
DEFAULT_ALBUMS = DATA_DIR / "albums.jsonl"
DEFAULT_TRACKS = DATA_DIR / "tracks.jsonl"
SPOTIFY_ID_PATTERN = re.compile(r"[0-9A-Za-z]{22}")
THUMB_WIDTH = 64
BATCH_SIZE = 5000

# 0~1 범위 그대로 올리는 오디오 특징입니다. loudness(dB)와 tempo(BPM)는 범위가 달라 따로 검사합니다.
UNIT_FEATURES = ["acousticness", "danceability", "instrumentalness", "liveness", "speechiness"]
COLUMNS = [
    "id", "title", "artist", "artist_ids", "duration_ms", "play_count", "album_id", "album_thumb_url", "preview_url",
    "valence", "arousal", *UNIT_FEATURES, "loudness", "tempo",
]
UPSERT = (
    f"INSERT INTO tracks_v5 ({', '.join(COLUMNS)}) VALUES ({', '.join(['%s'] * len(COLUMNS))}) "
    f"ON CONFLICT (id) DO UPDATE SET {', '.join(f'{c} = EXCLUDED.{c}' for c in COLUMNS[1:])}"
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="재생할 수 있고 오디오 분석에 성공한 곡을 DB의 tracks_v5 테이블에 올립니다.")
    parser.add_argument("--albums", type=Path, default=DEFAULT_ALBUMS, help="앨범 JSONL 파일")
    parser.add_argument("--tracks", type=Path, default=DEFAULT_TRACKS, help="곡 JSONL 파일 (fetch_tracks.py의 결과)")
    parser.add_argument("--yes", action="store_true", help="DB에 실제로 올립니다. 없으면 미리 보기만 합니다.")
    args = parser.parse_args()

    for path in (args.albums, args.tracks):
        if not path.is_file():
            parser.error(f"입력 파일이 없습니다: {path}")
    return args


def id_from_uri(item: dict) -> str:
    """id가 비어 있으면 uri(spotify:종류:ID)의 마지막 부분을 ID로 씁니다."""
    return item.get("id") or item["uri"].rsplit(":", 1)[-1]


def find_thumb_url(images: list[dict]) -> str | None:
    """앨범 커버 중 가로 THUMB_WIDTH 픽셀인 이미지의 URL을 돌려줍니다. 없으면 None입니다."""
    for image in images or []:
        if image.get("width") == THUMB_WIDTH:
            return image.get("url")
    return None


def to_coordinate(value: float) -> float:
    """0~1 값을 [-1, 1] 범위의 좌표로 바꿉니다."""
    return round(value * 2 - 1, 4)


def read_album_tracks(path: Path) -> dict[str, tuple[dict, dict]]:
    """앨범 JSONL에서 곡 ID별로 (수록곡, 앨범)을 모읍니다. 같은 곡이 여러 앨범에 있으면 처음 나온 것을 씁니다."""
    album_tracks: dict[str, tuple[dict, dict]] = {}
    unreadable = duplicates = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            album = json.loads(line)["album"]
            entries = [(id_from_uri(track), track) for track in album["tracks"]]
        except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
            unreadable += 1
            continue
        for track_id, track in entries:
            if track_id in album_tracks:
                duplicates += 1
                continue
            album_tracks[track_id] = (track, album)

    print(f"{path.name}: 수록곡 {len(album_tracks):,}곡 (읽을 수 없는 줄 {unreadable:,}개, 여러 앨범에 겹친 곡 {duplicates:,}곡)")
    if unreadable:
        raise SystemExit("읽을 수 없는 줄이 있어 중단합니다. 입력 파일을 확인해 주십시오.")
    return album_tracks


def to_row(track: dict, album: dict, record: dict) -> tuple:
    """수록곡과 tracks.jsonl의 기록 하나를 tracks_v5의 한 행으로 바꿉니다. COLUMNS와 같은 순서입니다."""
    artists = track["artists"]
    play_count = track.get("play_count")
    features = record["audio_features"]
    return (
        record["track_id"],
        track["name"],
        ", ".join(artist["name"] for artist in artists),
        [id_from_uri(artist) for artist in artists],
        track["duration_ms"],
        0 if play_count is None else play_count,
        album["id"],
        find_thumb_url(album.get("images")),
        record["track"].get("preview_url"),
        to_coordinate(features["valence"]),
        to_coordinate(features["energy"]),
        *(features[name] for name in UNIT_FEATURES),
        features["loudness"],
        features["tempo"],
    )


def is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def find_problem(row: tuple) -> str | None:
    """테이블의 제약을 어기는 값이 있으면 이유를 돌려줍니다."""
    values = dict(zip(COLUMNS, row))
    if not SPOTIFY_ID_PATTERN.fullmatch(values["id"]):
        return f"곡 ID 형식이 올바르지 않습니다: {values['id']!r}"
    if not values["title"].strip():
        return "곡 제목이 비어 있습니다."
    if not values["artist"].strip() or not values["artist_ids"]:
        return "곡 아티스트가 비어 있습니다."
    if not all(SPOTIFY_ID_PATTERN.fullmatch(artist_id) for artist_id in values["artist_ids"]):
        return f"아티스트 ID 형식이 올바르지 않습니다: {values['artist_ids']!r}"
    if not isinstance(values["duration_ms"], int) or values["duration_ms"] < 0:
        return f"곡 길이가 올바르지 않습니다: {values['duration_ms']!r}"
    if not isinstance(values["play_count"], int) or values["play_count"] < 0:
        return f"재생 수가 올바르지 않습니다: {values['play_count']!r}"
    if not SPOTIFY_ID_PATTERN.fullmatch(values["album_id"]):
        return f"앨범 ID 형식이 올바르지 않습니다: {values['album_id']!r}"
    if not values["preview_url"]:
        return "preview_url이 없습니다."
    for name in ("valence", "arousal"):
        if not is_number(values[name]) or not -1 <= values[name] <= 1:
            return f"{name}가 [-1, 1] 범위를 벗어났습니다: {values[name]!r}"
    for name in UNIT_FEATURES:
        if not is_number(values[name]) or not 0 <= values[name] <= 1:
            return f"{name}가 [0, 1] 범위를 벗어났습니다: {values[name]!r}"
    if not is_number(values["loudness"]):
        return f"loudness가 올바르지 않습니다: {values['loudness']!r}"
    if not is_number(values["tempo"]) or values["tempo"] < 0:
        return f"tempo가 올바르지 않습니다: {values['tempo']!r}"
    return None


def read_rows(tracks_path: Path, album_tracks: dict[str, tuple[dict, dict]]) -> list[tuple]:
    """tracks.jsonl에서 올릴 곡을 골라 행으로 바꿉니다. 같은 곡이 여러 번 나오면 마지막 줄을 씁니다."""
    rows: dict[str, tuple] = {}
    skipped = {"not_playable": 0, "no_features": 0, "not_in_albums": 0}
    total = unreadable = duplicates = 0
    problems: list[str] = []
    for number, line in enumerate(tracks_path.read_text(encoding="utf-8").splitlines(), start=1):
        try:
            record = json.loads(line)
            track_id = record["track_id"]
            playable = record["track"].get("playable")
            features = record.get("audio_features")
        except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
            unreadable += 1
            continue

        total += 1
        if playable is not True:
            skipped["not_playable"] += 1
            continue
        if not features:
            skipped["no_features"] += 1
            continue
        if track_id not in album_tracks:
            skipped["not_in_albums"] += 1
            continue
        try:
            row = to_row(*album_tracks[track_id], record)
        except (KeyError, TypeError, AttributeError) as error:
            problems.append(f"{number}번째 줄({track_id}): 값을 읽을 수 없습니다. ({error!r})")
            continue
        problem = find_problem(row)
        if problem:
            problems.append(f"{number}번째 줄({track_id}): {problem}")
            continue
        duplicates += track_id in rows
        rows[track_id] = row

    print(
        f"{tracks_path.name}: 전체 {total:,}곡 중 {len(rows):,}곡을 올립니다. (중복 곡 {duplicates:,}곡, 읽을 수 없는 줄 {unreadable:,}개)\n"
        f"  제외: 재생할 수 없음 {skipped['not_playable']:,}곡, 오디오 특징 없음 {skipped['no_features']:,}곡, "
        f"albums.jsonl에 없음 {skipped['not_in_albums']:,}곡"
    )
    if problems:
        print(f"올릴 수 없는 곡이 {len(problems):,}곡 있어 중단합니다. 앞의 10개:")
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


def find_missing_albums(cursor, rows: list[tuple]) -> list[str]:
    """곡의 album_id 중 albums_v5에 없는 앨범 ID를 돌려줍니다."""
    album_ids = sorted({row[COLUMNS.index("album_id")] for row in rows})
    cursor.execute("SELECT id FROM albums_v5 WHERE id = ANY(%s)", (album_ids,))
    existing = {found[0] for found in cursor.fetchall()}
    return [album_id for album_id in album_ids if album_id not in existing]


def main() -> None:
    args = parse_args()
    rows = read_rows(args.tracks, read_album_tracks(args.albums))
    column = {name: [row[i] for row in rows] for i, name in enumerate(COLUMNS)}
    print(f"앨범 {len(set(column['album_id'])):,}개에 속함, 64픽셀 커버 없는 곡 {column['album_thumb_url'].count(None):,}곡")
    for name in ("valence", "arousal", "loudness", "tempo"):
        print(f"  {name}: {min(column[name], default=None)} ~ {max(column[name], default=None)}")
    print(f"접속 대상: {describe_target()}")

    if not args.yes:
        print("\n미리 보기입니다. 앞의 3개 행:")
        for row in rows[:3]:
            print(f"  {dict(zip(COLUMNS, row))}")
        print("\nDB에는 접속하지 않았습니다. 실제로 올리려면 --yes를 붙여 다시 실행하십시오.")
        return

    with db.connect() as connection:
        with connection.cursor() as cursor:
            db.create_tables(cursor)
            missing = find_missing_albums(cursor, rows)
            if missing:
                raise SystemExit(
                    f"곡이 가리키는 앨범 {len(missing):,}개가 albums_v5에 없어 중단합니다. 앞의 5개: {', '.join(missing[:5])}\n"
                    "upload_albums.py로 앨범을 먼저 올려 주십시오."
                )

            cursor.execute("SELECT count(*) FROM tracks_v5")
            before = cursor.fetchone()[0]
            for start in range(0, len(rows), BATCH_SIZE):
                cursor.executemany(UPSERT, rows[start:start + BATCH_SIZE])
            cursor.execute("SELECT count(*) FROM tracks_v5")
            after = cursor.fetchone()[0]
    print(f"\n올렸습니다. tracks_v5: {before:,}행 -> {after:,}행 (새로 들어간 곡 {after - before:,}곡, 나머지 {len(rows) - (after - before):,}곡은 이미 있어 값을 고쳤습니다.)")


if __name__ == "__main__":
    main()
