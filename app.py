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
        import psycopg2
        conn = psycopg2.connect(DB_URL)
        try:
            yield conn
        finally:
            conn.close()
    else:
        db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "local_db.sqlite")
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

def init_db():
    with get_db() as conn:
        cursor = conn.cursor()
        try:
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
            cursor.execute('''CREATE TABLE IF NOT EXISTS user_favorites
                (id INTEGER PRIMARY KEY, username TEXT, document_id INTEGER,
                created_at TEXT, UNIQUE(username, document_id))''')
            cursor.execute('''CREATE TABLE IF NOT EXISTS user_recent
                (id INTEGER PRIMARY KEY, username TEXT, document_id INTEGER,
                accessed_at TEXT, UNIQUE(username, document_id))''')
            
            # МИГРАЦИИ: Только для SQLite
            if not DB_URL or not str(DB_URL).startswith("postgres"):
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
                
                # Миграция для поддержки избранного для папок
                ensure_column("user_favorites", "item_type", "TEXT")
                ensure_column("user_favorites", "item_id", "INTEGER")
                # Переносим старые записи документов в новый формат
                cursor.execute("UPDATE user_favorites SET item_type='doc', item_id=document_id WHERE item_type IS NULL AND document_id IS NOT NULL")
            
            cursor.execute("SELECT id, password FROM users WHERE username='admin'")
            admin_user = cursor.fetchone()
            if not admin_user:
                hashed_password = bcrypt.hashpw('1234'.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
                cursor.execute("INSERT INTO users (username, password, role) VALUES ('admin', ?, 'admin')", (hashed_password,))
            else:
                admin_id = admin_user[0]
                stored_pwd = admin_user[1]
                if stored_pwd and not str(stored_pwd).startswith('$2b$'):
                    hashed_password = bcrypt.hashpw(str(stored_pwd).encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
                    cursor.execute("UPDATE users SET password=? WHERE id=?", (hashed_password, admin_id))
            
            cursor.execute("SELECT id FROM projects WHERE name='Общий проект'")
            if not cursor.fetchone():
                cursor.execute("INSERT INTO projects (name, color, created_at) VALUES ('Общий проект', '#667eea', ?)",
                              (datetime.now().isoformat(),))
            
            cutoff = (datetime.now() - timedelta(days=TRASH_RETENTION_DAYS)).isoformat()
            cursor.execute("SELECT id FROM documents WHERE deleted_at IS NOT NULL AND deleted_at < ?", (cutoff,))
            old_docs = cursor.fetchall()
            for doc in old_docs:
                doc_id = doc[0]
                cursor.execute("SELECT file_path FROM versions WHERE document_id=?", (doc_id,))
                for v in cursor.fetchall():
                    if os.path.exists(v[0]):
                        try:
                            os.remove(v[0])
                        except:
                            pass
                cursor.execute("DELETE FROM versions WHERE document_id=?", (doc_id,))
            cursor.execute("DELETE FROM documents WHERE deleted_at IS NOT NULL AND deleted_at < ?", (cutoff,))
            cursor.execute("DELETE FROM folders WHERE deleted_at IS NOT NULL AND deleted_at < ?", (cutoff,))
            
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
            cursor.execute("""INSERT INTO activity_log (user, action, document_name, project_name, folder_name, timestamp)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (st.session_state.username, action, document_name, project_name, folder_name, datetime.now().isoformat()))
            conn.commit()
    except:
        pass

def get_folder_depth(folder_id):
    if folder_id is None:
        return 0
    depth = 0
    current_id = folder_id
    with get_db() as conn:
        cursor = conn.cursor()
        while current_id is not None and depth < 10:
            cursor.execute("SELECT parent_folder_id FROM folders WHERE id=? AND deleted_at IS NULL", (current_id,))
            result = cursor.fetchone()
            if result:
                current_id = result[0] if isinstance(result, tuple) else result['parent_folder_id']
                depth += 1
            else:
                break
    return depth

def get_ancestor_path(folder_id):
    path = set()
    if folder_id is None:
        return path
    with get_db() as conn:
        cursor = conn.cursor()
        current = folder_id
        while current is not None:
            path.add(current)
            cursor.execute("SELECT parent_folder_id FROM folders WHERE id=? AND deleted_at IS NULL", (current,))
            res = cursor.fetchone()
            if res:
                current = res[0] if isinstance(res, tuple) else res['parent_folder_id']
            else:
                break
    return path

def get_breadcrumb_chain(folder_id):
    chain = []
    if folder_id is None:
        return chain
    with get_db() as conn:
        cursor = conn.cursor()
        current = folder_id
        while current is not None:
            cursor.execute("SELECT id, name, parent_folder_id FROM folders WHERE id=? AND deleted_at IS NULL", (current,))
            res = cursor.fetchone()
            if res:
                fid = res[0] if isinstance(res, tuple) else res['id']
                fname = res[1] if isinstance(res, tuple) else res['name']
                pid = res[2] if isinstance(res, tuple) else res['parent_folder_id']
                chain.append((fid, fname))
                current = pid
            else:
                break
    chain.reverse()
    return chain

def get_val(row, key, index=None):
    if isinstance(row, (dict, sqlite3.Row)):
        return row.get(key) if isinstance(row, dict) else row[key]
    return row[index] if index is not None else row[0]

def format_date(iso_str):
    if not iso_str:
        return "—"
    try:
        dt = datetime.fromisoformat(iso_str.replace('Z', '+00:00'))
        return dt.strftime("%d.%m.%Y %H:%M")
    except:
        return str(iso_str)[:10] if iso_str else "—"

def get_file_icon(filename):
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    icons = {
        'pdf': '📕', 'docx': '📘', 'doc': '📘', 'xlsx': '📗', 'xls': '📗',
        'pptx': '📙', 'ppt': '📙', 'txt': '📄', 'csv': '📊',
        'png': '🖼️', 'jpg': '🖼️', 'jpeg': '🖼️',
    }
    return icons.get(ext, '📄')

def get_file_ext(file_path):
    return file_path.rsplit('.', 1)[-1].lower() if '.' in file_path else ''

@st.cache_data(ttl=60, show_spinner=False)
def get_all_tags(project_id, folder_id=None):
    with get_db() as conn:
        cursor = conn.cursor()
        if folder_id:
            cursor.execute("SELECT tags FROM documents WHERE project_id=? AND folder_id=? AND deleted_at IS NULL AND tags IS NOT NULL AND tags != ''",
                          (project_id, folder_id))
        else:
            cursor.execute("SELECT tags FROM documents WHERE project_id=? AND deleted_at IS NULL AND tags IS NOT NULL AND tags != ''",
                          (project_id,))
        rows = cursor.fetchall()
    tags_set = set()
    for row in rows:
        tags_str = get_val(row, 'tags', 0)
        if tags_str:
            for tag in str(tags_str).split(','):
                tag = tag.strip()
                if tag:
                    tags_set.add(tag)
    return sorted(tags_set)

@st.cache_data(ttl=30, show_spinner=False)
def get_all_projects():
    with get_db() as conn:
        cursor = conn.cursor()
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
            result = []
            for row in rows:
                if hasattr(row, 'keys'):
                    result.append(dict(row))
                else:
                    result.append(row)
            return result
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
            cursor.execute("""INSERT OR REPLACE INTO user_recent 
                             (username, document_id, accessed_at) VALUES (?, ?, ?)""",
                          (st.session_state.username, doc_id, datetime.now().isoformat()))
            cursor.execute("""DELETE FROM user_recent WHERE username=? AND id NOT IN 
                             (SELECT id FROM user_recent WHERE username=? 
                              ORDER BY accessed_at DESC LIMIT 20)""",
                          (st.session_state.username, st.session_state.username))
            conn.commit()
    except:
        pass

def toggle_favorite(item_type, item_id):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM user_favorites WHERE username=? AND item_type=? AND item_id=?",
                      (st.session_state.username, item_type, item_id))
        if cursor.fetchone():
            cursor.execute("DELETE FROM user_favorites WHERE username=? AND item_type=? AND item_id=?",
                          (st.session_state.username, item_type, item_id))
        else:
            cursor.execute("INSERT INTO user_favorites (username, item_type, item_id, created_at) VALUES (?, ?, ?, ?)",
                          (st.session_state.username, item_type, item_id, datetime.now().isoformat()))
        conn.commit()

def is_favorite(item_type, item_id):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM user_favorites WHERE username=? AND item_type=? AND item_id=?",
                      (st.session_state.username, item_type, item_id))
        return cursor.fetchone() is not None

def get_folder_full_path(folder_id):
    if not folder_id:
        return "Корень проекта"
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT project_id FROM folders WHERE id=?", (folder_id,))
        res = cursor.fetchone()
        if not res:
            return ""
        proj_id = get_val(res, 'project_id', 0)
        cursor.execute("SELECT name FROM projects WHERE id=?", (proj_id,))
        proj = cursor.fetchone()
        proj_name = get_val(proj, 'name', 0) if proj else "Проект"
        
        path_parts = []
        current = folder_id
        while current:
            cursor.execute("SELECT name, parent_folder_id FROM folders WHERE id=?", (current,))
            f_res = cursor.fetchone()
            if f_res:
                path_parts.insert(0, get_val(f_res, 'name', 0))
                current = get_val(f_res, 'parent_folder_id', 1)
            else:
                break
        path_parts.insert(0, proj_name)
        return " > ".join(path_parts)

def get_favorites():
    with get_db() as conn:
        cursor = conn.cursor()
        query = """
            SELECT 'doc' as item_type, d.id as item_id, d.name, d.status, d.description, d.tags, 
                   MAX(v.version_num) as version, MAX(v.uploaded_at) as updated, 
                   d.locked_by, d.project_id, p.name as project_name, d.folder_id, uf.created_at as favorited_at,
                   p.color as project_color
            FROM user_favorites uf
            JOIN documents d ON uf.item_id = d.id
            JOIN projects p ON d.project_id = p.id
            LEFT JOIN versions v ON d.id = v.document_id
            WHERE uf.username=? AND uf.item_type='doc' AND d.deleted_at IS NULL
            GROUP BY d.id
            
            UNION ALL
            
            SELECT 'folder' as item_type, f.id as item_id, f.name, NULL as status, NULL as description, NULL as tags,
                   NULL as version, f.created_at as updated, NULL as locked_by, f.project_id, p.name as project_name, 
                   f.parent_folder_id as folder_id, uf.created_at as favorited_at,
                   p.color as project_color
            FROM user_favorites uf
            JOIN folders f ON uf.item_id = f.id
            JOIN projects p ON f.project_id = p.id
            WHERE uf.username=? AND uf.item_type='folder' AND f.deleted_at IS NULL
            
            UNION ALL
            
            SELECT 'project' as item_type, p.id as item_id, p.name, NULL as status, NULL as description, NULL as tags,
                   NULL as version, p.created_at as updated, NULL as locked_by, p.id as project_id, p.name as project_name,
                   NULL as folder_id, uf.created_at as favorited_at,
                   p.color as project_color
            FROM user_favorites uf
            JOIN projects p ON uf.item_id = p.id
            WHERE uf.username=? AND uf.item_type='project'
            
            ORDER BY favorited_at DESC
        """
        cursor.execute(query, (st.session_state.username, st.session_state.username, st.session_state.username))
        return cursor.fetchall()

def get_recent():
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""SELECT 'doc' as item_type, d.id as item_id, d.name, d.status, d.description, d.tags, 
                                 MAX(v.version_num) as version, MAX(v.uploaded_at) as updated, 
                                 d.locked_by, d.project_id, p.name as project_name,
                                 d.folder_id, ur.accessed_at as favorited_at
                          FROM user_recent ur
                          JOIN documents d ON ur.document_id = d.id
                          JOIN projects p ON d.project_id = p.id
                          LEFT JOIN versions v ON d.id = v.document_id
                          WHERE ur.username=? AND d.deleted_at IS NULL
                          GROUP BY d.id
                          ORDER BY ur.accessed_at DESC
                          LIMIT 10""",
                      (st.session_state.username,))
        return cursor.fetchall()

# ==========================================
# ПРЕДПРОСМОТР ФАЙЛОВ
# ==========================================
def render_file_preview(file_path, doc_name, doc_id=None):
    if not os.path.exists(file_path):
        st.warning("⚠️ Файл не найден на диске")
        return
    ext = get_file_ext(file_path)
    
    if ext in IMAGE_EXTENSIONS:
        st.image(file_path, caption=doc_name, use_container_width=True)
        if doc_id: add_to_recent(doc_id)
        return
    
    if ext in PDF_EXTENSIONS:
        try:
            from streamlit_pdf_viewer import pdf_viewer
            with open(file_path, "rb") as f:
                pdf_bytes = f.read()
            pdf_viewer(input=pdf_bytes, width=1000)
            if doc_id: add_to_recent(doc_id)
            return
        except ImportError:
            pass
        except Exception as e:
            st.warning(f"⚠️ PDF viewer не сработал: {e}")
        
        try:
            with open(file_path, "rb") as f:
                pdf_base64 = base64.b64encode(f.read()).decode()
            st.markdown(
                f'<object data="data:application/pdf;base64,{pdf_base64}" '
                f'type="application/pdf" width="100%" height="600px">'
                f'<p>Не удалось отобразить PDF. '
                f'<a href="data:application/pdf;base64,{pdf_base64}" download="{doc_name}.pdf">Скачать файл</a></p>'
                f'</object>',
                unsafe_allow_html=True
            )
            if doc_id: add_to_recent(doc_id)
            return
        except Exception:
            pass
            
        with open(file_path, "rb") as f:
            if st.download_button(label=f"⬇️ Скачать PDF: {doc_name}", data=f.read(),
                                 file_name=f"{doc_name}.pdf", mime="application/pdf",
                                 use_container_width=True, key=f"preview_dl_{doc_id}" if doc_id else None):
                if doc_id:
                    add_to_recent(doc_id)
                    st.rerun()
        return
    
    if ext in ('txt', 'csv'):
        try:
            with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read(50000)
            st.code(content, language="text" if ext == "txt" else "csv")
            if doc_id: add_to_recent(doc_id)
            if len(content) >= 50000:
                st.caption("⚠️ Показан только фрагмент. Скачайте для полного просмотра.")
        except Exception as e:
            st.warning(f"Не удалось прочитать файл: {e}")
        return
    
    if ext in OFFICE_EXTENSIONS:
        st.info(f"📄 Предпросмотр **.{ext}** недоступен в браузере. Скачайте файл.")
        with open(file_path, "rb") as f:
            if st.download_button(label=f"⬇️ Скачать {doc_name}", data=f.read(),
                                 file_name=f"{doc_name}.{ext}", mime="application/octet-stream",
                                 use_container_width=True, key=f"preview_dl_{doc_id}" if doc_id else None):
                if doc_id:
                    add_to_recent(doc_id)
                    st.rerun()
        return
        
    st.info("Предпросмотр для этого типа файлов не поддерживается.")
    with open(file_path, "rb") as f:
        st.download_button(label=f"⬇️ Скачать {doc_name}", data=f.read(),
                          file_name=f"{doc_name}.{ext}", mime="application/octet-stream", use_container_width=True)

# ==========================================
# ДИАЛОГ ПЕРЕМЕЩЕНИЯ
# ==========================================
def get_folder_tree_for_move(project_id, exclude_folder_id=None):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""SELECT id, name, parent_folder_id FROM folders 
                         WHERE project_id=? AND deleted_at IS NULL ORDER BY name""", (project_id,))
        all_folders = cursor.fetchall()
    children_map = defaultdict(list)
    for f in all_folders:
        fid = get_val(f, 'id', 0)
        if exclude_folder_id and fid == exclude_folder_id:
            continue
        fname = get_val(f, 'name', 1)
        pid = get_val(f, 'parent_folder_id', 2)
        children_map[pid].append((fid, fname))
    return children_map

@st.dialog("📦 Переместить в папку")
def move_dialog(doc_id, doc_name, current_project_id, current_folder_id):
    st.write(f"Выберите новую папку для **{doc_name}**")
    children_map = get_folder_tree_for_move(current_project_id)
    if st.button("📁 Корень проекта", use_container_width=True, key=f"move_root_{doc_id}"):
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE documents SET folder_id=NULL WHERE id=?", (doc_id,))
            conn.commit()
        st.session_state.selected_docs.discard(doc_id)
        st.rerun()
    st.markdown("---")
    def draw_move_tree(parent_id, depth=0):
        children = children_map.get(parent_id, [])
        for fid, fname in children:
            indent = " " * depth
            if st.button(f"{indent}📂 {fname}", use_container_width=True, key=f"move_to_{doc_id}_{fid}"):
                with get_db() as conn:
                    cursor = conn.cursor()
                    cursor.execute("UPDATE documents SET folder_id=? WHERE id=?", (fid, doc_id))
                    conn.commit()
                st.session_state.selected_docs.discard(doc_id)
                st.rerun()
            draw_move_tree(fid, depth + 1)
    draw_move_tree(None)
    if st.button("❌ Отмена", use_container_width=True):
        st.rerun()

@st.dialog("📦 Переместить папку")
def move_folder_dialog(folder_id, folder_name, project_id):
    st.write(f"Выберите новую родительскую папку для **{folder_name}**")
    children_map = get_folder_tree_for_move(project_id, exclude_folder_id=folder_id)
    if st.button("📁 Корень проекта (верхний уровень)", use_container_width=True, key=f"move_folder_root_{folder_id}"):
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE folders SET parent_folder_id=NULL WHERE id=?", (folder_id,))
            conn.commit()
        st.rerun()
    st.markdown("---")
    def draw_move_tree(parent_id, depth=0):
        children = children_map.get(parent_id, [])
        for fid, fname in children:
            indent = " " * depth
            if st.button(f"{indent}📂 {fname}", use_container_width=True, key=f"move_folder_to_{folder_id}_{fid}"):
                new_depth = get_folder_depth(fid) + 1
                if new_depth >= MAX_FOLDER_DEPTH:
                    st.error(f"⚠️ Превышен максимальный уровень вложенности ({MAX_FOLDER_DEPTH})")
                else:
                    with get_db() as conn:
                        cursor = conn.cursor()
                        cursor.execute("UPDATE folders SET parent_folder_id=? WHERE id=?", (fid, folder_id))
                        conn.commit()
                    st.rerun()
            draw_move_tree(fid, depth + 1)
    draw_move_tree(None)
    if st.button("❌ Отмена", use_container_width=True):
        st.rerun()

# ==========================================
# ГЛОБАЛЬНЫЕ СТИЛИ
# ==========================================
def inject_global_styles():
    st.markdown("""
    <style>
    .stApp { background-color: #f8fafc; }
    .main .block-container { padding-top: 1.5rem; padding-bottom: 2rem; max-width: 1300px; }
    h1, h2, h3 { color: #1e293b; }
    div[data-testid="stMetric"] {
        background: white; border: 1px solid #e2e8f0; border-radius: 12px;
        padding: 16px; box-shadow: 0 1px 3px rgba(0,0,0,0.05);
    }
    div[data-testid="stMetric"] label { color: #64748b !important; font-size: 13px !important; }
    div[data-testid="stMetric"] div[data-testid="stMetricValue"] { color: #1e293b !important; font-size: 28px !important; }
    .project-card {
        background: white; border-radius: 12px; padding: 20px;
        border: 1px solid #e2e8f0; box-shadow: 0 2px 4px rgba(0,0,0,0.05);
        transition: transform 0.2s, box-shadow 0.2s; cursor: pointer; height: 100%;
    }
    .project-card:hover { transform: translateY(-2px); box-shadow: 0 8px 16px rgba(0,0,0,0.1); }
    .section-divider { border: none; height: 1px; background: linear-gradient(to right, transparent, #e2e8f0, transparent); margin: 24px 0; }
    section[data-testid="stSidebar"] { background: linear-gradient(180deg, #1e293b 0%, #334155 100%); }
    section[data-testid="stSidebar"] .stMarkdown { color: #f1f5f9; }
    section[data-testid="stSidebar"] h1, section[data-testid="stSidebar"] h2, section[data-testid="stSidebar"] h3 { color: #f1f5f9 !important; }
    div[data-testid="stSidebar"] button[kind="secondary"] {
        background: transparent !important; border: none !important; color: #cbd5e1 !important;
        text-align: left !important; padding: 8px 12px !important; min-height: auto !important;
        line-height: 1.4 !important; font-size: 14px !important; font-weight: 400 !important;
        border-radius: 8px !important; transition: all 0.15s !important;
    }
    div[data-testid="stSidebar"] button[kind="secondary"]:hover { background-color: rgba(255,255,255,0.1) !important; color: #ffffff !important; }
    div[data-testid="stSidebar"] button[kind="primary"] {
        background-color: rgba(102, 126, 234, 0.25) !important; border: none !important;
        border-left: 3px solid #667eea !important; color: #a5b4fc !important;
        text-align: left !important; padding: 8px 12px !important; min-height: auto !important;
        line-height: 1.4 !important; font-size: 14px !important; font-weight: 600 !important; border-radius: 8px !important;
    }
    div[data-testid="stSidebar"] button[kind="primary"]:hover { background-color: rgba(102, 126, 234, 0.35) !important; }
    .streamlit-expanderHeader { background: transparent !important; border: none !important; font-weight: 500 !important; }
    .locked-badge {
        display: inline-block; padding: 4px 10px; border-radius: 12px;
        font-size: 12px; font-weight: 500; background: #fef3c7; color: #92400e; margin-left: 8px;
    }
    .doc-row {
        background: white; border: 1px solid #e2e8f0; border-radius: 10px;
        padding: 12px 16px; margin-bottom: 8px; transition: all 0.15s;
    }
    .doc-row:hover { box-shadow: 0 2px 8px rgba(0,0,0,0.08); }
    .breadcrumb-current {
        background: #f1f5f9; border: 1px solid #cbd5e1;
        border-radius: 8px; padding: 6px 12px;
        color: #1e293b; font-size: 13px; font-weight: 600;
    }
    .recent-card {
        background: white; border: 1px solid #e2e8f0; border-radius: 10px;
        padding: 12px; margin-bottom: 6px; cursor: pointer;
        transition: all 0.15s;
    }
    .recent-card:hover { border-color: #667eea; box-shadow: 0 2px 8px rgba(102,126,234,0.15); }
    </style>
    """, unsafe_allow_html=True)

# ==========================================
# АВТОРИЗАЦИЯ
# ==========================================
def login():
    col1, col2, col3 = st.columns([1, 2, 1])
    with col2:
        st.markdown("## 📁 DocManager")
        st.markdown("##### Система управления документами")
        st.markdown("---")
        st.markdown("#### Вход в систему")
        user = st.text_input("Логин", placeholder="admin")
        pwd = st.text_input("Пароль", type="password", placeholder="••••")
        if st.button("Войти", use_container_width=True, type="primary"):
            with get_db() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT id, username, password, role FROM users WHERE username=?", (user,))
                result = cursor.fetchone()
            if result:
                stored_password = get_val(result, 'password', 2)
                user_role = get_val(result, 'role', 3) or 'viewer'
                try:
                    if stored_password and bcrypt.checkpw(pwd.encode('utf-8'), str(stored_password).encode('utf-8')):
                        st.session_state.logged_in = True
                        st.session_state.username = user
                        st.session_state.role = user_role
                        st.rerun()
                    else:
                        st.error("Неверный логин или пароль")
                except Exception:
                    st.error("Ошибка аутентификации")
            else:
                st.error("Неверный логин или пароль")
        st.markdown("---")
        st.caption("Демо-доступ: admin / 1234")

# ==========================================
# SIDEBAR
# ==========================================
def render_sidebar():
    st.sidebar.markdown("### 📁 DocManager")
    st.sidebar.markdown(f"👤 {st.session_state.username}")
    st.sidebar.markdown(f"Роль: {st.session_state.role}")
    st.sidebar.markdown("---")
    if st.sidebar.button("🏠  Главная", use_container_width=True):
        st.session_state.current_view = "main"
        st.session_state.current_project_id = None
        st.session_state.current_folder_id = None
        st.session_state.search_query = ""
        st.session_state.selected_docs = set()
        st.session_state.doc_limit = PAGE_SIZE
        st.rerun()
    if st.sidebar.button("⭐  Избранное", use_container_width=True):
        st.session_state.current_view = "favorites"
        st.session_state.selected_docs = set()
        st.rerun()
    if st.sidebar.button("🕒  Недавние", use_container_width=True):
        st.session_state.current_view = "recent"
        st.session_state.selected_docs = set()
        st.rerun()
    if st.sidebar.button("📊  Статистика", use_container_width=True):
        st.session_state.current_view = "stats"
        st.session_state.selected_docs = set()
        st.rerun()
    if st.sidebar.button("🗑️  Корзина", use_container_width=True):
        st.session_state.current_view = "trash"
        st.session_state.selected_docs = set()
        st.rerun()
    st.sidebar.markdown("---")
    if st.session_state.current_view in ["project", "folder"]:
        st.sidebar.markdown("##### 📂 Навигация")
        with get_db() as conn:
            cursor = conn.cursor()
            if st.session_state.current_view == "folder":
                cursor.execute("SELECT project_id FROM folders WHERE id=? AND deleted_at IS NULL", (st.session_state.current_folder_id,))
                res = cursor.fetchone()
                project_id = get_val(res, 'project_id', 0) if res else st.session_state.current_project_id
            else:
                project_id = st.session_state.current_project_id
            
            if st.session_state.sidebar_last_project != project_id:
                st.session_state.sidebar_expanded = set()
                st.session_state.sidebar_last_project = project_id
            cursor.execute("SELECT id, name, parent_folder_id FROM folders WHERE project_id=? AND deleted_at IS NULL ORDER BY name", (project_id,))
            all_folders = cursor.fetchall()
        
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
                display_label = f"{base_label}  {'▾' if is_expanded else '▸'}" if has_children else base_label
                
                if depth > 0:
                    indent_ratio = min(depth * 0.07, 0.35)
                    col_indent, col_content = st.sidebar.columns([indent_ratio, 1 - indent_ratio])
                else:
                    col_content = st.sidebar.container()
                    
                with col_content:
                    if st.button(display_label, key=f"nav_tree_{fid}", use_container_width=True, type=button_type):
                        if is_expanded:
                            st.session_state.sidebar_expanded.discard(fid)
                        else:
                            st.session_state.sidebar_expanded.add(fid)
                        st.session_state.current_view = "folder"
                        st.session_state.current_folder_id = fid
                        st.session_state.search_query = ""
                        st.session_state.selected_docs = set()
                        st.session_state.doc_limit = PAGE_SIZE
                        st.rerun()
                if is_expanded:
                    draw_tree(fid, depth + 1)
        draw_tree(None)
    st.sidebar.markdown("---")
    if st.sidebar.button("🚪  Выйти", use_container_width=True):
        for key in list(st.session_state.keys()):
            del st.session_state[key]
        st.session_state.logged_in = False
        st.rerun()

# ==========================================
# КЛИКАБЕЛЬНЫЕ ХЛЕБНЫЕ КРОШКИ
# ==========================================
def render_breadcrumbs(project_name=None, folder_id=None, project_id=None):
    parts = [("🏠 Главная", "main", None, None)]
    if project_name:
        parts.append((f"📁 {project_name}", "project", project_id, project_id))
    if folder_id:
        chain = get_breadcrumb_chain(folder_id)
        for fid, fname in chain:
            parts.append((f"📂 {fname}", "folder", fid, project_id))
    
    bc_container = st.container()
    with bc_container:
        cols = st.columns(len(parts) * 2 - 1)
        for i, (label, view, target_id, proj_id) in enumerate(parts):
            col_idx = i * 2
            with cols[col_idx]:
                if i < len(parts) - 1:
                    if st.button(label, key=f"bc_{i}_{target_id}_{view}", use_container_width=True):
                        if view == "main":
                            st.session_state.current_view = "main"
                            st.session_state.current_project_id = None
                            st.session_state.current_folder_id = None
                        elif view == "project":
                            st.session_state.current_view = "project"
                            st.session_state.current_project_id = proj_id
                            st.session_state.current_folder_id = None
                        elif view == "folder":
                            st.session_state.current_view = "folder"
                            st.session_state.current_project_id = proj_id
                            st.session_state.current_folder_id = target_id
                        st.session_state.search_query = ""
                        st.session_state.selected_docs = set()
                        st.session_state.doc_limit = PAGE_SIZE
                        st.rerun()
                else:
                    st.markdown(f'<div class="breadcrumb-current">{label}</div>', unsafe_allow_html=True)
            
            if i < len(parts) - 1:
                with cols[col_idx + 1]:
                    st.markdown('<div style="text-align:center; padding:6px 0; color:#94a3b8; font-size:14px;">→</div>', unsafe_allow_html=True)

# ==========================================
# ПОИСК И ФИЛЬТРЫ
# ==========================================
def render_search_filters(project_id, folder_id=None):
    st.markdown("#### 🔍 Поиск и фильтры")
    col1, col2, col3 = st.columns([2, 1, 1])
    with col1:
        search = st.text_input("Поиск", value=st.session_state.search_query,
                              placeholder="Название документа или тег...",
                              label_visibility="collapsed", key="search_input")
        st.session_state.search_query = search
    with col2:
        status_options = ["Все"] + list(STATUS_CONFIG.keys())
        filter_status = st.selectbox("Статус", options=status_options,
            index=status_options.index(st.session_state.filter_status) if st.session_state.filter_status in status_options else 0,
            label_visibility="collapsed", key="filter_status_select")
        st.session_state.filter_status = filter_status
    with col3:
        sort_options = {
            "updated_desc": "📅 Новые сначала", "updated_asc": "📅 Старые сначала",
            "name_asc": "🔤 По названию А-Я", "name_desc": "🔤 По названию Я-А",
            "versions_desc": "📊 По версиям ↓",
        }
        sort_by = st.selectbox("Сортировка", options=list(sort_options.keys()),
            format_func=lambda x: sort_options[x],
            index=list(sort_options.keys()).index(st.session_state.sort_by) if st.session_state.sort_by in sort_options else 0,
            label_visibility="collapsed", key="sort_select")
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
                    
    if search or filter_status != "Все":
        if st.button("✕ Сбросить фильтры", key="reset_filters"):
            st.session_state.search_query = ""
            st.session_state.filter_status = "Все"
            st.session_state.sort_by = "updated_desc"
            st.rerun()

def filter_documents(docs, search_query, filter_status, sort_by):
    filtered = []
    for doc in docs:
        doc_name = str(get_val(doc, 'name', 1) or "")
        doc_tags = str(get_val(doc, 'tags', 4) or "")
        doc_status = get_val(doc, 'status', 2)
        if search_query:
            query_lower = search_query.lower()
            name_match = query_lower in doc_name.lower()
            tags_match = any(query_lower in tag.strip().lower() for tag in doc_tags.split(','))
            desc_match = query_lower in str(get_val(doc, 'description', 3) or "").lower()
            if not (name_match or tags_match or desc_match):
                continue
        if filter_status != "Все" and doc_status != filter_status:
            continue
        filtered.append(doc)
        
    if sort_by == "updated_desc":
        filtered.sort(key=lambda d: str(get_val(d, 'updated', 6) or ""), reverse=True)
    elif sort_by == "updated_asc":
        filtered.sort(key=lambda d: str(get_val(d, 'updated', 6) or ""))
    elif sort_by == "name_asc":
        filtered.sort(key=lambda d: str(get_val(d, 'name', 1)).lower())
    elif sort_by == "name_desc":
        filtered.sort(key=lambda d: str(get_val(d, 'name', 1)).lower(), reverse=True)
    elif sort_by == "versions_desc":
        filtered.sort(key=lambda d: int(get_val(d, 'version', 5) or 0), reverse=True)
    return filtered

# ==========================================
# КАРТОЧКА ДОКУМЕНТА
# ==========================================
def render_document_card(doc, context_project_name, context_folder_name=None, show_checkbox=False):
    doc_id = get_val(doc, 'id', 0)
    doc_name = str(get_val(doc, 'name', 1) or "")
    doc_status = get_val(doc, 'status', 2)
    doc_description = get_val(doc, 'description', 3)
    doc_tags = get_val(doc, 'tags', 4)
    doc_version = get_val(doc, 'version', 5)
    doc_updated = get_val(doc, 'updated', 6)
    doc_locked_by = get_val(doc, 'locked_by', 7) if len(doc) > 7 else None
    
    recent_key = f"recent_marked_{doc_id}"
    if recent_key not in st.session_state:
        add_to_recent(doc_id)
        st.session_state[recent_key] = True
        
    status_cfg = STATUS_CONFIG.get(doc_status, {"icon": "📄", "color": "#94a3b8"})
    fav_mark = "⭐" if is_favorite('doc', doc_id) else ""
    lock_badge = f'<span class="locked-badge">🔒 {doc_locked_by}</span>' if doc_locked_by else ""
    
    c_checkbox, c_icon, c_name, c_status, c_ver, c_menu = st.columns([0.04, 0.04, 0.50, 0.15, 0.10, 0.08])
    
    with c_checkbox:
        if show_checkbox:
            is_selected = st.checkbox("", key=f"sel_{doc_id}", value=doc_id in st.session_state.selected_docs, label_visibility="collapsed")
            if is_selected:
                st.session_state.selected_docs.add(doc_id)
            elif doc_id in st.session_state.selected_docs:
                st.session_state.selected_docs.discard(doc_id)
    
    with c_icon:
        st.markdown(f"<div style='font-size:18px; padding-top:4px;'>{get_file_icon(doc_name)}</div>", unsafe_allow_html=True)
    
    with c_name:
        st.markdown(f"**{doc_name}** {fav_mark} {lock_badge}")
    
    with c_status:
        st.markdown(f"<div style='color:#64748b; font-size:13px;'>{status_cfg['icon']} {doc_status}</div>", unsafe_allow_html=True)
    
    with c_ver:
        st.markdown(f"<div style='color:#94a3b8; font-size:13px;'>v{doc_version}</div>", unsafe_allow_html=True)
    
    with c_menu:
        with st.popover("⋮", key=f"pop_{doc_id}"):
            st.markdown(f"**{doc_name}**")
            st.caption(f"v{doc_version} · {format_date(doc_updated)}")
            st.markdown("---")
            
            with get_db() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT file_path FROM versions WHERE document_id=? ORDER BY version_num DESC LIMIT 1", (doc_id,))
                latest = cursor.fetchone()
                
            if latest and os.path.exists(get_val(latest, 'file_path', 0)):
                f_path = get_val(latest, 'file_path', 0)
                ext = get_file_ext(f_path)
                with open(f_path, "rb") as f:
                    if st.download_button("⬇️ Скачать последнюю версию", data=f.read(),
                                         file_name=f"{doc_name}.{ext}", key=f"pop_dl_{doc_id}",
                                         use_container_width=True):
                        add_to_recent(doc_id)
            
            is_fav = is_favorite('doc', doc_id)
            if st.button("⭐ Убрать из избранного" if is_fav else "⭐ В избранное",
                        key=f"pop_fav_{doc_id}", use_container_width=True):
                toggle_favorite('doc', doc_id)
                add_to_recent(doc_id)
                st.rerun()
            
            if st.session_state.role in ['admin', 'editor']:
                st.markdown("---")
                new_name = st.text_input("Новое название", value=doc_name, key=f"pop_rename_{doc_id}")
                if new_name.strip() and new_name.strip() != doc_name:
                    if st.button("✏️ Переименовать", key=f"pop_rename_btn_{doc_id}", use_container_width=True):
                        with get_db() as conn:
                            cursor = conn.cursor()
                            cursor.execute("UPDATE documents SET name=? WHERE id=?", (new_name.strip(), doc_id))
                            conn.commit()
                        log_activity("переименовал документ", document_name=f"{doc_name} → {new_name.strip()}",
                                    project_name=context_project_name, folder_name=context_folder_name)
                        add_to_recent(doc_id)
                        st.success(f"Переименован в '{new_name.strip()}'")
                        st.rerun()
                
                new_status = st.selectbox("Статус", list(STATUS_CONFIG.keys()),
                    index=list(STATUS_CONFIG.keys()).index(doc_status) if doc_status in STATUS_CONFIG else 0,
                    key=f"pop_status_{doc_id}")
                if new_status != doc_status:
                    if st.button("💾 Сохранить статус", key=f"pop_status_btn_{doc_id}", use_container_width=True):
                        with get_db() as conn:
                            cursor = conn.cursor()
                            cursor.execute("UPDATE documents SET status=? WHERE id=?", (new_status, doc_id))
                            conn.commit()
                        log_activity(f"изменил статус на '{new_status}'", document_name=doc_name,
                                    project_name=context_project_name, folder_name=context_folder_name)
                        add_to_recent(doc_id)
                        st.rerun()
                
                if doc_locked_by:
                    if doc_locked_by == st.session_state.username:
                        if st.button("🔓 Разблокировать", key=f"pop_unlock_{doc_id}", use_container_width=True):
                            with get_db() as conn:
                                cursor = conn.cursor()
                                cursor.execute("UPDATE documents SET locked_by=NULL, locked_at=NULL WHERE id=?", (doc_id,))
                                conn.commit()
                            log_activity("разблокировал документ", document_name=doc_name,
                                        project_name=context_project_name, folder_name=context_folder_name)
                            st.rerun()
                    else:
                        st.info(f"🔒 Заблокировано: {doc_locked_by}")
                else:
                    if st.button("🔒 Заблокировать (check-out)", key=f"pop_lock_{doc_id}", use_container_width=True):
                        with get_db() as conn:
                            cursor = conn.cursor()
                            cursor.execute("UPDATE documents SET locked_by=?, locked_at=? WHERE id=?",
                                          (st.session_state.username, datetime.now().isoformat(), doc_id))
                            conn.commit()
                        log_activity("заблокировал документ", document_name=doc_name,
                                    project_name=context_project_name, folder_name=context_folder_name)
                        add_to_recent(doc_id)
                        st.rerun()
                
                if st.button("📦 Переместить в...", key=f"pop_move_{doc_id}", use_container_width=True):
                    move_dialog(doc_id, doc_name, st.session_state.current_project_id, st.session_state.current_folder_id)
                
                st.markdown("---")
                if st.button("🗑️ В корзину", key=f"pop_del_{doc_id}", use_container_width=True, type="primary"):
                    with get_db() as conn:
                        cursor = conn.cursor()
                        cursor.execute("UPDATE documents SET deleted_at=? WHERE id=?", (datetime.now().isoformat(), doc_id))
                        conn.commit()
                    log_activity("переместил в корзину", document_name=doc_name,
                                project_name=context_project_name, folder_name=context_folder_name)
                    st.session_state.selected_docs.discard(doc_id)
                    st.rerun()
    
    with st.expander("📋 Подробности и история версий", expanded=False):
        meta_col1, meta_col2 = st.columns(2)
        with meta_col1:
            if doc_description:
                st.markdown(f"**📝 Описание:** {doc_description}")
            if doc_tags:
                tags_html = " ".join([
                    f"<span style='background:#e0e7ff; color:#4338ca; padding:2px 8px; border-radius:10px; font-size:12px; margin-right:4px;'>🏷️ {t.strip()}</span>"
                    for t in str(doc_tags).split(',') if t.strip()
                ])
                st.markdown(f"**Теги:** {tags_html}", unsafe_allow_html=True)
            st.markdown(f"**📅 Обновлено:** {format_date(doc_updated)}")
        with meta_col2:
            st.markdown(f"**📊 Версий:** {doc_version}")
            st.markdown(f"**📌 Статус:** {status_cfg['icon']} {doc_status}")
        
        st.markdown("---")
        
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("""SELECT id, version_num, file_path FROM versions 
                             WHERE document_id=? ORDER BY version_num DESC LIMIT 1""", (doc_id,))
            latest_ver = cursor.fetchone()
        if latest_ver:
            latest_path = get_val(latest_ver, 'file_path', 2)
            with st.expander("👁️ Предпросмотр последней версии", expanded=False):
                render_file_preview(latest_path, doc_name, doc_id=doc_id)
        
        st.markdown("---")
        
        if st.session_state.role in ['admin', 'editor']:
            with st.expander("📤 Загрузить новую версию", expanded=False):
                if doc_locked_by and doc_locked_by != st.session_state.username:
                    st.warning(f"🔒 Документ заблокирован пользователем **{doc_locked_by}**.")
                else:
                    st.caption("Название, теги и описание сохранятся. Изменится только файл.")
                    with st.form(key=f"upload_ver_form_{doc_id}"):
                        new_file = st.file_uploader("Выберите файл", type=ALLOWED_EXTENSIONS,
                                                   key=f"new_file_uploader_{doc_id}", label_visibility="collapsed")
                        submit_new_ver = st.form_submit_button("📤 Загрузить новую версию",
                                                              use_container_width=True, type="primary")
                        if submit_new_ver:
                            if not new_file:
                                st.error("Выберите файл!")
                            else:
                                with get_db() as conn:
                                    cursor = conn.cursor()
                                    cursor.execute("SELECT MAX(version_num) FROM versions WHERE document_id=?", (doc_id,))
                                    res = cursor.fetchone()
                                    max_ver = int(get_val(res, 'MAX(version_num)', 0) or 0)
                                    new_ver = max_ver + 1
                                    file_ext = new_file.name.split('.')[-1]
                                    unique_filename = f"{uuid.uuid4().hex}.{file_ext}"
                                    file_path = os.path.join(UPLOAD_DIR, unique_filename)
                                    with open(file_path, "wb") as f:
                                        f.write(new_file.getbuffer())
                                    cursor.execute(
                                        "INSERT INTO versions (document_id, version_num, file_path, uploaded_by, uploaded_at) VALUES (?, ?, ?, ?, ?)",
                                        (doc_id, new_ver, file_path, st.session_state.username, datetime.now().isoformat())
                                    )
                                    conn.commit()
                                log_activity(f"загрузил версию {new_ver}", document_name=doc_name,
                                            project_name=context_project_name, folder_name=context_folder_name)
                                add_to_recent(doc_id)
                                st.success(f"✅ Версия {new_ver} добавлена!")
                                st.rerun()
        
        st.markdown("---")
        
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("""SELECT id, version_num, file_path, uploaded_by, uploaded_at
                              FROM versions WHERE document_id=? ORDER BY version_num DESC""", (doc_id,))
            versions = cursor.fetchall()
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
                        if st.download_button(
                            label=f"⬇️ v{ver_num}",
                            data=file_bytes,
                            file_name=f"{doc_name}_v{ver_num}.{f_path.split('.')[-1]}",
                            mime="application/octet-stream",
                            key=f"dl_{doc_id}_{ver_id}",
                            use_container_width=True
                        ):
                            add_to_recent(doc_id)
                            st.rerun()

# ==========================================
# ПАНЕЛЬ МАССОВЫХ ОПЕРАЦИЙ
# ==========================================
def render_bulk_actions_panel(project_id, folder_id, project_name, folder_name):
    selected = st.session_state.selected_docs
    if not selected:
        return
    st.markdown("---")
    st.markdown(f"### ✅ Выбрано документов: {len(selected)}")
    bcol1, bcol2, bcol3, bcol4, bcol5 = st.columns(5)
    with bcol1:
        new_status = st.selectbox("Статус для всех", list(STATUS_CONFIG.keys()), key="bulk_status")
        if st.button("📌 Изменить статус", use_container_width=True):
            with get_db() as conn:
                cursor = conn.cursor()
                for doc_id in selected:
                    cursor.execute("UPDATE documents SET status=? WHERE id=?", (new_status, doc_id))
                conn.commit()
            log_activity(f"массово изменил статус на '{new_status}' ({len(selected)} шт.)",
                        project_name=project_name, folder_name=folder_name)
            st.session_state.selected_docs = set()
            st.rerun()
    with bcol2:
        if st.button("📦 Переместить выбранные", use_container_width=True):
            st.info("Используйте '⋮' на каждой карточке для точного выбора папки.")
    with bcol3:
        if st.button("📥 Скачать архивом (ZIP)", use_container_width=True):
            zip_buffer = io.BytesIO()
            with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
                for doc_id in selected:
                    with get_db() as conn:
                        cursor = conn.cursor()
                        cursor.execute("SELECT name FROM documents WHERE id=?", (doc_id,))
                        doc_row = cursor.fetchone()
                        if not doc_row:
                            continue
                        d_name = get_val(doc_row, 'name', 0)
                        cursor.execute("SELECT file_path FROM versions WHERE document_id=? ORDER BY version_num DESC LIMIT 1", (doc_id,))
                        ver_row = cursor.fetchone()
                        if ver_row and os.path.exists(get_val(ver_row, 'file_path', 0)):
                            f_path = get_val(ver_row, 'file_path', 0)
                            ext = get_file_ext(f_path)
                            zip_file.write(f_path, f"{d_name}.{ext}")
            zip_buffer.seek(0)
            st.download_button("⬇️ Скачать ZIP", data=zip_buffer.getvalue(),
                              file_name=f"documents_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip",
                              mime="application/zip", use_container_width=True)
    with bcol4:
        if st.button("🗑️ В корзину", use_container_width=True, type="primary"):
            with get_db() as conn:
                cursor = conn.cursor()
                now = datetime.now().isoformat()
                for doc_id in selected:
                    cursor.execute("UPDATE documents SET deleted_at=? WHERE id=?", (now, doc_id))
                conn.commit()
            log_activity(f"массово переместил в корзину ({len(selected)} шт.)",
                        project_name=project_name, folder_name=folder_name)
            st.session_state.selected_docs = set()
            st.rerun()
    with bcol5:
        if st.button("✕ Снять выделение", use_container_width=True):
            st.session_state.selected_docs = set()
            st.rerun()

# ==========================================
# КОМПАКТНАЯ КАРТОЧКА
# ==========================================
def render_compact_doc_card(doc, prefix=""):
    doc_id = get_val(doc, 'item_id', 1)
    doc_name = str(get_val(doc, 'name', 2) or "")
    doc_status = get_val(doc, 'status', 3)
    doc_version = get_val(doc, 'version', 6)
    doc_updated = get_val(doc, 'updated', 7)
    project_name = str(get_val(doc, 'project_name', 10) or "")
    project_id = get_val(doc, 'project_id', 9)
    folder_id = get_val(doc, 'folder_id', 11)
    status_cfg = STATUS_CONFIG.get(doc_status, {"icon": "📄", "color": "#94a3b8"})
    
    st.markdown(f"""
    <div class="recent-card">
        <div style="display:flex; justify-content:space-between; align-items:center;">
            <div>
                <div style="font-weight:600; color:#1e293b;">{get_file_icon(doc_name)} {doc_name}</div>
                <div style="font-size:12px; color:#64748b; margin-top:2px;">
                    {status_cfg['icon']} {doc_status} · v{doc_version} · 📁 {project_name}
                </div>
            </div>
            <div style="font-size:12px; color:#94a3b8;">{format_date(doc_updated)}</div>
        </div>
    </div>
    """, unsafe_allow_html=True)
    
    # Добавлен префикс к ключу для избежания дубликатов
    if st.button(f"📂 Перейти к документу", key=f"{prefix}go_doc_{doc_id}", use_container_width=True):
        st.session_state.current_project_id = project_id
        if folder_id:
            st.session_state.current_folder_id = folder_id
            st.session_state.current_view = "folder"
        else:
            st.session_state.current_folder_id = None
            st.session_state.current_view = "project"
        st.session_state.doc_limit = PAGE_SIZE
        st.rerun()

def render_compact_project_card(project):
    project_id = get_val(project, 'item_id', 1)
    project_name = str(get_val(project, 'name', 2) or "")
    project_color = get_val(project, 'project_color', 13) or "#667eea"
    
    # Получаем статистику проекта
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM documents WHERE project_id=? AND deleted_at IS NULL", (project_id,))
        doc_count = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM folders WHERE project_id=? AND deleted_at IS NULL", (project_id,))
        folder_count = cursor.fetchone()[0]
    
    st.markdown(f"""
    <div class="recent-card" style="border-left: 4px solid {project_color};">
        <div style="display:flex; justify-content:space-between; align-items:center;">
            <div>
                <div style="font-weight:600; color:#1e293b;">📁 {project_name}</div>
                <div style="font-size:12px; color:#64748b; margin-top:2px;">
                    📄 {doc_count} документов · 📂 {folder_count} папок
                </div>
            </div>
        </div>
    </div>
    """, unsafe_allow_html=True)
    
    if st.button(f"📂 Открыть проект", key=f"go_project_{project_id}", use_container_width=True):
        st.session_state.current_project_id = project_id
        st.session_state.current_folder_id = None
        st.session_state.current_view = "project"
        st.session_state.doc_limit = PAGE_SIZE
        st.session_state.selected_docs = set()
        st.rerun()

def render_compact_folder_card(folder):
    folder_id = get_val(folder, 'item_id', 1)
    folder_name = str(get_val(folder, 'name', 2) or "")
    project_id = get_val(folder, 'project_id', 9)
    full_path = get_folder_full_path(folder_id)
    
    st.markdown(f"""
    <div class="recent-card">
        <div style="display:flex; justify-content:space-between; align-items:center;">
            <div>
                <div style="font-weight:600; color:#1e293b;">📂 {folder_name}</div>
                <div style="font-size:12px; color:#64748b; margin-top:2px;">
                    📁 {full_path}
                </div>
            </div>
        </div>
    </div>
    """, unsafe_allow_html=True)
    
    if st.button(f"📂 Перейти в папку", key=f"go_folder_{folder_id}", use_container_width=True):
        st.session_state.current_project_id = project_id
        st.session_state.current_folder_id = folder_id
        st.session_state.current_view = "folder"
        st.session_state.doc_limit = PAGE_SIZE
        st.rerun()

# ==========================================
# ФОРМА ЗАГРУЗКИ
# ==========================================
def render_upload_form(project_id, folder_id, project_name, folder_name=None):
    with st.form(f"upload_form_{folder_id or 'root'}", clear_on_submit=True):
        st.markdown("##### 📤 Загрузить документ")
        st.caption("💡 Перетащите файл в область ниже или нажмите для выбора")
        col1, col2 = st.columns(2)
        with col1:
            doc_name = st.text_input("Название документа *")
            tags = st.text_input("Теги (через запятую)", placeholder="отчет, финансы, 2024")
            description = st.text_area("Описание", placeholder="Краткое описание...")
            status = st.selectbox("Статус", list(STATUS_CONFIG.keys()))
        with col2:
            uploaded_file = st.file_uploader("Выберите файл", type=ALLOWED_EXTENSIONS)
            st.caption(f"Форматы: {', '.join(ALLOWED_EXTENSIONS)}")
        submitted = st.form_submit_button("📤 Загрузить документ", use_container_width=True, type="primary")
        if submitted:
            if not doc_name.strip():
                st.error("Укажите название!")
            elif not uploaded_file:
                st.error("Выберите файл!")
            else:
                with get_db() as conn:
                    cursor = conn.cursor()
                    if folder_id:
                        cursor.execute("SELECT id FROM documents WHERE name=? AND folder_id=? AND deleted_at IS NULL", (doc_name.strip(), folder_id))
                    else:
                        cursor.execute("SELECT id FROM documents WHERE name=? AND project_id=? AND folder_id IS NULL AND deleted_at IS NULL", (doc_name.strip(), project_id))
                    doc = cursor.fetchone()
                    file_ext = uploaded_file.name.split('.')[-1]
                    unique_filename = f"{uuid.uuid4().hex}.{file_ext}"
                    file_path = os.path.join(UPLOAD_DIR, unique_filename)
                    with open(file_path, "wb") as f:
                        f.write(uploaded_file.getbuffer())
                    if doc:
                        d_id = get_val(doc, 'id', 0)
                        cursor.execute("SELECT MAX(version_num) FROM versions WHERE document_id=?", (d_id,))
                        res = cursor.fetchone()
                        max_ver = int(get_val(res, 'MAX(version_num)', 0) or 0)
                        new_ver = max_ver + 1
                        cursor.execute("INSERT INTO versions (document_id, version_num, file_path, uploaded_by, uploaded_at) VALUES (?, ?, ?, ?, ?)",
                                       (d_id, new_ver, file_path, st.session_state.username, datetime.now().isoformat()))
                        st.success(f"✅ Добавлена версия {new_ver}")
                        log_activity("загрузил новую версию", document_name=doc_name, project_name=project_name, folder_name=folder_name)
                        add_to_recent(d_id)
                    else:
                        if folder_id:
                            cursor.execute("""INSERT INTO documents (project_id, folder_id, name, tags, description, status, created_by, created_at)
                                              VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                                           (project_id, folder_id, doc_name.strip(), tags, description, status, st.session_state.username, datetime.now().isoformat()))
                        else:
                            cursor.execute("""INSERT INTO documents (project_id, name, tags, description, status, created_by, created_at)
                                              VALUES (?, ?, ?, ?, ?, ?, ?)""",
                                           (project_id, doc_name.strip(), tags, description, status, st.session_state.username, datetime.now().isoformat()))
                        d_id = cursor.lastrowid
                        cursor.execute("INSERT INTO versions (document_id, version_num, file_path, uploaded_by, uploaded_at) VALUES (?, ?, ?, ?, ?)",
                                       (d_id, 1, file_path, st.session_state.username, datetime.now().isoformat()))
                        st.success(f"✅ Документ '{doc_name.strip()}' создан!")
                        log_activity("загрузил документ", document_name=doc_name.strip(), project_name=project_name, folder_name=folder_name)
                        add_to_recent(d_id)
                    conn.commit()
                get_all_tags.clear()
                get_all_projects.clear()
                st.session_state.show_upload_form = False
                st.rerun()

def render_upload_section(project_id, folder_id, project_name, folder_name=None):
    context = f"{project_id}_{folder_id if folder_id else 'root'}"
    if st.session_state.upload_form_context != context:
        st.session_state.upload_form_context = context
        st.session_state.show_upload_form = False
    is_open = st.session_state.show_upload_form
    label = "✕ Скрыть форму" if is_open else "📤 Загрузить документ"
    if st.button(label, key=f"toggle_upload_{context}", type="secondary" if is_open else "primary"):
        st.session_state.show_upload_form = not is_open
        is_open = st.session_state.show_upload_form
    if is_open:
        render_upload_form(project_id, folder_id, project_name, folder_name)

# ==========================================
# ЭКРАНЫ
# ==========================================
def render_main_screen():
    st.markdown("## 📁 Хранилище документов")
    st.markdown("Добро пожаловать в систему управления документами.")
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    
    with st.expander("➕ Создать новый проект", expanded=False):
        col1, col2 = st.columns([3, 1])
        with col1:
            new_proj_name = st.text_input("Название проекта", key="new_proj_name")
        with col2:
            proj_color = st.color_picker("Цвет", value="#667eea", key="new_proj_color")
        if st.button("🚀 Создать проект", use_container_width=True, type="primary"):
            if new_proj_name.strip():
                with get_db() as conn:
                    cursor = conn.cursor()
                    cursor.execute("SELECT name FROM projects WHERE name=?", (new_proj_name.strip(),))
                    if cursor.fetchone():
                        st.error("Проект с таким названием уже существует!")
                    else:
                        cursor.execute("INSERT INTO projects (name, color, created_at) VALUES (?, ?, ?)",
                                       (new_proj_name.strip(), proj_color, datetime.now().isoformat()))
                        conn.commit()
                log_activity("создал проект", project_name=new_proj_name.strip())
                get_all_projects.clear()
                st.success(f"✅ Проект '{new_proj_name.strip()}' создан!")
                st.rerun()
            else:
                st.warning("Введите название")
    
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    
    fav_items = get_favorites()
    recent_docs = get_recent()
    
    # Разделяем избранное по типам
    fav_projects = [item for item in fav_items if get_val(item, 'item_type', 0) == 'project']
    fav_docs = [item for item in fav_items if get_val(item, 'item_type', 0) == 'doc']
    
    if fav_projects or fav_docs or recent_docs:
        # Избранные проекты — отдельным блоком сверху
        if fav_projects:
            st.markdown("### 📁 Избранные проекты")
            proj_cols = st.columns(min(len(fav_projects), 3))
            for idx, proj in enumerate(fav_projects[:6]):
                with proj_cols[idx % 3]:
                    render_compact_project_card(proj)
            if len(fav_projects) > 6:
                if st.button(f"Показать все проекты ({len(fav_projects)})", key="show_all_fav_projects", use_container_width=True):
                    st.session_state.current_view = "favorites"
                    st.rerun()
            st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
        
                # Избранные документы и недавние — в две колонки
        quick_col1, quick_col2 = st.columns(2)
        with quick_col1:
            if fav_docs:
                st.markdown("### ⭐ Избранные документы")
                for doc in fav_docs[:5]:
                    render_compact_doc_card(doc, prefix="main_fav_")  # <-- ДОБАВЛЕН ПРЕФИКС
                if len(fav_docs) > 5:
                    if st.button(f"Показать все ({len(fav_docs)})", key="show_all_fav", use_container_width=True):
                        st.session_state.current_view = "favorites"
                        st.rerun()
        with quick_col2:
            if recent_docs:
                st.markdown("### 🕒 Недавние документы")
                for doc in recent_docs[:5]:
                    render_compact_doc_card(doc, prefix="main_recent_")  # <-- ДОБАВЛЕН ПРЕФИКС
                if len(recent_docs) > 5:
                    if st.button(f"Показать все ({len(recent_docs)})", key="show_all_recent", use_container_width=True):
                        st.session_state.current_view = "recent"
                        st.rerun()
        st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    
    # Фильтруем только документы для блока "Недавние"
    recent_docs_list = [item for item in fav_items if get_val(item, 'item_type', 0) == 'doc'] if False else get_recent()
    
    if fav_items or recent_docs:
        quick_col1, quick_col2 = st.columns(2)
        with quick_col1:
            fav_docs = [item for item in fav_items if get_val(item, 'item_type', 0) == 'doc']
            if fav_docs:
                st.markdown("### ⭐ Избранные документы")
                for doc in fav_docs[:5]:
                    render_compact_doc_card(doc)
                if len(fav_docs) > 5:
                    if st.button(f"Показать все ({len(fav_docs)})", key="show_all_fav", use_container_width=True):
                        st.session_state.current_view = "favorites"
                        st.rerun()
        with quick_col2:
            if recent_docs:
                st.markdown("### 🕒 Недавние документы")
                for doc in recent_docs[:5]:
                    render_compact_doc_card(doc)
                if len(recent_docs) > 5:
                    if st.button(f"Показать все ({len(recent_docs)})", key="show_all_recent", use_container_width=True):
                        st.session_state.current_view = "recent"
                        st.rerun()
        st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM projects")
        total_projects = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM documents WHERE deleted_at IS NULL")
        total_docs = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM folders WHERE deleted_at IS NULL")
        total_folders = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM versions")
        total_versions = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM documents WHERE deleted_at IS NOT NULL")
        trash_count = cursor.fetchone()[0]

    mcol1, mcol2, mcol3, mcol4, mcol5 = st.columns(5)
    with mcol1:
        st.metric("📁 Проектов", total_projects)
    with mcol2:
        st.metric("📂 Папок", total_folders)
    with mcol3:
        st.metric("📄 Документов", total_docs)
    with mcol4:
        st.metric("📊 Версий", total_versions)
    with mcol5:
        st.metric("🗑️ В корзине", trash_count)
    
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    
    projects = get_all_projects()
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
                        <h3 style="margin:0; color:#1e293b;">📁 {proj_name}</h3>
                        <p style="margin:4px 0 0 0; color:#64748b; font-size:13px;">
                            📄 {doc_count} документов · 📂 {folder_count} папок · 📅 Обновлено: {format_date(last_update)}
                        </p>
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
                    st.session_state.selected_docs = set()
                    st.session_state.doc_limit = PAGE_SIZE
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
                                with get_db() as conn:
                                    cursor = conn.cursor()
                                    cursor.execute("UPDATE projects SET name=?, color=? WHERE id=?", (new_name.strip(), new_color, proj_id))
                                    conn.commit()
                                log_activity("обновил проект", project_name=new_name.strip())
                                st.success("Проект обновлён!")
                                st.rerun()
                    if st.button(f"🗑️ Удалить проект '{proj_name}'", key=f"del_proj_{proj_id}", type="primary"):
                        with get_db() as conn:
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
                        get_all_projects.clear()
                        get_all_tags.clear()
                        st.success(f"Проект '{proj_name}' удалён!")
                        st.rerun()
            st.markdown("")
    else:
        st.info("Пока нет проектов. Создайте первый проект! 🚀")

def render_favorites_screen():
    st.markdown("## ⭐ Избранное")
    st.caption("Сохраненные проекты, папки и документы для быстрого доступа.")
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    
    fav_items = get_favorites()
    if fav_items:
        st.caption(f"Всего в избранном: {len(fav_items)}")
        
        # Группируем по типам
        fav_projects = [item for item in fav_items if get_val(item, 'item_type', 0) == 'project']
        fav_folders = [item for item in fav_items if get_val(item, 'item_type', 0) == 'folder']
        fav_docs = [item for item in fav_items if get_val(item, 'item_type', 0) == 'doc']
        
        if fav_projects:
            st.subheader("📁 Избранные проекты")
            for item in fav_projects:
                render_compact_project_card(item)
            st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
        
        if fav_folders:
            st.subheader("📂 Избранные папки")
            for item in fav_folders:
                render_compact_folder_card(item)
            st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
        
        if fav_docs:
            st.subheader("📄 Избранные документы")
            for item in fav_docs:
                render_compact_doc_card(item, prefix="fav_screen_")  # <-- ДОБАВЛЕН ПРЕФИКС
    else:
        st.info("⭐ В избранном пока пусто. Добавьте проекты, папки или документы через соответствующие кнопки.")

def render_recent_screen():
    st.markdown("## 🕒 Недавние документы")
    st.caption("Последние 10 документов, с которыми вы работали.")
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    recent_docs = get_recent()
    if recent_docs:
        for doc in recent_docs:
            render_compact_doc_card(doc, prefix="recent_screen_")  # <-- ДОБАВЛЕН ПРЕФИКС
    else:
        st.info("🕒 Пока нет недавних документов. Начните работу с документами, и они появятся здесь.")

def render_project_screen():
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT name, color FROM projects WHERE id=?", (st.session_state.current_project_id,))
        project = cursor.fetchone()
    if not project:
        st.error("Проект не найден")
        st.session_state.current_view = "main"
        st.rerun()
        return
    proj_name = get_val(project, 'name', 0)
    proj_color = get_val(project, 'color', 1)
    proj_name = get_val(project, 'name', 0)
    proj_color = get_val(project, 'color', 1)
    
    # Кнопка избранного для проекта
    is_fav_project = is_favorite('project', st.session_state.current_project_id)
    fav_btn_label = "⭐ Убрать проект из избранного" if is_fav_project else "☆ Добавить проект в избранное"
    
    st.markdown(f"""
    <div style="background: linear-gradient(135deg, {proj_color} 0%, {proj_color}cc 100%);
                padding: 24px; border-radius: 12px; color: white; margin-bottom: 20px;">
        <div style="display: flex; justify-content: space-between; align-items: center;">
            <div>
                <h2 style="margin: 0; color: white;">📁 {proj_name}</h2>
                <p style="margin: 8px 0 0 0; opacity: 0.9;">Управление документами проекта</p>
            </div>
        </div>
    </div>
    """, unsafe_allow_html=True)
    
    if st.button(fav_btn_label, key=f"fav_project_header_{st.session_state.current_project_id}"):
        toggle_favorite('project', st.session_state.current_project_id)
        st.rerun()
    render_breadcrumbs(project_name=proj_name, project_id=st.session_state.current_project_id)
    
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM folders WHERE project_id=? AND deleted_at IS NULL", (st.session_state.current_project_id,))
        folder_count = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM documents WHERE project_id=? AND deleted_at IS NULL", (st.session_state.current_project_id,))
        doc_count = cursor.fetchone()[0]
    pm1, pm2 = st.columns(2)
    with pm1:
        st.metric("📂 Папок", folder_count)
    with pm2:
        st.metric("📄 Документов", doc_count)
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    
    col_action1, col_action2 = st.columns(2)
    with col_action1:
        with st.expander("➕ Создать папку", expanded=False):
            new_folder_name = st.text_input("Название папки", key="new_folder_proj")
            if st.button("📂 Создать папку", use_container_width=True, type="primary"):
                if new_folder_name.strip():
                    with get_db() as conn:
                        cursor = conn.cursor()
                        cursor.execute("INSERT INTO folders (project_id, parent_folder_id, name, created_at, created_by) VALUES (?, NULL, ?, ?, ?)",
                                       (st.session_state.current_project_id, new_folder_name.strip(), datetime.now().isoformat(), st.session_state.username))
                        conn.commit()
                    log_activity("создал папку", project_name=proj_name, folder_name=new_folder_name.strip())
                    get_all_projects.clear()
                    st.success(f"✅ Папка '{new_folder_name.strip()}' создана!")
                    st.rerun()
    with col_action2:
        render_upload_section(st.session_state.current_project_id, None, proj_name, None)
    
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""SELECT f.id, f.name,
                          (SELECT COUNT(*) FROM folders sf WHERE sf.parent_folder_id=f.id AND sf.deleted_at IS NULL) as subfolder_count,
                          (SELECT COUNT(*) FROM documents d WHERE d.folder_id=f.id AND d.deleted_at IS NULL) as doc_count
                          FROM folders f WHERE f.project_id=? AND f.parent_folder_id IS NULL AND f.deleted_at IS NULL ORDER BY name""",
                       (st.session_state.current_project_id,))
        folders = cursor.fetchall()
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
                <div style="background: white; border: 1px solid #e2e8f0; border-radius: 10px; padding: 16px; margin-bottom: 8px;">
                    <div style="font-size: 16px; font-weight: 600;">📂 {folder_name}</div>
                    <div style="font-size: 12px; color: #64748b; margin-top: 4px;">
                        📁 {sub_count} подпапок · 📄 {doc_count_f} документов
                    </div>
                </div>
                """, unsafe_allow_html=True)
                open_col, move_col = st.columns(2)
                with open_col:
                    if st.button(f"Открыть", key=f"open_folder_{folder_id}", use_container_width=True):
                        st.session_state.current_view = "folder"
                        st.session_state.current_folder_id = folder_id
                        st.session_state.search_query = ""
                        st.session_state.selected_docs = set()
                        st.session_state.doc_limit = PAGE_SIZE
                        st.rerun()
                with move_col:
                    if st.button(f"📦 Переместить", key=f"move_folder_{folder_id}", use_container_width=True):
                        move_folder_dialog(folder_id, folder_name, st.session_state.current_project_id)
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    render_search_filters(st.session_state.current_project_id, None)
    st.markdown("##### 📄 Документы в корне проекта")
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""SELECT d.id, d.name, d.status, d.description, d.tags, MAX(v.version_num) as version, MAX(v.uploaded_at) as updated, d.locked_by
                          FROM documents d
                          LEFT JOIN versions v ON d.id = v.document_id
                          WHERE d.project_id=? AND d.folder_id IS NULL AND d.deleted_at IS NULL
                          GROUP BY d.id""", (st.session_state.current_project_id,))
        docs = cursor.fetchall()
    filtered_docs = filter_documents(docs, st.session_state.search_query, st.session_state.filter_status, st.session_state.sort_by)
    
    display_docs = filtered_docs[:st.session_state.doc_limit]
    if display_docs:
        st.caption(f"Показано {len(display_docs)} из {len(filtered_docs)}")
        for doc in display_docs:
            render_document_card(doc, proj_name, None, show_checkbox=True)
        if len(filtered_docs) > st.session_state.doc_limit:
            remaining = len(filtered_docs) - st.session_state.doc_limit
            if st.button(f"📄 Показать ещё ({remaining} осталось)", use_container_width=True):
                st.session_state.doc_limit += PAGE_SIZE
                st.rerun()
        render_bulk_actions_panel(st.session_state.current_project_id, None, proj_name, None)
    elif docs:
        st.info("🔍 Нет документов по фильтрам")
    else:
        st.info("В корне проекта пока нет документов")

def render_folder_screen():
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT name, project_id, parent_folder_id FROM folders WHERE id=? AND deleted_at IS NULL",
                       (st.session_state.current_folder_id,))
        folder = cursor.fetchone()
    if not folder:
        st.error("Папка не найдена")
        st.session_state.current_view = "main"
        st.rerun()
        return
    folder_name = get_val(folder, 'name', 0)
    project_id = get_val(folder, 'project_id', 1)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT name, color FROM projects WHERE id=?", (project_id,))
        project = cursor.fetchone()
    proj_name = get_val(project, 'name', 0)
    proj_color = get_val(project, 'color', 1)
    
    # Заголовок папки с кнопкой избранного
    is_fav_folder = is_favorite('folder', st.session_state.current_folder_id)
    fav_btn_label = "⭐ Убрать из избранного" if is_fav_folder else "☆ Добавить папку в избранное"
    
    st.markdown(f"""
    <div style="background: linear-gradient(135deg, {proj_color} 0%, {proj_color}cc 100%;
                padding: 24px; border-radius: 12px; color: white; margin-bottom: 20px;">
        <div style="display: flex; justify-content: space-between; align-items: center;">
            <div>
                <h2 style="margin: 0; color: white;">📂 {folder_name}</h2>
                <p style="margin: 8px 0 0 0; opacity: 0.9;">в проекте «{proj_name}»</p>
            </div>
        </div>
    </div>
    """, unsafe_allow_html=True)
    
    if st.button(fav_btn_label, key=f"fav_folder_header_{st.session_state.current_folder_id}"):
        toggle_favorite('folder', st.session_state.current_folder_id)
        st.rerun()
        
    render_breadcrumbs(project_name=proj_name, folder_id=st.session_state.current_folder_id, project_id=project_id)
    
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM folders WHERE parent_folder_id=? AND deleted_at IS NULL", (st.session_state.current_folder_id,))
        sub_count = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM documents WHERE folder_id=? AND deleted_at IS NULL", (st.session_state.current_folder_id,))
        doc_count = cursor.fetchone()[0]
    fm1, fm2 = st.columns(2)
    with fm1:
        st.metric("📂 Подпапок", sub_count)
    with fm2:
        st.metric("📄 Документов", doc_count)
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    
    with st.expander("⚙️ Управление папкой", expanded=False):
        uc1, uc2, uc3 = st.columns(3)
        with uc1:
            new_folder_name = st.text_input("Новое название", value=folder_name, key="rename_folder")
            if st.button("✏️ Переименовать", key="rename_folder_btn", use_container_width=True):
                if new_folder_name.strip() and new_folder_name.strip() != folder_name:
                    with get_db() as conn:
                        cursor = conn.cursor()
                        cursor.execute("UPDATE folders SET name=? WHERE id=?", (new_folder_name.strip(), st.session_state.current_folder_id))
                        conn.commit()
                    log_activity("переименовал папку", project_name=proj_name, folder_name=f"{folder_name} → {new_folder_name.strip()}")
                    st.success(f"Папка переименована!")
                    st.rerun()
        with uc2:
            st.markdown("<br>", unsafe_allow_html=True)
            if st.button("📦 Переместить папку", key="move_current_folder", use_container_width=True):
                move_folder_dialog(st.session_state.current_folder_id, folder_name, project_id)
        with uc3:
            st.markdown("<br>", unsafe_allow_html=True)
            if st.button(f"🗑️ В корзину", key="del_folder", type="primary", use_container_width=True):
                with get_db() as conn:
                    cursor = conn.cursor()
                    now = datetime.now().isoformat()
                    def soft_delete_folder(fid):
                        cursor.execute("SELECT id FROM folders WHERE parent_folder_id=? AND deleted_at IS NULL", (fid,))
                        for s in cursor.fetchall():
                            soft_delete_folder(get_val(s, 'id', 0))
                        cursor.execute("UPDATE documents SET deleted_at=? WHERE folder_id=? AND deleted_at IS NULL", (now, fid))
                        cursor.execute("UPDATE folders SET deleted_at=? WHERE id=?", (now, fid))
                    soft_delete_folder(st.session_state.current_folder_id)
                    conn.commit()
                log_activity("переместил папку в корзину", project_name=proj_name, folder_name=folder_name)
                st.session_state.current_view = "project"
                st.session_state.current_project_id = project_id
                st.session_state.current_folder_id = None
                st.session_state.selected_docs = set()
                get_all_projects.clear()
                get_all_tags.clear()
                st.success(f"Папка '{folder_name}' перемещена в корзину!")
                st.rerun()
    
    current_depth = get_folder_depth(st.session_state.current_folder_id)
    if current_depth < MAX_FOLDER_DEPTH:
        col_action1, col_action2 = st.columns(2)
        with col_action1:
            with st.expander("➕ Создать подпапку", expanded=False):
                new_subfolder_name = st.text_input("Название подпапки", key="new_subfolder")
                if st.button("📂 Создать подпапку", use_container_width=True, type="primary"):
                    if new_subfolder_name.strip():
                        with get_db() as conn:
                            cursor = conn.cursor()
                            cursor.execute("INSERT INTO folders (project_id, parent_folder_id, name, created_at, created_by) VALUES (?, ?, ?, ?, ?)",
                                           (project_id, st.session_state.current_folder_id, new_subfolder_name.strip(),
                                            datetime.now().isoformat(), st.session_state.username))
                            conn.commit()
                        log_activity("создал папку", project_name=proj_name, folder_name=new_subfolder_name.strip())
                        get_all_projects.clear()
                        st.success(f"✅ Папка создана!")
                        st.rerun()
        with col_action2:
            render_upload_section(project_id, st.session_state.current_folder_id, proj_name, folder_name)
    else:
        st.warning(f"⚠️ Достигнут максимум вложенности ({MAX_FOLDER_DEPTH})")
        render_upload_section(project_id, st.session_state.current_folder_id, proj_name, folder_name)
    
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""SELECT f.id, f.name,
                          (SELECT COUNT(*) FROM folders sf WHERE sf.parent_folder_id=f.id AND sf.deleted_at IS NULL) as subfolder_count,
                          (SELECT COUNT(*) FROM documents d WHERE d.folder_id=f.id AND d.deleted_at IS NULL) as doc_count
                          FROM folders f WHERE f.parent_folder_id=? AND f.deleted_at IS NULL ORDER BY name""",
                       (st.session_state.current_folder_id,))
        subfolders = cursor.fetchall()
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
                <div style="background: white; border: 1px solid #e2e8f0; border-radius: 10px; padding: 16px; margin-bottom: 8px;">
                    <div style="font-size: 16px; font-weight: 600;">📂 {sf_name}</div>
                    <div style="font-size: 12px; color: #64748b; margin-top: 4px;">
                        📁 {sf_sub_count} подпапок · 📄 {sf_doc_count} документов
                    </div>
                </div>
                """, unsafe_allow_html=True)
                open_col, move_col = st.columns(2)
                with open_col:
                    if st.button(f"Открыть", key=f"open_subfolder_{sf_id}", use_container_width=True):
                        st.session_state.current_view = "folder"
                        st.session_state.current_folder_id = sf_id
                        st.session_state.search_query = ""
                        st.session_state.selected_docs = set()
                        st.session_state.doc_limit = PAGE_SIZE
                        st.rerun()
                with move_col:
                    if st.button(f"📦 Переместить", key=f"move_subfolder_{sf_id}", use_container_width=True):
                        move_folder_dialog(sf_id, sf_name, project_id)
    
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    render_search_filters(project_id, st.session_state.current_folder_id)
    st.markdown("##### 📄 Документы в этой папке")
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""SELECT d.id, d.name, d.status, d.description, d.tags, MAX(v.version_num) as version, MAX(v.uploaded_at) as updated, d.locked_by
                          FROM documents d
                          LEFT JOIN versions v ON d.id = v.document_id
                          WHERE d.folder_id=? AND d.deleted_at IS NULL
                          GROUP BY d.id""", (st.session_state.current_folder_id,))
        docs = cursor.fetchall()
    filtered_docs = filter_documents(docs, st.session_state.search_query, st.session_state.filter_status, st.session_state.sort_by)
    
    display_docs = filtered_docs[:st.session_state.doc_limit]
    if display_docs:
        st.caption(f"Показано {len(display_docs)} из {len(filtered_docs)}")
        for doc in display_docs:
            render_document_card(doc, proj_name, folder_name, show_checkbox=True)
        if len(filtered_docs) > st.session_state.doc_limit:
            remaining = len(filtered_docs) - st.session_state.doc_limit
            if st.button(f"📄 Показать ещё ({remaining} осталось)", use_container_width=True):
                st.session_state.doc_limit += PAGE_SIZE
                st.rerun()
        render_bulk_actions_panel(project_id, st.session_state.current_folder_id, proj_name, folder_name)
    elif docs:
        st.info("🔍 Нет документов по фильтрам")
    else:
        st.info("В этой папке пока нет документов")

def render_trash_screen():
    st.markdown("## 🗑️ Корзина")
    st.caption(f"Удалённые элементы хранятся {TRASH_RETENTION_DAYS} дней, затем автоматически очищаются.")
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""SELECT d.id, d.name, d.deleted_at, d.project_id, p.name as project_name
                          FROM documents d JOIN projects p ON d.project_id = p.id
                          WHERE d.deleted_at IS NOT NULL ORDER BY d.deleted_at DESC""")
        deleted_docs = cursor.fetchall()
        cursor.execute("""SELECT f.id, f.name, f.deleted_at, p.name as project_name
                          FROM folders f JOIN projects p ON f.project_id = p.id
                          WHERE f.deleted_at IS NOT NULL ORDER BY f.deleted_at DESC""")
        deleted_folders = cursor.fetchall()
    
    if deleted_folders:
        st.subheader("📂 Удалённые папки")
        for f in deleted_folders:
            fid = get_val(f, 'id', 0)
            fname = get_val(f, 'name', 1)
            fdate = get_val(f, 'deleted_at', 2)
            pname = get_val(f, 'project_name', 3)
            col1, col2, col3, col4 = st.columns([3, 2, 1, 1])
            with col1:
                st.markdown(f"📂 **{fname}**")
                st.caption(f"Проект: {pname} · Удалено: {format_date(fdate)}")
            with col2:
                days_left = TRASH_RETENTION_DAYS - (datetime.now() - datetime.fromisoformat(fdate)).days
                st.caption(f"⏳ Осталось дней: {max(0, days_left)}")
            with col3:
                if st.button("♻️ Восстановить", key=f"restore_f_{fid}"):
                    with get_db() as conn:
                        cursor = conn.cursor()
                        cursor.execute("UPDATE folders SET deleted_at=NULL WHERE id=?", (fid,))
                        def restore_subfolders(parent_id):
                            cursor.execute("SELECT id FROM folders WHERE parent_folder_id=? AND deleted_at IS NOT NULL", (parent_id,))
                            for s in cursor.fetchall():
                                sid = get_val(s, 'id', 0)
                                cursor.execute("UPDATE folders SET deleted_at=NULL WHERE id=?", (sid,))
                                restore_subfolders(sid)
                        restore_subfolders(fid)
                        cursor.execute("UPDATE documents SET deleted_at=NULL WHERE folder_id=?", (fid,))
                        conn.commit()
                    st.rerun()
            with col4:
                if st.button("❌ Удалить навсегда", key=f"perm_del_f_{fid}", type="primary"):
                    with get_db() as conn:
                        cursor = conn.cursor()
                        def perm_delete_folder(fid):
                            cursor.execute("SELECT id FROM folders WHERE parent_folder_id=?", (fid,))
                            for s in cursor.fetchall():
                                perm_delete_folder(get_val(s, 'id', 0))
                            cursor.execute("SELECT id FROM documents WHERE folder_id=?", (fid,))
                            for d in cursor.fetchall():
                                did = get_val(d, 'id', 0)
                                cursor.execute("SELECT file_path FROM versions WHERE document_id=?", (did,))
                                for v in cursor.fetchall():
                                    if os.path.exists(get_val(v, 'file_path', 0)):
                                        try: os.remove(get_val(v, 'file_path', 0))
                                        except: pass
                                cursor.execute("DELETE FROM versions WHERE document_id=?", (did,))
                            cursor.execute("DELETE FROM documents WHERE folder_id=?", (fid,))
                            cursor.execute("DELETE FROM folders WHERE id=?", (fid,))
                        perm_delete_folder(fid)
                        conn.commit()
                    st.rerun()
    else:
        st.info("📂 Удалённых папок нет")
    
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    
    if deleted_docs:
        st.subheader("📄 Удалённые документы")
        for d in deleted_docs:
            did = get_val(d, 'id', 0)
            dname = get_val(d, 'name', 1)
            ddate = get_val(d, 'deleted_at', 2)
            pname = get_val(d, 'project_name', 3)
            col1, col2, col3, col4 = st.columns([3, 2, 1, 1])
            with col1:
                st.markdown(f"{get_file_icon(dname)} **{dname}**")
                st.caption(f"Проект: {pname} · Удалено: {format_date(ddate)}")
            with col2:
                days_left = TRASH_RETENTION_DAYS - (datetime.now() - datetime.fromisoformat(ddate)).days
                st.caption(f"⏳ Осталось дней: {max(0, days_left)}")
            with col3:
                if st.button("♻️ Восстановить", key=f"restore_d_{did}"):
                    with get_db() as conn:
                        cursor = conn.cursor()
                        cursor.execute("UPDATE documents SET deleted_at=NULL WHERE id=?", (did,))
                        conn.commit()
                    st.rerun()
            with col4:
                if st.button("❌ Навсегда", key=f"perm_del_d_{did}", type="primary"):
                    with get_db() as conn:
                        cursor = conn.cursor()
                        cursor.execute("SELECT file_path FROM versions WHERE document_id=?", (did,))
                        for v in cursor.fetchall():
                            if os.path.exists(get_val(v, 'file_path', 0)):
                                try: os.remove(get_val(v, 'file_path', 0))
                                except: pass
                        cursor.execute("DELETE FROM versions WHERE document_id=?", (did,))
                        cursor.execute("DELETE FROM documents WHERE id=?", (did,))
                        conn.commit()
                    st.rerun()
    else:
        st.info("📄 Удалённых документов нет")

def render_stats_screen():
    st.markdown("## 📊 Статистика")
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM projects")
        total_projects = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM documents WHERE deleted_at IS NULL")
        total_docs = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM folders WHERE deleted_at IS NULL")
        total_folders = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM versions")
        total_versions = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(DISTINCT user) FROM activity_log")
        active_users = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM documents WHERE deleted_at IS NOT NULL")
        trash_count = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM documents WHERE locked_by IS NOT NULL AND deleted_at IS NULL")
        locked_count = cursor.fetchone()[0]
        cursor.execute("SELECT status, COUNT(*) FROM documents WHERE deleted_at IS NULL GROUP BY status")
        status_counts = cursor.fetchall()
    m1, m2, m3, m4, m5, m6 = st.columns(6)
    with m1: st.metric("📁 Проектов", total_projects)
    with m2: st.metric("📂 Папок", total_folders)
    with m3: st.metric("📄 Документов", total_docs)
    with m4: st.metric("📊 Версий", total_versions)
    with m5: st.metric("👥 Пользователей", active_users)
    with m6: st.metric("🔒 Заблокировано", locked_count)
    
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    col1, col2 = st.columns(2)
    with col1:
        st.subheader("📌 Документы по статусам")
        if status_counts:
            for sc in status_counts:
                status = str(get_val(sc, 'status', 0) or "Без статуса")
                count = int(get_val(sc, 1, 1) if isinstance(sc, tuple) else get_val(sc, 'COUNT(*)', 1))
                cfg = STATUS_CONFIG.get(status, {"icon": "📄", "color": "#94a3b8"})
                pct = (count / total_docs * 100) if total_docs > 0 else 0
                st.markdown(f"""
                <div style="display:flex; align-items:center; margin-bottom:8px;">
                    <span style="width:24px;">{cfg['icon']}</span>
                    <span style="flex:1; margin-left:8px;">{status}</span>
                    <span style="font-weight:600; margin-right:12px;">{count}</span>
                    <div style="width:100px; background:#e2e8f0; border-radius:4px; height:8px;">
                        <div style="width:{pct}%; background:{cfg['color']}; border-radius:4px; height:100%;"></div>
                    </div>
                </div>
                """, unsafe_allow_html=True)
    with col2:
        st.subheader("📁 Проекты по размеру")
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT p.name, p.color, COUNT(DISTINCT d.id) as doc_count
                FROM projects p LEFT JOIN documents d ON p.id = d.project_id AND d.deleted_at IS NULL
                GROUP BY p.id ORDER BY doc_count DESC LIMIT 5
            """)
            top_projects = cursor.fetchall()
        if top_projects:
            max_docs = max(int(get_val(tp, 'doc_count', 2) or 0) for tp in top_projects) or 1
            for tp in top_projects:
                tp_name = get_val(tp, 'name', 0)
                tp_color = get_val(tp, 'color', 1)
                tp_docs = int(get_val(tp, 'doc_count', 2) or 0)
                pct = (tp_docs / max_docs * 100) if max_docs > 0 else 0
                st.markdown(f"""
                <div style="display:flex; align-items:center; margin-bottom:8px;">
                    <span style="flex:1;">{tp_name}</span>
                    <span style="font-weight:600; margin-right:12px;">{tp_docs}</span>
                    <div style="width:100px; background:#e2e8f0; border-radius:4px; height:8px;">
                        <div style="width:{pct}%; background:{tp_color or '#667eea'}; border-radius:4px; height:100%;"></div>
                    </div>
                </div>
                """, unsafe_allow_html=True)
    
    st.markdown("<hr class='section-divider'>", unsafe_allow_html=True)
    st.subheader("📥 Экспорт данных")
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT p.name as project, f.name as folder, d.name as document,
                   d.status, d.tags, d.description, d.created_by, d.created_at,
                   MAX(v.version_num) as latest_version, MAX(v.uploaded_at) as last_updated
            FROM documents d
            JOIN projects p ON d.project_id = p.id
            LEFT JOIN folders f ON d.folder_id = f.id AND f.deleted_at IS NULL
            LEFT JOIN versions v ON d.id = v.document_id
            WHERE d.deleted_at IS NULL
            GROUP BY d.id ORDER BY p.name, f.name, d.name
        """)
        rows = cursor.fetchall()
    columns_ru = ["Проект", "Папка", "Документ", "Статус", "Теги", 
                  "Описание", "Автор", "Создан", "Версия", "Обновлён"]
    df = pd.DataFrame([[get_val(row, i, i) for i in range(len(row))] for row in rows], columns=columns_ru)
    exp_col1, exp_col2 = st.columns(2)
    with exp_col1:
        if st.button("📊 Скачать отчёт (Excel .xlsx)", use_container_width=True, type="primary"):
            output = io.BytesIO()
            with pd.ExcelWriter(output, engine='openpyxl') as writer:
                df.to_excel(writer, index=False, sheet_name='Документы')
                worksheet = writer.sheets['Документы']
                for idx, col in enumerate(df.columns):
                    series_as_str = df[col].fillna('').astype(str)
                    max_data_len = series_as_str.apply(len).max()
                    max_len = max(int(max_data_len) if max_data_len else 0, len(col)) + 2
                    col_letter = chr(65 + idx)
                    worksheet.column_dimensions[col_letter].width = min(max_len, 40)
            output.seek(0)
            st.download_button(label="⬇️ Скачать Excel-файл", data=output.getvalue(),
                              file_name=f"docmanager_report_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
                              mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                              use_container_width=True)
    with exp_col2:
        if st.button("📄 Скачать отчёт (CSV)", use_container_width=True):
            output = io.StringIO()
            df.to_csv(output, index=False, sep=';', encoding='utf-8-sig')
            st.download_button(label="⬇️ Скачать CSV", data=output.getvalue().encode('utf-8-sig'),
                              file_name=f"docmanager_report_{datetime.now().strftime('%Y%m%d_%H%M')}.csv",
                              mime="text/csv", use_container_width=True)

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
    elif st.session_state.current_view == "trash":
        render_trash_screen()
    elif st.session_state.current_view == "favorites":
        render_favorites_screen()
    elif st.session_state.current_view == "recent":
        render_recent_screen()

if __name__ == "__main__":
    if not st.session_state.logged_in:
        login()
    else:
        main()
