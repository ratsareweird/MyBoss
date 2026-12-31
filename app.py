import json
import os
from datetime import date, timedelta

import psycopg2
from psycopg2.extras import RealDictCursor
from flask import Flask, jsonify, render_template, request
from pywebpush import WebPushException, webpush

app = Flask(__name__)

DATABASE_URL = os.environ.get("DATABASE_URL")
VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY", "")
VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY", "")
VAPID_EMAIL = os.environ.get("VAPID_EMAIL", "mailto:example@example.com")
CRON_SECRET = os.environ.get("CRON_SECRET", "")


def get_db():
    return psycopg2.connect(DATABASE_URL)


def init_db():
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id SERIAL PRIMARY KEY,
                title TEXT NOT NULL,
                task_date DATE NOT NULL DEFAULT CURRENT_DATE,
                done BOOLEAN NOT NULL DEFAULT FALSE
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS push_subscriptions (
                id SERIAL PRIMARY KEY,
                subscription_json TEXT NOT NULL UNIQUE
            );
            """
        )
    conn.commit()
    conn.close()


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


@app.route("/")
def index():
    return render_template("index.html", vapid_public_key=VAPID_PUBLIC_KEY)


@app.route("/api/subscribe", methods=["POST"])
def subscribe():
    sub = request.get_json()
    if not sub:
        return jsonify({"error": "Missing subscription"}), 400

    sub_json = json.dumps(sub)
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO push_subscriptions (subscription_json)
            VALUES (%s)
            ON CONFLICT (subscription_json) DO NOTHING
            """,
            (sub_json,),
        )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/tasks", methods=["GET"])
def get_tasks():
    today = date.today()
    # Monday through Sunday of the current week
    week_start = today - timedelta(days=today.weekday())
    week_end = week_start + timedelta(days=6)

    conn = get_db()
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            """
            SELECT id, title, task_date::text AS task_date, done
            FROM tasks
            WHERE task_date = %s
            ORDER BY id ASC
            """,
            (today,),
        )
        today_tasks = cur.fetchall()

        cur.execute(
            """
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE done) AS completed
            FROM tasks
            WHERE task_date BETWEEN %s AND %s
            """,
            (week_start, week_end),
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

    due_date_str = data.get("due_date") or date.today().isoformat()
    task_date = date.fromisoformat(due_date_str)
    iso_year, iso_week, _ = task_date.isocalendar()
    week_key = f"{iso_year}-W{iso_week:02d}"

    conn = get_db()
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO tasks (title, task_date, week_key, done) VALUES (%s, %s, %s, FALSE)",
            (title, task_date, week_key),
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

    conn = get_db()
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE tasks SET done = NOT done WHERE id = %s",
            (task_id,),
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

    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM tasks WHERE id = %s", (task_id,))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/calendar", methods=["GET"])
def get_calendar():
    start_str = request.args.get("start")
    end_str = request.args.get("end")

    conn = get_db()
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        if start_str and end_str:
            cur.execute(
                """
                SELECT id, title, task_date::text AS task_date, done
                FROM tasks
                WHERE task_date BETWEEN %s AND %s
                ORDER BY task_date ASC, id ASC
                """,
                (start_str, end_str),
            )
        else:
            cur.execute(
                """
                SELECT id, title, task_date::text AS task_date, done
                FROM tasks
                ORDER BY task_date ASC, id ASC
                """
            )
        rows = cur.fetchall()
    conn.close()
    return jsonify({"tasks": rows})


@app.route("/api/tasks/upcoming", methods=["GET"])
def get_upcoming():
    tomorrow = date.today() + timedelta(days=1)
    week_out = date.today() + timedelta(days=7)

    conn = get_db()
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            """
            SELECT id, title, task_date::text AS task_date, done
            FROM tasks
            WHERE task_date BETWEEN %s AND %s
            ORDER BY task_date ASC, id ASC
            """,
            (tomorrow, week_out),
        )
        rows = cur.fetchall()
    conn.close()
    return jsonify({"upcoming_tasks": rows})


@app.route("/api/cron/daily", methods=["GET"])
def cron_daily():
    auth_header = request.headers.get("Authorization", "")
    if not CRON_SECRET or auth_header != f"Bearer {CRON_SECRET}":
        return jsonify({"error": "Unauthorized"}), 401

    send_push_to_all("Today's Orders", "Check school work and review today's tasks.")
    return jsonify({"ok": True})


if __name__ == "__main__":
    init_db()
    app.run(debug=True)