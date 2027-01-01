import html
import json
import os
from datetime import date, timedelta

import psycopg2
from authlib.integrations.base_client import OAuthError
from authlib.integrations.flask_client import OAuth
from flask import Flask, jsonify, redirect, render_template, request, session, url_for
from psycopg2.extras import RealDictCursor
from pywebpush import WebPushException, webpush
from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
app.secret_key = os.environ.get("SECRET_KEY", "dev-fallback-change-me")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=True,      # Only sent over HTTPS
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(days=365),
)

DATABASE_URL = os.environ.get("DATABASE_URL")
VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY", "")
VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY", "")
VAPID_EMAIL = os.environ.get("VAPID_EMAIL", "mailto:example@example.com")
CRON_SECRET = os.environ.get("CRON_SECRET", "")

GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
GITHUB_CLIENT_ID = os.environ.get("GITHUB_CLIENT_ID", "")
GITHUB_CLIENT_SECRET = os.environ.get("GITHUB_CLIENT_SECRET", "")

oauth = OAuth(app)
if GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET:
    oauth.register(
        name="google",
        client_id=GOOGLE_CLIENT_ID,
        client_secret=GOOGLE_CLIENT_SECRET,
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"},
    )
if GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET:
    oauth.register(
        name="github",
        client_id=GITHUB_CLIENT_ID,
        client_secret=GITHUB_CLIENT_SECRET,
        authorize_url="https://github.com/login/oauth/authorize",
        access_token_url="https://github.com/login/oauth/access_token",
        api_base_url="https://api.github.com/",
        client_kwargs={"scope": "read:user user:email"},
    )


def get_db():
    return psycopg2.connect(DATABASE_URL)


def init_db():
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY,
                email TEXT UNIQUE,
                name TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS user_identities (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                provider TEXT NOT NULL,
                provider_user_id TEXT NOT NULL,
                UNIQUE (provider, provider_user_id)
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id SERIAL PRIMARY KEY,
                user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
                title TEXT NOT NULL,
                task_date DATE NOT NULL DEFAULT CURRENT_DATE,
                week_key TEXT NOT NULL,
                done BOOLEAN NOT NULL DEFAULT FALSE,
                position INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_tasks_user_date
            ON tasks (user_id, task_date);
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS subtasks (
                id SERIAL PRIMARY KEY,
                task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                parent_id INTEGER REFERENCES subtasks(id) ON DELETE CASCADE,
                title TEXT NOT NULL,
                done BOOLEAN NOT NULL DEFAULT FALSE,
                position INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_subtasks_task_parent
            ON subtasks (task_id, parent_id, position, id);
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS push_subscriptions (
                id SERIAL PRIMARY KEY,
                user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
                subscription_json TEXT NOT NULL UNIQUE
            );
            """
        )
    conn.commit()
    conn.close()


def upsert_oauth_user(provider: str, provider_user_id: str, email: str | None, name: str | None) -> int:
    norm_email = email.strip().lower() if email else None
    clean_name = (name or "").strip() or None

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT user_id
                FROM user_identities
                WHERE provider = %s AND provider_user_id = %s
                """,
                (provider, provider_user_id),
            )
            row = cur.fetchone()
            if row:
                user_id = row[0]
                if clean_name:
                    cur.execute(
                        "UPDATE users SET name = COALESCE(name, %s) WHERE id = %s",
                        (clean_name, user_id),
                    )
                conn.commit()
                return user_id

            # Auto-link accounts that share a verified email address
            if norm_email:
                cur.execute(
                    "SELECT id FROM users WHERE LOWER(email) = %s",
                    (norm_email,),
                )
                existing = cur.fetchone()
                if existing:
                    user_id = existing[0]
                    cur.execute(
                        """
                        INSERT INTO user_identities (user_id, provider, provider_user_id)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (provider, provider_user_id) DO NOTHING
                        """,
                        (user_id, provider, provider_user_id),
                    )
                    if clean_name:
                        cur.execute(
                            "UPDATE users SET name = COALESCE(name, %s) WHERE id = %s",
                            (clean_name, user_id),
                        )
                    conn.commit()
                    return user_id

            cur.execute(
                """
                INSERT INTO users (email, name)
                VALUES (%s, %s)
                RETURNING id
                """,
                (norm_email, clean_name),
            )
            user_id = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO user_identities (user_id, provider, provider_user_id)
                VALUES (%s, %s, %s)
                """,
                (user_id, provider, provider_user_id),
            )
        conn.commit()
        return user_id
    finally:
        conn.close()


def get_current_user():
    user_id = session.get("user_id")
    if not user_id:
        return None
    conn = get_db()
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT id, email, name FROM users WHERE id = %s", (user_id,))
        user = cur.fetchone()
    conn.close()
    return user


def attach_subtasks(cur, tasks):
    if not tasks:
        return tasks
    task_ids = [t["id"] for t in tasks]
    cur.execute(
        """
        SELECT id, task_id, parent_id, title, done, position
        FROM subtasks
        WHERE task_id = ANY(%s)
        ORDER BY position ASC, id ASC
        """,
        (task_ids,),
    )
    rows = cur.fetchall()
    nodes_by_id = {}
    for row in rows:
        row["subtasks"] = []
        nodes_by_id[row["id"]] = row

    roots_by_task = {tid: [] for tid in task_ids}
    for row in rows:
        pid = row.get("parent_id")
        if pid is not None and pid in nodes_by_id:
            nodes_by_id[pid]["subtasks"].append(row)
        else:
            roots_by_task[row["task_id"]].append(row)

    for t in tasks:
        t["subtasks"] = roots_by_task.get(t["id"], [])
    return tasks


def set_descendants_done(cur, root_subtask_id, done):
    cur.execute(
        """
        WITH RECURSIVE tree AS (
            SELECT id FROM subtasks WHERE parent_id = %s
            UNION ALL
            SELECT s.id FROM subtasks s
            JOIN tree tr ON s.parent_id = tr.id
        )
        UPDATE subtasks
        SET done = %s
        WHERE id IN (SELECT id FROM tree)
        """,
        (root_subtask_id, done),
    )


def sync_parent_done(cur, task_id, start_parent_id=None):
    # Walk up any ancestor subtasks first
    visited = set()
    pid = start_parent_id
    while pid is not None and pid not in visited:
        visited.add(pid)
        cur.execute(
            """
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE done) AS completed
            FROM subtasks
            WHERE parent_id = %s
            """,
            (pid,),
        )
        stats = cur.fetchone()
        total = stats[0] if stats else 0
        completed = stats[1] if stats else 0
        if total > 0:
            cur.execute(
                "UPDATE subtasks SET done = %s WHERE id = %s",
                (completed == total, pid),
            )
        cur.execute("SELECT parent_id FROM subtasks WHERE id = %s", (pid,))
        parent_row = cur.fetchone()
        pid = parent_row[0] if parent_row else None

    # Then sync the top-level task from its direct subtasks
    cur.execute(
        """
        SELECT COUNT(*) AS total,
               COUNT(*) FILTER (WHERE done) AS completed
        FROM subtasks
        WHERE task_id = %s AND parent_id IS NULL
        """,
        (task_id,),
    )
    stats = cur.fetchone()
    total = stats[0] if stats else 0
    completed = stats[1] if stats else 0
    if total > 0:
        cur.execute(
            "UPDATE tasks SET done = %s WHERE id = %s",
            (completed == total, task_id),
        )


def send_push_to_all(title: str, body: str):
    if not VAPID_PRIVATE_KEY:
        print("VAPID_PRIVATE_KEY is missing; skipping push.")
        return

    payload = json.dumps({"title": title, "body": body})
    conn = get_db()
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT id, subscription_json FROM push_subscriptions")
        rows = cur.fetchall()
        for row in rows:
            try:
                sub_info = json.loads(row["subscription_json"])
                webpush(
                    subscription_info=sub_info,
                    data=payload,
                    vapid_private_key=VAPID_PRIVATE_KEY,
                    vapid_claims={"sub": VAPID_EMAIL},
                )
            except WebPushException as ex:
                print("WebPush error:", ex)
                if ex.response is not None:
                    print("Status:", ex.response.status_code, "Body:", ex.response.text)
                    if ex.response.status_code in (404, 410):
                        cur.execute(
                            "DELETE FROM push_subscriptions WHERE id = %s",
                            (row["id"],),
                        )
    conn.commit()
    conn.close()


PUBLIC_PATHS = {
    "/login",
    "/login/google",
    "/login/github",
    "/auth/google/callback",
    "/auth/github/callback",
    "/logout",
    "/manifest.json",
    "/sw.js",
    "/api/cron/daily",
}


@app.before_request
def require_login():
    if request.path in PUBLIC_PATHS or request.path.startswith("/static/"):
        return None
    if session.get("user_id"):
        return None

    # API calls get a 401; browser/PWA page loads get sent to /login
    if request.path.startswith("/api/"):
        return jsonify({"error": "Unauthorized"}), 401
    return redirect(url_for("login"))


@app.route("/login")
def login():
    error = request.args.get("error", "")
    google_btn = (
        '<a class="oauth-btn google" href="/login/google">Continue with Google</a>'
        if GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET
        else ""
    )
    github_btn = (
        '<a class="oauth-btn github" href="/login/github">Continue with GitHub</a>'
        if GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET
        else ""
    )
    no_providers_msg = (
        '<div class="err">No OAuth providers configured. Set Google or GitHub client credentials in environment variables.</div>'
        if not (google_btn or github_btn)
        else ""
    )

    return f"""
    <!DOCTYPE html>
    <html lang="en">
    <head>
      <meta charset="UTF-8" />
      <meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover" />
      <meta name="apple-mobile-web-app-capable" content="yes" />
      <title>Sign In</title>
      <style>
        body {{
          font-family: -apple-system, BlinkMacSystemFont, sans-serif;
          background: #111; color: #f5f5f5;
          display: flex; align-items: center; justify-content: center;
          min-height: 100vh; margin: 0; padding: 20px; box-sizing: border-box;
          touch-action: manipulation;
        }}
        .card {{
          background: #1e1e1e; padding: 28px 24px; border-radius: 16px;
          width: 100%; max-width: 340px; display: flex; flex-direction: column; gap: 12px;
          text-align: center;
        }}
        h2 {{ margin: 0 0 2px; font-size: 1.5rem; }}
        p {{ margin: 0 0 8px; color: #aaa; font-size: 0.92rem; }}
        .oauth-btn {{
          display: block; padding: 13px 16px; border-radius: 10px;
          text-decoration: none; font-weight: 600; font-size: 1rem;
        }}
        .google {{ background: #fff; color: #111; }}
        .github {{ background: #2c2c2c; color: #fff; border: 1px solid #3a3a3c; }}
        .err {{ color: #ff453a; font-size: 0.88rem; }}
      </style>
    </head>
    <body>
      <div class="card">
        <h2>Tasks</h2>
        <p>Sign in to access your tasks.</p>
        {f'<div class="err">{html.escape(error)}</div>' if error else ''}
        {no_providers_msg}
        {google_btn}
        {github_btn}
      </div>
    </body>
    </html>
    """


@app.route("/login/google")
def login_google():
    if not (GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET):
        return redirect(url_for("login", error="Google sign-in is not configured."))
    redirect_uri = url_for("auth_google_callback", _external=True)
    return oauth.google.authorize_redirect(redirect_uri)


@app.route("/auth/google/callback")
def auth_google_callback():
    if not (GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET):
        return redirect(url_for("login", error="Google sign-in is not configured."))
    try:
        token = oauth.google.authorize_access_token()
        userinfo = token.get("userinfo")
        if not userinfo:
            userinfo = oauth.google.userinfo()
        provider_user_id = str(userinfo.get("sub") or "")
        if not provider_user_id:
            return redirect(url_for("login", error="Could not read Google account ID."))
        email = userinfo.get("email") if userinfo.get("email_verified") else None
        name = userinfo.get("name") or userinfo.get("given_name") or email
        user_id = upsert_oauth_user("google", provider_user_id, email, name)
    except OAuthError:
        return redirect(url_for("login", error="Google sign-in failed. Please try again."))

    session.clear()
    session.permanent = True
    session["user_id"] = user_id
    return redirect(url_for("index"))


@app.route("/login/github")
def login_github():
    if not (GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET):
        return redirect(url_for("login", error="GitHub sign-in is not configured."))
    redirect_uri = url_for("auth_github_callback", _external=True)
    return oauth.github.authorize_redirect(redirect_uri)


@app.route("/auth/github/callback")
def auth_github_callback():
    if not (GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET):
        return redirect(url_for("login", error="GitHub sign-in is not configured."))
    try:
        token = oauth.github.authorize_access_token()
        profile_resp = oauth.github.get("user", token=token)
        profile_resp.raise_for_status()
        profile = profile_resp.json()
        provider_user_id = str(profile.get("id") or "")
        if not provider_user_id:
            return redirect(url_for("login", error="Could not read GitHub account ID."))

        # Only link accounts using a verified email from GitHub
        email = None
        emails_resp = oauth.github.get("user/emails", token=token)
        if emails_resp.ok:
            emails = emails_resp.json() or []
            primary_verified = next(
                (e["email"] for e in emails if e.get("primary") and e.get("verified")),
                None,
            )
            any_verified = next(
                (e["email"] for e in emails if e.get("verified")),
                None,
            )
            email = primary_verified or any_verified

        name = profile.get("name") or profile.get("login") or email
        user_id = upsert_oauth_user("github", provider_user_id, email, name)
    except Exception:
        return redirect(url_for("login", error="GitHub sign-in failed. Please try again."))

    session.clear()
    session.permanent = True
    session["user_id"] = user_id
    return redirect(url_for("index"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
def index():
    user = get_current_user()
    if not user:
        session.clear()
        return redirect(url_for("login"))
    user_label = user.get("name") or user.get("email") or "Account"
    return render_template(
        "index.html",
        vapid_public_key=VAPID_PUBLIC_KEY,
        user_label=user_label,
    )


@app.route("/api/subscribe", methods=["POST"])
def subscribe():
    sub = request.get_json()
    if not sub:
        return jsonify({"error": "Missing subscription"}), 400

    user_id = session["user_id"]
    sub_json = json.dumps(sub)
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO push_subscriptions (user_id, subscription_json)
            VALUES (%s, %s)
            ON CONFLICT (subscription_json)
            DO UPDATE SET user_id = EXCLUDED.user_id
            """,
            (user_id, sub_json),
        )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


def get_client_today():
    today_str = request.args.get("today")
    if today_str:
        try:
            return date.fromisoformat(today_str)
        except ValueError:
            pass
    return date.today()


@app.route("/api/tasks", methods=["GET"])
def get_tasks():
    user_id = session["user_id"]
    today = get_client_today()
    week_start = today - timedelta(days=today.weekday())
    week_end = week_start + timedelta(days=6)

    conn = get_db()
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            """
            SELECT id, title, task_date::text AS task_date, done, position
            FROM tasks
            WHERE user_id = %s AND task_date = %s
            ORDER BY position ASC, id ASC
            """,
            (user_id, today),
        )
        today_tasks = attach_subtasks(cur, cur.fetchall())

        cur.execute(
            """
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE done) AS completed
            FROM tasks
            WHERE user_id = %s AND task_date BETWEEN %s AND %s
            """,
            (user_id, week_start, week_end),
        )
        stats = cur.fetchone()
    conn.close()

    week_total = stats["total"] or 0
    week_completed = stats["completed"] or 0
    week_pct = round((week_completed / week_total) * 100) if week_total > 0 else 0

    return jsonify(
        {
            "today_tasks": today_tasks,
            "week_total": week_total,
            "week_completed": week_completed,
            "week_pct": week_pct,
        }
    )


@app.route("/api/tasks", methods=["POST"])
def add_task():
    data = request.get_json() or {}
    title = (data.get("title") or "").strip()
    if not title:
        return jsonify({"error": "Title required"}), 400

    user_id = session["user_id"]
    due_date_str = data.get("due_date") or date.today().isoformat()
    task_date = date.fromisoformat(due_date_str)
    iso_year, iso_week, _ = task_date.isocalendar()
    week_key = f"{iso_year}-W{iso_week:02d}"

    conn = get_db()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 FROM tasks WHERE user_id = %s AND task_date = %s",
            (user_id, task_date),
        )
        next_pos = cur.fetchone()[0]
        cur.execute(
            """
            INSERT INTO tasks (user_id, title, task_date, week_key, done, position)
            VALUES (%s, %s, %s, %s, FALSE, %s)
            """,
            (user_id, title, task_date, week_key, next_pos),
        )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/tasks/reorder", methods=["POST"])
def reorder_tasks():
    data = request.get_json() or {}
    ordered_ids = data.get("ordered_ids") or []
    if not ordered_ids:
        return jsonify({"error": "Missing ordered_ids"}), 400

    user_id = session["user_id"]
    conn = get_db()
    with conn.cursor() as cur:
        for idx, tid in enumerate(ordered_ids):
            cur.execute(
                "UPDATE tasks SET position = %s WHERE id = %s AND user_id = %s",
                (idx, tid, user_id),
            )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/tasks/toggle", methods=["POST"])
def toggle_task():
    data = request.get_json() or {}
    task_id = data.get("id")
    if not task_id:
        return jsonify({"error": "Missing task id"}), 400

    user_id = session["user_id"]
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE tasks SET done = NOT done WHERE id = %s AND user_id = %s RETURNING done",
            (task_id, user_id),
        )
        row = cur.fetchone()
        if row is not None:
            cur.execute(
                "UPDATE subtasks SET done = %s WHERE task_id = %s",
                (row[0], task_id),
            )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/tasks/delete", methods=["POST"])
def delete_task():
    data = request.get_json() or {}
    task_id = data.get("id")
    if not task_id:
        return jsonify({"error": "Missing task id"}), 400

    user_id = session["user_id"]
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM tasks WHERE id = %s AND user_id = %s",
            (task_id, user_id),
        )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/subtasks", methods=["POST"])
def add_subtask():
    data = request.get_json() or {}
    task_id = data.get("task_id")
    parent_id = data.get("parent_id")
    title = (data.get("title") or "").strip()
    if (not task_id and not parent_id) or not title:
        return jsonify({"error": "task_id (or parent_id) and title required"}), 400

    user_id = session["user_id"]
    conn = get_db()
    with conn.cursor() as cur:
        if parent_id is not None:
            cur.execute(
                """
                SELECT s.task_id
                FROM subtasks s
                JOIN tasks t ON s.task_id = t.id
                WHERE s.id = %s AND t.user_id = %s
                """,
                (parent_id, user_id),
            )
            parent_row = cur.fetchone()
            if not parent_row:
                conn.close()
                return jsonify({"error": "Parent subtask not found"}), 404
            task_id = parent_row[0]
        else:
            cur.execute(
                "SELECT 1 FROM tasks WHERE id = %s AND user_id = %s",
                (task_id, user_id),
            )
            if not cur.fetchone():
                conn.close()
                return jsonify({"error": "Task not found"}), 404

        cur.execute(
            """
            SELECT COALESCE(MAX(position), -1) + 1
            FROM subtasks
            WHERE task_id = %s AND parent_id IS NOT DISTINCT FROM %s
            """,
            (task_id, parent_id),
        )
        next_pos = cur.fetchone()[0]
        cur.execute(
            """
            INSERT INTO subtasks (task_id, parent_id, title, done, position)
            VALUES (%s, %s, %s, FALSE, %s)
            """,
            (task_id, parent_id, title, next_pos),
        )
        sync_parent_done(cur, task_id, start_parent_id=parent_id)
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/subtasks/edit", methods=["POST"])
def edit_subtask():
    data = request.get_json() or {}
    sub_id = data.get("id")
    title = (data.get("title") or "").strip()
    if not sub_id or not title:
        return jsonify({"error": "Missing subtask id or title"}), 400

    user_id = session["user_id"]
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE subtasks s
            SET title = %s
            FROM tasks t
            WHERE s.id = %s AND s.task_id = t.id AND t.user_id = %s
            """,
            (title, sub_id, user_id),
        )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/subtasks/reorder", methods=["POST"])
def reorder_subtasks():
    data = request.get_json() or {}
    ordered_ids = data.get("ordered_ids") or []
    if not ordered_ids:
        return jsonify({"error": "Missing ordered_ids"}), 400

    user_id = session["user_id"]
    conn = get_db()
    with conn.cursor() as cur:
        for idx, sid in enumerate(ordered_ids):
            cur.execute(
                """
                UPDATE subtasks s
                SET position = %s
                FROM tasks t
                WHERE s.id = %s AND s.task_id = t.id AND t.user_id = %s
                """,
                (idx, sid, user_id),
            )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/subtasks/toggle", methods=["POST"])
def toggle_subtask():
    data = request.get_json() or {}
    sub_id = data.get("id")
    if not sub_id:
        return jsonify({"error": "Missing subtask id"}), 400

    user_id = session["user_id"]
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE subtasks s
            SET done = NOT s.done
            FROM tasks t
            WHERE s.id = %s AND s.task_id = t.id AND t.user_id = %s
            RETURNING s.task_id, s.parent_id, s.done
            """,
            (sub_id, user_id),
        )
        row = cur.fetchone()
        if row:
            task_id, parent_id, new_done = row
            set_descendants_done(cur, sub_id, new_done)
            sync_parent_done(cur, task_id, start_parent_id=parent_id)
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/subtasks/delete", methods=["POST"])
def delete_subtask():
    data = request.get_json() or {}
    sub_id = data.get("id")
    if not sub_id:
        return jsonify({"error": "Missing subtask id"}), 400

    user_id = session["user_id"]
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute(
            """
            DELETE FROM subtasks s
            USING tasks t
            WHERE s.id = %s AND s.task_id = t.id AND t.user_id = %s
            RETURNING s.task_id, s.parent_id
            """,
            (sub_id, user_id),
        )
        row = cur.fetchone()
        if row:
            sync_parent_done(cur, row[0], start_parent_id=row[1])
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/calendar", methods=["GET"])
def get_calendar():
    user_id = session["user_id"]
    start_str = request.args.get("start")
    end_str = request.args.get("end")

    conn = get_db()
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        if start_str and end_str:
            cur.execute(
                """
                SELECT id, title, task_date::text AS task_date, done, position
                FROM tasks
                WHERE user_id = %s AND task_date BETWEEN %s AND %s
                ORDER BY task_date ASC, position ASC, id ASC
                """,
                (user_id, start_str, end_str),
            )
        else:
            cur.execute(
                """
                SELECT id, title, task_date::text AS task_date, done, position
                FROM tasks
                WHERE user_id = %s
                ORDER BY task_date ASC, position ASC, id ASC
                """,
                (user_id,),
            )
        rows = attach_subtasks(cur, cur.fetchall())
    conn.close()
    return jsonify({"tasks": rows})


@app.route("/api/tasks/upcoming", methods=["GET"])
def get_upcoming():
    user_id = session["user_id"]
    today = get_client_today()
    tomorrow = today + timedelta(days=1)
    week_out = today + timedelta(days=7)

    conn = get_db()
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            """
            SELECT id, title, task_date::text AS task_date, done, position
            FROM tasks
            WHERE user_id = %s AND task_date BETWEEN %s AND %s
            ORDER BY task_date ASC, position ASC, id ASC
            """,
            (user_id, tomorrow, week_out),
        )
        rows = attach_subtasks(cur, cur.fetchall())
    conn.close()
    return jsonify({"upcoming_tasks": rows})


@app.route("/api/cron/daily", methods=["GET"])
def cron_daily():
    auth_header = request.headers.get("Authorization", "")
    if not CRON_SECRET or auth_header != f"Bearer {CRON_SECRET}":
        return jsonify({"error": "Unauthorized"}), 401

    send_push_to_all("Today's Orders", "Check school work and review today's tasks.")
    return jsonify({"ok": True})


@app.route("/api/tasks/edit", methods=["POST"])
def edit_task():
    data = request.get_json() or {}
    task_id = data.get("id")
    title = (data.get("title") or "").strip()
    if not task_id or not title:
        return jsonify({"error": "Missing task id or title"}), 400

    user_id = session["user_id"]
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE tasks SET title = %s WHERE id = %s AND user_id = %s",
            (title, task_id, user_id),
        )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


if __name__ == "__main__":
    init_db()
    app.run(debug=True)