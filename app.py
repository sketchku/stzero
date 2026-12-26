"""STRIKER ZERO 백엔드 — 이 방(미니앱) 안에서만 함께 쓰는 리더보드와 동접자 수.

저장은 DATA_DIR/stzero.db (SQLite) 하나뿐이다. 바깥 인터넷·계정·파일은 건드리지 않으므로
스토어 복사본(공유 실행)에서도 그대로 동작한다.

- GET  /api/load        모두가 같은 화면에서 보는 리더보드 TOP 10 + 참가자 수.
                        시각·접속자 수처럼 매번 달라지는 값은 넣지 않는다(새로고침 알림 반복 방지).
- POST /api/presence    하트비트. 최근 90초 안에 접속한 고유 사용자 수(online)와
                        역대 최대 동접자 수(peak_online)를 meta에 영속 저장해 함께 준다.
- POST /api/score       한 판의 최고 점수를 올린다(사용자당 최고 기록 1줄 유지).
- GET  /api/leaderboard 최신 리더보드 TOP 10 + 내 최고 기록/순위 + 접속 인원.
- POST /api/nickname    닉네임(파일럿 호출부호) 변경. 내 기록과 접속 명단의 이름을 고친다.
"""

import os
import sqlite3
import time

from flask import Flask, jsonify, request

app = Flask(__name__)

JETS = ("kf21", "f22", "f35", "su57", "f15")
MAX_NICK = 12
MAX_SCORE = 999999999
MAX_STAGE = 3
MAX_WAVE = 99999
MAX_LOOP = 999
PRESENCE_WINDOW = 90          # 초 — 이 안에 하트비트가 온 사용자를 접속 중으로 센다
PRESENCE_KEEP = 86400         # 하루 지난 접속 기록은 정리


def _db_path():
    d = os.environ.get("DATA_DIR", ".") or "."
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        pass
    return os.path.join(d, "stzero.db")


def _connect():
    con = sqlite3.connect(_db_path(), timeout=5.0)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA busy_timeout=5000")
        con.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass
    return con


def _init_db(con):
    con.execute(
        """CREATE TABLE IF NOT EXISTS scores (
            user_id TEXT PRIMARY KEY,
            nickname TEXT NOT NULL DEFAULT '',
            score INTEGER NOT NULL DEFAULT 0,
            jet TEXT NOT NULL DEFAULT 'kf21',
            stage INTEGER NOT NULL DEFAULT 1,
            wave INTEGER NOT NULL DEFAULT 1,
            loop INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT ''
        )"""
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS presence (
            user_id TEXT PRIMARY KEY,
            nickname TEXT NOT NULL DEFAULT '',
            last_seen INTEGER NOT NULL DEFAULT 0
        )"""
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL DEFAULT ''
        )"""
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_scores_rank ON scores(score DESC, updated_at ASC, user_id ASC)"
    )
    con.execute("CREATE INDEX IF NOT EXISTS idx_presence_seen ON presence(last_seen)")
    con.commit()


def _me():
    uid = (request.headers.get("X-User") or "").strip()
    return uid or "local"


def _clean_nickname(raw):
    if raw is None:
        return "파일럿"
    if not isinstance(raw, str):
        raw = str(raw)
    s = "".join(ch for ch in raw if ch.isprintable())
    s = " ".join(s.split())
    s = s.strip()[:MAX_NICK]
    return s or "파일럿"


def _as_int(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v) if v.is_integer() else None
    if isinstance(v, str):
        t = v.strip()
        if t and (t.isdigit() or (t[0] == "-" and t[1:].isdigit())):
            try:
                return int(t)
            except ValueError:
                return None
    return None


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(time.time())))


# 사람마다 가장 좋은 한 판만 남기고 전체 순위를 매긴다.
# 정렬: score DESC, 먼저 그 기록을 세운 사람(updated_at ASC), user_id ASC.
_RANKED = """
SELECT user_id, nickname, score, jet, stage, wave, loop
FROM scores
ORDER BY score DESC, updated_at ASC, user_id ASC
"""


def _ranked(con):
    rows = con.execute(_RANKED).fetchall()
    out = []
    for i, r in enumerate(rows):
        out.append(
            {
                "rank": i + 1,
                "user_id": r["user_id"],
                "nickname": r["nickname"],
                "score": int(r["score"]),
                "jet": r["jet"],
                "stage": int(r["stage"]),
                "wave": int(r["wave"]),
                "loop": int(r["loop"]),
            }
        )
    return out


def _public_board(rows, me=None, limit=10):
    out = []
    for r in rows[:limit]:
        item = {
            "rank": r["rank"],
            "nickname": r["nickname"],
            "score": r["score"],
            "jet": r["jet"],
            "stage": r["stage"],
            "wave": r["wave"],
            "loop": r["loop"],
        }
        if me is not None:
            item["mine"] = r["user_id"] == me
        out.append(item)
    return out


def _my_best(rows, me):
    for r in rows:
        if r["user_id"] == me:
            return r["score"], r["rank"]
    return None, None


def _online_now(con, now):
    n = int(
        con.execute(
            "SELECT COUNT(*) FROM presence WHERE last_seen >= ?",
            (now - PRESENCE_WINDOW,),
        ).fetchone()[0]
    )
    return max(1, n)


def _peak_get(con):
    row = con.execute("SELECT value FROM meta WHERE key = 'peak_online'").fetchone()
    if row is None:
        return 1
    try:
        return max(1, int(row["value"]))
    except (TypeError, ValueError):
        return 1


def _peak_set(con, value):
    con.execute(
        "INSERT INTO meta (key, value) VALUES ('peak_online', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(int(value)),),
    )


def _board_payload(con, rows, me, now):
    online = _online_now(con, now)
    peak = max(_peak_get(con), online)
    return {
        "leaderboard": _public_board(rows, me=me),
        "total_players": len(rows),
        "online": online,
        "peak_online": peak,
    }


@app.get("/api/load")
def api_load():
    """앱이 페이지를 열 때마다 부르는 답. 바뀌는 값(시각·접속자 수)은 넣지 않는다."""
    con = _connect()
    try:
        _init_db(con)
        rows = _ranked(con)
        return jsonify(leaderboard=_public_board(rows), total_players=len(rows))
    finally:
        con.close()


@app.post("/api/score")
def api_score():
    me = _me()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="json_body_required"), 400

    nickname = _clean_nickname(data.get("nickname"))
    score = _as_int(data.get("score"))
    jet = data.get("jet")
    stage = _as_int(data.get("stage"))
    wave = _as_int(data.get("wave"))
    loop = _as_int(data.get("loop", 0))

    if score is None or not (1 <= score <= MAX_SCORE):
        return jsonify(ok=False, error="invalid_score"), 400
    if jet not in JETS:
        return jsonify(ok=False, error="invalid_jet"), 400
    if stage is None or not (1 <= stage <= MAX_STAGE):
        return jsonify(ok=False, error="invalid_stage"), 400
    if wave is None or not (0 <= wave <= MAX_WAVE):
        return jsonify(ok=False, error="invalid_wave"), 400
    if loop is None or not (0 <= loop <= MAX_LOOP):
        return jsonify(ok=False, error="invalid_loop"), 400

    now_i = int(time.time())
    now = _now_iso()
    con = _connect()
    try:
        _init_db(con)
        row = con.execute("SELECT * FROM scores WHERE user_id = ?", (me,)).fetchone()
        improved = False
        if row is None:
            con.execute(
                "INSERT INTO scores (user_id, nickname, score, jet, stage, wave, loop, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (me, nickname, score, jet, stage, wave, loop, now, now),
            )
            improved = True
        elif score > int(row["score"]):
            con.execute(
                "UPDATE scores SET nickname = ?, score = ?, jet = ?, stage = ?, wave = ?, loop = ?, updated_at = ? "
                "WHERE user_id = ?",
                (nickname, score, jet, stage, wave, loop, now, me),
            )
            improved = True
        elif nickname != row["nickname"]:
            # 최고점이 그대로면 이름만 고친다.
            con.execute("UPDATE scores SET nickname = ? WHERE user_id = ?", (nickname, me))
        con.commit()

        rows = _ranked(con)
        best, rank = _my_best(rows, me)
        payload = _board_payload(con, rows, me, now_i)
        payload.update(
            ok=True,
            improved=improved,
            my_best=best,
            my_rank=rank,
            my_nickname=nickname,
        )
        return jsonify(**payload)
    finally:
        con.close()


@app.post("/api/presence")
def api_presence():
    me = _me()
    data = request.get_json(silent=True)
    nickname = None
    if isinstance(data, dict) and data.get("nickname") is not None:
        nickname = _clean_nickname(data.get("nickname"))

    now = int(time.time())
    con = _connect()
    try:
        _init_db(con)
        if nickname is not None:
            con.execute(
                """INSERT INTO presence (user_id, nickname, last_seen) VALUES (?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET nickname = excluded.nickname, last_seen = excluded.last_seen""",
                (me, nickname, now),
            )
        else:
            con.execute(
                """INSERT INTO presence (user_id, nickname, last_seen) VALUES (?, '', ?)
                   ON CONFLICT(user_id) DO UPDATE SET last_seen = excluded.last_seen""",
                (me, now),
            )
        con.execute("DELETE FROM presence WHERE last_seen < ?", (now - PRESENCE_KEEP,))
        con.commit()

        online = _online_now(con, now)
        if online > _peak_get(con):
            _peak_set(con, online)
            con.commit()

        rows = _ranked(con)
        payload = _board_payload(con, rows, me, now)
        payload["ok"] = True
        return jsonify(**payload)
    finally:
        con.close()


@app.get("/api/leaderboard")
def api_leaderboard():
    me = _me()
    now = int(time.time())
    con = _connect()
    try:
        _init_db(con)
        rows = _ranked(con)
        best, rank = _my_best(rows, me)
        payload = _board_payload(con, rows, me, now)
        payload.update(ok=True, my_best=best, my_rank=rank)
        return jsonify(**payload)
    finally:
        con.close()


@app.post("/api/nickname")
def api_nickname():
    me = _me()
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("nickname") is None:
        return jsonify(ok=False, error="nickname_required"), 400
    nickname = _clean_nickname(data.get("nickname"))

    now = int(time.time())
    con = _connect()
    try:
        _init_db(con)
        con.execute(
            """INSERT INTO presence (user_id, nickname, last_seen) VALUES (?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET nickname = excluded.nickname, last_seen = excluded.last_seen""",
            (me, nickname, now),
        )
        con.execute("UPDATE scores SET nickname = ? WHERE user_id = ?", (nickname, me))
        con.commit()

        rows = _ranked(con)
        best, rank = _my_best(rows, me)
        payload = _board_payload(con, rows, me, now)
        payload.update(ok=True, my_best=best, my_rank=rank, my_nickname=nickname)
        return jsonify(**payload)
    finally:
        con.close()
