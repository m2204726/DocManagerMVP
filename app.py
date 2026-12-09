import os
import sqlite3
import csv
import io
import time
import pandas as pd
import streamlit as st
from collections import defaultdict
from datetime import datetime
import uuid

# ==========================================
# КОНФИГУРАЦИЯ
# ==========================================
UPLOAD_DIR = "uploads"
MAX_FOLDER_DEPTH = 5
ALLOWED_EXTENSIONS = ['pdf', 'docx', 'xlsx', 'txt', 'png', 'jpg', 'jpeg', 'pptx', 'csv']
STATUS_CONFIG = {
    "Черновик": {"icon": "📝", "color": "#94a3b8"},
    "На согласовании": {"icon": "🔄", "color": "#f59e0b"},
    "Утвержден": {"icon": "✅", "color": "#10b981"},
    "Архив": {"icon": "📦", "color": "#6b7280"},
}

# ==========================================
# БАЗА ДАННЫХ
# ==========================================
DB_URL = os.getenv("DATABASE_URL")
if DB_URL and DB_URL.startswith("postgres"):
    import psycopg2
    def get_db():
        return psycopg2.connect(DB_URL)
else:
    def get_db():
        conn = sqlite3.connect("local_db.sqlite", check_same_thread=False, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA cache_size=-8000")
        return conn

def init_db():
    max_retries = 5
    for attempt in range(max_retries):
        try:
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute('''CREATE TABLE IF NOT EXISTS users
                (id INTEGER PRIMARY KEY, username TEXT UNIQUE, password TEXT, role TEXT)''')
            cursor.execute('''CREATE TABLE IF NOT EXISTS projects
                (id INTEGER PRIMARY KEY, name TEXT UNIQUE, color TEXT DEFAULT '#667eea', created_at TEXT)''')
            cursor.execute('''CREATE TABLE IF NOT EXISTS folders
                (id INTEGER PRIMARY KEY, project_id INTEGER, parent_folder_id INTEGER,
                 name TEXT, created_at TEXT, created_by TEXT)''')
            cursor.execute('''CREATE TABLE IF NOT EXISTS documents
                (id INTEGER PRIMARY KEY, project_id INTEGER, folder_id INTEGER,
                 name TEXT, tags TEXT, description TEXT, status TEXT DEFAULT 'Черновик',
                 created_by TEXT, created_at TEXT)''')
            cursor.execute('''CREATE TABLE IF NOT EXISTS versions
                (id INTEGER PRIMARY KEY, document_id INTEGER, version_num INTEGER,
                 file_path TEXT, uploaded_by TEXT, uploaded_at TEXT)''')
            cursor.execute('''CREATE TABLE IF NOT EXISTS activity_log
                (id INTEGER PRIMARY KEY, user TEXT, action TEXT,
                 document_name TEXT, project_name TEXT, folder_name TEXT, timestamp TEXT)''')
            migrations = [
                "ALTER TABLE projects ADD COLUMN color TEXT DEFAULT '#667eea'",
                "ALTER TABLE projects ADD COLUMN created_at TEXT",
                "ALTER TABLE documents ADD COLUMN folder_id INTEGER",
                "ALTER TABLE documents ADD COLUMN description TEXT",
                "ALTER TABLE documents ADD COLUMN status TEXT DEFAULT 'Черновик'",
            ]
            for migration in migrations:
                try:
                    cursor.execute(migration)
                except sqlite3.OperationalError:
                    pass
            cursor.execute("INSERT OR IGNORE INTO users (username, password, role) VALUES ('admin', '1234', 'admin')")
            cursor.execute("SELECT id FROM projects WHERE name='Общий проект'")
            if not cursor.fetchone():
                cursor.execute("INSERT INTO projects (name, color, created_at) VALUES ('Общий проект', '#667eea', ?)",
                               (datetime.now().isoformat(),))
            conn.commit()
            conn.close()
            return
        except sqlite3.OperationalError as e:
            if "locked" in str(e).lower() and attempt < max_retries - 1:
                time.sleep(0.5 * (attempt + 1))
                continue
            raise

os.makedirs(UPLOAD_DIR, exist_ok=True)
init_db()

# ==========================================
# СЕССИЯ
# ==========================================
if "logged_in" not in st.session_state:
    st.session_state.logged_in = False
    st.session_state.username = ""
if "current_view" not in st.session_state:
    st.session_state.current_view = "main"
if "current_project_id" not in st.session_state:
    st.session_state.current_project_id = None
if "current_folder_id" not in st.session_state:
    st.session_state.current_folder_id = None
if "sidebar_expanded" not in st.session_state:
    st.session_state.sidebar_expanded = set()
if "sidebar_last_project" not in st.session_state:
    st.session_state.sidebar_last_project = None
if "search_query" not in st.session_state:
    st.session_state.search_query = ""
if "filter_status" not in st.session_state:
    st.session_state.filter_status = "Все"
if "sort_by" not in st.session_state:
    st.session_state.sort_by = "updated_desc"
if "show_upload_form" not in st.session_state:
    st.session_state.show_upload_form = False
if "upload_form_context" not in st.session_state:
    st.session_state.upload_form_context = None

# ==========================================
# УТИЛИТЫ
# ==========================================
def db_execute_with_retry(sql, params=(), max_retries=3):
    """Выполняет SQL-запрос с повторными попытками при блокировке БД"""
    for attempt in range(max_retries):
        try:
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute(sql, params)
            conn.commit()
            last_id = cursor.lastrowid
            conn.close()
            return last_id
        except sqlite3.OperationalError as e:
            if "locked" in str(e).lower() and attempt < max_retries - 1:
                time.sleep(0.3 * (attempt + 1))
                continue
            raise
    return None

def log_activity(action, document_name=None, project_name=None, folder_name=None):
    max_retries = 3
    for attempt in range(max_retries):
        try:
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("""INSERT INTO activity_log (user, action, document_name, project_name, folder_name, timestamp)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (st.session_state.username, action, document_name, project_name, folder_name, datetime.now().isoformat()))
            conn.commit()
            conn.close()
            return
        except sqlite3.OperationalError as e:
            if "locked" in str(e).lower() and attempt < max_retries - 1:
                time.sleep(0.3 * (attempt + 1))
                continue
            try:
                conn.close()
            except:
                pass
            return

def get_folder_depth(folder_id):
    if folder_id is None:
        return 0
    conn = get_db()
    cursor = conn.cursor()
    depth = 0
    current_id = folder_id
    while current_id is not None and depth < 10:
        cursor.execute("SELECT parent_folder_id FROM folders WHERE id=?", (current_id,))
        result = cursor.fetchone()
        if result:
            current_id = result[0] if isinstance(result, tuple) else result['parent_folder_id']
            depth += 1
        else:
            break
    conn.close()
    return depth

def get_ancestor_path(folder_id):
    path = set()
    if folder_id is None:
        return path
    conn = get_db()
    cursor = conn.cursor()
    current = folder_id
    while current is not None:
        path.add(current)
        cursor.execute("SELECT parent_folder_id FROM folders WHERE id=?", (current,))
        res = cursor.fetchone()
        if res:
            current = res[0] if isinstance(res, tuple) else res['parent_folder_id']
        else:
            break
    conn.close()
    return path

def get_breadcrumb_chain(folder_id):
    chain = []
    if folder_id is None:
        return chain
    conn = get_db()
    cursor = conn.cursor()
    current = folder_id
    while current is not None:
        cursor.execute("SELECT id, name, parent_folder_id FROM folders WHERE id=?", (current,))
        res = cursor.fetchone()
        if res:
            fid = res[0] if isinstance(res, tuple) else res['id']
            fname = res[1] if isinstance(res, tuple) else res['name']
            pid = res[2] if isinstance(res, tuple) else res['parent_folder_id']
            chain.append((fid, fname))
            current = pid
        else:
            break
    conn.close()
    chain.reverse()
    return chain

def get_val(row, key, index=None):
    if isinstance(row, tuple):
        return row[index]
    return row[key]

def format_date(iso_str):
    if not iso_str:
        return "—"
    try:
        dt = datetime.fromisoformat(iso_str.replace('Z', '+00:00'))
        return dt.strftime("%d.%m.%Y %H:%M")
    except:
        return iso_str[:10] if iso_str else "—"

def get_file_icon(filename):
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    icons = {
        'pdf': '📕', 'docx': '📘', 'doc': '📘', 'xlsx': '📗', 'xls': '📗',
        'pptx': '📙', 'ppt': '📙', 'txt': '📄', 'csv': '📊',
        'png': '🖼️', 'jpg': '🖼️', 'jpeg': '🖼️',
    }
    return icons.get(ext, '📄')

def get_all_tags(project_id, folder_id=None):
    conn = get_db()
    cursor = conn.cursor()
    if folder_id:
        cursor.execute("SELECT tags FROM documents WHERE project_id=? AND folder_id=? AND tags IS NOT NULL AND tags != ''",
                       (project_id, folder_id))
    else:
        cursor.execute("SELECT tags FROM documents WHERE project_id=? AND tags IS NOT NULL AND tags != ''",
                       (project_id,))
    rows = cursor.fetchall()
    conn.close()
    tags_set = set()
    for row in rows:
        tags_str = row[0] if isinstance(row, tuple) else row['tags']
        if tags_str:
            for tag in tags_str.split(','):
                tag = tag.strip()
                if tag:
                    tags_set.add(tag)
    return sorted(tags_set)

# ==========================================
# ГЛОБАЛЬНЫЕ СТИЛИ (с поддержкой тёмной темы)
# ==========================================
def inject_global_styles():
    st.markdown("""
    <style>
    /* ===== CSS-ПЕРЕМЕННЫЕ ===== */
    :root, [data-theme="light"] {
        --bg-app: #f8fafc;
        --bg-card: #ffffff;
        --bg-card-hover: #f1f5f9;
        --bg-input: #ffffff;
        --bg-table-header: #f1f5f9;
        --bg-breadcrumb: #ffffff;
        --bg-expander: #ffffff;
        --text-primary: #1e293b;
        --text-secondary: #64748b;
        --text-muted: #94a3b8;
        --border-color: #e2e8f0;
        --divider-gradient: linear-gradient(to right, transparent, #e2e8f0, transparent);
        --shadow-sm: 0 1px 3px rgba(0,0,0,0.05);
        --shadow-md: 0 4px 12px rgba(0,0,0,0.08);
        --shadow-lg: 0 8px 16px rgba(0,0,0,0.1);
    }
    [data-theme="dark"] {
        --bg-app: #0f172a;
        --bg-card: #1e293b;
        --bg-card-hover: #334155;
        --bg-input: #1e293b;
        --bg-table-header: #334155;
        --bg-breadcrumb: #1e293b;
        --bg-expander: #1e293b;
        --text-primary: #f1f5f9;
        --text-secondary: #cbd5e1;
        --text-muted: #94a3b8;
        --border-color: #334155;
        --divider-gradient: linear-gradient(to right, transparent, #334155, transparent);
        --shadow-sm: 0 1px 3px rgba(0,0,0,0.3);
        --shadow-md: 0 4px 12px rgba(0,0,0,0.4);
        --shadow-lg: 0 8px 16px rgba(0,0,0,0.5);
    }

    /* ===== ОСНОВНОЙ ФОН ===== */
    .stApp { background-color: var(--bg-app) !important; }
    .main .block-container {
        padding-top: 1.5rem;
        padding-bottom: 2rem;
        max-width: 1300px;
    }
    h1, h2, h3, h4, h5, h6 { color: var(--text-primary) !important; }
    p, span, div, label { color: var(--text-primary); }
    .stMarkdown h2 { color: var(--text-primary) !important; font-weight: 600 !important; }
    .stMarkdown p { color: var(--text-secondary) !important; }

    /* ===== КАРТОЧКИ МЕТРИК ===== */
    div[data-testid="stMetric"] {
        background: var(--bg-card) !important;
        border: 1px solid var(--border-color) !important;
        border-radius: 12px !important;
        padding: 16px !important;
        box-shadow: var(--shadow-sm) !important;
    }
    div[data-testid="stMetric"] label {
        color: var(--text-secondary) !important;
        font-size: 13px !important;
    }
    div[data-testid="stMetric"] div[data-testid="stMetricValue"] {
        color: var(--text-primary) !important;
        font-size: 28px !important;
    }

    /* ===== КАРТОЧКИ ПРОЕКТОВ ===== */
    .project-card {
        background: var(--bg-card) !important;
        border-radius: 12px !important;
        padding: 20px !important;
        border: 1px solid var(--border-color) !important;
        box-shadow: var(--shadow-sm) !important;
        transition: transform 0.2s, box-shadow 0.2s !important;
        cursor: pointer !important;
        height: 100% !important;
    }
    .project-card:hover {
        transform: translateY(-2px) !important;
        box-shadow: var(--shadow-lg) !important;
    }
    .project-card h3 { color: var(--text-primary) !important; margin: 0 !important; }
    .project-card p { color: var(--text-secondary) !important; margin: 4px 0 0 0 !important; font-size: 13px !important; }

    /* ===== КАРТОЧКИ ПАПОК ===== */
    .folder-card {
        background: var(--bg-card) !important;
        border: 1px solid var(--border-color) !important;
        border-radius: 10px !important;
        padding: 16px !important;
        margin-bottom: 8px !important;
    }
    .folder-card-title {
        font-size: 16px !important;
        font-weight: 600 !important;
        color: var(--text-primary) !important;
    }
    .folder-card-sub {
        font-size: 12px !important;
        color: var(--text-secondary) !important;
        margin-top: 4px !important;
    }

    /* ===== СТАТУС-БЕЙДЖИ ===== */
    .status-badge {
        display: inline-block !important;
        padding: 3px 10px !important;
        border-radius: 12px !important;
        font-size: 12px !important;
        font-weight: 500 !important;
    }

    /* ===== ПОИСК ===== */
    .search-container {
        background: var(--bg-card) !important;
        border: 1px solid var(--border-color) !important;
        border-radius: 12px !important;
        padding: 16px 20px !important;
        margin-bottom: 16px !important;
    }

    /* ===== РАЗДЕЛИТЕЛЬ ===== */
    .section-divider {
        border: none !important;
        height: 1px !important;
        background: var(--divider-gradient) !important;
        margin: 24px 0 !important;
    }

    /* ===== SIDEBAR (тёмный всегда) ===== */
    section[data-testid="stSidebar"] {
        background: linear-gradient(180deg, #1e293b 0%, #334155 100%) !important;
    }
    section[data-testid="stSidebar"] .stMarkdown { color: #f1f5f9 !important; }
    section[data-testid="stSidebar"] h1,
    section[data-testid="stSidebar"] h2,
    section[data-testid="stSidebar"] h3 { color: #f1f5f9 !important; }

    div[data-testid="stSidebar"] button[kind="secondary"] {
        background: transparent !important;
        border: none !important;
        color: #cbd5e1 !important;
        text-align: left !important;
        padding: 8px 12px !important;
        min-height: auto !important;
        line-height: 1.4 !important;
        font-size: 14px !important;
        font-weight: 400 !important;
        border-radius: 8px !important;
        transition: all 0.15s !important;
    }
    div[data-testid="stSidebar"] button[kind="secondary"]:hover {
        background-color: rgba(255,255,255,0.1) !important;
        color: #ffffff !important;
    }
    div[data-testid="stSidebar"] button[kind="primary"] {
        background-color: rgba(102, 126, 234, 0.25) !important;
        border: none !important;
        border-left: 3px solid #667eea !important;
        color: #a5b4fc !important;
        text-align: left !important;
        padding: 8px 12px !important;
        min-height: auto !important;
        line-height: 1.4 !important;
        font-size: 14px !important;
        font-weight: 600 !important;
        border-radius: 8px !important;
    }
    div[data-testid="stSidebar"] button[kind="primary"]:hover {
        background-color: rgba(102, 126, 234, 0.35) !important;
    }
    div[data-testid="stSidebar"] .stColumns > div { padding: 0 !important; }

    /* ===== EXPANDER ===== */
    .streamlit-expanderHeader {
        background: var(--bg-expander) !important;
        border: 1px solid var(--border-color) !important;
        border-radius: 8px !important;
        padding: 12px 16px !important;
        font-weight: 500 !important;
        color: var(--text-primary) !important;
    }
    .streamlit-expanderHeader:hover {
        background: var(--bg-card-hover) !important;
    }
    .streamlit-expanderContent {
        background: var(--bg-card) !important;
        border: 1px solid var(--border-color) !important;
        border-top: none !important;
        border-radius: 0 0 8px 8px !important;
        padding: 16px !important;
    }

    /* ===== КНОПКИ ===== */
    button[kind="primary"] {
        background-color: #667eea !important;
        color: white !important;
        border: none !important;
        border-radius: 8px !important;
        padding: 8px 16px !important;
        font-weight: 500 !important;
        transition: all 0.2s !important;
    }
    button[kind="primary"]:hover {
        background-color: #5568d3 !important;
        transform: translateY(-1px) !important;
    }
    button[kind="secondary"] {
        background: var(--bg-card) !important;
        color: var(--text-primary) !important;
        border: 1px solid var(--border-color) !important;
        border-radius: 8px !important;
        padding: 8px 16px !important;
        transition: all 0.2s !important;
    }
    button[kind="secondary"]:hover {
        background: var(--bg-card-hover) !important;
        border-color: var(--text-muted) !important;
    }

    /* ===== ПОЛЯ ВВОДА ===== */
    input[type="text"], input[type="password"], textarea, select {
        background: var(--bg-input) !important;
        color: var(--text-primary) !important;
        border: 1px solid var(--border-color) !important;
        border-radius: 8px !important;
        padding: 8px 12px !important;
    }
    input[type="text"]:focus, input[type="password"]:focus, textarea:focus, select:focus {
        border-color: #667eea !important;
        outline: none !important;
    }

    /* ===== ТАБЛИЦА ДОКУМЕНТОВ ===== */
    .doc-table {
        width: 100% !important;
        border-collapse: separate !important;
        border-spacing: 0 !important;
    }
    .doc-table th {
        background: var(--bg-table-header) !important;
        padding: 10px 12px !important;
        text-align: left !important;
        font-size: 12px !important;
        text-transform: uppercase !important;
        color: var(--text-secondary) !important;
        font-weight: 600 !important;
        letter-spacing: 0.5px !important;
    }
    .doc-table td {
        padding: 12px !important;
        border-bottom: 1px solid var(--border-color) !important;
        color: var(--text-primary) !important;
    }
    .doc-table tr:hover td { background: var(--bg-card-hover) !important; }

    /* ===== ЗАГОЛОВОК ПРОЕКТА/ПАПКИ ===== */
    .project-header {
        padding: 24px !important;
        border-radius: 12px !important;
        color: white !important;
        margin-bottom: 20px !important;
        box-shadow: var(--shadow-md) !important;
    }
    .project-header h2 { margin: 0 !important; color: white !important; }
    .project-header p { margin: 8px 0 0 0 !important; opacity: 0.9 !important; color: white !important; }

    /* ===== ХЛЕБНЫЕ КРОШКИ ===== */
    .breadcrumb-bar {
        background: var(--bg-breadcrumb) !important;
        border: 1px solid var(--border-color) !important;
        border-radius: 8px !important;
        padding: 10px 16px !important;
        margin-bottom: 20px !important;
        font-size: 14px !important;
        color: var(--text-secondary) !important;
    }

    /* ===== ЛОГИН ===== */
    .login-wrapper {
        max-width: 420px !important;
        margin: 80px auto !important;
        padding: 40px !important;
        background: var(--bg-card) !important;
        border-radius: 16px !important;
        box-shadow: var(--shadow-md) !important;
        border: 1px solid var(--border-color) !important;
    }
    .login-wrapper h2, .login-wrapper h4 { color: var(--text-primary) !important; }

    /* ===== ПРОГРЕСС-БАРЫ ===== */
    .progress-bar-bg {
        background: var(--border-color) !important;
        border-radius: 4px !important;
        height: 8px !important;
    }
    .progress-bar-fill {
        border-radius: 4px !important;
        height: 100% !important;
    }

    /* ===== УВЕДОМЛЕНИЯ ===== */
    .stAlert {
        background: var(--bg-card) !important;
        border: 1px solid var(--border-color) !important;
        border-radius: 8px !important;
        color: var(--text-primary) !important;
    }
    </style>
    """, unsafe_allow_html=True)

# ==========================================
# АВТОРИЗАЦИЯ
# ==========================================
def login():
    st.markdown("""
    <style>
    .login-wrapper {
        max-width: 420px;
        margin: 80px auto;
        padding: 40px;
        background: white;
        border-radius: 16px;
        box-shadow: 0 4px 24px rgba(0,0,0,0.08);
    }
    </style>
    """, unsafe_allow_html=True)
    col1, col2, col3 = st.columns([1, 2, 1])
    with col2:
        st.markdown("## 📁 DocManager")
        st.markdown("##### Система управления документами")
        st.markdown("---")
        st.markdown("#### Вход в систему")
        user = st.text_input("Логин", placeholder="admin")
        pwd = st.text_input("Пароль", type="password", placeholder="••••")
        if st.button("Войти", use_container_width=True, type="primary"):
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM users WHERE username=? AND password=?", (user, pwd))
            result = cursor.fetchone()
            conn.close()
            if result:
                st.session_state.logged_in = True
                st.session_state.username = user
                st.rerun()
            else:
                st.error("Неверный логин или пароль")
        st.markdown("---")
        st.caption("Демо-доступ: **admin** / **1234**")

# ==========================================
# SIDEBAR
# ==========================================
def render_sidebar():
    st.sidebar.markdown("### 📁 DocManager")
    st.sidebar.markdown(f"Пользователь: {st.session_state.username}")
    st.sidebar.markdown("---")
    if st.sidebar.button("🏠  Главная", use_container_width=True):
        st.session_state.current_view = "main"
        st.session_state.current_project_id = None
        st.session_state.current_folder_id = None
        st.session_state.search_query = ""
        st.rerun()
    if st.sidebar.button("📊  Статистика", use_container_width=True):
        st.session_state.current_view = "stats"
        st.rerun()
    st.sidebar.markdown("---")
    if st.session_state.current_view in ["project", "folder"]:
        st.sidebar.markdown("##### 📂 Навигация")
        conn = get_db()
        cursor = conn.cursor()
        if st.session_state.current_view == "folder":
            cursor.execute("SELECT project_id FROM folders WHERE id=?",
                           (st.session_state.current_folder_id,))
            project_id = cursor.fetchone()[0]
        else:
            project_id = st.session_state.current_project_id
        if st.session_state.sidebar_last_project != project_id:
            st.session_state.sidebar_expanded = set()
            st.session_state.sidebar_last_project = project_id
        cursor.execute("SELECT id, name, parent_folder_id FROM folders WHERE project_id=? ORDER BY name",
                       (project_id,))
        all_folders = cursor.fetchall()
        conn.close()
        children_map = defaultdict(list)
        for f in all_folders:
            fid = get_val(f, 'id', 0)
            fname = get_val(f, 'name', 1)
            pid = get_val(f, 'parent_folder_id', 2)
            children_map[pid].append((fid, fname))
        ancestor_ids = get_ancestor_path(st.session_state.current_folder_id)
        for aid in ancestor_ids:
            st.session_state.sidebar_expanded.add(aid)
        def draw_tree(parent_id, depth=0):
            children = children_map.get(parent_id, [])
            if not children:
                return
            for fid, fname in children:
                is_current = (st.session_state.current_folder_id == fid)
                has_children = len(children_map.get(fid, [])) > 0
                is_expanded = fid in st.session_state.sidebar_expanded
                icon = "📂" if (is_current or is_expanded) else "📁"
                button_type = "primary" if is_current else "secondary"
                base_label = f"{icon} {fname}"
                if has_children:
                    arrow = "▾" if is_expanded else "▸"
                    display_label = f"{base_label}  {arrow}"
                else:
                    display_label = base_label
                if depth > 0:
                    indent_ratio = min(depth * 0.07, 0.35)
                    col_indent, col_content = st.sidebar.columns([indent_ratio, 1 - indent_ratio])
                else:
                    col_content = st.sidebar.container()
                with col_content:
                    if st.button(
                        display_label,
                        key=f"nav_tree_{fid}",
                        use_container_width=True,
                        type=button_type
                    ):
                        if is_expanded:
                            st.session_state.sidebar_expanded.discard(fid)
                        else:
                            st.session_state.sidebar_expanded.add(fid)
                        st.session_state.current_view = "folder"
                        st.session_state.current_folder_id = fid
                        st.session_state.search_query = ""
                        st.rerun()
                if is_expanded:
                    draw_tree(fid, depth + 1)
        draw_tree(None)
    st.sidebar.markdown("---")
    st.sidebar.markdown("---")
    if st.sidebar.button("🚪  Выйти", use_container_width=True):
        for key in list(st.session_state.keys()):
            del st.session_state[key]
        st.session_state.logged_in = False
        st.rerun()

# ==========================================
# BREADCRUMBS
# ==========================================
def render_breadcrumbs(project_name=None, folder_id=None):
    parts = ["🏠 Главная"]
    if project_name:
        parts.append(f"📁 {project_name}")
    if folder_id:
        chain = get_breadcrumb_chain(folder_id)
        for fid, fname in chain:
            parts.append(f"📂 {fname}")
    breadcrumb_html = " &nbsp;→&nbsp; ".join(parts)
    st.markdown(f"""
    <div class="breadcrumb-bar">
        {breadcrumb_html}
    </div>
    """, unsafe_allow_html=True)

# ==========================================
# ПОИСК И ФИЛЬТРЫ
# ==========================================
def render_search_filters(project_id, folder_id=None):
    st.markdown("#### 🔍 Поиск и фильтры")
    col1, col2, col3 = st.columns([2, 1, 1])
    with col1:
        search = st.text_input(
            "Поиск по названию и тегам",
            value=st.session_state.search_query,
            placeholder="Введите название документа или тег...",
            label_visibility="collapsed",
            key="search_input"
        )
        st.session_state.search_query = search
    with col2:
        status_options = ["Все"] + list(STATUS_CONFIG.keys())
        filter_status = st.selectbox(
            "Статус",
            options=status_options,
            index=status_options.index(st.session_state.filter_status) if st.session_state.filter_status in status_options else 0,
            label_visibility="collapsed",
            key="filter_status_select"
        )
        st.session_state.filter_status = filter_status
    with col3:
        sort_options = {
            "updated_desc": "📅 Новые сначала",
            "updated_asc": "📅 Старые сначала",
            "name_asc": "🔤 По названию А-Я",
            "name_desc": "🔤 По названию Я-А",
            "versions_desc": "📊 По версиям ↓",
        }
        sort_by = st.selectbox(
            "Сортировка",
            options=list(sort_options.keys()),
            format_func=lambda x: sort_options[x],
            index=list(sort_options.keys()).index(st.session_state.sort_by) if st.session_state.sort_by in sort_options else 0,
            label_visibility="collapsed",
            key="sort_select"
        )
        st.session_state.sort_by = sort_by
    all_tags = get_all_tags(project_id, folder_id)
    if all_tags:
        st.markdown("**Популярные теги:**")
        tag_cols = st.columns(min(len(all_tags), 8))
        for idx, tag in enumerate(all_tags[:8]):
            with tag_cols[idx]:
                if st.button(f"🏷️ {tag}", key=f"tag_filter_{tag}", use_container_width=True):
                    st.session_state.search_query = tag
                    st.rerun()
    active_filters = []
    if search:
        active_filters.append(f"🔍 \"{search}\"")
    if filter_status != "Все":
        active_filters.append(f"{STATUS_CONFIG[filter_status]['icon']} {filter_status}")
    if active_filters:
        st.markdown(f"**Активные фильтры:** {' | '.join(active_filters)}")
        if st.button("✕ Сбросить фильтры", key="reset_filters"):
            st.session_state.search_query = ""
            st.session_state.filter_status = "Все"
            st.session_state.sort_by = "updated_desc"
            st.session_state.search_input = ""
            st.session_state.filter_status_select = "Все"
            st.session_state.sort_select = "updated_desc"
            st.rerun()

def filter_documents(docs, search_query, filter_status, sort_by):
    filtered = []
    for doc in docs:
        doc_name = get_val(doc, 'name', 1)
        doc_tags = get_val(doc, 'tags', 4) or ""
        doc_status = get_val(doc, 'status', 2)
        if search_query:
            query_lower = search_query.lower()
            name_match = query_lower in doc_name.lower()
            tags_match = any(query_lower in tag.strip().lower() for tag in doc_tags.split(','))
            desc_match = query_lower in (get_val(doc, 'description', 3) or "").lower()
            if not (name_match or tags_match or desc_match):
                continue
        if filter_status != "Все" and doc_status != filter_status:
            continue
        filtered.append(doc)
    if sort_by == "updated_desc":
        filtered.sort(key=lambda d: get_val(d, 'updated', 6) or "", reverse=True)
    elif sort_by == "updated_asc":
        filtered.sort(key=lambda d: get_val(d, 'updated', 6) or "")
    elif sort_by == "name_asc":
        filtered.sort(key=lambda d: get_val(d, 'name', 1).lower())
    elif sort_by == "name_desc":
        filtered.sort(key=lambda d: get_val(d, 'name', 1).lower(), reverse=True)
    elif sort_by == "versions_desc":
        filtered.sort(key=lambda d: get_val(d, 'version', 5) or 0, reverse=True)
    return filtered

# ==========================================
# КАРТОЧКА ДОКУМЕНТА
# ==========================================
def render_document_card(doc, context_project_name, context_folder_name=None):
    doc_id = get_val(doc, 'id', 0)
    doc_name = get_val(doc, 'name', 1)
    doc_status = get_val(doc, 'status', 2)
    doc_description = get_val(doc, 'description', 3)
    doc_tags = get_val(doc, 'tags', 4)
    doc_version = get_val(doc, 'version', 5)
    doc_updated = get_val(doc, 'updated', 6)
    status_cfg = STATUS_CONFIG.get(doc_status, {"icon": "📄", "color": "#94a3b8"})

    with st.expander(
        f"{get_file_icon(doc_name)} **{doc_name}** &nbsp;•&nbsp; "
        f"{status_cfg['icon']} {doc_status} &nbsp;•&nbsp; "
        f"_v{doc_version} · {format_date(doc_updated)}_",
        expanded=False
    ):
        meta_col1, meta_col2 = st.columns(2)
        with meta_col1:
            if doc_description:
                st.markdown(f"**📝 Описание:** {doc_description}")
            if doc_tags:
                tags_html = " ".join([
                    f"<span style='background:#e0e7ff; color:#4338ca; padding:2px 8px; "
                    f"border-radius:10px; font-size:12px; margin-right:4px;'>🏷️ {t.strip()}</span>"
                    for t in doc_tags.split(',') if t.strip()
                ])
                st.markdown(f"**Теги:** {tags_html}", unsafe_allow_html=True)
            st.markdown(f"**📅 Обновлено:** {format_date(doc_updated)}")
        with meta_col2:
            st.markdown(f"**📊 Версий:** {doc_version}")
            st.markdown(f"**📌 Статус:** {status_cfg['icon']} {doc_status}")
        st.markdown("---")
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""SELECT id, version_num, file_path, uploaded_by, uploaded_at
                          FROM versions WHERE document_id=? ORDER BY version_num DESC""", (doc_id,))
        versions = cursor.fetchall()
        conn.close()
        if versions:
            st.markdown("**📜 История версий:**")
            for ver in versions:
                ver_id = get_val(ver, 'id', 0)
                ver_num = get_val(ver, 'version_num', 1)
                f_path = get_val(ver, 'file_path', 2)
                author = get_val(ver, 'uploaded_by', 3)
                date = get_val(ver, 'uploaded_at', 4)
                vcol1, vcol2, vcol3, vcol4 = st.columns([1, 2, 2, 2])
                with vcol1:
                    st.markdown(f"**v{ver_num}**")
                with vcol2:
                    st.caption(f"👤 {author}")
                with vcol3:
                    st.caption(f"📅 {format_date(date)}")
                with vcol4:
                    if os.path.exists(f_path):
                        with open(f_path, "rb") as file:
                            file_bytes = file.read()
                        st.download_button(
                            label=f"⬇️ Скачать v{ver_num}",
                            data=file_bytes,
                            file_name=f"{doc_name}_v{ver_num}.{f_path.split('.')[-1]}",
                            mime="application/octet-stream",
                            key=f"dl_{doc_id}_{ver_id}",
                            use_container_width=True
                        )
        st.markdown("---")
        st.markdown("**📤 Загрузить новую версию**")
        st.caption("Файл сохранится как следующая версия. Название, теги и описание останутся прежними.")
        new_version_file = st.file_uploader(
            "Выберите файл для новой версии",
            type=ALLOWED_EXTENSIONS,
            key=f"new_ver_uploader_{doc_id}"
        )
        if new_version_file and st.button(
            f"⬆️ Добавить как v{doc_version + 1}",
            key=f"upload_new_ver_{doc_id}",
            type="primary",
            use_container_width=True
        ):
            file_ext = new_version_file.name.split('.')[-1]
            unique_filename = f"{uuid.uuid4().hex}.{file_ext}"
            file_path = os.path.join(UPLOAD_DIR, unique_filename)
            with open(file_path, "wb") as f:
                f.write(new_version_file.getbuffer())
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("INSERT INTO versions (document_id, version_num, file_path, uploaded_by, uploaded_at) VALUES (?, ?, ?, ?, ?)",
                           (doc_id, doc_version + 1, file_path, st.session_state.username, datetime.now().isoformat()))
            conn.commit()
            log_activity(f"загрузил версию {doc_version + 1}",
                        document_name=doc_name,
                        project_name=context_project_name,
                        folder_name=context_folder_name)
            conn.close()
            st.success(f"✅ Добавлена версия {doc_version + 1}")
            st.rerun()
        st.markdown("---")
        st.markdown("**⚙️ Управление документом**")
        act_col1, act_col2 = st.columns(2)
        with act_col1:
            new_status = st.selectbox(
                "Статус",
                options=list(STATUS_CONFIG.keys()),
                index=list(STATUS_CONFIG.keys()).index(doc_status) if doc_status in STATUS_CONFIG else 0,
                key=f"status_change_{doc_id}"
            )
            new_name = st.text_input("Название", value=doc_name, key=f"rename_{doc_id}")
            new_tags = st.text_input("Теги (через запятую)", value=doc_tags or "", key=f"tags_{doc_id}")
            new_description = st.text_area("Описание", value=doc_description or "", key=f"desc_{doc_id}")
            if st.button("💾 Сохранить изменения", key=f"save_meta_{doc_id}", use_container_width=True, type="primary"):
                name_changed = new_name.strip() and new_name.strip() != doc_name
                tags_changed = (new_tags or "") != (doc_tags or "")
                desc_changed = (new_description or "") != (doc_description or "")
                status_changed = new_status != doc_status
                if not (name_changed or tags_changed or desc_changed or status_changed):
                    st.info("Ничего не изменилось")
                else:
                    conn = get_db()
                    cursor = conn.cursor()
                    cursor.execute("""UPDATE documents SET name=?, tags=?, description=?, status=? WHERE id=?""",
                                   (new_name.strip() or doc_name, new_tags, new_description, new_status, doc_id))
                    conn.commit()
                    changes = []
                    if name_changed:
                        changes.append(f"переименовал '{doc_name}' → '{new_name.strip()}'")
                    if tags_changed:
                        changes.append("обновил теги")
                    if desc_changed:
                        changes.append("обновил описание")
                    if status_changed:
                        changes.append(f"изменил статус на '{new_status}'")
                    log_activity(", ".join(changes),
                                document_name=doc_name,
                                project_name=context_project_name,
                                folder_name=context_folder_name)
                    conn.close()
                    st.success("✅ Изменения сохранены")
                    st.rerun()
        with act_col2:
            st.markdown("<br>", unsafe_allow_html=True)
            if st.button(f"🗑️ Удалить документ", key=f"del_doc_{doc_id}", type="secondary", use_container_width=True):
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("SELECT file_path FROM versions WHERE document_id=?", (doc_id,))
                files = cursor.fetchall()
                for f in files:
                    f_path = get_val(f, 'file_path', 0)
                    if os.path.exists(f_path):
                        os.remove(f_path)
                cursor.execute("DELETE FROM versions WHERE document_id=?", (doc_id,))
                cursor.execute("DELETE FROM documents WHERE id=?", (doc_id,))
                conn.commit()
                log_activity("удалил документ", document_name=doc_name,
                            project_name=context_project_name, folder_name=context_folder_name)
                conn.close()
                st.success(f"Документ '{doc_name}' удалён!")
                st.rerun()

# ==========================================
# ФОРМА ЗАГРУЗКИ
# ==========================================
def render_upload_form(project_id, folder_id, project_name, folder_name=None):
    with st.form(f"upload_form_{folder_id or 'root'}", clear_on_submit=True):
        st.markdown("##### 📤 Загрузить документ")
        col1, col2 = st.columns(2)
        with col1:
            doc_name = st.text_input("Название документа *")
            tags = st.text_input("Теги (через запятую)", placeholder="отчет, финансы, 2024")
            description = st.text_area("Описание", placeholder="Краткое описание документа...")
            status = st.selectbox("Статус", list(STATUS_CONFIG.keys()))
        with col2:
            uploaded_file = st.file_uploader("Выберите файл", type=ALLOWED_EXTENSIONS)
            st.caption(f"Поддерживаемые форматы: {', '.join(ALLOWED_EXTENSIONS)}")
        submitted = st.form_submit_button("📤 Загрузить документ", use_container_width=True, type="primary")
        if submitted:
            if not doc_name.strip():
                st.error("Укажите название документа!")
            elif not uploaded_file:
                st.error("Выберите файл для загрузки!")
            else:
                conn = get_db()
                cursor = conn.cursor()
                if folder_id:
                    cursor.execute("SELECT id FROM documents WHERE name=? AND folder_id=?",
                                   (doc_name.strip(), folder_id))
                else:
                    cursor.execute("SELECT id FROM documents WHERE name=? AND project_id=? AND folder_id IS NULL",
                                   (doc_name.strip(), project_id))
                doc = cursor.fetchone()
                file_ext = uploaded_file.name.split('.')[-1]
                unique_filename = f"{uuid.uuid4().hex}.{file_ext}"
                file_path = os.path.join(UPLOAD_DIR, unique_filename)
                with open(file_path, "wb") as f:
                    f.write(uploaded_file.getbuffer())
                if doc:
                    doc_id = get_val(doc, 'id', 0)
                    cursor.execute("SELECT MAX(version_num) FROM versions WHERE document_id=?", (doc_id,))
                    res = cursor.fetchone()
                    max_ver = (res[0] if isinstance(res, tuple) else res['MAX(version_num)']) or 0
                    new_ver = max_ver + 1
                    cursor.execute("INSERT INTO versions (document_id, version_num, file_path, uploaded_by, uploaded_at) VALUES (?, ?, ?, ?, ?)",
                                   (doc_id, new_ver, file_path, st.session_state.username, datetime.now().isoformat()))
                    st.success(f"✅ Добавлена версия {new_ver} документа '{doc_name}'")
                    log_activity("загрузил новую версию", document_name=doc_name,
                                project_name=project_name, folder_name=folder_name)
                else:
                    if folder_id:
                        cursor.execute("""INSERT INTO documents (project_id, folder_id, name, tags, description, status, created_by, created_at)
                                          VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                                       (project_id, folder_id, doc_name.strip(), tags, description, status,
                                        st.session_state.username, datetime.now().isoformat()))
                    else:
                        cursor.execute("""INSERT INTO documents (project_id, folder_id, name, tags, description, status, created_by, created_at)
                                          VALUES (?, NULL, ?, ?, ?, ?, ?, ?)""",
                                       (project_id, doc_name.strip(), tags, description, status,
                                        st.session_state.username, datetime.now().isoformat()))
                    doc_id = cursor.lastrowid
                    cursor.execute("INSERT INTO versions (document_id, version_num, file_path, uploaded_by, uploaded_at) VALUES (?, ?, ?, ?, ?)",
                                   (doc_id, 1, file_path, st.session_state.username, datetime.now().isoformat()))
                    st.success(f"✅ Документ '{doc_name.strip()}' создан!")
                    log_activity("загрузил документ", document_name=doc_name.strip(),
                                project_name=project_name, folder_name=folder_name)
                conn.commit()
                conn.close()
                st.session_state.show_upload_form = False
                st.rerun()

# ==========================================
# ЗАГРУЗКА ПО КНОПКЕ
# ==========================================
def render_upload_section(project_id, folder_id, project_name, folder_name=None):
    context = f"{project_id}_{folder_id if folder_id else 'root'}"
    if st.session_state.upload_form_context != context:
        st.session_state.upload_form_context = context
        st.session_state.show_upload_form = False
    is_open = st.session_state.show_upload_form
    label = "✕ Скрыть форму загрузки" if is_open else "📤 Загрузить документ"
    if st.button(
        label,
        key=f"toggle_upload_{context}",
        type="secondary" if is_open else "primary",
    ):
        st.session_state.show_upload_form = not is_open
        is_open = st.session_state.show_upload_form
    if is_open:
        render_upload_form(project_id, folder_id, project_name, folder_name)

# ==========================================
# ЭКРАН: ГЛАВНАЯ
# ==========================================
def render_main_screen():
    st.markdown("## 📁 Хранилище документов")
    st.markdown("Добро пожаловать в систему управления документами. Выберите проект для начала работы.")
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    with st.expander("➕ Создать новый проект", expanded=False):
        col1, col2 = st.columns([3, 1])
        with col1:
            new_proj_name = st.text_input("Название проекта", key="new_proj_name")
        with col2:
            proj_color = st.color_picker("Цвет", value="#667eea", key="new_proj_color")
        if st.button("🚀 Создать проект", use_container_width=True, type="primary"):
            if new_proj_name.strip():
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("SELECT name FROM projects WHERE name=?", (new_proj_name.strip(),))
                if cursor.fetchone():
                    st.error("Проект с таким названием уже существует!")
                else:
                    cursor.execute("INSERT INTO projects (name, color, created_at) VALUES (?, ?, ?)",
                                   (new_proj_name.strip(), proj_color, datetime.now().isoformat()))
                    conn.commit()
                    log_activity("создал проект", project_name=new_proj_name.strip())
                    conn.close()
                    st.success(f"✅ Проект '{new_proj_name.strip()}' создан!")
                    st.rerun()
            else:
                st.warning("Введите название проекта")
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM projects")
    total_projects = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM documents")
    total_docs = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM folders")
    total_folders = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM versions")
    total_versions = cursor.fetchone()[0]
    conn.close()
    mcol1, mcol2, mcol3, mcol4 = st.columns(4)
    with mcol1:
        st.metric("📁 Проектов", total_projects)
    with mcol2:
        st.metric("📂 Папок", total_folders)
    with mcol3:
        st.metric("📄 Документов", total_docs)
    with mcol4:
        st.metric("📊 Версий", total_versions)
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT p.id, p.name, p.color, p.created_at,
               COUNT(DISTINCT d.id) as doc_count,
               COUNT(DISTINCT f.id) as folder_count,
               MAX(v.uploaded_at) as last_update
        FROM projects p
        LEFT JOIN documents d ON p.id = d.project_id
        LEFT JOIN folders f ON p.id = f.project_id
        LEFT JOIN versions v ON d.id = v.document_id
        GROUP BY p.id
        ORDER BY last_update DESC
    """)
    projects = cursor.fetchall()
    conn.close()
    if projects:
        st.subheader("📊 Ваши проекты")
        for proj in projects:
            proj_id = get_val(proj, 'id', 0)
            proj_name = get_val(proj, 'name', 1)
            proj_color = get_val(proj, 'color', 2)
            doc_count = get_val(proj, 'doc_count', 4)
            folder_count = get_val(proj, 'folder_count', 5)
            last_update = get_val(proj, 'last_update', 6)
            st.markdown(f"""
            <div class="project-card" style="border-left: 4px solid {proj_color}; margin-bottom: 12px;">
                <div style="display: flex; justify-content: space-between; align-items: center;">
                    <div>
                        <h3>📁 {proj_name}</h3>
                        <p>📄 {doc_count} документов &nbsp;·&nbsp; 📂 {folder_count} папок &nbsp;·&nbsp; 📅 Обновлено: {format_date(last_update)}</p>
                    </div>
                </div>
            </div>
            """, unsafe_allow_html=True)
            col_open, col_manage = st.columns([1, 5])
            with col_open:
                if st.button(f"📂 Открыть", key=f"open_proj_{proj_id}", use_container_width=True, type="primary"):
                    st.session_state.current_view = "project"
                    st.session_state.current_project_id = proj_id
                    st.session_state.current_folder_id = None
                    st.session_state.search_query = ""
                    st.rerun()
            with col_manage:
                with st.expander("⚙️ Управление проектом"):
                    mc1, mc2, mc3 = st.columns(3)
                    with mc1:
                        new_name = st.text_input("Новое название", value=proj_name, key=f"rename_proj_{proj_id}")
                    with mc2:
                        new_color = st.color_picker("Новый цвет", value=proj_color or "#667eea", key=f"color_proj_{proj_id}")
                    with mc3:
                        st.markdown("<br>", unsafe_allow_html=True)
                        if st.button("💾 Сохранить", key=f"save_proj_{proj_id}", use_container_width=True):
                            if new_name.strip() and new_name.strip() != proj_name:
                                conn = get_db()
                                cursor = conn.cursor()
                                cursor.execute("UPDATE projects SET name=?, color=? WHERE id=?",
                                               (new_name.strip(), new_color, proj_id))
                                conn.commit()
                                log_activity("обновил проект", project_name=new_name.strip())
                                conn.close()
                                st.success("Проект обновлён!")
                                st.rerun()
                    if st.button(f"🗑️ Удалить проект '{proj_name}'", key=f"del_proj_{proj_id}", type="secondary"):
                        conn = get_db()
                        cursor = conn.cursor()
                        cursor.execute("SELECT file_path FROM versions v JOIN documents d ON v.document_id=d.id WHERE d.project_id=?", (proj_id,))
                        files = cursor.fetchall()
                        for f in files:
                            f_path = get_val(f, 'file_path', 0)
                            if os.path.exists(f_path):
                                os.remove(f_path)
                        cursor.execute("DELETE FROM versions WHERE document_id IN (SELECT id FROM documents WHERE project_id=?)", (proj_id,))
                        cursor.execute("DELETE FROM documents WHERE project_id=?", (proj_id,))
                        cursor.execute("DELETE FROM folders WHERE project_id=?", (proj_id,))
                        cursor.execute("DELETE FROM projects WHERE id=?", (proj_id,))
                        conn.commit()
                        log_activity("удалил проект", project_name=proj_name)
                        conn.close()
                        st.success(f"Проект '{proj_name}' удалён!")
                        st.rerun()
            st.markdown("")
    else:
        st.info("Пока нет проектов. Создайте первый проект выше! 🚀")
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    st.subheader("📈 Последняя активность")
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""SELECT user, action, document_name, project_name, folder_name, timestamp
                      FROM activity_log ORDER BY timestamp DESC LIMIT 15""")
    activities = cursor.fetchall()
    conn.close()
    if activities:
        for act in activities:
            user = get_val(act, 'user', 0)
            action = get_val(act, 'action', 1)
            doc_name = get_val(act, 'document_name', 2)
            proj_name = get_val(act, 'project_name', 3)
            timestamp = get_val(act, 'timestamp', 5)
            text = f"**{user}** {action}"
            if doc_name:
                text += f" «{doc_name}»"
            if proj_name:
                text += f" в проекте «{proj_name}»"
            text += f" — _{format_date(timestamp)}_"
            st.markdown(f"• {text}")
    else:
        st.info("Пока нет активности")

# ==========================================
# ЭКРАН: ПРОЕКТ
# ==========================================
def render_project_screen():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT name, color FROM projects WHERE id=?", (st.session_state.current_project_id,))
    project = cursor.fetchone()
    conn.close()
    if not project:
        st.error("Проект не найден")
        st.session_state.current_view = "main"
        st.rerun()
        return
    proj_name = get_val(project, 'name', 0)
    proj_color = get_val(project, 'color', 1)
    st.markdown(f"""
    <div class="project-header" style="background: linear-gradient(135deg, {proj_color} 0%, {proj_color}cc 100%);">
        <h2>📁 {proj_name}</h2>
        <p>Управление документами проекта</p>
    </div>
    """, unsafe_allow_html=True)
    render_breadcrumbs(project_name=proj_name)
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM folders WHERE project_id=?", (st.session_state.current_project_id,))
    folder_count = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM documents WHERE project_id=?", (st.session_state.current_project_id,))
    doc_count = cursor.fetchone()[0]
    cursor.execute("""SELECT COUNT(*) FROM versions v
                      JOIN documents d ON v.document_id=d.id WHERE d.project_id=?""",
                   (st.session_state.current_project_id,))
    ver_count = cursor.fetchone()[0]
    conn.close()
    pm1, pm2, pm3 = st.columns(3)
    with pm1:
        st.metric("📂 Папок", folder_count)
    with pm2:
        st.metric("📄 Документов", doc_count)
    with pm3:
        st.metric("📊 Версий", ver_count)
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    col_action1, col_action2 = st.columns(2)
    with col_action1:
        with st.expander("➕ Создать папку", expanded=False):
            new_folder_name = st.text_input("Название папки", key="new_folder_proj")
            if st.button("📂 Создать папку", use_container_width=True, type="primary"):
                if new_folder_name.strip():
                    conn = get_db()
                    cursor = conn.cursor()
                    cursor.execute("INSERT INTO folders (project_id, parent_folder_id, name, created_at, created_by) VALUES (?, NULL, ?, ?, ?)",
                                   (st.session_state.current_project_id, new_folder_name.strip(), datetime.now().isoformat(), st.session_state.username))
                    conn.commit()
                    log_activity("создал папку", project_name=proj_name, folder_name=new_folder_name.strip())
                    conn.close()
                    st.success(f"✅ Папка '{new_folder_name.strip()}' создана!")
                    st.rerun()
    with col_action2:
        render_upload_section(st.session_state.current_project_id, None, proj_name, None)
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""SELECT f.id, f.name,
                      (SELECT COUNT(*) FROM folders sf WHERE sf.parent_folder_id=f.id) as subfolder_count,
                      (SELECT COUNT(*) FROM documents d WHERE d.folder_id=f.id) as doc_count
                      FROM folders f WHERE f.project_id=? AND f.parent_folder_id IS NULL ORDER BY name""",
                   (st.session_state.current_project_id,))
    folders = cursor.fetchall()
    conn.close()
    if folders:
        st.subheader("📂 Папки")
        cols = st.columns(3)
        for idx, folder in enumerate(folders):
            folder_id = get_val(folder, 'id', 0)
            folder_name = get_val(folder, 'name', 1)
            sub_count = get_val(folder, 'subfolder_count', 2)
            doc_count_f = get_val(folder, 'doc_count', 3)
            with cols[idx % 3]:
                st.markdown(f"""
                <div class="folder-card">
                    <div class="folder-card-title">📂 {folder_name}</div>
                    <div class="folder-card-sub">📁 {sub_count} подпапок · 📄 {doc_count_f} документов</div>
                </div>
                """, unsafe_allow_html=True)
                if st.button(f"Открыть", key=f"open_folder_{folder_id}", use_container_width=True):
                    st.session_state.current_view = "folder"
                    st.session_state.current_folder_id = folder_id
                    st.session_state.search_query = ""
                    st.rerun()
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    render_search_filters(st.session_state.current_project_id, None)
    st.markdown("##### 📄 Документы в корне проекта")
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""SELECT d.id, d.name, d.status, d.description, d.tags, MAX(v.version_num) as version, MAX(v.uploaded_at) as updated
                      FROM documents d
                      LEFT JOIN versions v ON d.id = v.document_id
                      WHERE d.project_id=? AND d.folder_id IS NULL
                      GROUP BY d.id""", (st.session_state.current_project_id,))
    docs = cursor.fetchall()
    conn.close()
    filtered_docs = filter_documents(docs, st.session_state.search_query, st.session_state.filter_status, st.session_state.sort_by)
    if filtered_docs:
        st.caption(f"Найдено документов: {len(filtered_docs)}")
        for doc in filtered_docs:
            render_document_card(doc, proj_name, None)
    elif docs:
        st.info("🔍 Нет документов, соответствующих фильтрам")
    else:
        st.info("В корне проекта пока нет документов")

# ==========================================
# ЭКРАН: ПАПКА
# ==========================================
def render_folder_screen():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT name, project_id, parent_folder_id FROM folders WHERE id=?",
                   (st.session_state.current_folder_id,))
    folder = cursor.fetchone()
    if not folder:
        st.error("Папка не найдена")
        st.session_state.current_view = "main"
        st.rerun()
        return
    folder_name = get_val(folder, 'name', 0)
    project_id = get_val(folder, 'project_id', 1)
    parent_folder_id = get_val(folder, 'parent_folder_id', 2)
    cursor.execute("SELECT name, color FROM projects WHERE id=?", (project_id,))
    project = cursor.fetchone()
    proj_name = get_val(project, 'name', 0)
    proj_color = get_val(project, 'color', 1)
    conn.close()
    st.markdown(f"""
    <div class="project-header" style="background: linear-gradient(135deg, {proj_color} 0%, {proj_color}cc 100%);">
        <h2>📂 {folder_name}</h2>
        <p>Папка в проекте «{proj_name}»</p>
    </div>
    """, unsafe_allow_html=True)
    render_breadcrumbs(project_name=proj_name, folder_id=st.session_state.current_folder_id)
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM folders WHERE parent_folder_id=?", (st.session_state.current_folder_id,))
    sub_count = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM documents WHERE folder_id=?", (st.session_state.current_folder_id,))
    doc_count = cursor.fetchone()[0]
    conn.close()
    fm1, fm2 = st.columns(2)
    with fm1:
        st.metric("📂 Подпапок", sub_count)
    with fm2:
        st.metric("📄 Документов", doc_count)
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    with st.expander("⚙️ Управление папкой", expanded=False):
        uc1, uc2 = st.columns(2)
        with uc1:
            new_folder_name = st.text_input("Новое название папки", value=folder_name, key="rename_folder")
            if st.button("✏️ Переименовать", key="rename_folder_btn", use_container_width=True):
                if new_folder_name.strip() and new_folder_name.strip() != folder_name:
                    conn = get_db()
                    cursor = conn.cursor()
                    cursor.execute("UPDATE folders SET name=? WHERE id=?", (new_folder_name.strip(), st.session_state.current_folder_id))
                    conn.commit()
                    log_activity("переименовал папку", project_name=proj_name,
                                folder_name=f"{folder_name} → {new_folder_name.strip()}")
                    conn.close()
                    st.success(f"Папка переименована в '{new_folder_name.strip()}'")
                    st.rerun()
        with uc2:
            st.markdown("<br>", unsafe_allow_html=True)
            if st.button(f"🗑️ Удалить папку '{folder_name}'", key="del_folder", type="secondary", use_container_width=True):
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("SELECT id FROM documents WHERE folder_id=?", (st.session_state.current_folder_id,))
                doc_ids = [get_val(d, 'id', 0) for d in cursor.fetchall()]
                for did in doc_ids:
                    cursor.execute("SELECT file_path FROM versions WHERE document_id=?", (did,))
                    files = cursor.fetchall()
                    for f in files:
                        f_path = get_val(f, 'file_path', 0)
                        if os.path.exists(f_path):
                            os.remove(f_path)
                    cursor.execute("DELETE FROM versions WHERE document_id=?", (did,))
                cursor.execute("DELETE FROM documents WHERE folder_id=?", (st.session_state.current_folder_id,))
                def delete_subfolders(fid):
                    cursor.execute("SELECT id FROM folders WHERE parent_folder_id=?", (fid,))
                    subs = cursor.fetchall()
                    for s in subs:
                        sid = get_val(s, 'id', 0)
                        delete_subfolders(sid)
                    cursor.execute("DELETE FROM folders WHERE id=?", (fid,))
                delete_subfolders(st.session_state.current_folder_id)
                conn.commit()
                log_activity("удалил папку", project_name=proj_name, folder_name=folder_name)
                conn.close()
                st.session_state.current_view = "project"
                st.session_state.current_project_id = project_id
                st.session_state.current_folder_id = None
                st.success(f"Папка '{folder_name}' удалена!")
                st.rerun()
    current_depth = get_folder_depth(st.session_state.current_folder_id)
    if current_depth < MAX_FOLDER_DEPTH:
        col_action1, col_action2 = st.columns(2)
        with col_action1:
            with st.expander("➕ Создать подпапку", expanded=False):
                new_subfolder_name = st.text_input("Название подпапки", key="new_subfolder")
                if st.button("📂 Создать подпапку", use_container_width=True, type="primary"):
                    if new_subfolder_name.strip():
                        conn = get_db()
                        cursor = conn.cursor()
                        cursor.execute("INSERT INTO folders (project_id, parent_folder_id, name, created_at, created_by) VALUES (?, ?, ?, ?, ?)",
                                       (project_id, st.session_state.current_folder_id, new_subfolder_name.strip(),
                                        datetime.now().isoformat(), st.session_state.username))
                        conn.commit()
                        log_activity("создал папку", project_name=proj_name, folder_name=new_subfolder_name.strip())
                        conn.close()
                        st.success(f"✅ Папка '{new_subfolder_name.strip()}' создана!")
                        st.rerun()
        with col_action2:
            render_upload_section(project_id, st.session_state.current_folder_id, proj_name, folder_name)
    else:
        st.warning(f"⚠️ Достигнут максимальный уровень вложенности папок ({MAX_FOLDER_DEPTH})")
        render_upload_section(project_id, st.session_state.current_folder_id, proj_name, folder_name)
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""SELECT f.id, f.name,
                      (SELECT COUNT(*) FROM folders sf WHERE sf.parent_folder_id=f.id) as subfolder_count,
                      (SELECT COUNT(*) FROM documents d WHERE d.folder_id=f.id) as doc_count
                      FROM folders f WHERE f.parent_folder_id=? ORDER BY name""",
                   (st.session_state.current_folder_id,))
    subfolders = cursor.fetchall()
    conn.close()
    if subfolders:
        st.subheader("📂 Подпапки")
        cols = st.columns(3)
        for idx, subfolder in enumerate(subfolders):
            sf_id = get_val(subfolder, 'id', 0)
            sf_name = get_val(subfolder, 'name', 1)
            sf_sub_count = get_val(subfolder, 'subfolder_count', 2)
            sf_doc_count = get_val(subfolder, 'doc_count', 3)
            with cols[idx % 3]:
                st.markdown(f"""
                <div class="folder-card">
                    <div class="folder-card-title">📂 {sf_name}</div>
                    <div class="folder-card-sub">📁 {sf_sub_count} подпапок · 📄 {sf_doc_count} документов</div>
                </div>
                """, unsafe_allow_html=True)
                if st.button(f"Открыть", key=f"open_subfolder_{sf_id}", use_container_width=True):
                    st.session_state.current_view = "folder"
                    st.session_state.current_folder_id = sf_id
                    st.session_state.search_query = ""
                    st.rerun()
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    render_search_filters(project_id, st.session_state.current_folder_id)
    st.markdown("##### 📄 Документы в этой папке")
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""SELECT d.id, d.name, d.status, d.description, d.tags, MAX(v.version_num) as version, MAX(v.uploaded_at) as updated
                      FROM documents d
                      LEFT JOIN versions v ON d.id = v.document_id
                      WHERE d.folder_id=?
                      GROUP BY d.id""", (st.session_state.current_folder_id,))
    docs = cursor.fetchall()
    conn.close()
    filtered_docs = filter_documents(docs, st.session_state.search_query, st.session_state.filter_status, st.session_state.sort_by)
    if filtered_docs:
        st.caption(f"Найдено документов: {len(filtered_docs)}")
        for doc in filtered_docs:
            render_document_card(doc, proj_name, folder_name)
    elif docs:
        st.info("🔍 Нет документов, соответствующих фильтрам")
    else:
        st.info("В этой папке пока нет документов")

# ==========================================
# ЭКРАН: СТАТИСТИКА
# ==========================================
def render_stats_screen():
    st.markdown("## 📊 Статистика")
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM projects")
    total_projects = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM documents")
    total_docs = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM folders")
    total_folders = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM versions")
    total_versions = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(DISTINCT user) FROM activity_log")
    active_users = cursor.fetchone()[0]
    cursor.execute("SELECT status, COUNT(*) FROM documents GROUP BY status")
    status_counts = cursor.fetchall()
    conn.close()
    m1, m2, m3, m4, m5 = st.columns(5)
    with m1:
        st.metric("📁 Проектов", total_projects)
    with m2:
        st.metric("📂 Папок", total_folders)
    with m3:
        st.metric("📄 Документов", total_docs)
    with m4:
        st.metric("📊 Версий", total_versions)
    with m5:
        st.metric("👥 Пользователей", active_users)
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    col1, col2 = st.columns(2)
    with col1:
        st.subheader("📌 Документы по статусам")
        if status_counts:
            for sc in status_counts:
                status = get_val(sc, 'status', 0) or "Без статуса"
                count = get_val(sc, 1, 1) if isinstance(sc, tuple) else get_val(sc, 'COUNT(*)', 1)
                cfg = STATUS_CONFIG.get(status, {"icon": "📄", "color": "#94a3b8"})
                pct = (count / total_docs * 100) if total_docs > 0 else 0
                st.markdown(f"""
                <div style="display:flex; align-items:center; margin-bottom:8px;">
                    <span style="width:24px;">{cfg['icon']}</span>
                    <span style="flex:1; margin-left:8px;">{status}</span>
                    <span style="font-weight:600; margin-right:12px;">{count}</span>
                    <div class="progress-bar-bg" style="width:100px;">
                        <div class="progress-bar-fill" style="width:{pct}%; background:{cfg['color']};"></div>
                    </div>
                </div>
                """, unsafe_allow_html=True)
        else:
            st.info("Нет данных")
    with col2:
        st.subheader("📁 Проекты по размеру")
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
            SELECT p.name, p.color, COUNT(DISTINCT d.id) as doc_count
            FROM projects p
            LEFT JOIN documents d ON p.id = d.project_id
            GROUP BY p.id
            ORDER BY doc_count DESC
            LIMIT 5
        """)
        top_projects = cursor.fetchall()
        conn.close()
        if top_projects:
            max_docs = max(get_val(tp, 'doc_count', 2) for tp in top_projects) or 1
            for tp in top_projects:
                tp_name = get_val(tp, 'name', 0)
                tp_color = get_val(tp, 'color', 1)
                tp_docs = get_val(tp, 'doc_count', 2)
                pct = (tp_docs / max_docs * 100) if max_docs > 0 else 0
                st.markdown(f"""
                <div style="display:flex; align-items:center; margin-bottom:8px;">
                    <span style="flex:1;">{tp_name}</span>
                    <span style="font-weight:600; margin-right:12px;">{tp_docs}</span>
                    <div class="progress-bar-bg" style="width:100px;">
                        <div class="progress-bar-fill" style="width:{pct}%; background:{tp_color or '#667eea'};"></div>
                    </div>
                </div>
                """, unsafe_allow_html=True)
        else:
            st.info("Нет данных")
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    st.subheader("📥 Экспорт данных")
    if st.button("📊 Сформировать отчёт", use_container_width=True):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
            SELECT p.name as project, f.name as folder, d.name as document,
                   d.status, d.tags, d.description, d.created_by, d.created_at,
                   MAX(v.version_num) as latest_version, MAX(v.uploaded_at) as last_updated
            FROM documents d
            JOIN projects p ON d.project_id = p.id
            LEFT JOIN folders f ON d.folder_id = f.id
            LEFT JOIN versions v ON d.id = v.document_id
            GROUP BY d.id
            ORDER BY p.name, f.name, d.name
        """)
        rows = cursor.fetchall()
        conn.close()
        data = []
        for row in rows:
            data.append({
                "Проект": row['project'],
                "Папка": row['folder'] or "—",
                "Документ": row['document'],
                "Статус": row['status'],
                "Теги": row['tags'] or "",
                "Описание": row['description'] or "",
                "Автор": row['created_by'],
                "Создан": format_date(row['created_at']),
                "Версия": row['latest_version'],
                "Обновлён": format_date(row['last_updated']),
            })
        df = pd.DataFrame(data)
        output = io.BytesIO()
        with pd.ExcelWriter(output, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name="Документы")
        excel_bytes = output.getvalue()
        st.download_button(
            label="⬇️ Скачать Excel-отчёт",
            data=excel_bytes,
            file_name=f"docmanager_report_{datetime.now().strftime('%Y%m%d')}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True,
        )
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    st.subheader("📈 Хронология активности")
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""SELECT user, action, document_name, project_name, folder_name, timestamp
                      FROM activity_log ORDER BY timestamp DESC LIMIT 30""")
    activities = cursor.fetchall()
    conn.close()
    if activities:
        for act in activities:
            user = get_val(act, 'user', 0)
            action = get_val(act, 'action', 1)
            doc_name = get_val(act, 'document_name', 2)
            proj_name = get_val(act, 'project_name', 3)
            timestamp = get_val(act, 'timestamp', 5)
            text = f"**{user}** {action}"
            if doc_name:
                text += f" «{doc_name}»"
            if proj_name:
                text += f" в проекте «{proj_name}»"
            text += f" — _{format_date(timestamp)}_"
            st.markdown(f"• {text}")
    else:
        st.info("Пока нет активности")

# ==========================================
# MAIN
# ==========================================
def main():
    st.set_page_config(page_title="DocManager", layout="wide", page_icon="📁")
    inject_global_styles()
    render_sidebar()
    if st.session_state.current_view == "main":
        render_main_screen()
    elif st.session_state.current_view == "project":
        render_project_screen()
    elif st.session_state.current_view == "folder":
        render_folder_screen()
    elif st.session_state.current_view == "stats":
        render_stats_screen()

if __name__ == "__main__":
    if not st.session_state.logged_in:
        login()
    else:
        main()
