"""앨범의 모든 수록곡을 조회하고, 미리듣기를 ReccoBeats로 분석해 오디오 특징과 함께 data/tracks.jsonl에 저장합니다.

    python v5/fetch_tracks.py [--min-interval 3] [--analysis-concurrency 3] [--locale ko] [--limit 개수] [--input 파일] [--output 파일]

- data/albums.jsonl의 수록곡을 중복 없이 모아 play_count가 큰 곡부터 처리합니다. 중간에 멈춰도 인기곡부터 채워집니다.
  수록곡의 id는 비어 있으므로 uri(spotify:track:ID)에서 읽습니다.
- 곡마다 다음 순서로 처리합니다.
  1. SpotifyScraper의 get_track으로 곡 상세(미리듣기 URL 포함)를 조회합니다.
  2. 미리듣기(30초 MP3)를 받습니다. 파일은 메모리에서만 다루고 저장하지 않습니다.
  3. ReccoBeats 분석 API(POST /v1/analysis/audio-features)에 올려 오디오 특징 9개를 받습니다.
- Spotify 쪽(1, 2단계)은 한 번에 한 곡씩만 요청하며, 곡을 시작하는 간격을 --min-interval초(기본값 3) 이상으로 둡니다.
  조회와 다운로드가 그보다 오래 걸리면 쉬지 않고 다음 곡으로 넘어갑니다.
- 분석(3단계)은 Spotify 쪽과 겹쳐서 동시에 --analysis-concurrency개(기본값 3)까지 진행합니다.
  분석이 모두 진행 중이고 대기열도 차면 Spotify 쪽이 다음 곡을 받지 않고 기다리므로, 받아 둔 음원이 쌓이지 않습니다.
- 곡마다 한 줄을 다음 형식으로 기록합니다.
  {"track_id": 요청한 ID, "track": {get_track 응답}, "audio_features": {분석 응답} 또는 null, "skip_reason": null, "no-preview", "unanalyzable" 중 하나}
  track은 응답을 그대로 담되, albums.jsonl에 이미 있는 커버 이미지 목록(images, album.images)은 파일 크기를 줄이려고 뺍니다.
  audio_features는 acousticness, danceability, energy, instrumentalness, liveness, loudness, speechiness, tempo, valence입니다.
- 다시 해도 결과가 같은 경우만 기록하고, 이미 기록된 곡은 다시 처리하지 않습니다.
  - 미리듣기가 없는 곡: skip_reason이 "no-preview"입니다.
  - 분석 API가 400으로 거부한 곡: skip_reason이 "unanalyzable"입니다.
  - 미리듣기 URL이 이미 분석한 곡과 같으면 같은 음원이므로, 받거나 분석하지 않고 그 결과를 재사용합니다.
  - 존재하지 않는 곡, 네트워크 오류, 서버 오류, 다운로드 실패는 기록하지 않으므로 다시 실행하면 재시도합니다.
- 요청이 제한되면(429) 서버가 알려 준 시간만큼, 알려 주지 않으면 60초 쉬었다가 다시 시도합니다.
  Spotify 쪽이나 분석 쪽에서 연속으로 20곡이 실패하면 차단이나 장애로 보고 중단합니다.
- Ctrl+C를 한 번 누르면 새 곡을 받지 않고, 이미 받은 곡의 분석까지 마친 뒤 멈춥니다. 한 번 더 누르면 즉시 종료합니다.
- 곡 이름의 표기 언어는 --locale(BCP-47 언어 태그, 기본값 ko)로 정합니다.
"""

import argparse
import asyncio
import collections
import json
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from spotify_scraper import AsyncSpotifyClient
from spotify_scraper.errors import NotFoundError, RateLimitedError
from tqdm import tqdm

DATA_DIR = Path(__file__).resolve().parent / "data"
DEFAULT_INPUT = DATA_DIR / "albums.jsonl"
DEFAULT_OUTPUT = DATA_DIR / "tracks.jsonl"
ANALYSIS_URL = "https://api.reccobeats.com/v1/analysis/audio-features"
FEATURE_KEYS = (
    "acousticness", "danceability", "energy", "instrumentalness", "liveness",
    "loudness", "speechiness", "tempo", "valence",
)
USER_AGENT = "capstone-data/1.0"
MAX_AUDIO_BYTES = 5 * 1024 * 1024  # 분석 API가 받는 최대 파일 크기입니다.
RATE_LIMIT_PAUSE_SEC = 60  # 서버가 대기 시간을 알려 주지 않을 때 쉬는 시간
MAX_RATE_LIMIT_RETRIES = 3
MAX_CONSECUTIVE_FAILURES = 20  # 연속으로 이만큼 실패하면 차단이나 장애로 보고 중단합니다.
REFRESH_SEC = 0.5  # 진행 상황을 다시 그리는 간격


class RateLimited(Exception):
    """요청이 제한되었음을 나타냅니다. wait는 쉬어야 하는 시간(초)입니다."""

    def __init__(self, wait: float):
        super().__init__(f"요청 제한 ({wait:g}초)")
        self.wait = wait


class Unanalyzable(Exception):
    """분석 API가 음원을 분석할 수 없다고 거부했음을 나타냅니다. 다시 요청해도 결과가 같습니다."""


@dataclass
class TrackInfo:
    """albums.jsonl에서 읽은 곡 정보입니다. 진행 상황을 표시하고 처리 순서를 정하는 데 씁니다."""

    id: str
    label: str  # "아티스트 - 제목"
    play_count: int
    rank: int = 0  # play_count 순서(1부터)


@dataclass
class Job:
    """미리듣기를 받아 분석을 기다리는 곡입니다."""

    info: TrackInfo
    track: dict
    preview_url: str
    audio: bytes


@dataclass
class Status:
    """진행 상황 표시에 쓰는 현재 상태입니다."""

    spotify_track: TrackInfo | None = None
    spotify_stage: str = "준비 중"
    spotify_stage_since: float = field(default_factory=time.monotonic)
    analyzing: dict[str, tuple[TrackInfo, float]] = field(default_factory=dict)  # 곡 ID → (곡, 시작 시각)
    analysis_seconds: collections.deque = field(default_factory=lambda: collections.deque(maxlen=20))
    last_done: str = "-"
    counts: collections.Counter = field(default_factory=collections.Counter)
    spotify_consecutive_failures: int = 0
    analysis_consecutive_failures: int = 0

    def set_stage(self, stage: str, track: TrackInfo | None = None) -> None:
        if track is not None:
            self.spotify_track = track
        self.spotify_stage = stage
        self.spotify_stage_since = time.monotonic()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="앨범의 모든 수록곡을 조회하고 미리듣기의 오디오 특징을 분석해 저장합니다.")
    parser.add_argument("--min-interval", type=float, default=3.0, help="Spotify 쪽에서 곡을 시작하는 최소 간격(초). 기본값은 3")
    parser.add_argument("--analysis-concurrency", type=int, default=3, help="동시에 진행할 분석 수. 기본값은 3")
    parser.add_argument("--locale", default="ko", help="이름의 표기 언어(BCP-47). 기본값은 ko")
    parser.add_argument("--limit", type=int, help="이번 실행에서 처리할 최대 곡 수")
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT, help="앨범 JSONL 파일")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="결과 JSONL 파일")
    args = parser.parse_args()

    if args.min_interval < 0:
        parser.error("--min-interval은 0 이상이어야 합니다.")
    if args.analysis_concurrency < 1:
        parser.error("--analysis-concurrency는 1 이상이어야 합니다.")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit은 1 이상이어야 합니다.")
    if not args.input.is_file():
        parser.error(f"입력 파일이 없습니다: {args.input}")
    return args


def uri_id(ref: dict, kind: str) -> str | None:
    """참조의 ID를 돌려줍니다. id가 비어 있으면 uri(spotify:종류:ID)의 마지막 부분을 씁니다. 둘 다 없으면 None입니다."""
    if ref.get("id"):
        return ref["id"]
    uri = ref.get("uri") or ""
    return uri.rsplit(":", 1)[-1] if uri.startswith(f"spotify:{kind}:") else None


def read_tracks(path: Path) -> list[TrackInfo]:
    """앨범 JSONL에서 수록곡을 중복 없이 읽어 play_count가 큰 순서로 돌려줍니다. 같으면 처음 나온 순서입니다. 읽을 수 없는 줄은 무시합니다."""
    tracks: dict[str, TrackInfo] = {}
    references = no_id = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            album_tracks = json.loads(line)["album"]["tracks"]
        except (json.JSONDecodeError, KeyError, TypeError):
            continue
        for track in album_tracks:
            references += 1
            found = uri_id(track, "track")
            if found is None:
                no_id += 1
                continue
            if found in tracks:
                continue
            artists = ", ".join(artist.get("name") or "?" for artist in track.get("artists") or [])
            tracks[found] = TrackInfo(found, f"{artists} - {track.get('name') or '?'}", int(track.get("play_count") or 0))
    ordered = sorted(tracks.values(), key=lambda info: -info.play_count)  # 정렬은 안정적이므로 같으면 처음 나온 순서입니다.
    for rank, info in enumerate(ordered, 1):
        info.rank = rank
    print(f"{path.name}: 수록곡 참조 {references:,}개, 고유 곡 {len(ordered):,}곡, ID가 없어 건너뛴 참조 {no_id:,}개")
    return ordered


def read_done(path: Path) -> tuple[set[str], dict[str, dict]]:
    """이미 기록된 곡 ID와, 분석한 미리듣기 URL별 오디오 특징을 읽습니다. 중단되어 일부만 기록된 줄은 무시합니다."""
    done: set[str] = set()
    features_by_url: dict[str, dict] = {}
    if not path.is_file():
        return done, features_by_url
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
            done.add(record["track_id"])
            if record.get("audio_features") and record["track"].get("preview_url"):
                features_by_url[record["track"]["preview_url"]] = record["audio_features"]
        except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
            continue
    return done, features_by_url


def terminate_last_line(path: Path) -> None:
    """파일이 개행으로 끝나지 않으면 개행을 넣습니다. 강제 종료로 끊긴 줄에 새 기록이 이어 붙는 것을 막습니다."""
    if not path.is_file() or path.stat().st_size == 0:
        return
    with path.open("rb") as file:
        file.seek(-1, 2)
        if file.read(1) == b"\n":
            return
    with path.open("a", encoding="utf-8") as file:
        file.write("\n")


def trim_track(track) -> dict:
    """get_track 응답에서 albums.jsonl에 이미 있는 커버 이미지 목록을 뺍니다."""
    data = track.to_dict()
    data.pop("images", None)
    if isinstance(data.get("album"), dict):
        data["album"] = {key: value for key, value in data["album"].items() if key != "images"}
    return data


def retry_after(response: httpx.Response) -> float:
    """429 응답의 Retry-After(초)를 읽습니다. 없거나 읽을 수 없으면 기본 대기 시간입니다."""
    try:
        return max(1.0, float(response.headers.get("Retry-After", "")))
    except ValueError:
        return RATE_LIMIT_PAUSE_SEC


async def download_preview(http: httpx.AsyncClient, url: str) -> bytes:
    """미리듣기를 받습니다. 제한되면 RateLimited를, 그 밖의 실패는 예외를 던집니다."""
    response = await http.get(url)
    if response.status_code == 429:
        raise RateLimited(retry_after(response))
    response.raise_for_status()
    if not response.content:
        raise ValueError("미리듣기 파일이 비어 있습니다.")
    if len(response.content) > MAX_AUDIO_BYTES:
        raise ValueError(f"미리듣기 파일이 너무 큽니다. ({len(response.content):,}바이트)")
    return response.content


async def analyze(http: httpx.AsyncClient, audio: bytes) -> dict:
    """음원을 분석 API에 올려 오디오 특징을 받습니다. 거부되면 Unanalyzable을, 제한되면 RateLimited를 던집니다."""
    response = await http.post(ANALYSIS_URL, files={"audioFile": ("preview.mp3", audio, "audio/mpeg")})
    if response.status_code == 429:
        raise RateLimited(retry_after(response))
    if response.status_code == 400:
        raise Unanalyzable(response.text[:200])
    response.raise_for_status()
    data = response.json()
    if not all(isinstance(data.get(key), (int, float)) for key in FEATURE_KEYS):
        raise ValueError(f"분석 응답에 값이 빠져 있습니다: {response.text[:200]}")
    return {key: data[key] for key in FEATURE_KEYS}


async def run(args: argparse.Namespace, pending: list[TrackInfo], already: int, features_by_url: dict[str, dict]) -> None:
    args.output.parent.mkdir(parents=True, exist_ok=True)
    terminate_last_line(args.output)
    status = Status()
    stop = asyncio.Event()  # 새 곡을 받지 않도록 하는 신호입니다.
    jobs: asyncio.Queue[Job | None] = asyncio.Queue(maxsize=args.analysis_concurrency)
    # 분석 중인 미리듣기 URL입니다. 같은 URL의 곡이 뒤따르면 분석을 다시 하지 않고 결과를 기다립니다.
    in_flight: dict[str, asyncio.Future] = {}
    waiters: set[asyncio.Task] = set()
    loop = asyncio.get_running_loop()

    bar = tqdm(total=already + len(pending), initial=already, unit="곡", dynamic_ncols=True, position=0, smoothing=0.05)
    lines = [tqdm(bar_format="{desc}", position=i, dynamic_ncols=True) for i in range(1, 5)]

    def on_interrupt() -> None:
        stop.set()
        loop.remove_signal_handler(signal.SIGINT)
        tqdm.write("중단합니다. 새 곡은 받지 않고, 받아 둔 곡의 분석을 마치는 중입니다. (한 번 더 누르면 즉시 종료합니다.)")

    loop.add_signal_handler(signal.SIGINT, on_interrupt)

    def render() -> None:
        now = time.monotonic()
        c = status.counts
        lines[0].set_description_str(
            f"  결과   성공 {c['ok']:,} · 재사용 {c['reused']:,} · 미리듣기 없음 {c['no_preview']:,} · "
            f"분석 불가 {c['unanalyzable']:,} · 곡 없음 {c['not_found']:,} · 실패 {c['failed']:,}"
        )
        track = status.spotify_track
        current = f"({track.rank:,}위) {track.label} [{track.id}]" if track else "-"
        lines[1].set_description_str(
            f"  조회   {current} · {status.spotify_stage} {now - status.spotify_stage_since:.1f}초"
        )
        recent = status.analysis_seconds
        average = f"{sum(recent) / len(recent):.1f}초" if recent else "-"
        running = ", ".join(
            f"{info.label[:24]} {now - started:.1f}초" for info, started in list(status.analyzing.values())
        ) or "-"
        lines[2].set_description_str(
            f"  분석   {len(status.analyzing)}/{args.analysis_concurrency} 진행 중 · 대기 {jobs.qsize()} · "
            f"최근 평균 {average} · {running}"
        )
        lines[3].set_description_str(f"  완료   {status.last_done}")
        bar.set_postfix_str(f"남은 곡 {bar.total - bar.n:,}")
        bar.refresh()

    async def ticker() -> None:
        while True:
            render()
            await asyncio.sleep(REFRESH_SEC)

    def write_record(info: TrackInfo, track: dict, features: dict | None, skip_reason: str | None, counter: str) -> None:
        record = {"track_id": info.id, "track": track, "audio_features": features, "skip_reason": skip_reason}
        output.write(json.dumps(record, ensure_ascii=False) + "\n")
        output.flush()
        status.counts[counter] += 1
        status.last_done = f"({info.rank:,}위) {info.label} [{counter}]"
        bar.update(1)

    def fail(info: TrackInfo, side: str, message: str) -> None:
        """한 곡의 실패를 셉니다. 같은 쪽에서 연속으로 실패하면 중단합니다."""
        status.counts["failed"] += 1
        bar.update(1)
        tqdm.write(f"실패({side}): ({info.rank:,}위) {info.label} [{info.id}] - {message[:160]}")
        key = "spotify_consecutive_failures" if side == "Spotify" else "analysis_consecutive_failures"
        setattr(status, key, getattr(status, key) + 1)
        if getattr(status, key) >= MAX_CONSECUTIVE_FAILURES and not stop.is_set():
            tqdm.write(f"{side} 쪽에서 연속 {MAX_CONSECUTIVE_FAILURES}곡이 실패해 중단합니다. 차단되었거나 장애일 수 있습니다.")
            stop.set()

    async def wait_for_shared(info: TrackInfo, track: dict, future: asyncio.Future) -> None:
        """같은 미리듣기 URL을 분석 중인 곡의 결과를 기다려 재사용합니다."""
        try:
            outcome = await future
        except Exception as error:
            fail(info, "분석", f"같은 미리듣기의 분석이 실패했습니다: {error}")
            return
        if outcome is None:
            write_record(info, track, None, "unanalyzable", "unanalyzable")
        else:
            write_record(info, track, outcome, None, "reused")

    async def spotify_side(client: AsyncSpotifyClient, http: httpx.AsyncClient) -> None:
        next_start = 0.0
        for info in pending:
            if stop.is_set():
                break
            delay = next_start - time.monotonic()
            if delay > 0:
                status.set_stage("다음 요청까지 대기 중", info)
                await asyncio.sleep(delay)
                if stop.is_set():
                    break
            next_start = time.monotonic() + args.min_interval

            # 1. 곡 상세
            status.set_stage("곡 상세 조회 중", info)
            track = None
            for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
                try:
                    track = trim_track(await client.get_track(info.id, locale=args.locale))
                    break
                except NotFoundError:
                    status.counts["not_found"] += 1
                    status.spotify_consecutive_failures = 0  # 곡이 없는 것은 차단이나 장애의 신호가 아닙니다.
                    bar.update(1)
                    tqdm.write(f"곡 없음: ({info.rank:,}위) {info.label} [{info.id}]")
                    break
                except RateLimitedError as error:
                    if attempt == MAX_RATE_LIMIT_RETRIES:
                        fail(info, "Spotify", "요청 제한이 계속됩니다.")
                        break
                    wait = getattr(error, "retry_after", None) or RATE_LIMIT_PAUSE_SEC
                    status.set_stage(f"곡 상세 요청 제한으로 {wait:g}초 쉬는 중")
                    tqdm.write(f"Spotify 요청 제한을 받아 {wait:g}초 쉽니다. ({info.id})")
                    await asyncio.sleep(wait)
                except Exception as error:  # 어떤 실패도 한 곡의 실패로만 다루고 다음으로 넘어갑니다.
                    fail(info, "Spotify", f"곡 상세: {type(error).__name__}: {error}")
                    break
            if track is None:
                continue

            preview_url = track.get("preview_url")
            if not preview_url:
                write_record(info, track, None, "no-preview", "no_preview")
                status.spotify_consecutive_failures = 0
                continue
            if preview_url in features_by_url:
                write_record(info, track, features_by_url[preview_url], None, "reused")
                status.spotify_consecutive_failures = 0
                continue
            if preview_url in in_flight:
                task = asyncio.create_task(wait_for_shared(info, track, in_flight[preview_url]))
                waiters.add(task)
                task.add_done_callback(waiters.discard)
                status.spotify_consecutive_failures = 0
                continue

            # 2. 미리듣기 다운로드
            status.set_stage("미리듣기 다운로드 중")
            audio = None
            for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
                try:
                    audio = await download_preview(http, preview_url)
                    break
                except RateLimited as error:
                    if attempt == MAX_RATE_LIMIT_RETRIES:
                        fail(info, "Spotify", "미리듣기 요청 제한이 계속됩니다.")
                        break
                    status.set_stage(f"미리듣기 요청 제한으로 {error.wait:g}초 쉬는 중")
                    tqdm.write(f"미리듣기 요청 제한을 받아 {error.wait:g}초 쉽니다. ({info.id})")
                    await asyncio.sleep(error.wait)
                except Exception as error:
                    fail(info, "Spotify", f"미리듣기 다운로드: {type(error).__name__}: {error}")
                    break
            if audio is None:
                continue
            status.spotify_consecutive_failures = 0

            # 3. 분석 대기열에 넣기. 대기열이 차 있으면 자리가 날 때까지 기다립니다.
            in_flight[preview_url] = loop.create_future()
            status.set_stage("분석 대기열에 자리가 나기를 기다리는 중" if jobs.full() else "분석 대기열에 넣는 중")
            await jobs.put(Job(info, track, preview_url, audio))
        status.set_stage("새 곡을 받지 않습니다" if stop.is_set() else "모든 곡을 받았습니다", None)
        status.spotify_track = None

    async def analysis_worker(http: httpx.AsyncClient) -> None:
        while True:
            job = await jobs.get()
            if job is None:
                return
            info = job.info
            future = in_flight[job.preview_url]
            started = time.monotonic()
            status.analyzing[info.id] = (info, started)
            try:
                for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
                    try:
                        features = await analyze(http, job.audio)
                    except RateLimited as error:
                        if attempt == MAX_RATE_LIMIT_RETRIES:
                            raise
                        tqdm.write(f"분석 요청 제한을 받아 {error.wait:g}초 쉽니다. ({info.id})")
                        await asyncio.sleep(error.wait)
                    else:
                        break
            except Unanalyzable as error:
                tqdm.write(f"분석 불가: ({info.rank:,}위) {info.label} [{info.id}] - {error}")
                write_record(info, job.track, None, "unanalyzable", "unanalyzable")
                status.analysis_consecutive_failures = 0
                future.set_result(None)
            except Exception as error:
                fail(info, "분석", f"{type(error).__name__}: {error}")
                future.set_exception(error)
                future.exception()  # 기다리는 곡이 없어도 경고가 나지 않게 예외를 확인해 둡니다.
            else:
                status.analysis_seconds.append(time.monotonic() - started)
                features_by_url[job.preview_url] = features
                write_record(info, job.track, features, None, "ok")
                status.analysis_consecutive_failures = 0
                future.set_result(features)
            finally:
                del in_flight[job.preview_url]
                del status.analyzing[info.id]

    ticker_task = asyncio.create_task(ticker())
    try:
        with args.output.open("a", encoding="utf-8") as output:
            async with (
                AsyncSpotifyClient() as client,
                httpx.AsyncClient(timeout=60, headers={"User-Agent": USER_AGENT}, follow_redirects=True) as spotify_http,
                httpx.AsyncClient(timeout=120, headers={"User-Agent": USER_AGENT}) as analysis_http,
            ):
                workers = [asyncio.create_task(analysis_worker(analysis_http)) for _ in range(args.analysis_concurrency)]
                await spotify_side(client, spotify_http)
                for _ in workers:
                    await jobs.put(None)
                await asyncio.gather(*workers)
                if waiters:
                    await asyncio.gather(*waiters)
    finally:
        ticker_task.cancel()
        render()
        for line in reversed(lines):
            line.close()
        bar.close()

    c = status.counts
    state = "중단되었습니다" if stop.is_set() else "끝났습니다"
    print(
        f"\n{state}. 성공 {c['ok']:,}곡, 재사용 {c['reused']:,}곡, 미리듣기 없음 {c['no_preview']:,}곡, "
        f"분석 불가 {c['unanalyzable']:,}곡, 곡 없음 {c['not_found']:,}곡, 실패 {c['failed']:,}곡"
    )
    print("(곡 없음과 실패는 기록하지 않으므로 다시 실행하면 재시도합니다.)")
    print(f"결과 파일: {args.output}")


def main() -> None:
    args = parse_args()
    all_tracks = read_tracks(args.input)
    done, features_by_url = read_done(args.output)
    pending = [info for info in all_tracks if info.id not in done]
    already = len(all_tracks) - len(pending)
    print(f"이미 기록된 곡 {already:,}곡을 제외하고 {len(pending):,}곡을 처리합니다. (재사용할 수 있는 분석 결과 {len(features_by_url):,}개)")
    if args.limit is not None:
        pending = pending[: args.limit]
        print(f"--limit에 따라 {len(pending):,}곡만 처리합니다.")
    if not pending:
        print("처리할 곡이 없습니다.")
        return
    try:
        asyncio.run(run(args, pending, already, features_by_url))
    except KeyboardInterrupt:
        raise SystemExit("즉시 종료했습니다. 기록된 곡은 다시 처리하지 않습니다.")


if __name__ == "__main__":
    main()
