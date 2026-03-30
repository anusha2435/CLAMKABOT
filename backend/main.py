# backend/main.py — ClamkaBot v4.1 FastAPI Server
# All routes in one file for simplicity

import os
import io
import json
import re
import uuid
from datetime import datetime, timedelta

import pandas as pd
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Depends, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
from jose import jwt, JWTError
from passlib.context import CryptContext
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from db import init_db, get_db
from mistral_client import call_mistral
from nlp_processor import (
    preprocess_question,
    build_llm_prompt,
    build_row_scoped_agg_sql,
    build_mutation_syntax_template,
)
from safety import is_safe, check_rate_limit, execute_on_sqlite
from export_utils import generate_pdf, generate_docx

load_dotenv()

# ── App Setup ─────────────────────────────────────────────
app = FastAPI(title="ClamkaBot API", version="4.1")

# CORS — Bug #9 fix: explicit origins, no wildcard with credentials
CORS_ORIGINS = os.getenv("CORS_ORIGINS", "http://localhost:5173,http://localhost:3000").split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Auth Config ───────────────────────────────────────────
SECRET_KEY = os.getenv("SECRET_KEY", "clamkabot-super-secret-jwt-key-2025")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_HOURS = 24

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
security = HTTPBearer()

# ── In-Memory State ───────────────────────────────────────
_datasets: dict = {}          # {email: {table_name: DataFrame}}
_last_cleared: dict = {}      # {email: ISO timestamp} for notification badge
_tfidf_models: dict = {}      # {email_table: (vectorizer, corpus)}

ROW_SCOPED_AGG_REGEX = re.compile(r"\b(top|first|last)\s+(\d+)\b", re.IGNORECASE)


# ── Startup ───────────────────────────────────────────────
@app.on_event("startup")
def startup():
    init_db()


# ═══════════════════════════════════════════════════════════
# AUTH HELPERS
# ═══════════════════════════════════════════════════════════
def create_token(email: str) -> str:
    payload = {
        "sub": email,
        "exp": datetime.utcnow() + timedelta(hours=ACCESS_TOKEN_EXPIRE_HOURS)
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def get_email(credentials: HTTPAuthorizationCredentials = Depends(security)) -> str:
    """Extract email from JWT token. Used as a dependency in protected routes."""
    try:
        payload = jwt.decode(credentials.credentials, SECRET_KEY, algorithms=[ALGORITHM])
        email = payload.get("sub")
        if email is None:
            raise HTTPException(401, "Invalid token")
        return email
    except JWTError:
        raise HTTPException(401, "Invalid or expired token")


# ═══════════════════════════════════════════════════════════
# AUTH ENDPOINTS
# ═══════════════════════════════════════════════════════════
class AuthRequest(BaseModel):
    email: str
    password: str
    name: str = ""


@app.post("/auth/register")
def register(req: AuthRequest):
    if not req.email or not req.password:
        raise HTTPException(400, "Email and password required")
    if len(req.password) < 6:
        raise HTTPException(400, "Password must be at least 6 characters")

    conn = get_db()
    try:
        c = conn.cursor()
        # Check if user exists
        c.execute("SELECT id FROM users WHERE email=?", (req.email,))
        if c.fetchone():
            raise HTTPException(409, "Email already registered")

        hashed = pwd_context.hash(req.password)
        c.execute(
            "INSERT INTO users (name, email, password, created) VALUES (?, ?, ?, ?)",
            (req.name.strip() or req.email.split('@')[0], req.email, hashed, datetime.now().isoformat())
        )
        conn.commit()
    finally:
        conn.close()

    token = create_token(req.email)
    return {"token": token, "email": req.email, "name": req.name.strip() or req.email.split('@')[0], "message": "Registered successfully"}


@app.post("/auth/login")
def login(req: AuthRequest):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("SELECT name, email, password FROM users WHERE email=?", (req.email,))
        user = c.fetchone()
    finally:
        conn.close()

    if not user or not pwd_context.verify(req.password, user["password"]):
        raise HTTPException(401, "Invalid email or password")

    token = create_token(req.email)
    return {"token": token, "email": req.email, "name": user["name"] or req.email.split('@')[0], "message": "Login successful"}


# ═══════════════════════════════════════════════════════════
# DATASET ENDPOINTS
# ═══════════════════════════════════════════════════════════
@app.post("/dataset/upload")
async def upload_dataset(file: UploadFile = File(...), email: str = Depends(get_email)):
    if not file.filename:
        raise HTTPException(400, "No file provided")

    ext = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
    if ext not in ("csv", "xlsx", "xls"):
        raise HTTPException(400, "Only CSV and Excel files are supported")

    try:
        contents = await file.read()
        if ext == "csv":
            df = pd.read_csv(io.BytesIO(contents))
        else:
            df = pd.read_excel(io.BytesIO(contents))
    except Exception as e:
        raise HTTPException(400, f"Failed to parse file: {str(e)}")

    # Sanitize table name
    table_name = re.sub(r'[^a-zA-Z0-9_]', '_', file.filename.rsplit(".", 1)[0]).lower()
    if not table_name or table_name[0].isdigit():
        table_name = "t_" + table_name

    # Store in memory
    if email not in _datasets:
        _datasets[email] = {}
    _datasets[email][table_name] = df

    # Log to DB
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            "INSERT INTO datasets (email, table_name, original_name, row_count, col_count, columns_json, uploaded_at) VALUES (?,?,?,?,?,?,?)",
            (email, table_name, file.filename, len(df), len(df.columns),
             json.dumps(list(df.columns)), datetime.now().isoformat())
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "table_name": table_name,
        "columns": list(df.columns),
        "row_count": len(df),
        "col_count": len(df.columns),
        "preview": {
            "table_name": table_name,
            "columns": list(df.columns),
            "rows": df.head(5).fillna("").to_dict("records"),
            "row_count": len(df),
        }
    }


@app.get("/dataset/{name}/preview")
def preview_dataset(name: str, email: str = Depends(get_email)):
    if email not in _datasets or name not in _datasets[email]:
        raise HTTPException(404, "Dataset not found. Please upload a CSV first.")
    df = _datasets[email][name]
    return {
        "table_name": name,
        "columns": list(df.columns),
        "rows": df.head(5).fillna("").to_dict("records"),
        "row_count": len(df),
    }


# ═══════════════════════════════════════════════════════════
# QUERY ENDPOINTS
# ═══════════════════════════════════════════════════════════
def _needs_row_scoped_agg(question: str, intent: str) -> bool:
    if intent not in {"sum", "average"}:
        return False
    return bool(ROW_SCOPED_AGG_REGEX.search(question or ""))


def _has_row_scoped_agg_sql(sql: str) -> bool:
    lowered = (sql or "").lower()
    if "sum(" not in lowered and "avg(" not in lowered:
        return False
    return "from (" in lowered and "limit" in lowered


def _repair_row_scoped_agg(question: str, sql: str, table_name: str, columns: list, intent: str) -> str:
    """Deterministically enforce subquery-based row-scoped SUM/AVG when needed."""
    if not _needs_row_scoped_agg(question, intent):
        return sql
    if _has_row_scoped_agg_sql(sql):
        return sql

    repaired = build_row_scoped_agg_sql(question, table_name, columns, intent)
    return repaired or sql


class GenerateRequest(BaseModel):
    question: str
    table_name: str


@app.post("/query/generate")
def generate_query(req: GenerateRequest, email: str = Depends(get_email)):
    if email not in _datasets or req.table_name not in _datasets[email]:
        raise HTTPException(404, "Dataset not loaded. Upload a CSV first.")

    df = _datasets[email][req.table_name]
    columns = list(df.columns)

    # NLP pre-processing
    nlp_result = preprocess_question(req.question, columns, req.table_name)

    # Deterministic invalid-input and mutation-syntax handling (edge cases)
    if nlp_result.get("is_meaningless"):
        sql = "invalid input"
    elif nlp_result.get("is_mutation_intent"):
        sql = build_mutation_syntax_template(nlp_result["corrected"], req.table_name, columns)
    else:
        # Build prompt for Mistral
        prompt = build_llm_prompt(
            nlp_result["corrected"],
            req.table_name,
            columns,
            nlp_result["intent"]
        )

        # Call Mistral
        sql = call_mistral(prompt)
        sql = _repair_row_scoped_agg(
            nlp_result["corrected"],
            sql,
            req.table_name,
            columns,
            nlp_result["intent"],
        )

    # Save to history
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            "INSERT INTO query_history (email, session_id, nl_query, sql_query, table_name, row_count, intent, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (email, str(uuid.uuid4())[:8], req.question, sql, req.table_name,
             None, nlp_result["intent"], datetime.now().isoformat())
        )
        conn.commit()
        history_id = c.lastrowid
    finally:
        conn.close()

    return {
        "id": history_id,
        "nl_query": req.question,
        "sql_query": sql,
        "table_name": req.table_name,
        "intent": nlp_result["intent"],
        "nlp": nlp_result,
    }


class RunRequest(BaseModel):
    history_id: int
    table_name: str


@app.post("/query/run")
def run_query(req: RunRequest, email: str = Depends(get_email)):
    # 1. Rate limit
    if not check_rate_limit(email):
        raise HTTPException(429, "Rate limit: max 30 queries/minute")

    conn = get_db()
    try:  # Bug #2 FIX: always close conn
        c = conn.cursor()

        # 2. Fetch SQL from history
        c.execute("SELECT sql_query, intent FROM query_history WHERE id=? AND email=?",
                  (req.history_id, email))
        row = c.fetchone()
        if not row:
            raise HTTPException(404, "Query not found")
        sql = row["sql_query"]
        intent = (row["intent"] or "").strip().lower()

        if (sql or "").strip().lower() == "invalid input":
            c.execute(
                "INSERT INTO execution_log (email, history_id, sql_query, blocked, block_reason, executed_at) VALUES (?,?,?,1,?,?)",
                (email, req.history_id, sql, "Invalid input query is not executable", datetime.now().isoformat())
            )
            conn.commit()
            raise HTTPException(400, "Blocked: invalid input")

        if intent == "mutation":
            c.execute(
                "INSERT INTO execution_log (email, history_id, sql_query, blocked, block_reason, executed_at) VALUES (?,?,?,1,?,?)",
                (email, req.history_id, sql, "Mutation syntax generation is non-executable by design", datetime.now().isoformat())
            )
            conn.commit()
            raise HTTPException(400, "Blocked: mutation syntax is not executable")

        # 3. Safety check
        safe, reason = is_safe(sql)
        if not safe:
            c.execute(
                "INSERT INTO execution_log (email, history_id, sql_query, blocked, block_reason, executed_at) VALUES (?,?,?,1,?,?)",
                (email, req.history_id, sql, reason, datetime.now().isoformat())
            )
            conn.commit()
            raise HTTPException(400, f"Blocked: {reason}")

        # 4. Dataset check
        if email not in _datasets or req.table_name not in _datasets[email]:
            raise HTTPException(
                404,
                "Dataset not loaded. Please re-upload your CSV — "
                "datasets are held in memory and reset on server restart."
            )
        df = _datasets[email][req.table_name]

        # 5. Execute
        results, cols, exec_ms = execute_on_sqlite(sql, df, req.table_name)

        # 6. Log success
        c.execute("UPDATE query_history SET executed=1, row_count=? WHERE id=?",
                  (len(results), req.history_id))
        c.execute(
            "INSERT INTO execution_log (email, history_id, sql_query, row_count, exec_time_ms, blocked, executed_at) VALUES (?,?,?,?,?,0,?)",
            (email, req.history_id, sql, len(results), exec_ms, datetime.now().isoformat())
        )
        conn.commit()

    finally:
        conn.close()

    return {"columns": cols, "results": results,
            "row_count": len(results), "exec_ms": exec_ms}


# ═══════════════════════════════════════════════════════════
# TF-IDF SUGGEST
# ═══════════════════════════════════════════════════════════
@app.get("/query/suggest")
def suggest_query(q: str, table_name: str, email: str = Depends(get_email)):
    """TF-IDF based auto-suggest from query history."""
    if not q or len(q) < 2:
        return {"suggestions": []}

    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            "SELECT id, nl_query, sql_query FROM query_history WHERE email=? AND table_name=? ORDER BY created_at DESC LIMIT 200",
            (email, table_name)
        )
        rows = [dict(r) for r in c.fetchall()]
    finally:
        conn.close()

    if not rows:
        return {"suggestions": []}

    corpus = [r["nl_query"] for r in rows]
    try:
        vectorizer = TfidfVectorizer(stop_words="english", max_features=500)
        tfidf_matrix = vectorizer.fit_transform(corpus)
        query_vec = vectorizer.transform([q])
        sims = cosine_similarity(query_vec, tfidf_matrix).flatten()

        # Top 5 most similar
        top_indices = sims.argsort()[-5:][::-1]
        suggestions = []
        for idx in top_indices:
            if sims[idx] > 0.05:  # minimum similarity threshold
                score_val: float = float(sims[idx])
                suggestions.append({
                    "id": rows[idx]["id"],
                    "nl_query": rows[idx]["nl_query"],
                    "sql_query": rows[idx]["sql_query"],
                    "score": round(score_val, 3),
                })
    except Exception:
        suggestions = []

    return {"suggestions": suggestions}


# ═══════════════════════════════════════════════════════════
# HISTORY + SEARCH
# ═══════════════════════════════════════════════════════════
@app.get("/history")
def get_history(page: int = 1, email: str = Depends(get_email)):
    limit = 50
    offset = (page - 1) * limit
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            "SELECT id, nl_query, sql_query, table_name, intent, row_count, executed, created_at FROM query_history WHERE email=? ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (email, limit, offset)
        )
        queries = [dict(r) for r in c.fetchall()]

        c.execute("SELECT COUNT(*) as total FROM query_history WHERE email=?", (email,))
        total = c.fetchone()["total"]
    finally:
        conn.close()

    return {"queries": queries, "total": total, "page": page}


@app.get("/history/search")
def search_history(q: str, email: str = Depends(get_email)):
    if not q or len(q) < 2:
        return {"results": []}
    conn = get_db()
    try:
        c = conn.cursor()
        pattern = f"%{q.lower()}%"
        c.execute("""
            SELECT id, nl_query, sql_query, table_name, intent, created_at, row_count
            FROM query_history
            WHERE email=?
              AND (LOWER(nl_query) LIKE ? OR LOWER(sql_query) LIKE ?)
            ORDER BY created_at DESC
            LIMIT 50
        """, (email, pattern, pattern))
        rows = [dict(r) for r in c.fetchall()]
    finally:
        conn.close()
    return {"results": rows, "count": len(rows)}


# ═══════════════════════════════════════════════════════════
# EXPORT (PDF / DOCX)
# ═══════════════════════════════════════════════════════════
@app.get("/history/{history_id}/export/pdf")
def export_pdf(history_id: int, email: str = Depends(get_email)):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("SELECT * FROM query_history WHERE id=? AND email=?",
                  (history_id, email))
        h = c.fetchone()
        if not h:
            raise HTTPException(404, "Not found")
        h = dict(h)

        # Try to get cached results if dataset still in memory
        rows, cols = [], []
        if email in _datasets and h["table_name"] in _datasets[email]:
            df = _datasets[email][h["table_name"]]
            try:
                rows, cols, _ = execute_on_sqlite(h["sql_query"], df, h["table_name"])
            except Exception:
                pass

        pdf_bytes = generate_pdf(
            h["nl_query"], h["sql_query"], h["table_name"],
            h["intent"] or "select", rows, cols
        )

        # Log artifact
        fname = f"query_{history_id}.pdf"
        c.execute(
            "INSERT INTO artifacts (email, history_id, filename, format, created_at) VALUES (?,?,?,?,?)",
            (email, history_id, fname, "pdf", datetime.now().isoformat())
        )
        conn.commit()
    finally:
        conn.close()

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'}
    )


@app.get("/history/{history_id}/export/docx")
def export_docx(history_id: int, email: str = Depends(get_email)):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("SELECT * FROM query_history WHERE id=? AND email=?",
                  (history_id, email))
        h = c.fetchone()
        if not h:
            raise HTTPException(404, "Not found")
        h = dict(h)

        rows, cols = [], []
        if email in _datasets and h["table_name"] in _datasets[email]:
            df = _datasets[email][h["table_name"]]
            try:
                rows, cols, _ = execute_on_sqlite(h["sql_query"], df, h["table_name"])
            except Exception:
                pass

        docx_bytes = generate_docx(
            h["nl_query"], h["sql_query"], h["table_name"],
            h["intent"] or "select", rows, cols
        )

        fname = f"query_{history_id}.docx"
        c.execute(
            "INSERT INTO artifacts (email, history_id, filename, format, created_at) VALUES (?,?,?,?,?)",
            (email, history_id, fname, "docx", datetime.now().isoformat())
        )
        conn.commit()
    finally:
        conn.close()

    return Response(
        content=docx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'}
    )


# ═══════════════════════════════════════════════════════════
# ARTIFACTS
# ═══════════════════════════════════════════════════════════
@app.get("/artifacts")
def list_artifacts(email: str = Depends(get_email)):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            "SELECT * FROM artifacts WHERE email=? ORDER BY created_at DESC",
            (email,)
        )
        artifacts = [dict(r) for r in c.fetchall()]
    finally:
        conn.close()
    return {"artifacts": artifacts}


# ═══════════════════════════════════════════════════════════
# NOTIFICATIONS
# ═══════════════════════════════════════════════════════════
@app.get("/notifications/count")
def notification_count(email: str = Depends(get_email)):
    since = _last_cleared.get(email, "1970-01-01")
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            "SELECT COUNT(*) as n FROM query_history WHERE email=? AND created_at > ?",
            (email, since)
        )
        count = c.fetchone()["n"]
    finally:
        conn.close()
    return {"count": count}


@app.post("/notifications/clear")
def clear_notifications(email: str = Depends(get_email)):
    _last_cleared[email] = datetime.now().isoformat()
    return {"cleared": True}


# ═══════════════════════════════════════════════════════════
# HEALTH CHECK
# ═══════════════════════════════════════════════════════════
@app.get("/")
def health():
    return {"status": "ok", "version": "4.1", "name": "ClamkaBot"}


@app.get("/health")
def health_check():
    return {"status": "ok", "version": "4.1"}


# ═══════════════════════════════════════════════════════════
# DB EXPLORER — for demo/jury: shows all SQLite tables & data
# ═══════════════════════════════════════════════════════════
@app.get("/db/tables")
def db_tables(email: str = Depends(get_email)):
    """List all tables in the SQLite database with row counts."""
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
        tables = []
        for row in c.fetchall():
            name = row["name"]
            c.execute(f'SELECT COUNT(*) as cnt FROM "{name}"')
            count = c.fetchone()["cnt"]
            # Get column info
            c.execute(f'PRAGMA table_info("{name}")')
            columns = [{"name": col["name"], "type": col["type"]} for col in c.fetchall()]
            tables.append({"name": name, "row_count": count, "columns": columns})
    finally:
        conn.close()
    return {"tables": tables, "db_path": DB_PATH}


@app.get("/db/table/{table_name}")
def db_table_data(table_name: str, page: int = 1, limit: int = 50, email: str = Depends(get_email)):
    """Fetch rows from any table (paginated). For demo purposes."""
    # Whitelist only our known tables
    allowed = {"users", "datasets", "query_history", "artifacts", "execution_log"}
    if table_name not in allowed:
        raise HTTPException(400, f"Table '{table_name}' not accessible. Allowed: {allowed}")

    offset = (page - 1) * limit
    conn = get_db()
    try:
        c = conn.cursor()
        # Get columns
        c.execute(f'PRAGMA table_info("{table_name}")')
        columns = [col["name"] for col in c.fetchall()]

        # Get data (hide password hashes from users table)
        if table_name == "users":
            c.execute(f'SELECT id, email, created FROM "{table_name}" ORDER BY id DESC LIMIT ? OFFSET ?',
                      (limit, offset))
            columns = ["id", "email", "created"]
        else:
            c.execute(f'SELECT * FROM "{table_name}" ORDER BY id DESC LIMIT ? OFFSET ?',
                      (limit, offset))

        rows = [dict(r) for r in c.fetchall()]

        # Total count
        c.execute(f'SELECT COUNT(*) as cnt FROM "{table_name}"')
        total = c.fetchone()["cnt"]
    finally:
        conn.close()

    return {"table": table_name, "columns": columns, "rows": rows,
            "total": total, "page": page, "limit": limit}


@app.get("/db/schema")
def db_schema(email: str = Depends(get_email)):
    """Return the full CREATE TABLE SQL for all tables — for jury demo."""
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
        schemas = [{"table": row["name"], "sql": row["sql"]} for row in c.fetchall()]
    finally:
        conn.close()
    return {"schemas": schemas}
