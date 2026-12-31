import os
import json
from datetime import datetime, date
from flask import Flask, render_template, request, jsonify, send_from_directory
import psycopg2
from psycopg2.extras import RealDictCursor
from pywebpush import webpush, WebPushException

app = Flask(__name__)

DATABASE_URL = os.environ["DATABASE_URL"]
VAPID_PUBLIC_KEY = os.environ["VAPID_PUBLIC_KEY"]
VAPID_PRIVATE_KEY = os.environ["VAPID_PRIVATE_KEY"]
VAPID_EMAIL = os.environ.get("VAPID_EMAIL", "mailto:you@example.com")
CRON_SECRET = os.environ["CRON_SECRET"]

DEFAULT_WEEKDAY_TASKS = [
    "Check school work",
    "Add this week's deadlines to calendar",
]

def get_db():
    return psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)

def current_week_key():
    iso = date.today().isocalendar()
    return f"{iso.year}-W{iso.week}"

def ensure_weekday_tasks():
    if datetime.today().weekday() >= 5:  # Skip Sat/Sun
        return
    today = date.today()
    week = current_week_key()
    with get_db() as conn, conn.cursor() as cur:
        cur.execute("SELECT title FROM tasks WHERE task_date = %s", (today,))
        existing = {row["title"] for row in cur.fetchall()}
        for title in DEFAULT_WEEKDAY_TASKS:
            if title not in existing:
                cur.execute(
                    "INSERT INTO tasks (title, task_date, week_key) VALUES (%s, %s, %s)",
                    (title, today, week),
                )

def send_push_to_all(title: str, body: str):
    payload = json.dumps({"title": title, "body": body})
    with get_db() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, subscription_json FROM push_subscriptions")
        for row in cur.fetchall():
            try:
                webpush(
                    subscription_info=json.loads(row["subscription_json"]),
                    data=payload,
                    vapid_private_key=VAPID_PRIVATE_KEY,
                    vapid_claims={"sub": VAPID_EMAIL},
                )
            except WebPushException as ex:
                print("WebPush error:", ex)
                if ex.response is not None:
                    print("Status:", ex.response.status_code, "Body:", ex.response.text)
                if ex.response and ex.response.status_code in (404, 410):
                    cur.execute("DELETE FROM push_subscriptions WHERE id = %s", (row["id"],))

@app.route("/")
def index():
    return render_template("index.html", vapid_public_key=VAPID_PUBLIC_KEY)

@app.route("/sw.js")
def service_worker():
    return send_from_directory("static", "sw.js", mimetype="application/javascript")

@app.route("/manifest.json")
def manifest():
    return send_from_directory("static", "manifest.json")

@app.route("/api/tasks", methods=["GET"])
def get_tasks():
    ensure_weekday_tasks()
    today = date.today()
    week = current_week_key()
    with get_db() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM tasks WHERE task_date = %s ORDER BY id", (today,))
        today_tasks = cur.fetchall()
        cur.execute(
            "SELECT COUNT(*) AS total, SUM(CASE WHEN done THEN 1 ELSE 0 END) AS done FROM tasks WHERE week_key = %s",
            (week,),
        )
        stats = cur.fetchone()
    total = stats["total"] or 0
    done = stats["done"] or 0
    pct = round((done / total) * 100) if total else 0
    return jsonify({"today_tasks": today_tasks, "week_completed": done, "week_total": total, "week_pct": pct})

@app.route("/api/tasks", methods=["POST"])
def add_task():
    title = (request.json or {}).get("title", "").strip()
    if not title:
        return jsonify({"error": "Empty task"}), 400
    with get_db() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO tasks (title, task_date, week_key) VALUES (%s, %s, %s)",
            (title, date.today(), current_week_key()),
        )
    return jsonify({"ok": True})

@app.route("/api/tasks/toggle", methods=["POST"])
def toggle_task():
    task_id = (request.json or {}).get("id")
    with get_db() as conn, conn.cursor() as cur:
        cur.execute("UPDATE tasks SET done = NOT done WHERE id = %s", (task_id,))
    return jsonify({"ok": True})

@app.route("/api/subscribe", methods=["POST"])
def subscribe():
    sub = json.dumps(request.json)
    with get_db() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO push_subscriptions (subscription_json) VALUES (%s) ON CONFLICT DO NOTHING",
            (sub,),
        )
    return jsonify({"ok": True})

# --- Vercel Cron Endpoints (Vercel sends GET + Bearer CRON_SECRET) ---
def check_cron_auth():
    return request.headers.get("Authorization") == f"Bearer {CRON_SECRET}"

@app.route("/api/cron/daily", methods=["GET"])
def cron_daily():
    if not check_cron_auth():
        return jsonify({"error": "Unauthorized"}), 401
    ensure_weekday_tasks()
    send_push_to_all("Today's Orders", "Check school work and review today's tasks.")
    return jsonify({"ok": True})

@app.route("/api/cron/weekly", methods=["GET"])
def cron_weekly():
    if not check_cron_auth():
        return jsonify({"error": "Unauthorized"}), 401
    with get_db() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) AS total, SUM(CASE WHEN done THEN 1 ELSE 0 END) AS done FROM tasks WHERE week_key = %s",
            (current_week_key(),),
        )
        stats = cur.fetchone()
    total = stats["total"] or 0
    done = stats["done"] or 0
    pct = round((done / total) * 100) if total else 0
    send_push_to_all("Weekly Task Report", f"Completed {done}/{total} tasks this week ({pct}%).")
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