-- 아티스트. 곡과 앨범의 artist_ids가 가리키는 아티스트이며, 블랙리스트 화면에서 이름과 사진을 보여 줄 때 씁니다.
CREATE TABLE IF NOT EXISTS artists_v5 (
    id text PRIMARY KEY CHECK (id ~ '^[0-9A-Za-z]{22}$'),
    name text NOT NULL CHECK (btrim(name) <> ''),
    -- 프로필 사진입니다. 사진이 없는 아티스트는 640픽셀만 있고, 그 이미지는 앨범 커버일 수 있습니다.
    image_url_640 text,
    image_url_320 text,
    image_url_160 text,
    monthly_listeners bigint CHECK (monthly_listeners >= 0) -- Spotify 월간 청취자 수. 값이 없으면 NULL
);

-- 앨범. 곡이 속한 앨범이며, 큰 커버 이미지는 여기서 돌려줍니다.
CREATE TABLE IF NOT EXISTS albums_v5 (
    id text PRIMARY KEY CHECK (id ~ '^[0-9A-Za-z]{22}$'),
    name text NOT NULL CHECK (btrim(name) <> ''),
    type text NOT NULL CHECK (type IN ('album', 'single', 'ep', 'compilation')),
    artist text NOT NULL CHECK (btrim(artist) <> ''), -- 앨범 아티스트 이름을 ', '로 이은 표시용 문자열
    artist_ids text[] NOT NULL CHECK (cardinality(artist_ids) > 0), -- artist와 같은 순서
    release_date date NOT NULL,
    cover_url_640 text NOT NULL,
    cover_url_300 text NOT NULL,
    cover_url_64 text NOT NULL
);

-- 곡. 서비스에서 추천하고 재생하는 단위이며, 재생할 수 있고 오디오 분석에 성공한 곡만 담습니다.
-- 오디오 특징 9개는 Spotify 미리듣기를 ReccoBeats로 분석한 값입니다.
-- valence, arousal은 서비스가 쓰는 감정 좌표로, ReccoBeats의 valence, energy(0~1)를 [-1, 1] 범위로 바꾼 값입니다.
-- 나머지 7개는 ReccoBeats 응답 원본입니다.
CREATE TABLE IF NOT EXISTS tracks_v5 (
    id text PRIMARY KEY CHECK (id ~ '^[0-9A-Za-z]{22}$'),
    title text NOT NULL CHECK (btrim(title) <> ''),
    artist text NOT NULL CHECK (btrim(artist) <> ''), -- 참여 아티스트 이름을 ', '로 이은 표시용 문자열
    artist_ids text[] NOT NULL CHECK (cardinality(artist_ids) > 0), -- artist와 같은 순서
    album_id text NOT NULL REFERENCES albums_v5 (id),
    album_thumb_url text, -- 목록 화면용 64픽셀 앨범 커버. 앨범 테이블을 조인하지 않으려고 곡에 둠
    duration_ms integer NOT NULL CHECK (duration_ms >= 0),
    play_count bigint NOT NULL DEFAULT 0 CHECK (play_count >= 0), -- Spotify 누적 재생 수. 값이 없는 곡은 0
    preview_url text NOT NULL, -- 30초 미리듣기 MP3. 오디오 특징을 분석한 음원이며, 사용자 미리듣기에도 씁니다.
    
    -- 이하는 오디오 특징 값입니다.
    valence double precision NOT NULL CHECK (valence BETWEEN -1 AND 1),
    arousal double precision NOT NULL CHECK (arousal BETWEEN -1 AND 1), -- ReccoBeats의 energy
    acousticness double precision NOT NULL CHECK (acousticness BETWEEN 0 AND 1),
    danceability double precision NOT NULL CHECK (danceability BETWEEN 0 AND 1),
    instrumentalness double precision NOT NULL CHECK (instrumentalness BETWEEN 0 AND 1),
    liveness double precision NOT NULL CHECK (liveness BETWEEN 0 AND 1),
    loudness double precision NOT NULL, -- dB
    speechiness double precision NOT NULL CHECK (speechiness BETWEEN 0 AND 1),
    tempo double precision NOT NULL CHECK (tempo >= 0) -- BPM
);

-- note: 백엔드에서 인메모리 조회를 하고 있으므로 인덱스는 생성하지 않음