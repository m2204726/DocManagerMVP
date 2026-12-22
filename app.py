import os
import sqlite3
import csv
import io
import base64
import zipfile
import streamlit as st
from collections import defaultdict
from datetime import datetime, timedelta
import uuid
from contextlib import contextmanager
import pandas as pd
import bcrypt

# ==========================================
# КОНФИГУРАЦИЯ
# ==========================================
UPLOAD_DIR = "uploads"
MAX_FOLDER_DEPTH = 5
TRASH_RETENTION_DAYS = 30
PAGE_SIZE = 20
ALLOWED_EXTENSIONS = ['pdf', 'docx', 'xlsx', 'txt', 'png', 'jpg', 'jpeg', 'pptx', 'csv']
IMAGE_EXTENSIONS = ['png', 'jpg', 'jpeg']
PDF_EXTENSIONS = ['pdf']
OFFICE_EXTENSIONS = ['docx', 'xlsx', 'pptx']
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

@contextmanager
def get_db():
    if DB_URL and str(DB_URL).startswith("postgres"):
        try:
            import psycopg2
            # Автоматически добавляем sslmode=require для облачных провайдеров, если его нет
            if "sslmode" not in DB_URL:
                separator = "&" if "?" in DB_URL else "?"
                safe_url = f"{DB_URL}{separator}sslmode=require"
            else:
                safe_url = DB_URL
                
            conn = psycopg2.connect(safe_url)
            try:
                yield conn
            finally:
                conn.close()
        except Exception as e:
            st.error("❌ Ошибка подключения к базе данных PostgreSQL!")
            st.exception(e) # Покажет точную причину (например, "password authentication failed")
            st.info("💡 **Как это исправить:**\n"
                    "1. Зайдите в **Settings -> Secrets** в Streamlit Cloud.\n"
                    "2. Проверьте переменную `DATABASE_URL`. Убедитесь, что она заканчивается на `?sslmode=require`.\n"
                    "3. Убедитесь, что в файле `requirements.txt` указана библиотека `psycopg2-binary`.\n"
                    "4. Если у вас **нет** внешней базы данных, просто **удалите** `DATABASE_URL` из Secrets, и приложение переключится на SQLite.")
            st.stop()
    else:
        # Fallback на SQLite, если DATABASE_URL не задан
        db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "local_db.sqlite")
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()
            
def extract_text_from_file(file_path, ext):
    """Извлекает текст из файла для полнотекстового поиска"""
    try:
        if ext in PDF_EXTENSIONS:
            from pypdf import PdfReader
            reader = PdfReader(file_path)
            return " ".join([page.extract_text() or "" for page in reader.pages])
        elif ext == 'docx':
            import docx
            doc = docx.Document(file_path)
            return " ".join([para.text for para in doc.paragraphs])
        elif ext in ['txt', 'csv']:
            with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                return f.read()
        return ""
    except Exception:
        return ""

def init_db():
    with get_db() as conn:
        cursor = conn.cursor()
        try:
            is_postgres = DB_URL and str(DB_URL).startswith("postgres")
            
            cursor.execute('''CREATE TABLE IF NOT EXISTS users
                (id SERIAL PRIMARY KEY, username TEXT UNIQUE, password TEXT, role TEXT)''')
            cursor.execute('''CREATE TABLE IF NOT EXISTS projects
                (id SERIAL PRIMARY KEY, name TEXT UNIQUE, color TEXT DEFAULT '#667eea', created_at TEXT)''')
            cursor.execute('''CREATE TABLE IF NOT EXISTS folders
                (id SERIAL PRIMARY KEY, project_id INTEGER, parent_folder_id INTEGER,
                name TEXT, created_at TEXT, created_by TEXT)''')
            cursor.execute('''CREATE TABLE IF NOT EXISTS documents
                (id SERIAL PRIMARY KEY, project_id INTEGER, folder_id INTEGER,
                name TEXT, tags TEXT, description TEXT, status TEXT DEFAULT 'Черновик',
                created_by TEXT, created_at TEXT)''')
            cursor.execute('''CREATE TABLE IF NOT EXISTS versions
                (id SERIAL PRIMARY KEY, document_id INTEGER, version_num INTEGER,
                file_path TEXT, uploaded_by TEXT, uploaded_at TEXT)''')
            cursor.execute('''CREATE TABLE IF NOT EXISTS activity_log
                (id SERIAL PRIMARY KEY, user TEXT, action TEXT,
                document_name TEXT, project_name TEXT, folder_name TEXT, timestamp TEXT)''')
            cursor.execute('''CREATE TABLE IF NOT EXISTS user_favorites
                (id SERIAL PRIMARY KEY, username TEXT, item_type TEXT, item_id INTEGER,
                created_at TEXT, UNIQUE(username, item_type, item_id))''')
            cursor.execute('''CREATE TABLE IF NOT EXISTS user_recent
                (id SERIAL PRIMARY KEY, username TEXT, document_id INTEGER,
                accessed_at TEXT, UNIQUE(username, document_id))''')

            if not is_postgres:
                # МИГРАЦИИ ДЛЯ SQLITE
                def ensure_column(table_name, column_name, column_type):
                    cursor.execute(f"PRAGMA table_info({table_name})")
                    columns = [row[1] for row in cursor.fetchall()]
                    if column_name not in columns:
                        cursor.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}")
                
                ensure_column("projects", "color", "TEXT DEFAULT '#667eea'")
                ensure_column("projects", "created_at", "TEXT")
                ensure_column("documents", "folder_id", "INTEGER")
                ensure_column("documents", "description", "TEXT")
                ensure_column("documents", "status", "TEXT DEFAULT 'Черновик'")
                ensure_column("documents", "deleted_at", "TEXT")
                ensure_column("documents", "locked_by", "TEXT")
                ensure_column("documents", "locked_at", "TEXT")
                ensure_column("folders", "deleted_at", "TEXT")
                ensure_column("activity_log", "project_name", "TEXT")
                ensure_column("activity_log", "folder_name", "TEXT")
                ensure_column("user_favorites", "item_type", "TEXT")
                ensure_column("user_favorites", "item_id", "INTEGER")
                
                cursor.execute("UPDATE user_favorites SET item_type='doc', item_id=document_id WHERE item_type IS NULL AND document_id IS NOT NULL")
                
                # ПОЛНОТЕКСТОВЫЙ ПОИСК SQLITE (FTS5)
                cursor.execute('''CREATE VIRTUAL TABLE IF NOT EXISTS document_text_index USING fts5(document_id, content)''')
            else:
                # МИГРАЦИИ ДЛЯ POSTGRESQL
                cursor.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS deleted_at TEXT")
                cursor.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS locked_by TEXT")
                cursor.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS locked_at TEXT")
                cursor.execute("ALTER TABLE folders ADD COLUMN IF NOT EXISTS deleted_at TEXT")
                cursor.execute("ALTER TABLE user_favorites ADD COLUMN IF NOT EXISTS item_type TEXT")
                cursor.execute("ALTER TABLE user_favorites ADD COLUMN IF NOT EXISTS item_id INTEGER")
                
                # ПОЛНОТЕКСТОВЫЙ ПОИСК POSTGRESQL (tsvector)
                cursor.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS search_vector tsvector")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_documents_search ON documents USING GIN(search_vector)")

            cursor.execute("SELECT id, password FROM users WHERE username='admin'")
            admin_user = cursor.fetchone()
            if not admin_user:
                hashed_password = bcrypt.hashpw('1234'.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
                cursor.execute("INSERT INTO users (username, password, role) VALUES ('admin', %s, 'admin')" if is_postgres else "INSERT INTO users (username, password, role) VALUES ('admin', ?, 'admin')", (hashed_password,))
            else:
                admin_id = admin_user[0]
                stored_pwd = admin_user[1]
                if stored_pwd and not str(stored_pwd).startswith('$2b$'):
                    hashed_password = bcrypt.hashpw(str(stored_pwd).encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
                    cursor.execute("UPDATE users SET password=%s WHERE id=%s" if is_postgres else "UPDATE users SET password=? WHERE id=?", (hashed_password, admin_id))
            
            cursor.execute("SELECT id FROM projects WHERE name='Общий проект'")
            if not cursor.fetchone():
                cursor.execute("INSERT INTO projects (name, color, created_at) VALUES ('Общий проект', '#667eea', %s)" if is_postgres else "INSERT INTO projects (name, color, created_at) VALUES ('Общий проект', '#667eea', ?)",
                              (datetime.now().isoformat(),))
            
            # Автоочистка корзины
            cutoff = (datetime.now() - timedelta(days=TRASH_RETENTION_DAYS)).isoformat()
            cursor.execute("SELECT id FROM documents WHERE deleted_at IS NOT NULL AND deleted_at < %s" if is_postgres else "SELECT id FROM documents WHERE deleted_at IS NOT NULL AND deleted_at < ?", (cutoff,))
            old_docs = cursor.fetchall()
            for doc in old_docs:
                doc_id = doc[0]
                cursor.execute("SELECT file_path FROM versions WHERE document_id=%s" if is_postgres else "SELECT file_path FROM versions WHERE document_id=?", (doc_id,))
                for v in cursor.fetchall():
                    if os.path.exists(v[0]):
                        try: os.remove(v[0])
                        except: pass
                cursor.execute("DELETE FROM versions WHERE document_id=%s" if is_postgres else "DELETE FROM versions WHERE document_id=?", (doc_id,))
            cursor.execute("DELETE FROM documents WHERE deleted_at IS NOT NULL AND deleted_at < %s" if is_postgres else "DELETE FROM documents WHERE deleted_at IS NOT NULL AND deleted_at < ?", (cutoff,))
            cursor.execute("DELETE FROM folders WHERE deleted_at IS NOT NULL AND deleted_at < %s" if is_postgres else "DELETE FROM folders WHERE deleted_at IS NOT NULL AND deleted_at < ?", (cutoff,))
            
            conn.commit()
        except Exception as e:
            st.error(f"Критическая ошибка инициализации БД: {e}")

init_db()
os.makedirs(UPLOAD_DIR, exist_ok=True)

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
if "role" not in st.session_state:
    st.session_state.role = "viewer"
if "selected_docs" not in st.session_state:
    st.session_state.selected_docs = set()
if "doc_limit" not in st.session_state:
    st.session_state.doc_limit = PAGE_SIZE

# ==========================================
# УТИЛИТЫ
# ==========================================
def log_activity(action, document_name=None, project_name=None, folder_name=None):
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            is_postgres = DB_URL and str(DB_URL).startswith("postgres")
            cursor.execute("""INSERT INTO activity_log (user, action, document_name, project_name, folder_name, timestamp)
                VALUES (%s, %s, %s, %s, %s, %s)""" if is_postgres else """INSERT INTO activity_log (user, action, document_name, project_name, folder_name, timestamp)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (st.session_state.username, action, document_name, project_name, folder_name, datetime.now().isoformat()))
            conn.commit()
    except:
        pass

def get_val(row, key, index=None):
    if isinstance(row, (dict, sqlite3.Row)):
        return row.get(key) if isinstance(row, dict) else row[key]
    return row[index] if index is not None else row[0]

def format_date(iso_str):
    if not iso_str: return "—"
    try:
        dt = datetime.fromisoformat(iso_str.replace('Z', '+00:00'))
        return dt.strftime("%d.%m.%Y %H:%M")
    except:
        return str(iso_str)[:10] if iso_str else "—"

def get_file_icon(filename):
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    icons = {'pdf': '📕', 'docx': '📘', 'doc': '📘', 'xlsx': '📗', 'xls': '📗', 'pptx': '📙', 'ppt': '📙', 'txt': '📄', 'csv': '📊', 'png': '🖼️', 'jpg': '🖼️', 'jpeg': '🖼️'}
    return icons.get(ext, '📄')

def get_file_ext(file_path):
    return file_path.rsplit('.', 1)[-1].lower() if '.' in file_path else ''

@st.cache_data(ttl=60, show_spinner=False)
def get_all_projects():
    with get_db() as conn:
        cursor = conn.cursor()
        is_postgres = DB_URL and str(DB_URL).startswith("postgres")
        try:
            cursor.execute("""
                SELECT p.id, p.name, p.color, p.created_at,
                       COUNT(DISTINCT d.id) as doc_count,
                       COUNT(DISTINCT f.id) as folder_count,
                       MAX(v.uploaded_at) as last_update
                FROM projects p
                LEFT JOIN documents d ON p.id = d.project_id AND d.deleted_at IS NULL
                LEFT JOIN folders f ON p.id = f.project_id AND f.deleted_at IS NULL
                LEFT JOIN versions v ON d.id = v.document_id
                GROUP BY p.id
                ORDER BY last_update DESC
            """)
            rows = cursor.fetchall()
            return [dict(row) if hasattr(row, 'keys') else row for row in rows]
        except Exception as e:
            st.error(f"Ошибка запроса проектов: {e}")
            return []

# ==========================================
# ИЗБРАННОЕ И НЕДАВНИЕ
# ==========================================
def add_to_recent(doc_id):
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            is_postgres = DB_URL and str(DB_URL).startswith("postgres")
            cursor.execute("""INSERT INTO user_recent (username, document_id, accessed_at) 
                             VALUES (%s, %s, %s) 
                             ON CONFLICT (username, document_id) 
                             DO UPDATE SET accessed_at = EXCLUDED.accessed_at""" if is_postgres else 
                             """INSERT OR REPLACE INTO user_recent (username, document_id, accessed_at) VALUES (?, ?, ?)""",
                          (st.session_state.username, doc_id, datetime.now().isoformat()))
            conn.commit()
    except:
        pass

def toggle_favorite(item_type, item_id):
    with get_db() as conn:
        cursor = conn.cursor()
        is_postgres = DB_URL and str(DB_URL).startswith("postgres")
        cursor.execute("SELECT id FROM user_favorites WHERE username=%s AND item_type=%s AND item_id=%s" if is_postgres else "SELECT id FROM user_favorites WHERE username=? AND item_type=? AND item_id=?",
                      (st.session_state.username, item_type, item_id))
        if cursor.fetchone():
            cursor.execute("DELETE FROM user_favorites WHERE username=%s AND item_type=%s AND item_id=%s" if is_postgres else "DELETE FROM user_favorites WHERE username=? AND item_type=? AND item_id=?",
                          (st.session_state.username, item_type, item_id))
        else:
            cursor.execute("INSERT INTO user_favorites (username, item_type, item_id, created_at) VALUES (%s, %s, %s, %s)" if is_postgres else "INSERT INTO user_favorites (username, item_type, item_id, created_at) VALUES (?, ?, ?, ?)",
                          (st.session_state.username, item_type, item_id, datetime.now().isoformat()))
        conn.commit()

def is_favorite(item_type, item_id):
    with get_db() as conn:
        cursor = conn.cursor()
        is_postgres = DB_URL and str(DB_URL).startswith("postgres")
        cursor.execute("SELECT id FROM user_favorites WHERE username=%s AND item_type=%s AND item_id=%s" if is_postgres else "SELECT id FROM user_favorites WHERE username=? AND item_type=? AND item_id=?",
                      (st.session_state.username, item_type, item_id))
        return cursor.fetchone() is not None

def get_favorites():
    with get_db() as conn:
        cursor = conn.cursor()
        is_postgres = DB_URL and str(DB_URL).startswith("postgres")
        # Упрощенный UNION для совместимости
        query = """
            SELECT 'doc' as item_type, d.id as item_id, d.name, d.status, d.description, d.tags, 
                   MAX(v.version_num) as version, MAX(v.uploaded_at) as updated, 
                   d.locked_by, d.project_id, p.name as project_name, d.folder_id, uf.created_at as favorited_at, p.color as project_color
            FROM user_favorites uf JOIN documents d ON uf.item_id = d.id JOIN projects p ON d.project_id = p.id
            LEFT JOIN versions v ON d.id = v.document_id
            WHERE uf.username=%s AND uf.item_type='doc' AND d.deleted_at IS NULL GROUP BY d.id, p.color
            
            UNION ALL
            
            SELECT 'folder' as item_type, f.id as item_id, f.name, NULL, NULL, NULL, NULL, f.created_at, NULL, f.project_id, p.name, f.parent_folder_id, uf.created_at, p.color
            FROM user_favorites uf JOIN folders f ON uf.item_id = f.id JOIN projects p ON f.project_id = p.id
            WHERE uf.username=%s AND uf.item_type='folder' AND f.deleted_at IS NULL
            
            UNION ALL
            
            SELECT 'project' as item_type, p.id as item_id, p.name, NULL, NULL, NULL, NULL, p.created_at, NULL, p.id, p.name, NULL, uf.created_at, p.color
            FROM user_favorites uf JOIN projects p ON uf.item_id = p.id
            WHERE uf.username=%s AND uf.item_type='project'
            
            ORDER BY favorited_at DESC
        """
        cursor.execute(query, (st.session_state.username, st.session_state.username, st.session_state.username))
        return cursor.fetchall()

def get_recent():
    with get_db() as conn:
        cursor = conn.cursor()
        is_postgres = DB_URL and str(DB_URL).startswith("postgres")
        cursor.execute("""SELECT 'doc' as item_type, d.id as item_id, d.name, d.status, d.description, d.tags, 
                                 MAX(v.version_num) as version, MAX(v.uploaded_at) as updated, 
                                 d.locked_by, d.project_id, p.name as project_name, d.folder_id, ur.accessed_at as favorited_at, p.color as project_color
                          FROM user_recent ur JOIN documents d ON ur.document_id = d.id JOIN projects p ON d.project_id = p.id
                          LEFT JOIN versions v ON d.id = v.document_id
                          WHERE ur.username=%s AND d.deleted_at IS NULL GROUP BY d.id, p.color ORDER BY ur.accessed_at DESC LIMIT 10""" if is_postgres else
                         """SELECT 'doc' as item_type, d.id as item_id, d.name, d.status, d.description, d.tags, 
                                 MAX(v.version_num) as version, MAX(v.uploaded_at) as updated, 
                                 d.locked_by, d.project_id, p.name as project_name, d.folder_id, ur.accessed_at as favorited_at, p.color as project_color
                          FROM user_recent ur JOIN documents d ON ur.document_id = d.id JOIN projects p ON d.project_id = p.id
                          LEFT JOIN versions v ON d.id = v.document_id
                          WHERE ur.username=? AND d.deleted_at IS NULL GROUP BY d.id ORDER BY ur.accessed_at DESC LIMIT 10""",
                      (st.session_state.username,))
        return cursor.fetchall()

# ==========================================
# ЭКСПОРТ В ZIP
# ==========================================
def generate_folder_zip(project_id, folder_id=None):
    zip_buffer = io.BytesIO()
    with get_db() as conn:
        cursor = conn.cursor()
        is_postgres = DB_URL and str(DB_URL).startswith("postgres")
        
        if folder_id:
            cursor.execute("SELECT name FROM folders WHERE id=%s" if is_postgres else "SELECT name FROM folders WHERE id=?", (folder_id,))
            folder_name = cursor.fetchone()[0]
            cursor.execute("""SELECT d.name, v.file_path 
                              FROM documents d JOIN versions v ON d.id = v.document_id 
                              WHERE d.folder_id=%s AND d.deleted_at IS NULL 
                              AND v.version_num = (SELECT MAX(version_num) FROM versions WHERE document_id=d.id)""" if is_postgres else
                           """SELECT d.name, v.file_path 
                              FROM documents d JOIN versions v ON d.id = v.document_id 
                              WHERE d.folder_id=? AND d.deleted_at IS NULL 
                              AND v.version_num = (SELECT MAX(version_num) FROM versions WHERE document_id=d.id)""", (folder_id,))
        else:
            folder_name = "project_root"
            cursor.execute("""SELECT d.name, v.file_path 
                              FROM documents d JOIN versions v ON d.id = v.document_id 
                              WHERE d.project_id=%s AND d.folder_id IS NULL AND d.deleted_at IS NULL 
                              AND v.version_num = (SELECT MAX(version_num) FROM versions WHERE document_id=d.id)""" if is_postgres else
                           """SELECT d.name, v.file_path 
                              FROM documents d JOIN versions v ON d.id = v.document_id 
                              WHERE d.project_id=? AND d.folder_id IS NULL AND d.deleted_at IS NULL 
                              AND v.version_num = (SELECT MAX(version_num) FROM versions WHERE document_id=d.id)""", (project_id,))
        
        files = cursor.fetchall()
        
        if not files:
            return None
            
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
            for f in files:
                doc_name = get_val(f, 'name', 0)
                file_path = get_val(f, 'file_path', 1)
                if os.path.exists(file_path):
                    ext = get_file_ext(file_path)
                    arcname = f"{folder_name}/{doc_name}.{ext}"
                    zip_file.write(file_path, arcname=arcname)
                    
    zip_buffer.seek(0)
    return zip_buffer.getvalue()

# ==========================================
# ПОИСК И ФИЛЬТРЫ (С FTS)
# ==========================================
def get_documents_with_search(project_id, folder_id, search_query, filter_status, sort_by, limit=None):
    with get_db() as conn:
        cursor = conn.cursor()
        is_postgres = DB_URL and str(DB_URL).startswith("postgres")
        
        base_query = """
            SELECT d.id, d.name, d.status, d.description, d.tags, MAX(v.version_num) as version, MAX(v.uploaded_at) as updated, d.locked_by
            FROM documents d
            LEFT JOIN versions v ON d.id = v.document_id
            WHERE d.project_id = {proj_cond} AND d.deleted_at IS NULL
        """
        
        if folder_id is not None:
            proj_cond = "%s AND d.folder_id = %s" if is_postgres else "? AND d.folder_id = ?"
            params = [project_id, folder_id]
        else:
            proj_cond = "%s AND d.folder_id IS NULL" if is_postgres else "? AND d.folder_id IS NULL"
            params = [project_id]
            
        if filter_status != "Все":
            base_query += " AND d.status = %s" if is_postgres else " AND d.status = ?"
            params.append(filter_status)
            
        # ПОЛНОТЕКСТОВЫЙ ПОИСК
        if search_query:
            if is_postgres:
                base_query += " AND d.search_vector @@ to_tsquery('russian', %s)"
                # Преобразуем запрос в формат PostgreSQL tsquery (замена пробелов на &)
                ts_query = " & ".join(search_query.split())
                params.append(ts_query)
            else:
                base_query += " AND d.id IN (SELECT document_id FROM document_text_index WHERE content MATCH ?)"
                # Для SQLite FTS5 используем простой префиксный поиск
                fts_query = " ".join([f"{term}*" for term in search_query.split()])
                params.append(fts_query)
                
        base_query += " GROUP BY d.id"
        
        if sort_by == "updated_desc":
            base_query += " ORDER BY MAX(v.uploaded_at) DESC"
        elif sort_by == "updated_asc":
            base_query += " ORDER BY MAX(v.uploaded_at) ASC"
        elif sort_by == "name_asc":
            base_query += " ORDER BY d.name ASC"
        elif sort_by == "name_desc":
            base_query += " ORDER BY d.name DESC"
        elif sort_by == "versions_desc":
            base_query += " ORDER BY MAX(v.version_num) DESC"
            
        if limit:
            base_query += " LIMIT %s" if is_postgres else " LIMIT ?"
            params.append(limit)
            
        cursor.execute(base_query.format(proj_cond=proj_cond), tuple(params))
        return cursor.fetchall()

# ==========================================
# UI КОМПОНЕНТЫ
# ==========================================
def inject_global_styles():
    st.markdown("""
    <style>
    .stApp { background-color: #f8fafc; }
    .main .block-container { padding-top: 1.5rem; padding-bottom: 2rem; max-width: 1300px; }
    .project-card { background: white; border-radius: 12px; padding: 20px; border: 1px solid #e2e8f0; box-shadow: 0 2px 4px rgba(0,0,0,0.05); transition: transform 0.2s; cursor: pointer; }
    .project-card:hover { transform: translateY(-2px); box-shadow: 0 8px 16px rgba(0,0,0,0.1); }
    .recent-card { background: white; border: 1px solid #e2e8f0; border-radius: 10px; padding: 12px; margin-bottom: 6px; transition: all 0.15s; }
    .recent-card:hover { border-color: #667eea; box-shadow: 0 2px 8px rgba(102,126,234,0.15); }
    .locked-badge { display: inline-block; padding: 4px 10px; border-radius: 12px; font-size: 12px; font-weight: 500; background: #fef3c7; color: #92400e; margin-left: 8px; }
    </style>
    """, unsafe_allow_html=True)

def render_compact_doc_card(doc, prefix=""):
    doc_id = get_val(doc, 'item_id', 1)
    doc_name = str(get_val(doc, 'name', 2) or "")
    doc_status = get_val(doc, 'status', 3)
    doc_version = get_val(doc, 'version', 6)
    doc_updated = get_val(doc, 'updated', 7)
    project_name = str(get_val(doc, 'project_name', 10) or "")
    project_id = get_val(doc, 'project_id', 9)
    folder_id = get_val(doc, 'folder_id', 11)
    
    st.markdown(f"""
    <div class="recent-card">
        <div style="display:flex; justify-content:space-between; align-items:center;">
            <div>
                <div style="font-weight:600; color:#1e293b;">{get_file_icon(doc_name)} {doc_name}</div>
                <div style="font-size:12px; color:#64748b; margin-top:2px;">{doc_status} · v{doc_version} · 📁 {project_name}</div>
            </div>
            <div style="font-size:12px; color:#94a3b8;">{format_date(doc_updated)}</div>
        </div>
    </div>
    """, unsafe_allow_html=True)
    
    if st.button(f"📂 Перейти", key=f"{prefix}go_{doc_id}", use_container_width=True):
        st.session_state.current_project_id = project_id
        st.session_state.current_folder_id = folder_id
        st.session_state.current_view = "folder" if folder_id else "project"
        st.session_state.doc_limit = PAGE_SIZE
        st.rerun()

# ==========================================
# ОСНОВНЫЕ ЭКРАНЫ
# ==========================================
def render_main_screen():
    st.markdown("## 📁 Хранилище документов")
    st.markdown("<hr style='border: none; height: 1px; background: #e2e8f0; margin: 24px 0;'>", unsafe_allow_html=True)
    
    fav_items = get_favorites()
    recent_docs = get_recent()
    fav_projects = [item for item in fav_items if get_val(item, 'item_type', 0) == 'project']
    fav_docs = [item for item in fav_items if get_val(item, 'item_type', 0) == 'doc']
    
    if fav_projects or fav_docs or recent_docs:
        if fav_projects:
            st.markdown("### 📁 Избранные проекты")
            for proj in fav_projects[:3]:
                render_compact_doc_card(proj, prefix="fav_proj_")
            st.markdown("<hr style='border: none; height: 1px; background: #e2e8f0; margin: 24px 0;'>", unsafe_allow_html=True)
            
        col1, col2 = st.columns(2)
        with col1:
            if fav_docs:
                st.markdown("### ⭐ Избранные документы")
                for doc in fav_docs[:5]: render_compact_doc_card(doc, prefix="fav_doc_")
        with col2:
            if recent_docs:
                st.markdown("### 🕒 Недавние")
                for doc in recent_docs[:5]: render_compact_doc_card(doc, prefix="recent_")
        st.markdown("<hr style='border: none; height: 1px; background: #e2e8f0; margin: 24px 0;'>", unsafe_allow_html=True)

    projects = get_all_projects()
    if projects:
        st.subheader("📊 Ваши проекты")
        for proj in projects:
            proj_id = get_val(proj, 'id', 0)
            st.markdown(f"""
            <div class="project-card" style="border-left: 4px solid {get_val(proj, 'color', 2)}; margin-bottom: 12px;">
                <h3 style="margin:0;">📁 {get_val(proj, 'name', 1)}</h3>
                <p style="margin:4px 0 0 0; color:#64748b; font-size:13px;">📄 {get_val(proj, 'doc_count', 4)} документов</p>
            </div>
            """, unsafe_allow_html=True)
            if st.button("📂 Открыть", key=f"open_{proj_id}", use_container_width=True):
                st.session_state.current_project_id = proj_id
                st.session_state.current_view = "project"
                st.rerun()

def render_project_screen():
    with get_db() as conn:
        cursor = conn.cursor()
        is_postgres = DB_URL and str(DB_URL).startswith("postgres")
        cursor.execute("SELECT name, color FROM projects WHERE id=%s" if is_postgres else "SELECT name, color FROM projects WHERE id=?", (st.session_state.current_project_id,))
        project = cursor.fetchone()
    if not project: return
    
    proj_name = get_val(project, 'name', 0)
    st.markdown(f"## 📁 {proj_name}")
    
    # Кнопка экспорта всего проекта в ZIP
    zip_data = generate_folder_zip(st.session_state.current_project_id, folder_id=None)
    if zip_data:
        st.download_button("📥 Скачать весь проект (.zip)", data=zip_data, file_name=f"{proj_name}_archive.zip", mime="application/zip", use_container_width=True)

    st.markdown("##### 🔍 Поиск по проекту")
    search_query = st.text_input("Поиск по названию, тегам или содержимому файлов", key="proj_search")
    
    docs = get_documents_with_search(st.session_state.current_project_id, None, search_query, "Все", "updated_desc")
    if docs:
        for doc in docs:
            st.markdown(f"- {get_file_icon(get_val(doc, 'name', 1))} **{get_val(doc, 'name', 1)}** (v{get_val(doc, 'version', 5)})")
    else:
        st.info("Документы не найдены")

def login():
    col1, col2, col3 = st.columns([1, 2, 1])
    with col2:
        st.markdown("## 📁 DocManager")
        user = st.text_input("Логин", placeholder="admin")
        pwd = st.text_input("Пароль", type="password", placeholder="••••")
        if st.button("Войти", use_container_width=True, type="primary"):
            with get_db() as conn:
                cursor = conn.cursor()
                is_postgres = DB_URL and str(DB_URL).startswith("postgres")
                cursor.execute("SELECT username, password, role FROM users WHERE username=%s" if is_postgres else "SELECT username, password, role FROM users WHERE username=?", (user,))
                result = cursor.fetchone()
            if result and bcrypt.checkpw(pwd.encode('utf-8'), str(get_val(result, 'password', 1)).encode('utf-8')):
                st.session_state.logged_in = True
                st.session_state.username = get_val(result, 'username', 0)
                st.session_state.role = get_val(result, 'role', 2) or 'viewer'
                st.rerun()
            else:
                st.error("Неверный логин или пароль")

def main():
    st.set_page_config(page_title="DocManager", layout="wide", page_icon="📁")
    inject_global_styles()
    
    if not st.session_state.logged_in:
        login()
    else:
        st.sidebar.markdown(f"👤 {st.session_state.username} ({st.session_state.role})")
        if st.sidebar.button("🏠 Главная"): 
            st.session_state.current_view = "main"
            st.rerun()
        if st.sidebar.button("🚪 Выйти"):
            st.session_state.logged_in = False
            st.rerun()
            
        if st.session_state.current_view == "main":
            render_main_screen()
        elif st.session_state.current_view == "project":
            render_project_screen()

if __name__ == "__main__":
    main()
