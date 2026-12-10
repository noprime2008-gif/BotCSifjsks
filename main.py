import asyncio
import hmac
import json
import os
import secrets
import threading
import traceback
import uuid
from datetime import datetime
from urllib.parse import urlparse

from flask import Flask, redirect, render_template_string, request, session
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ==========================================================
# CONFIGURATION (EDIT HERE IF NEEDED)
# ==========================================================
# Only ONE environment variable is required: BOT_TOKEN
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()

# Admin panel password at route "/" (change this before going live)
ADMIN_PASSWORD = "admin123"

# Single JSON file used to store channels, codes, users, and tasks
DATA_FILE = "data.json"

# Minimum points required before a user can submit a withdrawal
MIN_WITHDRAW_POINTS = 100

# Default structure created automatically if data.json does not exist
DEFAULT_DATA = {
    "channels": [],
    "codes": [],
    "users": {},
    "tasks": [],
}

# Thread lock so Flask and the Telegram bot never write to data.json at the same time
DATA_LOCK = threading.Lock()

# Tracks running 15-second VPLink timers in memory to prevent double claims
ACTIVE_VPLINK_TIMERS = set()

# ==========================================================
# DATA.JSON HELPERS
# ==========================================================


def ensure_data_file():
    """Create data.json with default structure if it does not exist."""
    if not os.path.exists(DATA_FILE):
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_DATA, f, indent=2)


def load_data():
    """Read and return the latest data from data.json."""
    with DATA_LOCK:
        ensure_data_file()
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            print(f"[ERROR] Failed to read {DATA_FILE}: {e}")
            traceback.print_exc()
            data = dict(DEFAULT_DATA)

        # Make sure all required keys exist
        if not isinstance(data, dict):
            data = dict(DEFAULT_DATA)
        data.setdefault("channels", [])
        data.setdefault("codes", [])
        data.setdefault("users", {})
        data.setdefault("tasks", [])
        return data


def save_data(data):
    """Save data immediately to data.json."""
    with DATA_LOCK:
        try:
            with open(DATA_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            print(f"[ERROR] Failed to save {DATA_FILE}: {e}")
            traceback.print_exc()


def parse_chat_id(raw_id):
    """Convert numeric channel IDs like '-1001234567890' to int, keep '@username' as str."""
    text = str(raw_id).strip()
    if text.lstrip("-").isdigit():
        return int(text)
    return text


def is_safe_http_url(url):
    """Allow only http:// or https:// links."""
    try:
        parsed = urlparse(url.strip())
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


# ==========================================================
# FLASK ADMIN PANEL (SERVED AT "/")
# ==========================================================
app = Flask(__name__)
app.secret_key = secrets.token_hex(32)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

LOGIN_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Bot Admin Login</title>
  <style>
    body { font-family: system-ui, -apple-system, sans-serif; background: #0f172a; color: #e2e8f0; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; }
    .card { background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 28px; width: 100%; max-width: 360px; box-shadow: 0 10px 30px rgba(0,0,0,0.3); }
    h1 { margin: 0 0 8px; font-size: 20px; }
    p { margin: 0 0 20px; color: #94a3b8; font-size: 14px; }
    input { width: 100%; box-sizing: border-box; padding: 10px 12px; border-radius: 8px; border: 1px solid #475569; background: #0f172a; color: #f8fafc; margin-bottom: 14px; font-size: 14px; }
    button { width: 100%; padding: 10px 14px; border: none; border-radius: 8px; background: #2563eb; color: white; font-weight: 600; cursor: pointer; font-size: 14px; }
    button:hover { background: #1d4ed8; }
    .err { background: #7f1d1d; color: #fecaca; padding: 10px 12px; border-radius: 8px; font-size: 13px; margin-bottom: 14px; }
  </style>
</head>
<body>
  <div class="card">
    <h1>Admin Panel</h1>
    <p>Enter password to manage channels, codes, and tasks.</p>
    {% if error %}
      <div class="err">{{ error }}</div>
    {% endif %}
    <form method="post" action="/login">
      <input type="password" name="password" placeholder="Admin Password" required autofocus>
      <button type="submit">Login</button>
    </form>
  </div>
</body>
</html>
"""

DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Telegram Redeem Bot - Admin Panel</title>
  <style>
    * { box-sizing: border-box; }
    body { font-family: system-ui, -apple-system, sans-serif; background: #0f172a; color: #e2e8f0; margin: 0; padding: 24px 16px; }
    .wrap { max-width: 1050px; margin: 0 auto; }
    .topbar { display: flex; justify-content: space-between; align-items: center; margin-bottom: 24px; gap: 12px; flex-wrap: wrap; }
    h1 { margin: 0; font-size: 22px; }
    .sub { color: #94a3b8; font-size: 13px; margin-top: 4px; }
    .stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 14px; margin-bottom: 24px; }
    .stat { background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 16px; }
    .stat-label { color: #94a3b8; font-size: 12px; text-transform: uppercase; letter-spacing: 0.05em; }
    .stat-val { font-size: 28px; font-weight: 700; margin-top: 6px; color: #f8fafc; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 18px; margin-bottom: 24px; }
    .card { background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 18px; margin-bottom: 18px; }
    .card h2 { margin: 0 0 14px; font-size: 16px; border-bottom: 1px solid #334155; padding-bottom: 10px; }
    label { display: block; font-size: 12px; color: #94a3b8; margin-bottom: 4px; }
    input, select { width: 100%; padding: 9px 11px; border-radius: 7px; border: 1px solid #475569; background: #0f172a; color: #f8fafc; margin-bottom: 10px; font-size: 14px; }
    .btn { padding: 9px 14px; border: none; border-radius: 7px; background: #2563eb; color: #fff; font-weight: 600; cursor: pointer; font-size: 13px; }
    .btn:hover { background: #1d4ed8; }
    .btn-red { background: #dc2626; padding: 5px 10px; font-size: 12px; }
    .btn-red:hover { background: #b91c1c; }
    .btn-gray { background: #334155; }
    .btn-gray:hover { background: #475569; }
    .btn-green { background: #16a34a; padding: 5px 10px; font-size: 12px; }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; padding: 9px 8px; border-bottom: 1px solid #334155; vertical-align: middle; }
    th { color: #94a3b8; font-weight: 600; }
    .badge { display: inline-block; padding: 2px 8px; border-radius: 6px; font-size: 11px; font-weight: 600; }
    .used { background: #7f1d1d; color: #fecaca; }
    .unused { background: #14532d; color: #bbf7d0; }
    .msg { background: #1e3a8a; border: 1px solid #3b82f6; color: #dbeafe; padding: 10px 14px; border-radius: 8px; margin-bottom: 18px; font-size: 13px; }
    .empty { color: #64748b; font-size: 13px; padding: 8px 0; }
    a { color: #60a5fa; text-decoration: none; }
    a:hover { text-decoration: underline; }
    code { background: #0f172a; padding: 2px 6px; border-radius: 4px; font-size: 12px; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="topbar">
      <div>
        <h1>Telegram Redeem Bot Admin</h1>
        <div class="sub">All changes save directly to <code>data.json</code> and apply instantly.</div>
      </div>
      <form method="post" action="/logout">
        <button type="submit" class="btn btn-gray">Logout</button>
      </form>
    </div>

    {% if msg %}
      <div class="msg">{{ msg }}</div>
    {% endif %}

    <div class="stats">
      <div class="stat">
        <div class="stat-label">Total Users</div>
        <div class="stat-val">{{ total_users }}</div>
      </div>
      <div class="stat">
        <div class="stat-label">Codes Used</div>
        <div class="stat-val">{{ used_codes }} / {{ total_codes }}</div>
      </div>
      <div class="stat">
        <div class="stat-label">Force-Join Channels</div>
        <div class="stat-val">{{ data.channels|length }}</div>
      </div>
      <div class="stat">
        <div class="stat-label">Active Tasks</div>
        <div class="stat-val">{{ data.tasks|length }}</div>
      </div>
    </div>

    <div class="grid">
      <!-- Force-Join Channels -->
      <div class="card">
        <h2>Force-Join Channels</h2>
        <form method="post" action="/channels/add">
          <label>Channel ID (e.g. @mychannel or -1001234567890)</label>
          <input type="text" name="channel_id" placeholder="@mychannel" required>
          <label>Button Name (optional)</label>
          <input type="text" name="name" placeholder="Join Channel 1">
          <label>Invite Link</label>
          <input type="url" name="invite_link" placeholder="https://t.me/mychannel" required>
          <button type="submit" class="btn">Add Channel</button>
        </form>
        <br>
        {% if data.channels %}
          <table>
            <tr><th>Channel</th><th>Link</th><th></th></tr>
            {% for ch in data.channels %}
              <tr>
                <td><strong>{{ ch.name or ch.id }}</strong><br><code>{{ ch.id }}</code></td>
                <td><a href="{{ ch.invite_link }}" target="_blank" rel="noopener">Open</a></td>
                <td>
                  <form method="post" action="/channels/delete" style="margin:0;">
                    <input type="hidden" name="index" value="{{ loop.index0 }}">
                    <button type="submit" class="btn btn-red">Delete</button>
                  </form>
                </td>
              </tr>
            {% endfor %}
          </table>
        {% else %}
          <div class="empty">No channels added yet.</div>
        {% endif %}
      </div>

      <!-- Redeem Codes -->
      <div class="card">
        <h2>Redeem Codes</h2>
        <form method="post" action="/codes/add">
          <label>Code (e.g. SIFU-1001)</label>
          <input type="text" name="code" placeholder="SIFU-1001" required>
          <label>Points</label>
          <input type="number" name="points" min="1" value="50" required>
          <button type="submit" class="btn">Add Code</button>
        </form>
        <br>
        {% if data.codes %}
          <table>
            <tr><th>Code</th><th>Points</th><th>Status</th><th></th></tr>
            {% for c in data.codes %}
              <tr>
                <td><code>{{ c.code }}</code></td>
                <td>{{ c.points }}</td>
                <td>
                  {% if c.used %}
                    <span class="badge used">Used</span>
                  {% else %}
                    <span class="badge unused">Active</span>
                  {% endif %}
                </td>
                <td>
                  <form method="post" action="/codes/delete" style="margin:0;">
                    <input type="hidden" name="index" value="{{ loop.index0 }}">
                    <button type="submit" class="btn btn-red">Delete</button>
                  </form>
                </td>
              </tr>
            {% endfor %}
          </table>
        {% else %}
          <div class="empty">No redeem codes added yet.</div>
        {% endif %}
      </div>
    </div>

    <!-- Daily Tasks & VPLink -->
    <div class="card">
      <h2>Daily Tasks (VPLink / Watch Ads / Join Channel)</h2>
      <form method="post" action="/tasks/add">
        <div class="grid" style="margin-bottom: 0; gap: 12px;">
          <div>
            <label>Task Title</label>
            <input type="text" name="title" placeholder="Visit VPLink & Wait 15s" required>
          </div>
          <div>
            <label>Task Type</label>
            <select name="task_type">
              <option value="vplink">VPLink (15 sec wait)</option>
              <option value="ads">Watch Ads (15 sec wait)</option>
              <option value="channel">Join Channel</option>
            </select>
          </div>
          <div>
            <label>Link (VPLink URL / Channel Invite URL)</label>
            <input type="url" name="url" placeholder="https://vplink.in/example" required>
          </div>
          <div>
            <label>Channel ID (only if Join Channel task)</label>
            <input type="text" name="channel_id" placeholder="@partnerchannel (optional)">
          </div>
          <div>
            <label>Points Reward</label>
            <input type="number" name="points" min="1" value="25" required>
          </div>
        </div>
        <button type="submit" class="btn">Add Task</button>
      </form>
      <br>
      {% if data.tasks %}
        <table>
          <tr><th>Title</th><th>Type</th><th>Points</th><th>Link</th><th></th></tr>
          {% for t in data.tasks %}
            <tr>
              <td><strong>{{ t.title }}</strong>{% if t.channel_id %}<br><code>{{ t.channel_id }}</code>{% endif %}</td>
              <td><code>{{ t.type }}</code></td>
              <td>+{{ t.points }}</td>
              <td><a href="{{ t.url }}" target="_blank" rel="noopener">Open Link</a></td>
              <td>
                <form method="post" action="/tasks/delete" style="margin:0;">
                  <input type="hidden" name="index" value="{{ loop.index0 }}">
                  <button type="submit" class="btn btn-red">Delete</button>
                </form>
              </td>
            </tr>
          {% endfor %}
        </table>
      {% else %}
        <div class="empty">No tasks added yet.</div>
      {% endif %}
    </div>

    <!-- Withdrawals -->
    <div class="card">
      <h2>Withdrawal Requests ({{ withdrawals|length }})</h2>
      {% if withdrawals %}
        <table>
          <tr><th>User ID</th><th>Name</th><th>Points</th><th>Details</th><th>Status</th><th></th></tr>
          {% for w in withdrawals %}
            <tr>
              <td><code>{{ w.user_id }}</code></td>
              <td>{{ w.name }}</td>
              <td>{{ w.amount }}</td>
              <td>{{ w.details }}</td>
              <td>
                {% if w.status == "paid" %}
                  <span class="badge unused">Paid</span>
                {% else %}
                  <span class="badge used">Pending</span>
                {% endif %}
              </td>
              <td>
                {% if w.status != "paid" %}
                  <form method="post" action="/withdrawals/mark" style="margin:0;">
                    <input type="hidden" name="index" value="{{ loop.index0 }}">
                    <button type="submit" class="btn btn-green">Mark Paid</button>
                  </form>
                {% endif %}
              </td>
            </tr>
          {% endfor %}
        </table>
      {% else %}
        <div class="empty">No withdrawal requests yet.</div>
      {% endif %}
    </div>

    <!-- Users -->
    <div class="card">
      <h2>Users ({{ total_users }})</h2>
      {% if data.users %}
        <table>
          <tr><th>User ID</th><th>Name</th><th>Username</th><th>Balance</th><th>Verified</th></tr>
          {% for uid, u in data.users.items() %}
            <tr>
              <td><code>{{ uid }}</code></td>
              <td>{{ u.name }}</td>
              <td>{% if u.username %}@{{ u.username }}{% else %}-{% endif %}</td>
              <td><strong>{{ u.balance }}</strong> pts</td>
              <td>{{ "Yes" if u.verified else "No" }}</td>
            </tr>
          {% endfor %}
        </table>
      {% else %}
        <div class="empty">No users have started the bot yet.</div>
      {% endif %}
    </div>
  </div>
</body>
</html>
"""


@app.route("/", methods=["GET"])
def admin_home():
    if not session.get("admin_logged_in"):
        return render_template_string(LOGIN_HTML, error=request.args.get("error", ""))

    data = load_data()
    total_users = len(data["users"])
    total_codes = len(data["codes"])
    used_codes = sum(1 for c in data["codes"] if c.get("used"))
    withdrawals = data.get("withdrawals", [])
    return render_template_string(
        DASHBOARD_HTML,
        data=data,
        total_users=total_users,
        total_codes=total_codes,
        used_codes=used_codes,
        withdrawals=withdrawals,
        msg=request.args.get("msg", ""),
    )


@app.route("/login", methods=["POST"])
def admin_login():
    password = request.form.get("password", "")
    if hmac.compare_digest(password, ADMIN_PASSWORD):
        session["admin_logged_in"] = True
        return redirect("/")
    return redirect("/?error=Wrong+password")


@app.route("/logout", methods=["POST"])
def admin_logout():
    session.clear()
    return redirect("/")


@app.route("/channels/add", methods=["POST"])
def add_channel():
    if not session.get("admin_logged_in"):
        return redirect("/")
    channel_id = request.form.get("channel_id", "").strip()
    name = request.form.get("name", "").strip() or channel_id
    invite_link = request.form.get("invite_link", "").strip()

    if not channel_id or not is_safe_http_url(invite_link):
        return redirect("/?msg=Invalid+channel+ID+or+invite+link")

    data = load_data()
    data["channels"].append(
        {
            "id": channel_id,
            "name": name,
            "invite_link": invite_link,
        }
    )
    save_data(data)
    return redirect("/?msg=Channel+added+to+data.json")


@app.route("/channels/delete", methods=["POST"])
def delete_channel():
    if not session.get("admin_logged_in"):
        return redirect("/")
    try:
        idx = int(request.form.get("index", "-1"))
        data = load_data()
        if 0 <= idx < len(data["channels"]):
            data["channels"].pop(idx)
            save_data(data)
    except Exception as e:
        print(f"[ERROR] delete_channel: {e}")
        traceback.print_exc()
    return redirect("/?msg=Channel+deleted")


@app.route("/codes/add", methods=["POST"])
def add_code():
    if not session.get("admin_logged_in"):
        return redirect("/")
    code = request.form.get("code", "").strip().upper()
    try:
        points = int(request.form.get("points", "0"))
    except ValueError:
        points = 0

    if not code or points <= 0:
        return redirect("/?msg=Invalid+code+or+points")

    data = load_data()
    data["codes"].append(
        {
            "code": code,
            "points": points,
            "used": False,
            "used_by": None,
        }
    )
    save_data(data)
    return redirect("/?msg=Redeem+code+added")


@app.route("/codes/delete", methods=["POST"])
def delete_code():
    if not session.get("admin_logged_in"):
        return redirect("/")
    try:
        idx = int(request.form.get("index", "-1"))
        data = load_data()
        if 0 <= idx < len(data["codes"]):
            data["codes"].pop(idx)
            save_data(data)
    except Exception as e:
        print(f"[ERROR] delete_code: {e}")
        traceback.print_exc()
    return redirect("/?msg=Redeem+code+deleted")


@app.route("/tasks/add", methods=["POST"])
def add_task():
    if not session.get("admin_logged_in"):
        return redirect("/")
    title = request.form.get("title", "").strip()
    task_type = request.form.get("task_type", "vplink").strip()
    url = request.form.get("url", "").strip()
    channel_id = request.form.get("channel_id", "").strip()
    try:
        points = int(request.form.get("points", "0"))
    except ValueError:
        points = 0

    if task_type not in ("vplink", "ads", "channel"):
        task_type = "vplink"

    if not title or not is_safe_http_url(url) or points <= 0:
        return redirect("/?msg=Invalid+task+title,+URL,+or+points")

    data = load_data()
    task_obj = {
        "id": uuid.uuid4().hex[:8],
        "title": title,
        "type": task_type,
        "url": url,
        "points": points,
    }
    if channel_id:
        task_obj["channel_id"] = channel_id

    data["tasks"].append(task_obj)
    save_data(data)
    return redirect("/?msg=Task+added")


@app.route("/tasks/delete", methods=["POST"])
def delete_task():
    if not session.get("admin_logged_in"):
        return redirect("/")
    try:
        idx = int(request.form.get("index", "-1"))
        data = load_data()
        if 0 <= idx < len(data["tasks"]):
            data["tasks"].pop(idx)
            save_data(data)
    except Exception as e:
        print(f"[ERROR] delete_task: {e}")
        traceback.print_exc()
    return redirect("/?msg=Task+deleted")


@app.route("/withdrawals/mark", methods=["POST"])
def mark_withdrawal():
    if not session.get("admin_logged_in"):
        return redirect("/")
    try:
        idx = int(request.form.get("index", "-1"))
        data = load_data()
        withdrawals = data.get("withdrawals", [])
        if 0 <= idx < len(withdrawals):
            withdrawals[idx]["status"] = "paid"
            save_data(data)
    except Exception as e:
        print(f"[ERROR] mark_withdrawal: {e}")
        traceback.print_exc()
    return redirect("/?msg=Withdrawal+marked+as+paid")


# ==========================================================
# TELEGRAM BOT LOGIC (python-telegram-bot v20)
# ==========================================================


def get_or_create_user(data, tg_user):
    """Ensure user exists in data['users'] and return their record."""
    uid = str(tg_user.id)
    if uid not in data["users"]:
        data["users"][uid] = {
            "name": tg_user.full_name or "User",
            "username": tg_user.username or "",
            "balance": 0,
            "verified": False,
            "completed_tasks": [],
        }
    else:
        data["users"][uid]["name"] = tg_user.full_name or data["users"][uid].get("name", "User")
        data["users"][uid]["username"] = tg_user.username or ""
        data["users"][uid].setdefault("completed_tasks", [])
    return data["users"][uid]


def get_join_keyboard(channels):
    """Build Join Channel buttons + Verify button."""
    buttons = []
    for i, ch in enumerate(channels, start=1):
        label = ch.get("name") or f"Join Channel {i}"
        link = ch.get("invite_link", "")
        if is_safe_http_url(link):
            buttons.append([InlineKeyboardButton(f"📢 {label}", url=link)])
    buttons.append([InlineKeyboardButton("✅ Verify", callback_data="verify")])
    return InlineKeyboardMarkup(buttons)


def get_main_menu_keyboard():
    """Main reply keyboard shown after channel verification."""
    return ReplyKeyboardMarkup(
        [
            ["🎁 Redeem Code", "📋 Daily Tasks"],
            ["💰 My Balance", "💸 Withdraw"],
        ],
        resize_keyboard=True,
    )


async def is_member_of_channel(bot, channel_id, user_id):
    """Check if user is currently a member of one Telegram channel."""
    try:
        member = await bot.get_chat_member(chat_id=parse_chat_id(channel_id), user_id=user_id)
        if member.status in ("member", "administrator", "creator"):
            return True, None
        if member.status == "restricted" and getattr(member, "is_member", False):
            return True, None
        return False, None
    except Exception as e:
        print(f"[ERROR] get_chat_member failed for channel={channel_id}, user={user_id}: {e}")
        traceback.print_exc()
        return False, str(e)


async def check_all_channels(bot, user_id, channels):
    """Check if user has joined every force-join channel in data.json."""
    for ch in channels:
        joined, err = await is_member_of_channel(bot, ch["id"], user_id)
        if not joined:
            return False, err
    return True, None


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /start command: show force-join channel buttons + Verify button."""
    try:
        context.user_data.clear()
        data = load_data()
        get_or_create_user(data, update.effective_user)
        save_data(data)

        channels = data.get("channels", [])
        if channels:
            text = (
                f"👋 Welcome, {update.effective_user.first_name}!\n\n"
                "Please join all required channels below, then click ✅ Verify to unlock the Main Menu."
            )
        else:
            text = (
                f"👋 Welcome, {update.effective_user.first_name}!\n\n"
                "Click ✅ Verify below to open the Main Menu."
            )

        await update.message.reply_text(text, reply_markup=get_join_keyboard(channels))
    except Exception as e:
        print(f"[ERROR] /start failed: {e}")
        traceback.print_exc()
        await update.message.reply_text(f"Error in /start: {e}")


async def show_daily_tasks(update: Update, data, user_record):
    """Send all tasks from data.json with interactive buttons."""
    tasks = data.get("tasks", [])
    if not tasks:
        await update.message.reply_text("📋 No tasks available right now. Check back later!")
        return

    completed = set(user_record.get("completed_tasks", []))
    await update.message.reply_text("📋 *Daily Tasks*\nComplete tasks below to earn points:", parse_mode="Markdown")

    for task in tasks:
        tid = task["id"]
        title = task["title"]
        pts = task["points"]
        ttype = task.get("type", "vplink")
        url = task.get("url", "")

        if tid in completed:
            await update.message.reply_text(f"✅ *{title}* (+{pts} pts) — Already Completed!", parse_mode="Markdown")
            continue

        buttons = []
        if is_safe_http_url(url):
            buttons.append([InlineKeyboardButton("🔗 Open Link", url=url)])

        if ttype in ("vplink", "ads"):
            buttons.append([InlineKeyboardButton(f"⏱ Open & Claim +{pts} pts (15s)", callback_data=f"vplink_claim:{tid}")])
        else:
            buttons.append([InlineKeyboardButton(f"✅ Verify Join & Claim +{pts} pts", callback_data=f"channel_claim:{tid}")])

        await update.message.reply_text(
            f"🎯 *{title}*\nReward: *+{pts} points*",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(buttons),
        )


async def complete_vplink_after_delay(bot, chat_id, user_id, task_id, task_title, points):
    """Wait 15 seconds for VPLink / Ad task, then award points and save to data.json."""
    timer_key = (str(user_id), str(task_id))
    try:
        await asyncio.sleep(15)
        data = load_data()
        uid = str(user_id)
        user_record = data["users"].get(uid)
        if not user_record:
            return

        completed = user_record.setdefault("completed_tasks", [])
        if task_id in completed:
            await bot.send_message(chat_id=chat_id, text=f"ℹ️ You already claimed '{task_title}'.")
            return

        user_record["balance"] = user_record.get("balance", 0) + points
        completed.append(task_id)
        save_data(data)

        await bot.send_message(
            chat_id=chat_id,
            text=(
                f"✅ 15 seconds complete for *{task_title}*!\n"
                f"🎉 You earned *+{points} points*.\n"
                f"💰 New Balance: *{user_record['balance']} points*"
            ),
            parse_mode="Markdown",
        )
    except Exception as e:
        print(f"[ERROR] complete_vplink_after_delay failed: {e}")
        traceback.print_exc()
        try:
            await bot.send_message(chat_id=chat_id, text=f"Error completing task: {e}")
        except Exception as send_err:
            print(f"[ERROR] Could not notify user: {send_err}")
    finally:
        ACTIVE_VPLINK_TIMERS.discard(timer_key)


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle inline button clicks (Verify, VPLink 15s timer, Channel task verify)."""
    query = update.callback_query
    user = query.from_user
    data = load_data()
    user_record = get_or_create_user(data, user)

    try:
        action = query.data or ""

        # 1. Verify force-join channels
        if action == "verify":
            channels = data.get("channels", [])
            joined, err = await check_all_channels(context.bot, user.id, channels)

            if joined:
                user_record["verified"] = True
                save_data(data)
                await query.answer("✅ Verified!", show_alert=False)
                await query.message.reply_text(
                    "🎉 Verification successful! Welcome to the Main Menu:",
                    reply_markup=get_main_menu_keyboard(),
                )
            else:
                await query.answer("You didn't join yet", show_alert=True)
                msg = "❌ You didn't join yet. Please join all channels and click Verify."
                if err:
                    msg += f"\n\n(Telegram API info: {err})"
                await query.message.reply_text(msg, reply_markup=get_join_keyboard(channels))
            return

        # 2. VPLink / Watch Ads 15-second reward
        if action.startswith("vplink_claim:"):
            task_id = action.split(":", 1)[1]
            task = next((t for t in data.get("tasks", []) if t["id"] == task_id), None)
            if not task:
                await query.answer("Task not found", show_alert=True)
                return

            if task_id in user_record.get("completed_tasks", []):
                await query.answer("Already completed!", show_alert=True)
                return

            timer_key = (str(user.id), str(task_id))
            if timer_key in ACTIVE_VPLINK_TIMERS:
                await query.answer("Timer already running! Wait 15 seconds.", show_alert=True)
                return

            ACTIVE_VPLINK_TIMERS.add(timer_key)
            await query.answer("⏳ 15-second timer started!")

            buttons = []
            if is_safe_http_url(task.get("url", "")):
                buttons.append([InlineKeyboardButton("🔗 Open VPLink Now", url=task["url"])])

            await query.message.reply_text(
                f"⏳ Open *{task['title']}* above and wait *15 seconds*...\n"
                f"Your *+{task['points']} points* will be credited automatically!",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup(buttons) if buttons else None,
            )

            context.application.create_task(
                complete_vplink_after_delay(
                    context.bot,
                    query.message.chat_id,
                    user.id,
                    task_id,
                    task["title"],
                    int(task["points"]),
                )
            )
            return

        # 3. Join Channel task verification
        if action.startswith("channel_claim:"):
            task_id = action.split(":", 1)[1]
            task = next((t for t in data.get("tasks", []) if t["id"] == task_id), None)
            if not task:
                await query.answer("Task not found", show_alert=True)
                return

            if task_id in user_record.get("completed_tasks", []):
                await query.answer("Already completed!", show_alert=True)
                return

            target_channel = task.get("channel_id", "").strip()
            if target_channel:
                joined, err = await is_member_of_channel(context.bot, target_channel, user.id)
                if not joined:
                    await query.answer("You didn't join yet", show_alert=True)
                    msg = "❌ You didn't join this task channel yet."
                    if err:
                        msg += f"\n(Telegram API info: {err})"
                    await query.message.reply_text(msg)
                    return

            pts = int(task["points"])
            user_record["balance"] = user_record.get("balance", 0) + pts
            user_record.setdefault("completed_tasks", []).append(task_id)
            save_data(data)

            await query.answer(f"+{pts} points added!", show_alert=True)
            await query.message.reply_text(
                f"✅ Task *{task['title']}* completed!\n💰 New Balance: *{user_record['balance']} points*",
                parse_mode="Markdown",
            )
            return

    except Exception as e:
        print(f"[ERROR] callback_handler failed: {e}")
        traceback.print_exc()
        await query.message.reply_text(f"Callback error: {e}")


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle Main Menu buttons and Redeem Code / Withdraw text inputs."""
    try:
        text = (update.message.text or "").strip()
        user = update.effective_user
        data = load_data()
        user_record = get_or_create_user(data, user)
        save_data(data)

        # Ensure user passed force-join if channels are configured
        channels = data.get("channels", [])
        if channels and not user_record.get("verified"):
            joined, _ = await check_all_channels(context.bot, user.id, channels)
            if not joined:
                await update.message.reply_text(
                    "❌ You didn't join yet. Please join the channels and click Verify first:",
                    reply_markup=get_join_keyboard(channels),
                )
                return
            user_record["verified"] = True
            save_data(data)

        # Main Menu button: Redeem Code
        if text in ("🎁 Redeem Code", "Redeem Code"):
            context.user_data["state"] = "awaiting_code"
            await update.message.reply_text("🎟 Send your redeem code now (example: `SIFU-1001`):", parse_mode="Markdown")
            return

        # Main Menu button: Daily Tasks
        if text in ("📋 Daily Tasks", "Daily Tasks"):
            context.user_data["state"] = None
            await show_daily_tasks(update, data, user_record)
            return

        # Main Menu button: My Balance
        if text in ("💰 My Balance", "My Balance"):
            context.user_data["state"] = None
            bal = user_record.get("balance", 0)
            done_count = len(user_record.get("completed_tasks", []))
            await update.message.reply_text(
                f"💰 *Your Account*\n\n"
                f"• User ID: `{user.id}`\n"
                f"• Balance: *{bal} points*\n"
                f"• Completed Tasks: *{done_count}*",
                parse_mode="Markdown",
            )
            return

        # Main Menu button: Withdraw
        if text in ("💸 Withdraw", "Withdraw"):
            context.user_data["state"] = None
            bal = user_record.get("balance", 0)
            if bal < MIN_WITHDRAW_POINTS:
                await update.message.reply_text(
                    f"💸 *Withdraw*\n\n"
                    f"Your Balance: *{bal} points*\n"
                    f"Minimum Withdraw: *{MIN_WITHDRAW_POINTS} points*\n\n"
                    f"You need *{MIN_WITHDRAW_POINTS - bal} more points* to withdraw.",
                    parse_mode="Markdown",
                )
                return

            context.user_data["state"] = "awaiting_withdraw"
            await update.message.reply_text(
                f"💸 Your balance is *{bal} points*.\n"
                "Send your payment details (UPI ID / PayPal / Email) to withdraw all points:",
                parse_mode="Markdown",
            )
            return

        # State: waiting for Redeem Code input
        if context.user_data.get("state") == "awaiting_code":
            context.user_data["state"] = None
            entered = text.upper()
            matched = next((c for c in data.get("codes", []) if c.get("code", "").upper() == entered), None)

            if not matched:
                await update.message.reply_text("❌ Invalid redeem code. Please check and try again.")
                return

            if matched.get("used"):
                await update.message.reply_text("⚠️ This code has already been used.")
                return

            pts = int(matched.get("points", 0))
            matched["used"] = True
            matched["used_by"] = str(user.id)
            user_record["balance"] = user_record.get("balance", 0) + pts
            save_data(data)

            await update.message.reply_text(
                f"🎉 Code `{entered}` redeemed!\n"
                f"➕ Added: *+{pts} points*\n"
                f"💰 New Balance: *{user_record['balance']} points*",
                parse_mode="Markdown",
            )
            return

        # State: waiting for Withdraw details
        if context.user_data.get("state") == "awaiting_withdraw":
            context.user_data["state"] = None
            bal = user_record.get("balance", 0)
            if bal < MIN_WITHDRAW_POINTS:
                await update.message.reply_text("❌ Not enough points to withdraw.")
                return

            withdrawals = data.setdefault("withdrawals", [])
            withdrawals.append(
                {
                    "user_id": str(user.id),
                    "name": user.full_name or "User",
                    "amount": bal,
                    "details": text,
                    "status": "pending",
                    "created_at": datetime.utcnow().isoformat(),
                }
            )
            user_record["balance"] = 0
            save_data(data)

            await update.message.reply_text(
                f"✅ Withdrawal request submitted for *{bal} points*!\n"
                f"Details: `{text}`",
                parse_mode="Markdown",
            )
            return

        # Fallback: show menu
        await update.message.reply_text("Choose an option from the menu below:", reply_markup=get_main_menu_keyboard())

    except Exception as e:
        print(f"[ERROR] text_handler failed: {e}")
        traceback.print_exc()
        await update.message.reply_text(f"Error handling message: {e}")


# ==========================================================
# START FLASK + TELEGRAM BOT TOGETHER
# ==========================================================


def run_flask():
    port = int(os.environ.get("PORT", 5000))
    print(f"[INFO] Starting Admin Panel at http://0.0.0.0:{port}/")
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


def run_bot():
    """Run Telegram bot polling inside a dedicated thread with its own asyncio event loop."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        print("[INFO] Starting Telegram Bot...")
        application = Application.builder().token(BOT_TOKEN).build()
        application.add_handler(CommandHandler("start", start_command))
        application.add_handler(CallbackQueryHandler(callback_handler))
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
        application.run_polling(
            drop_pending_updates=True,
            allowed_updates=Update.ALL_TYPES,
            stop_signals=None,
        )
    except Exception as e:
        print(f"[ERROR] Telegram bot stopped with error: {e}")
        traceback.print_exc()


def main():
    ensure_data_file()

    if not BOT_TOKEN:
        print("[ERROR] BOT_TOKEN environment variable is not set!")
        print("[INFO] Starting Flask Admin Panel only. Set BOT_TOKEN to start the Telegram bot.")
        run_flask()
        return

    # Run Telegram bot polling in a background daemon thread
    bot_thread = threading.Thread(target=run_bot, daemon=True)
    bot_thread.start()

    # Run Flask Admin Panel in the main thread (keeps Render web service port open)
    run_flask()


if __name__ == "__main__":
    main()

