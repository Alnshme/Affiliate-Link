import os
import sqlite3
import time
import threading
import hashlib
from functools import wraps
from datetime import datetime, timedelta

from flask import (
    Flask, render_template_string, request, jsonify,
    session, redirect, url_for, flash, g
)
from telegram import Bot, ParseMode
from werkzeug.security import generate_password_hash, check_password_hash

# ======================== إعداد التطبيق =========================
app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', os.urandom(24))
app.permanent_session_lifetime = timedelta(days=7)

# ======================== قاعدة البيانات ========================
# على Render: استخدم /data لحفظ البيانات بشكل دائم
DATA_DIR = os.environ.get('DATA_DIR', '/data' if os.path.exists('/data') else '.')
DATABASE = os.path.join(DATA_DIR, 'affiliate_pro.db')

def get_db():
    db = getattr(g, '_database', None)
    if db is None:
        db = g._database = sqlite3.connect(DATABASE, check_same_thread=False)
        db.row_factory = sqlite3.Row
    return db

@app.teardown_appcontext
def close_db(exception):
    db = getattr(g, '_database', None)
    if db is not None:
        db.close()

def init_db():
    with app.app_context():
        db = get_db()
        c = db.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY,
            username TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            role TEXT DEFAULT 'user',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS links (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            url TEXT NOT NULL,
            clicks INTEGER DEFAULT 0,
            category TEXT DEFAULT 'عام',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS channels (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            chat_id TEXT NOT NULL,
            bot_token TEXT NOT NULL,
            is_active INTEGER DEFAULT 1,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS templates (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS schedules (
            id INTEGER PRIMARY KEY,
            link_id INTEGER,
            channel_id INTEGER,
            template_id INTEGER,
            send_time TEXT NOT NULL,
            status TEXT DEFAULT 'pending',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(link_id) REFERENCES links(id),
            FOREIGN KEY(channel_id) REFERENCES channels(id),
            FOREIGN KEY(template_id) REFERENCES templates(id)
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS logs (
            id INTEGER PRIMARY KEY,
            link_id INTEGER,
            channel_id INTEGER,
            template_id INTEGER,
            sent_at TEXT DEFAULT CURRENT_TIMESTAMP,
            status TEXT,
            error TEXT,
            FOREIGN KEY(link_id) REFERENCES links(id),
            FOREIGN KEY(channel_id) REFERENCES channels(id)
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS daily_stats (
            id INTEGER PRIMARY KEY,
            date TEXT UNIQUE NOT NULL,
            links_sent INTEGER DEFAULT 0,
            clicks INTEGER DEFAULT 0,
            channels_used INTEGER DEFAULT 0
        )''')
        db.commit()

        admin = c.execute("SELECT * FROM users WHERE username='admin'").fetchone()
        if not admin:
            hashed = generate_password_hash('admin123')
            c.execute("INSERT INTO users (username, password, role) VALUES (?, ?, ?)",
                      ('admin', hashed, 'admin'))
            db.commit()
            print("✅ تم إنشاء المستخدم admin بكلمة مرور: admin123")

init_db()

# ======================== دوال المصادقة ========================
def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            flash('الرجاء تسجيل الدخول أولاً', 'warning')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated

def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if session.get('role') != 'admin':
            flash('غير مصرح لك بالدخول إلى هذه الصفحة', 'danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated

# ======================== خادم الجدولة ========================
def scheduler_worker():
    with app.app_context():
        while True:
            try:
                db = get_db()
                c = db.cursor()
                now = datetime.now().isoformat()
                rows = c.execute('''
                    SELECT s.id, s.link_id, s.channel_id, s.template_id,
                           l.url, l.name,
                           ch.chat_id, ch.bot_token,
                           t.content
                    FROM schedules s
                    JOIN links l ON s.link_id = l.id
                    JOIN channels ch ON s.channel_id = ch.id
                    LEFT JOIN templates t ON s.template_id = t.id
                    WHERE s.status = 'pending' AND s.send_time <= ?
                ''', (now,)).fetchall()

                for row in rows:
                    schedule_id, link_id, channel_id, template_id, url, link_name, chat_id, bot_token, content = row
                    if content:
                        text = content.replace('{link}', url).replace('{name}', link_name)
                    else:
                        text = f"رابط تابع: {url}\nالاسم: {link_name}"

                    try:
                        bot = Bot(token=bot_token)
                        bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML)
                        status = 'sent'
                        error = None
                    except Exception as e:
                        status = 'failed'
                        error = str(e)

                    c.execute("UPDATE schedules SET status=? WHERE id=?", (status, schedule_id))
                    c.execute('''
                        INSERT INTO logs (link_id, channel_id, template_id, status, error)
                        VALUES (?, ?, ?, ?, ?)
                    ''', (link_id, channel_id, template_id, status, error))
                    today = datetime.now().date().isoformat()
                    c.execute('''
                        INSERT INTO daily_stats (date, links_sent, channels_used)
                        VALUES (?, 1, 1)
                        ON CONFLICT(date) DO UPDATE SET
                        links_sent = links_sent + 1,
                        channels_used = channels_used + 1
                    ''', (today,))
                    db.commit()

                time.sleep(30)
            except Exception as e:
                print(f"خطأ في خادم الجدولة: {e}")
                time.sleep(60)

threading.Thread(target=scheduler_worker, daemon=True).start()

# ======================== Routes ========================
@app.route('/', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form['username']
        password = request.form['password']
        db = get_db()
        user = db.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        if user and check_password_hash(user['password'], password):
            session.permanent = True
            session['user_id'] = user['id']
            session['username'] = user['username']
            session['role'] = user['role']
            flash('تم تسجيل الدخول بنجاح', 'success')
            return redirect(url_for('dashboard'))
        else:
            flash('اسم المستخدم أو كلمة المرور غير صحيحة', 'danger')
    return render_template_string(LOGIN_HTML)

@app.route('/dashboard')
@login_required
def dashboard():
    db = get_db()
    links_count = db.execute("SELECT COUNT(*) FROM links").fetchone()[0]
    channels_count = db.execute("SELECT COUNT(*) FROM channels").fetchone()[0]
    pending_schedules = db.execute("SELECT COUNT(*) FROM schedules WHERE status='pending'").fetchone()[0]
    total_clicks = db.execute("SELECT SUM(clicks) FROM links").fetchone()[0] or 0
    return render_template_string(DASHBOARD_HTML,
                                  links_count=links_count,
                                  channels_count=channels_count,
                                  pending_schedules=pending_schedules,
                                  total_clicks=total_clicks,
                                  username=session['username'])

@app.route('/links')
@login_required
def list_links():
    db = get_db()
    links = db.execute("SELECT * FROM links ORDER BY created_at DESC").fetchall()
    return render_template_string(LINKS_HTML, links=links)

@app.route('/add_link', methods=['POST'])
@login_required
def add_link():
    name = request.form['name'].strip()
    url = request.form['url'].strip()
    category = request.form.get('category', 'عام')
    if not name or not url:
        flash('الرجاء ملء جميع الحقول', 'danger')
        return redirect(url_for('list_links'))
    db = get_db()
    db.execute("INSERT INTO links (name, url, category) VALUES (?, ?, ?)", (name, url, category))
    db.commit()
    flash('تم إضافة الرابط بنجاح', 'success')
    return redirect(url_for('list_links'))

@app.route('/delete_link/<int:id>')
@login_required
def delete_link(id):
    db = get_db()
    db.execute("DELETE FROM links WHERE id=?", (id,))
    db.commit()
    flash('تم حذف الرابط', 'info')
    return redirect(url_for('list_links'))

@app.route('/channels')
@login_required
def list_channels():
    db = get_db()
    channels = db.execute("SELECT * FROM channels ORDER BY created_at DESC").fetchall()
    return render_template_string(CHANNELS_HTML, channels=channels)

@app.route('/add_channel', methods=['POST'])
@login_required
def add_channel():
    name = request.form['name'].strip()
    chat_id = request.form['chat_id'].strip()
    bot_token = request.form['bot_token'].strip()
    if not name or not chat_id or not bot_token:
        flash('جميع الحقول مطلوبة', 'danger')
        return redirect(url_for('list_channels'))
    db = get_db()
    db.execute("INSERT INTO channels (name, chat_id, bot_token) VALUES (?, ?, ?)",
               (name, chat_id, bot_token))
    db.commit()
    flash('تمت إضافة القناة', 'success')
    return redirect(url_for('list_channels'))

@app.route('/delete_channel/<int:id>')
@login_required
def delete_channel(id):
    db = get_db()
    db.execute("DELETE FROM channels WHERE id=?", (id,))
    db.commit()
    flash('تم حذف القناة', 'info')
    return redirect(url_for('list_channels'))

@app.route('/templates')
@login_required
def list_templates():
    db = get_db()
    templates = db.execute("SELECT * FROM templates ORDER BY created_at DESC").fetchall()
    return render_template_string(TEMPLATES_HTML, templates=templates)

@app.route('/add_template', methods=['POST'])
@login_required
def add_template():
    name = request.form['name'].strip()
    content = request.form['content'].strip()
    if not name or not content:
        flash('الرجاء إدخال الاسم والمحتوى', 'danger')
        return redirect(url_for('list_templates'))
    db = get_db()
    db.execute("INSERT INTO templates (name, content) VALUES (?, ?)", (name, content))
    db.commit()
    flash('تم إضافة القالب', 'success')
    return redirect(url_for('list_templates'))

@app.route('/delete_template/<int:id>')
@login_required
def delete_template(id):
    db = get_db()
    db.execute("DELETE FROM templates WHERE id=?", (id,))
    db.commit()
    flash('تم حذف القالب', 'info')
    return redirect(url_for('list_templates'))

@app.route('/schedules')
@login_required
def list_schedules():
    db = get_db()
    schedules = db.execute('''
        SELECT s.*, l.name as link_name, ch.name as channel_name, t.name as template_name
        FROM schedules s
        JOIN links l ON s.link_id = l.id
        JOIN channels ch ON s.channel_id = ch.id
        LEFT JOIN templates t ON s.template_id = t.id
        ORDER BY s.created_at DESC
    ''').fetchall()
    links = db.execute("SELECT id, name FROM links").fetchall()
    channels = db.execute("SELECT id, name FROM channels WHERE is_active=1").fetchall()
    templates = db.execute("SELECT id, name FROM templates").fetchall()
    return render_template_string(SCHEDULES_HTML,
                                  schedules=schedules,
                                  links=links,
                                  channels=channels,
                                  templates=templates)

@app.route('/add_schedule', methods=['POST'])
@login_required
def add_schedule():
    link_id = request.form['link_id']
    channel_id = request.form['channel_id']
    template_id = request.form.get('template_id')
    send_time = request.form['send_time']
    if not link_id or not channel_id or not send_time:
        flash('الرجاء ملء جميع الحقول المطلوبة', 'danger')
        return redirect(url_for('list_schedules'))
    try:
        dt = datetime.fromisoformat(send_time)
        send_time_iso = dt.isoformat()
    except ValueError:
        flash('صيغة الوقت غير صحيحة', 'danger')
        return redirect(url_for('list_schedules'))

    db = get_db()
    db.execute('''
        INSERT INTO schedules (link_id, channel_id, template_id, send_time)
        VALUES (?, ?, ?, ?)
    ''', (link_id, channel_id, template_id, send_time_iso))
    db.commit()
    flash('تمت جدولة الرسالة بنجاح', 'success')
    return redirect(url_for('list_schedules'))

@app.route('/cancel_schedule/<int:id>')
@login_required
def cancel_schedule(id):
    db = get_db()
    db.execute("UPDATE schedules SET status='cancelled' WHERE id=?", (id,))
    db.commit()
    flash('تم إلغاء الجدولة', 'info')
    return redirect(url_for('list_schedules'))

@app.route('/stats')
@login_required
def stats():
    db = get_db()
    link_stats = db.execute('SELECT id, name, clicks, created_at FROM links ORDER BY clicks DESC').fetchall()
    week_ago = (datetime.now() - timedelta(days=7)).date().isoformat()
    daily = db.execute('''
        SELECT date, links_sent, clicks, channels_used
        FROM daily_stats WHERE date >= ? ORDER BY date
    ''', (week_ago,)).fetchall()
    logs = db.execute('''
        SELECT l.*, links.name as link_name, channels.name as channel_name
        FROM logs l
        LEFT JOIN links ON l.link_id = links.id
        LEFT JOIN channels ON l.channel_id = channels.id
        ORDER BY l.sent_at DESC LIMIT 50
    ''').fetchall()
    return render_template_string(STATS_HTML, link_stats=link_stats, daily=daily, logs=logs)

@app.route('/logout')
def logout():
    session.clear()
    flash('تم تسجيل الخروج', 'info')
    return redirect(url_for('login'))

# ======================== قوالب HTML ========================
LOGIN_HTML = '''
<!DOCTYPE html>
<html dir="rtl" lang="ar">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>نظام الروابط التابعة - تسجيل الدخول</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
</head>
<body class="bg-light">
<div class="container mt-5">
    <div class="row justify-content-center">
        <div class="col-md-4">
            <div class="card shadow">
                <div class="card-header bg-primary text-white text-center">
                    <h4>🔗 نظام الروابط التابعة</h4>
                </div>
                <div class="card-body">
                    {% with messages = get_flashed_messages(with_categories=true) %}
                        {% for category, message in messages %}
                            <div class="alert alert-{{ category }}">{{ message }}</div>
                        {% endfor %}
                    {% endwith %}
                    <form method="POST">
                        <div class="mb-3">
                            <label class="form-label">اسم المستخدم</label>
                            <input type="text" name="username" class="form-control" required>
                        </div>
                        <div class="mb-3">
                            <label class="form-label">كلمة المرور</label>
                            <input type="password" name="password" class="form-control" required>
                        </div>
                        <button type="submit" class="btn btn-primary w-100">دخول</button>
                    </form>
                    <div class="mt-3 text-center text-muted small">
                        المستخدم الافتراضي: admin / admin123
                    </div>
                </div>
            </div>
        </div>
    </div>
</div>
</body>
</html>
'''

DASHBOARD_HTML = '''
<!DOCTYPE html>
<html dir="rtl" lang="ar">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>لوحة التحكم</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
</head>
<body>
<nav class="navbar navbar-expand-lg navbar-dark bg-dark">
    <div class="container">
        <a class="navbar-brand" href="#">🔗 الروابط التابعة</a>
        <button class="navbar-toggler" type="button" data-bs-toggle="collapse" data-bs-target="#navbarNav">
            <span class="navbar-toggler-icon"></span>
        </button>
        <div class="collapse navbar-collapse" id="navbarNav">
            <ul class="navbar-nav me-auto">
                <li class="nav-item"><a class="nav-link active" href="{{ url_for('dashboard') }}">الرئيسية</a></li>
                <li class="nav-item"><a class="nav-link" href="{{ url_for('list_links') }}">الروابط</a></li>
                <li class="nav-item"><a class="nav-link" href="{{ url_for('list_channels') }}">القنوات</a></li>
                <li class="nav-item"><a class="nav-link" href="{{ url_for('list_templates') }}">القوالب</a></li>
                <li class="nav-item"><a class="nav-link" href="{{ url_for('list_schedules') }}">الجدولة</a></li>
                <li class="nav-item"><a class="nav-link" href="{{ url_for('stats') }}">الإحصائيات</a></li>
            </ul>
            <span class="navbar-text text-white me-2">مرحباً {{ username }}</span>
            <a href="{{ url_for('logout') }}" class="btn btn-outline-light btn-sm">تسجيل خروج</a>
        </div>
    </div>
</nav>
<div class="container mt-4">
    <div class="row">
        <div class="col-md-3">
            <div class="card text-white bg-primary mb-3">
                <div class="card-body">
                    <h5 class="card-title">الروابط</h5>
                    <p class="card-text display-6">{{ links_count }}</p>
                </div>
            </div>
        </div>
        <div class="col-md-3">
            <div class="card text-white bg-success mb-3">
                <div class="card-body">
                    <h5 class="card-title">القنوات</h5>
                    <p class="card-text display-6">{{ channels_count }}</p>
                </div>
            </div>
        </div>
        <div class="col-md-3">
            <div class="card text-white bg-warning mb-3">
                <div class="card-body">
                    <h5 class="card-title">جدولة معلقة</h5>
                    <p class="card-text display-6">{{ pending_schedules }}</p>
                </div>
            </div>
        </div>
        <div class="col-md-3">
            <div class="card text-white bg-info mb-3">
                <div class="card-body">
                    <h5 class="card-title">إجمالي النقرات</h5>
                    <p class="card-text display-6">{{ total_clicks }}</p>
                </div>
            </div>
        </div>
    </div>
    <div class="alert alert-secondary">
        <strong>💡 ملاحظة:</strong> يمكنك إضافة الروابط والقنوات والقوالب، ثم جدولة إرسالها إلى تيليجرام في الوقت المحدد.
    </div>
</div>
<script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
</body>
</html>
'''

LINKS_HTML = '''
<!DOCTYPE html>
<html dir="rtl" lang="ar">
<head><meta charset="UTF-8"><title>الروابط</title>
<link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
</head>
<body>
<div class="container mt-4">
    <h2>🔗 إدارة الروابط</h2>
    {% with messages = get_flashed_messages(with_categories=true) %}
        {% for category, message in messages %}
            <div class="alert alert-{{ category }}">{{ message }}</div>
        {% endfor %}
    {% endwith %}
    <form method="POST" action="{{ url_for('add_link') }}" class="row g-3 mb-4">
        <div class="col-md-4"><input type="text" name="name" class="form-control" placeholder="اسم الرابط" required></div>
        <div class="col-md-4"><input type="url" name="url" class="form-control" placeholder="الرابط (https://...)" required></div>
        <div class="col-md-2"><input type="text" name="category" class="form-control" placeholder="التصنيف"></div>
        <div class="col-md-2"><button type="submit" class="btn btn-primary w-100">إضافة</button></div>
    </form>
    <table class="table table-striped">
        <thead><tr><th>#</th><th>الاسم</th><th>الرابط</th><th>التصنيف</th><th>النقرات</th><th>تاريخ الإضافة</th><th>إجراء</th></tr></thead>
        <tbody>
        {% for link in links %}
        <tr><td>{{ link.id }}</td><td>{{ link.name }}</td><td><a href="{{ link.url }}" target="_blank">{{ link.url }}</a></td><td>{{ link.category }}</td><td>{{ link.clicks }}</td><td>{{ link.created_at }}</td>
        <td><a href="{{ url_for('delete_link', id=link.id) }}" class="btn btn-sm btn-danger" onclick="return confirm('هل أنت متأكد؟')">حذف</a></td></tr>
        {% endfor %}
        </tbody>
    </table>
    <a href="{{ url_for('dashboard') }}" class="btn btn-secondary">رجوع</a>
</div>
<script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
</body>
</html>
'''

CHANNELS_HTML = '''
<!DOCTYPE html>
<html dir="rtl" lang="ar">
<head><meta charset="UTF-8"><title>القنوات</title>
<link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
</head>
<body>
<div class="container mt-4">
    <h2>📢 إدارة القنوات</h2>
    {% with messages = get_flashed_messages(with_categories=true) %}
        {% for category, message in messages %}
            <div class="alert alert-{{ category }}">{{ message }}</div>
        {% endfor %}
    {% endwith %}
    <form method="POST" action="{{ url_for('add_channel') }}" class="row g-3 mb-4">
        <div class="col-md-3"><input type="text" name="name" class="form-control" placeholder="اسم القناة" required></div>
        <div class="col-md-3"><input type="text" name="chat_id" class="form-control" placeholder="معرف القناة (مثل @channel)" required></div>
        <div class="col-md-4"><input type="text" name="bot_token" class="form-control" placeholder="توكن البوت" required></div>
        <div class="col-md-2"><button type="submit" class="btn btn-primary w-100">إضافة</button></div>
    </form>
    <table class="table table-striped">
        <thead><tr><th>#</th><th>الاسم</th><th>المعرف</th><th>التوكن</th><th>الحالة</th><th>إجراء</th></tr></thead>
        <tbody>
        {% for ch in channels %}
        <tr><td>{{ ch.id }}</td><td>{{ ch.name }}</td><td>{{ ch.chat_id }}</td><td>{{ ch.bot_token[:8] }}...</td><td>{{ 'نشط' if ch.is_active else 'غير نشط' }}</td>
        <td><a href="{{ url_for('delete_channel', id=ch.id) }}" class="btn btn-sm btn-danger" onclick="return confirm('حذف؟')">حذف</a></td></tr>
        {% endfor %}
        </tbody>
    </table>
    <a href="{{ url_for('dashboard') }}" class="btn btn-secondary">رجوع</a>
</div>
</body>
</html>
'''

TEMPLATES_HTML = '''
<!DOCTYPE html>
<html dir="rtl" lang="ar">
<head><meta charset="UTF-8"><title>القوالب</title>
<link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
</head>
<body>
<div class="container mt-4">
    <h2>📝 إدارة القوالب</h2>
    {% with messages = get_flashed_messages(with_categories=true) %}
        {% for category, message in messages %}
            <div class="alert alert-{{ category }}">{{ message }}</div>
        {% endfor %}
    {% endwith %}
    <form method="POST" action="{{ url_for('add_template') }}" class="row g-3 mb-4">
        <div class="col-md-3"><input type="text" name="name" class="form-control" placeholder="اسم القالب" required></div>
        <div class="col-md-6"><textarea name="content" class="form-control" rows="2" placeholder="محتوى الرسالة (يمكن استخدام {link} و {name})" required></textarea></div>
        <div class="col-md-3"><button type="submit" class="btn btn-primary w-100">إضافة</button></div>
    </form>
    <table class="table table-striped">
        <thead><tr><th>#</th><th>الاسم</th><th>المحتوى</th><th>تاريخ الإنشاء</th><th>إجراء</th></tr></thead>
        <tbody>
        {% for tpl in templates %}
        <tr><td>{{ tpl.id }}</td><td>{{ tpl.name }}</td><td>{{ tpl.content[:50] }}...</td><td>{{ tpl.created_at }}</td>
        <td><a href="{{ url_for('delete_template', id=tpl.id) }}" class="btn btn-sm btn-danger" onclick="return confirm('حذف؟')">حذف</a></td></tr>
        {% endfor %}
        </tbody>
    </table>
    <a href="{{ url_for('dashboard') }}" class="btn btn-secondary">رجوع</a>
</div>
</body>
</html>
'''

SCHEDULES_HTML = '''
<!DOCTYPE html>
<html dir="rtl" lang="ar">
<head><meta charset="UTF-8"><title>الجدولة</title>
<link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
</head>
<body>
<div class="container mt-4">
    <h2>⏰ جدولة الرسائل</h2>
    {% with messages = get_flashed_messages(with_categories=true) %}
        {% for category, message in messages %}
            <div class="alert alert-{{ category }}">{{ message }}</div>
        {% endfor %}
    {% endwith %}
    <form method="POST" action="{{ url_for('add_schedule') }}" class="row g-3 mb-4">
        <div class="col-md-3">
            <select name="link_id" class="form-select" required>
                <option value="">اختر رابط</option>
                {% for link in links %}<option value="{{ link.id }}">{{ link.name }}</option>{% endfor %}
            </select>
        </div>
        <div class="col-md-3">
            <select name="channel_id" class="form-select" required>
                <option value="">اختر قناة</option>
                {% for ch in channels %}<option value="{{ ch.id }}">{{ ch.name }}</option>{% endfor %}
            </select>
        </div>
        <div class="col-md-2">
            <select name="template_id" class="form-select">
                <option value="">بدون قالب</option>
                {% for tpl in templates %}<option value="{{ tpl.id }}">{{ tpl.name }}</option>{% endfor %}
            </select>
        </div>
        <div class="col-md-2">
            <input type="datetime-local" name="send_time" class="form-control" required>
        </div>
        <div class="col-md-2"><button type="submit" class="btn btn-success w-100">جدولة</button></div>
    </form>
    <table class="table table-striped">
        <thead><tr><th>#</th><th>الرابط</th><th>القناة</th><th>القالب</th><th>وقت الإرسال</th><th>الحالة</th><th>إجراء</th></tr></thead>
        <tbody>
        {% for s in schedules %}
        <tr>
            <td>{{ s.id }}</td><td>{{ s.link_name }}</td><td>{{ s.channel_name }}</td>
            <td>{{ s.template_name or '-' }}</td><td>{{ s.send_time }}</td>
            <td><span class="badge bg-{{ 'warning' if s.status=='pending' else 'success' if s.status=='sent' else 'danger' }}">{{ s.status }}</span></td>
            <td>{% if s.status=='pending' %}<a href="{{ url_for('cancel_schedule', id=s.id) }}" class="btn btn-sm btn-secondary">إلغاء</a>{% endif %}</td>
        </tr>
        {% endfor %}
        </tbody>
    </table>
    <a href="{{ url_for('dashboard') }}" class="btn btn-secondary">رجوع</a>
</div>
</body>
</html>
'''

STATS_HTML = '''
<!DOCTYPE html>
<html dir="rtl" lang="ar">
<head><meta charset="UTF-8"><title>الإحصائيات</title>
<link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
</head>
<body>
<div class="container mt-4">
    <h2>📊 الإحصائيات</h2>
    <div class="row">
        <div class="col-md-6">
            <h4>أكثر الروابط نقرات</h4>
            <ul class="list-group">
                {% for link in link_stats %}
                <li class="list-group-item d-flex justify-content-between">
                    <span>{{ link.name }}</span>
                    <span class="badge bg-primary rounded-pill">{{ link.clicks }} نقرة</span>
                </li>
                {% endfor %}
            </ul>
        </div>
        <div class="col-md-6">
            <h4>النشاط اليومي (آخر 7 أيام)</h4>
            <table class="table table-sm">
                <thead><tr><th>التاريخ</th><th>مرسلة</th><th>نقرات</th><th>قنوات</th></tr></thead>
                <tbody>
                {% for d in daily %}
                <tr><td>{{ d.date }}</td><td>{{ d.links_sent }}</td><td>{{ d.clicks }}</td><td>{{ d.channels_used }}</td></tr>
                {% endfor %}
                </tbody>
            </table>
        </div>
    </div>
    <h4 class="mt-4">آخر عمليات الإرسال</h4>
    <table class="table table-striped table-sm">
        <thead><tr><th>الوقت</th><th>الرابط</th><th>القناة</th><th>الحالة</th></tr></thead>
        <tbody>
        {% for log in logs %}
        <tr><td>{{ log.sent_at }}</td><td>{{ log.link_name or 'محذوف' }}</td><td>{{ log.channel_name or 'محذوف' }}</td>
        <td><span class="badge bg-{{ 'success' if log.status=='sent' else 'danger' }}">{{ log.status }}</span></td></tr>
        {% endfor %}
        </tbody>
    </table>
    <a href="{{ url_for('dashboard') }}" class="btn btn-secondary">رجوع</a>
</div>
</body>
</html>
'''

# ======================== تشغيل التطبيق ========================
if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(debug=False, host='0.0.0.0', port=port)
