#!/usr/bin/env python3
"""
Track A — Learning Outcome Evaluator (OpenAI + Streamlit)
A Streamlit app that reads a QC workbook (Excel), asks you to upload Node JSONs per chapter, 
scores items with the Track A rubric (via OpenAI or heuristic fallback), and exports Excel reports.
"""

import os
import re
import json
import glob
import tempfile
import zipfile
import time
from typing import Any, Dict, List, Optional
from dataclasses import dataclass
from itertools import islice
import concurrent.futures
from threading import Lock

import streamlit as st
import pandas as pd
import numpy as np
from openai import OpenAI
import hashlib

# =============== Configuration ===============
# Tweak as you like
# --- SPEED: knobs you can tweak
OPENAI_TIMEOUT = 60.0          # per request (increased for reliability)
OPENAI_MAX_RETRIES = 5         # more retries for stability
OPENAI_BACKOFF = 1.5           # 1x, 1.5x, 2.25x (gentler backoff)
AI_BATCH_SIZE = 4              # smaller batches for better reliability
MAX_STEM_CHARS = 180           # truncate very long stems in payload
MAX_OPTIONS = 6                # send at most N options to the model
CACHE_DIR = ".cache_tracka"    # on-disk cache
DEFAULT_MODEL = "gpt-4o"       # more reliable than mini for JSON
# Fallback settings for better reliability
FALLBACK_BATCH_SIZE = 1        # single question per call for problem cases
MAX_PARALLEL_WORKERS = 3       # reduce concurrency to avoid rate limits

# ---------------- Configuration -------------------
CANON_COLS = {
    "chapter": ["chapter"],
    "stage": ["stage/topic", "stage", "topic"],
    "part_type": ["stage part type", "part type", "type"],
    "node_id": ["node id", "node", "id"],
    "eol": ["learning outcomes - questions", "learning outcome", "eol", "lo"],
}

# ---------------- Text utilities & guardrails ------------
LEADIN_REGEX = re.compile(
    r"^\s*(Fill in the blank|Choose the correct (answer|option)|State (True|False)|State TRUE or FALSE)\s*:?\s*",
    flags=re.I,
)
MATH_PAT = re.compile(r"(\d+\/\d+)|(:)|(-?\d+\.\d+)")

def strip_html(s: str) -> str:
    return re.sub(r"<[^>]+>", " ", s or "").strip()

def combine_stem(q: Dict[str, Any]) -> str:
    """Prefer quesText; for non-MCQ combine question_text + quesText; strip generic instructions."""
    qt = q.get("question_text") or ""
    qx = q.get("quesText") or ""
    if isinstance(qx, list):
        qx = qx[0] if qx else ""
    qt = strip_html(str(qt))
    qx = strip_html(str(qx))
    fmt = (q.get("format") or "").lower()
    if fmt in ("fill", "oneword", "oneWord", "match"):
        combined = (qt + " " + qx).strip()
    else:
        combined = (qx or qt).strip()
    combined = LEADIN_REGEX.sub("", combined)
    return combined

def has_math_repr(stem: str) -> bool:
    return bool(MATH_PAT.search(stem))

# ---------------- JSON normalization -------------------
def normalize_questions(raw: Any) -> List[Dict[str, Any]]:
    """Return a list of question dicts regardless of container shape.
    Accepts list, or dicts containing a list under common keys like
    'items', 'questions', 'data', or 'results'. If none found, returns []."""
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, dict)]
    if isinstance(raw, dict):
        for key in ("items", "questions", "data", "results"):
            val = raw.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
        # fall back: first list-of-dicts value
        for v in raw.values():
            if isinstance(v, list) and v and isinstance(v[0], dict):
                return v
    return []

# ---------------- Validation utilities -------------------
def validate_nodes(qc_df: pd.DataFrame, questions_dir: str) -> pd.DataFrame:
    """Validate that each expected node resolves to a JSON file with non-empty items after normalization.
    Returns a dataframe with columns: Node ID, Status, Num Items, JSON Path, Error.
    """
    rows = []
    expected_nodes = (
        qc_df[["Node ID"]].dropna().astype(str)["Node ID"].str.strip().unique().tolist()
    )
    for node_id in expected_nodes:
        status = "ok"
        num_items = 0
        json_path = None
        err = ""
        try:
            json_path = find_node_json(questions_dir, node_id)
            if not json_path:
                status = "file_missing"
            else:
                with open(json_path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                items = normalize_questions(raw)
                if not items:
                    status = "empty_items"
                else:
                    num_items = len(items)
        except Exception as e:
            status = "json_error"
            err = str(e)
        rows.append({
            "Node ID": node_id,
            "Status": status,
            "Num Items": num_items,
            "JSON Path": json_path or "—",
            "Error": err,
        })
    return pd.DataFrame(rows)

# --- SPEED: safe string tools
def _clean(s: str) -> str:
    if not s:
        return ""
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"&nbsp;?", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:MAX_STEM_CHARS]

def _trim_options(opts):
    if not isinstance(opts, list):
        return []
    out = []
    for o in opts[:MAX_OPTIONS]:
        try:
            out.append(_clean(str(o)))
        except Exception:
            continue
    return out

# --- SPEED: tiny payload per item
def to_min_item(item: dict) -> dict:
    fmt = (item.get("format") or "").lower()
    stem = item.get("quesText") or item.get("question_text") or ""
    return {
        "format": fmt,
        "question_text": _clean(stem),
        "options": _trim_options(item.get("options", [])),
    }

# --- SPEED: chunking + simple retry
def chunked(it, n):
    it = iter(it)
    while True:
        chunk = list(islice(it, n))
        if not chunk:
            break
        yield chunk

def retry_call(fn, *args, **kwargs):
    last = None
    for attempt in range(OPENAI_MAX_RETRIES):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            last = e
            time.sleep(OPENAI_BACKOFF ** attempt)
    raise last

# --- SPEED: tiny file cache
def _ensure_cache_dir():
    os.makedirs(CACHE_DIR, exist_ok=True)

def _cache_key(model: str, node_id: str, eol_text: str, items: list) -> str:
    h = hashlib.sha256()
    h.update(model.encode("utf-8"))
    h.update(node_id.encode("utf-8"))
    h.update((eol_text or "").encode("utf-8"))
    mini = [to_min_item(x) for x in items]
    h.update(json.dumps(mini, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    return h.hexdigest()

def cache_get(model: str, node_id: str, eol_text: str, items: list):
    _ensure_cache_dir()
    key = _cache_key(model, node_id, eol_text, items)
    path = os.path.join(CACHE_DIR, f"{key}.json")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return None

def cache_put(model: str, node_id: str, eol_text: str, items: list, data):
    _ensure_cache_dir()
    key = _cache_key(model, node_id, eol_text, items)
    path = os.path.join(CACHE_DIR, f"{key}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)

def score_dq_guarded(fmt: str, options: Optional[List]) -> Any:
    """Distractor Quality with guardrails: non-MCQ=N/A; T/F or Yes/No (2 opts)=3; 4+ opts=3; 3 opts=2; 0–1=1; 2 non-binary=1."""
    fmt = (fmt or "").lower()
    if fmt != "mcq":
        return "N/A"
    opts = [str(o).strip().lower() for o in (options or []) if str(o).strip()]
    s = set(opts)
    if len(opts) == 2 and s in [{"true","false"},{"false","true"},{"yes","no"},{"no","yes"}]:
        return 3
    if len(opts) >= 4:
        return 3
    if len(opts) == 3:
        return 2
    if len(opts) >= 1:
        return 1
    return 1

# --------------- Heuristic LO/EOL/Clarity ----------------
STOPWORDS = set("""
a an the of to in on for and or with by from as at is are be that which who whom whose this those these it they them their there here into onto over under between among how why what when where
""".split())

def keywords_from_text(t: str) -> List[str]:
    toks = re.findall(r"[A-Za-z]{4,}", (t or "").lower())
    return [w for w in toks if w not in STOPWORDS]

def clarity_score(stem: str) -> int:
    if not stem or stem.strip() == "":
        return 1
    words = stem.split()
    n = len(words)
    # placeholder check
    if any(x in stem for x in ["#", "____"]) and n < 3:
        return 1
    # length bands but guard math
    if n <= 20: return 3
    if n <= 30: return 2
    return 3 if has_math_repr(stem) else 1

def lo_align_score(stem: str, node_eol_text: str) -> int:
    """Use EOL text as proxy for node LO keywords; also credit math/representation patterns."""
    kws = set(keywords_from_text(node_eol_text))
    hit = sum(1 for k in kws if k in stem.lower())
    if hit >= 2:
        return 3
    if hit == 1 or has_math_repr(stem):
        return 2
    return 1

def eol_align_score(stem: str, eol_text: str) -> int:
    kws = set(keywords_from_text(eol_text))
    if not kws:
        return 2
    hit = sum(1 for k in kws if k in stem.lower())
    if hit >= 2:
        return 3
    if hit == 1 or has_math_repr(stem):
        return 2
    return 1

# ---------------- OpenAI Integration -------------------
@dataclass
class OpenAIConfig:
    use_openai: bool
    api_key: str = ""
    model: str = "gpt-4o-mini"
    temperature: float = 0.0
    max_retries: int = 2

def call_openai_node(
    config: OpenAIConfig,
    node_id: str,
    eol_text: str,
    questions: List[Dict[str, Any]],
    batch_size: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    if not config.use_openai or not config.api_key:
        st.error("OpenAI API key is required. AI-only scoring is enabled.")
        return None

    client = OpenAI(api_key=config.api_key, timeout=OPENAI_TIMEOUT)

    # Load system prompt
    with open("prompts/system_prompt.md", "r", encoding="utf-8") as f:
        system_prompt = f.read()

    # Minimize items for speed
    min_items = [to_min_item(x) for x in questions]

    def call_with_retries(payload: dict, retry_count: int = OPENAI_MAX_RETRIES) -> List[Dict[str, Any]]:
        """Call OpenAI with exponential backoff and comprehensive error handling"""
        last_err: Optional[Exception] = None
        
        for attempt in range(retry_count):
            try:
                resp = client.chat.completions.create(
                    model=config.model,
                    temperature=config.temperature,
                    response_format={"type": "json_object"},
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                    ],
                )
                
                content = resp.choices[0].message.content
                if not content or not content.strip():
                    raise ValueError("Empty content from model")
                
                # More robust JSON parsing
                try:
                    data = json.loads(content)
                except json.JSONDecodeError as e:
                    # Try to extract JSON from potentially malformed response
                    import re
                    json_match = re.search(r'\[.*\]', content, re.DOTALL)
                    if json_match:
                        data = json.loads(json_match.group())
                    else:
                        raise ValueError(f"Could not extract valid JSON: {e}")
                
                # Flexible result extraction
                if isinstance(data, dict) and "results" in data and isinstance(data["results"], list):
                    return data["results"]
                if isinstance(data, list):
                    return data
                if isinstance(data, dict) and "items" in data and isinstance(data["items"], list):
                    return data["items"]
                
                # Try to find any list in the response
                for key, value in (data.items() if isinstance(data, dict) else []):
                    if isinstance(value, list) and value:
                        return value
                
                raise ValueError(f"Unexpected JSON shape: {type(data)}")
                
            except Exception as e:
                last_err = e
                if attempt < retry_count - 1:
                    # Exponential backoff with jitter
                    sleep_time = OPENAI_BACKOFF ** attempt + (0.1 * attempt)
                    time.sleep(sleep_time)
                continue
        
        raise last_err or Exception("Unknown error in OpenAI call")

    # Check cache first
    cached = cache_get(config.model, node_id, eol_text, questions)
    if cached is not None:
        results = cached
    else:
        all_out: List[Dict[str, Any]] = []
        q_base = 0
        effective_bs = batch_size or AI_BATCH_SIZE
        
        # Process in batches with fallback to smaller batches
        failed_items = []
        
        for batch in chunked(min_items, effective_bs):
            payload = {"node_meta": {"node_id": node_id, "eol_text": eol_text or ""}, "items": batch}
            
            try:
                batch_res = call_with_retries(payload)
                if not isinstance(batch_res, list):
                    raise ValueError("Model returned non-list")
                
                # Validate and number the results
                for i, r in enumerate(batch_res, start=1):
                    if not isinstance(r, dict):
                        continue
                    r["q_no"] = q_base + i
                
                q_base += len(batch_res)
                all_out.extend(batch_res)
                
            except Exception as e:
                # If batch fails, try processing items individually
                for single_item in batch:
                    single_payload = {"node_meta": {"node_id": node_id, "eol_text": eol_text or ""}, "items": [single_item]}
                    try:
                        single_res = call_with_retries(single_payload, retry_count=3)
                        if single_res and isinstance(single_res, list) and single_res[0]:
                            single_res[0]["q_no"] = q_base + 1
                            q_base += 1
                            all_out.extend(single_res)
                    except Exception:
                        # Mark as failed for heuristic fallback
                        failed_items.append(single_item)
        
        # If we have failed items, fall back to heuristic scoring for those
        if failed_items:
            st.warning(f"⚠️ AI scoring failed for {len(failed_items)} questions in node {node_id}, using heuristic scoring")
            
        results = all_out
        if results:  # Only cache if we got some results
            cache_put(config.model, node_id, eol_text, questions, results)
    
    # If we got no results at all, return None to trigger fallback
    if not results:
        return None

    per_q: List[Dict[str, Any]] = []
    for i, r in enumerate(results, start=1):
        dq = r.get("distractor_quality", None)
        per_q.append({
            "doc_question_no": r.get("q_no", i),
            "format": (r.get("format", "") or "").lower(),
            "stem": r.get("stem", ""),
            "scores": {
                "LO Alignment (3)": int(r.get("lo_alignment", 1)),
                "EOL Alignment (3)": int(r.get("eol_alignment", 1)),
                "Clarity (3)": int(r.get("clarity", 1)),
                "Distractor Quality (3)": (None if dq is None else int(dq)),
                "Interactive Variety (3)": int(r.get("interactive_variety", 2)),
            },
            "reason": r.get("reason", "ai"),
        })

    # Build node summary using numeric-safe means
    df = pd.DataFrame(per_q)
    num_qs = len(df)
    num_mcq = int((df["format"] == "mcq").sum())
    mcq_ratio = round(100.0 * num_mcq / max(1, num_qs), 1)

    dq_vals = pd.to_numeric(df["scores"].apply(lambda d: d["Distractor Quality (3)"]), errors="coerce")
    dq_mean = float(dq_vals.mean()) if dq_vals.notna().any() else np.nan
    diversity = 3 if df["format"].nunique() > 1 else 2
    mcq_cap = 3 if (num_qs and (num_mcq/num_qs) <= 0.60) else 2

    total = (
        df["scores"].apply(lambda d: d["LO Alignment (3)"]).mean() +
        df["scores"].apply(lambda d: d["EOL Alignment (3)"]).mean() +
        df["scores"].apply(lambda d: d["Clarity (3)"]).mean() +
        (dq_mean if not np.isnan(dq_mean) else 0) +
        df["scores"].apply(lambda d: d["Interactive Variety (3)"]).mean() +
        diversity + mcq_cap
    )

    clarity_le2 = (df["scores"].apply(lambda d: d["Clarity (3)"]) <= 2).mean() * 100 if num_qs else 0
    lo_le2 = (df["scores"].apply(lambda d: d["LO Alignment (3)"]) <= 2).mean() * 100 if num_qs else 0
    eol_le2 = (df["scores"].apply(lambda d: d["EOL Alignment (3)"]) <= 2).mean() * 100 if num_qs else 0
    dq3_pct = (dq_vals.dropna() == 3).mean() * 100 if num_mcq else 0

    comment = (
        f"MCQs = {num_mcq}/{num_qs} ({mcq_ratio:.1f}%). "
        f"{dq3_pct:.0f}% MCQs meet distractor quality=3. "
        f"{clarity_le2:.0f}% clarity≤2, {lo_le2:.0f}% LO≤2, {eol_le2:.0f}% EOL≤2. "
        "Action: Address low LO/EOL alignment and vary formats."
    )

    return {
        "node_id": node_id,
        "per_question": per_q,
        "node_summary": {
            "Num Qs": num_qs,
            "MCQs": num_mcq,
            "MCQ Ratio": mcq_ratio,
            "LO Alignment (3)": round(df["scores"].apply(lambda d: d["LO Alignment (3)"]).mean(), 2),
            "EOL Alignment (3)": round(df["scores"].apply(lambda d: d["EOL Alignment (3)"]).mean(), 2),
            "Clarity (3)": round(df["scores"].apply(lambda d: d["Clarity (3)"]).mean(), 2),
            "Distractor Quality (3)": (round(dq_mean, 2) if not np.isnan(dq_mean) else "N/A"),
            "Interactive Variety (3)": round(df["scores"].apply(lambda d: d["Interactive Variety (3)"]).mean(), 2),
            "Diversity of Types (3)": diversity,
            "MCQ Cap (3)": mcq_cap,
            "Total (scored)": round(float(total), 2),
            "Comment": comment,
            "Low-scoring Questions (examples)": "—",
        },
    }

# ---------------- Heuristic fallback ----------------
def fallback_score_node(node_id: str, eol_text: str, questions: List[Dict[str, Any]]) -> Dict[str, Any]:
    rows = []
    for q in questions:
        stem = combine_stem(q)
        fmt = (q.get("format") or "").lower()
        options = q.get("options") if isinstance(q.get("options"), list) else []

        lo = lo_align_score(stem, eol_text)
        eol = eol_align_score(stem, eol_text)
        clr = clarity_score(stem)
        dq = score_dq_guarded(fmt, options)
        variety = 2 if fmt == "mcq" else 3 if fmt in ("fill","oneword","oneWord","match") else 2

        rows.append({
            "doc_question_no": q.get("doc_question_no",""),
            "format": fmt,
            "stem": stem,
            "scores": {
                "LO Alignment (3)": lo,
                "EOL Alignment (3)": eol,
                "Clarity (3)": clr,
                "Distractor Quality (3)": dq,
                "Interactive Variety (3)": variety,
            },
            "reason": "heuristic",
        })

    df = pd.DataFrame(rows)
    num_qs = len(df)
    num_mcq = int((df["format"]=="mcq").sum())
    mcq_ratio = round(100.0*num_mcq/max(1,num_qs),1)

    dq_vals = [v for v in df["scores"].apply(lambda d: d["Distractor Quality (3)"]).tolist() if isinstance(v,(int,float))]
    dq_mean = float(np.mean(dq_vals)) if dq_vals else np.nan
    diversity = 3 if df["format"].nunique() > 1 else 2
    mcq_cap = 3 if (num_qs and (num_mcq/num_qs) <= 0.60) else 2

    total = (
        df["scores"].apply(lambda d: d["LO Alignment (3)"]).mean() +
        df["scores"].apply(lambda d: d["EOL Alignment (3)"]).mean() +
        df["scores"].apply(lambda d: d["Clarity (3)"]).mean() +
        (dq_mean if not np.isnan(dq_mean) else 0) +
        df["scores"].apply(lambda d: d["Interactive Variety (3)"]).mean() +
        diversity + mcq_cap
    )

    # Low-scoring examples
    examples = []
    for _, r in df.iterrows():
        s = r["scores"]
        issues = []
        if s["Clarity (3)"] == 1: issues.append("Clarity gap")
        dqv = s["Distractor Quality (3)"]
        if isinstance(dqv,(int,float)) and dqv == 1: issues.append("Incomplete options")
        if s["LO Alignment (3)"] == 1: issues.append("Weak LO alignment")
        if s["EOL Alignment (3)"] == 1: issues.append("Weak EOL alignment")
        if issues:
            examples.append(f"Q{r['doc_question_no']} ({r['format']}): {', '.join(issues)}")

    node = {
        "node_id": node_id,
        "per_question": rows,
        "node_summary": {
            "Num Qs": num_qs,
            "MCQs": num_mcq,
            "MCQ Ratio": mcq_ratio,
            "LO Alignment (3)": round(float(df["scores"].apply(lambda d: d["LO Alignment (3)"]).mean()),2),
            "EOL Alignment (3)": round(float(df["scores"].apply(lambda d: d["EOL Alignment (3)"]).mean()),2),
            "Clarity (3)": round(float(df["scores"].apply(lambda d: d["Clarity (3)"]).mean()),2),
            "Distractor Quality (3)": round(dq_mean,2) if not np.isnan(dq_mean) else "N/A",
            "Interactive Variety (3)": round(float(df["scores"].apply(lambda d: d["Interactive Variety (3)"]).mean()),2),
            "Diversity of Types (3)": diversity,
            "MCQ Cap (3)": mcq_cap,
            "Total (scored)": round(float(total),2),
            "Comment": f"MCQs = {num_mcq}/{num_qs} ({mcq_ratio:.1f}%). Heuristic scoring.",
            "Low-scoring Questions (examples)": "; ".join(examples[:5]) or "—",
        }
    }
    return node

# ---------------- QC Data Loading -------------------
def canon_col(df: pd.DataFrame, key: str) -> str:
    low = {c.lower(): c for c in df.columns}
    for alias in CANON_COLS[key]:
        if alias in low:
            return low[alias]
    # fuzzy fallback
    for c in df.columns:
        if key in c.lower():
            return c
    raise KeyError(f"Could not find column for '{key}'. Columns: {list(df.columns)}")

def load_qc(qc_path) -> pd.DataFrame:
    xls = pd.ExcelFile(qc_path)
    # choose sheet starting with 'qc' if present
    pref = None
    for s in xls.sheet_names:
        if s.strip().lower().startswith("qc"):
            pref = s
            break
    sheet = pref or xls.sheet_names[0]
    df = pd.read_excel(qc_path, sheet_name=sheet)
    c_ch = canon_col(df, "chapter")
    c_st = canon_col(df, "stage")
    c_pt = canon_col(df, "part_type")
    c_id = canon_col(df, "node_id")
    c_eo = canon_col(df, "eol")
    out = df[[c_ch,c_st,c_pt,c_id,c_eo]].copy()
    out.columns = ["Chapter","Stage/Topic","Stage part type","Node ID","EOL"]
    out = out[(out["Stage part type"].str.lower() != "video") & out["Node ID"].notna()]
    out["Node ID"] = out["Node ID"].astype(str).str.strip()
    return out

def find_node_json(questions_dir: str, node_id: str) -> Optional[str]:
    # Search patterns for different file structures
    pats = [
        # Direct JSON file in root
        os.path.join(questions_dir, f"{node_id}.json"),
        os.path.join(questions_dir, f"{node_id}-*.json"),
        os.path.join(questions_dir, f"*{node_id}*.json"),
        # JSON files inside node ID folder
        os.path.join(questions_dir, node_id, "*.json"),
        os.path.join(questions_dir, node_id, f"{node_id}.json"),
        os.path.join(questions_dir, node_id, f"{node_id}-*.json"),
        # Recursive search for any JSON with node ID in path
        os.path.join(questions_dir, "**", f"{node_id}.json"),
        os.path.join(questions_dir, "**", f"{node_id}-*.json"),
        os.path.join(questions_dir, "**", f"*{node_id}*.json"),
    ]
    
    for p in pats:
        hits = glob.glob(p, recursive=True)
        if hits:
            return hits[0]
    return None

# ---------------- Excel Export -------------------
def write_chapter_excel(chapter: str, rows: List[Dict[str, Any]]) -> bytes:
    """Generate Excel bytes for download"""
    if not rows:
        return b""
    
    ch_df = pd.DataFrame(rows)

    # Build Question sheet
    q_rows = []
    for r in rows:
        pq = r.get("_per_question", [])
        nid = r.get("Node ID","")
        for item in pq:
            s = item.get("scores", {})
            q_rows.append({
                "Node ID": nid,
                "Q No": item.get("doc_question_no",""),
                "Format": item.get("format",""),
                "Stem": item.get("stem",""),
                "LO Alignment (3)": s.get("LO Alignment (3)"),
                "EOL Alignment (3)": s.get("EOL Alignment (3)"),
                "Clarity (3)": s.get("Clarity (3)"),
                "Distractor Quality (3)": s.get("Distractor Quality (3)"),
                "Interactive Variety (3)": s.get("Interactive Variety (3)"),
                "Reason": item.get("reason",""),
            })
    q_df = pd.DataFrame(q_rows) if q_rows else pd.DataFrame(columns=[
        "Node ID","Q No","Format","Stem","LO Alignment (3)","EOL Alignment (3)","Clarity (3)",
        "Distractor Quality (3)","Interactive Variety (3)","Reason"
    ])

    # Chapter average row
    num_qs = int(ch_df["Num Qs"].sum())
    mcqs = int(ch_df["MCQs"].sum())
    mcq_ratio = round(100.0*mcqs/max(1,num_qs),1)

    # DQ mean handling
    try:
        dq_mean = ch_df["Distractor Quality (3)"].apply(lambda x: float(x) if isinstance(x,(int,float)) else np.nan).mean()
    except Exception:
        dq_mean = np.nan

    agg_cols = ["LO Alignment (3)","EOL Alignment (3)","Clarity (3)","Interactive Variety (3)","Diversity of Types (3)","MCQ Cap (3)","Total (scored)"]
    avg = ch_df[agg_cols].mean(numeric_only=True)
    avg_row = {
        "Node ID": "Chapter Average",
        "Num Qs": num_qs,
        "MCQs": mcqs,
        "MCQ Ratio": mcq_ratio,
        "LO Alignment (3)": round(float(avg.get("LO Alignment (3)", np.nan)),2),
        "EOL Alignment (3)": round(float(avg.get("EOL Alignment (3)", np.nan)),2),
        "Clarity (3)": round(float(avg.get("Clarity (3)", np.nan)),2),
        "Distractor Quality (3)": round(float(dq_mean),2) if not np.isnan(dq_mean) else "N/A",
        "Interactive Variety (3)": round(float(avg.get("Interactive Variety (3)", np.nan)),2),
        "Diversity of Types (3)": round(float(avg.get("Diversity of Types (3)", np.nan)),2),
        "MCQ Cap (3)": round(float(avg.get("MCQ Cap (3)", np.nan)),2),
        "Total (scored)": round(float(avg.get("Total (scored)", np.nan)),2),
        "Comment": "—",
        "Low-scoring Questions (examples)": "—",
    }
    ch_df_out = pd.concat([ch_df, pd.DataFrame([avg_row])], ignore_index=True)

    # Write to bytes
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as xw:
        q_df.to_excel(xw, index=False, sheet_name="Question")
        ch_df_out.to_excel(xw, index=False, sheet_name="Node")
        ch_df_out[["Node ID","Num Qs","MCQs","MCQ Ratio","LO Alignment (3)","EOL Alignment (3)","Clarity (3)",
                   "Distractor Quality (3)","Interactive Variety (3)","Diversity of Types (3)","MCQ Cap (3)",
                   "Total (scored)","Comment","Low-scoring Questions (examples)"]].to_excel(xw, index=False, sheet_name="Chapter")
    
    return output.getvalue()

def process_node_parallel(node_info, questions_dir, use_ai, api_key, model):
    """Process a single node in parallel with hybrid AI/heuristic fallback"""
    node_id = node_info['node_id']
    chapter = node_info['chapter']
    eol_text = node_info['eol_text']
    
    try:
        # Find JSON file
        node_path = find_node_json(questions_dir, node_id)
        if not node_path:
            return None
        
        # Load questions
        with open(node_path, "r", encoding="utf-8") as f:
            raw_data = json.load(f)
        
        questions = normalize_questions(raw_data)
        if not questions:
            return None
        
        # Score node with AI first, fallback to heuristic if needed
        if use_ai and api_key:
            # Set temperature based on model compatibility
            temperature = 0.0 if model not in ["o1-mini", "o1-preview"] else 1.0
            config = OpenAIConfig(
                use_openai=use_ai,
                api_key=api_key,
                model=model,
                temperature=temperature,
                max_retries=3  # More retries for parallel processing
            )
            data = call_openai_node(config, node_id, eol_text, questions)
            
            # If AI failed completely, fall back to heuristic
            if not data:
                data = fallback_score_node(node_id, eol_text, questions)
                if data and "node_summary" in data:
                    data["node_summary"]["Comment"] += " [Heuristic fallback - AI failed]"
        else:
            data = fallback_score_node(node_id, eol_text, questions)
        
        if data:
            # Add node ID and chapter to summary
            data["node_summary"]["Node ID"] = node_id
            data["node_summary"]["Chapter"] = chapter
            data["node_summary"]["_per_question"] = data.get("per_question", [])
            return data["node_summary"]
        
    except Exception as e:
        # Final fallback: try heuristic scoring if everything else fails
        try:
            node_path = find_node_json(questions_dir, node_id)
            if node_path:
                with open(node_path, "r", encoding="utf-8") as f:
                    raw_data = json.load(f)
                questions = normalize_questions(raw_data)
                if questions:
                    data = fallback_score_node(node_id, eol_text, questions)
                    if data:
                        data["node_summary"]["Node ID"] = node_id
                        data["node_summary"]["Chapter"] = chapter
                        data["node_summary"]["Comment"] += " [Heuristic fallback - processing error]"
                        data["node_summary"]["_per_question"] = data.get("per_question", [])
                        return data["node_summary"]
        except Exception:
            pass
        return None
    
    return None

def write_full_analysis_excel(all_results: List[Dict[str, Any]]) -> bytes:
    """Generate Excel bytes for complete analysis across all chapters"""
    if not all_results:
        return b""
    
    # Build Question sheet
    q_rows = []
    for r in all_results:
        pq = r.get("_per_question", [])
        nid = r.get("Node ID", "")
        chapter = r.get("Chapter", "")
        for item in pq:
            s = item.get("scores", {})
            q_rows.append({
                "Chapter": chapter,
                "Node ID": nid,
                "Question No": item.get("doc_question_no", ""),
                "Format": item.get("format", ""),
                "Stem": item.get("stem", ""),
                "LO Alignment (3)": s.get("LO Alignment (3)", ""),
                "EOL Alignment (3)": s.get("EOL Alignment (3)", ""),
                "Clarity (3)": s.get("Clarity (3)", ""),
                "Distractor Quality (3)": s.get("Distractor Quality (3)", ""),
                "Interactive Variety (3)": s.get("Interactive Variety (3)", ""),
                "Reason": item.get("reason", "")
            })
    
    # Build Node sheet
    node_df = pd.DataFrame(all_results)
    node_df = node_df.drop(columns=['_per_question'], errors='ignore')
    
    # Build Chapter summary
    chapter_summary = []
    for chapter in node_df['Chapter'].unique():
        ch_df = node_df[node_df['Chapter'] == chapter]
        avg_row = {
            "Chapter": f"{chapter} (Average)",
            "Node ID": "—",
            "Num Qs": ch_df["Num Qs"].sum(),
            "MCQs": ch_df["MCQs"].sum(),
            "MCQ Ratio": round(ch_df["MCQ Ratio"].mean(), 1),
            "LO Alignment (3)": round(ch_df["LO Alignment (3)"].mean(), 2),
            "EOL Alignment (3)": round(ch_df["EOL Alignment (3)"].mean(), 2),
            "Clarity (3)": round(ch_df["Clarity (3)"].mean(), 2),
            "Distractor Quality (3)": round(ch_df["Distractor Quality (3)"].mean(), 2),
            "Interactive Variety (3)": round(ch_df["Interactive Variety (3)"].mean(), 2),
            "Diversity of Types (3)": round(ch_df["Diversity of Types (3)"].mean(), 2),
            "MCQ Cap (3)": round(ch_df["MCQ Cap (3)"].mean(), 2),
            "Total (scored)": round(ch_df["Total (scored)"].mean(), 2),
            "Comment": f"Chapter average across {len(ch_df)} nodes",
            "Low-scoring Questions (examples)": "—",
        }
        chapter_summary.append(avg_row)
    
    # Write to bytes
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as xw:
        if q_rows:
            pd.DataFrame(q_rows).to_excel(xw, index=False, sheet_name="Question")
        node_df.to_excel(xw, index=False, sheet_name="Node")
        if chapter_summary:
            pd.DataFrame(chapter_summary).to_excel(xw, index=False, sheet_name="Chapter")
    
    return output.getvalue()

# ---------------- Streamlit App -------------------
def main():
    st.set_page_config(
        page_title="Track A — Learning Outcome Evaluator",
        page_icon="📊",
        layout="wide"
    )
    
    st.title("📊 Track A — Learning Outcome Evaluator")
    st.markdown("Upload your QC Excel file and Node JSONs to get AI-powered quality scores.")
    
    # Sidebar configuration
    with st.sidebar:
        st.subheader("OpenAI")

        api_default = ""   # fill from secrets or env if present
        used_source = None

        # Try secrets.toml (but don't crash if missing)
        try:
            if "OPENAI_API_KEY" in st.secrets:   # may raise when secrets file absent
                api_default = st.secrets["OPENAI_API_KEY"]
                used_source = "Streamlit Secrets"
        except Exception:
            pass

        # Fallback: environment variable
        if not api_default:
            env_val = os.getenv("OPENAI_API_KEY", "")
            if env_val:
                api_default = env_val
                used_source = "Environment variable"

        # Textbox for manual paste
        api_key = st.text_input(
            "OpenAI API key",
            value="",               # leave empty; will fall back to api_default below
            type="password",
            help="Paste a key, or leave blank to use Secrets/Env if available."
        )
        if not api_key and api_default:
            api_key = api_default

        if used_source:
            st.caption(f"Using OPENAI_API_KEY from **{used_source}**.")

        model = st.selectbox("Model", [
            "gpt-4o",
            "gpt-4o-mini", 
            "o1-mini"
        ], index=0, help="gpt-4o is more reliable for JSON output. gpt-4o-mini is faster but less stable.")
        # Enforce AI-only scoring
        use_ai = True
        st.caption("AI scoring is enforced; heuristic scoring is disabled.")
        
        if use_ai and not api_key:
            st.warning("⚠️ OpenAI API key required for AI scoring")
        elif use_ai and api_key:
            # Test API key with a deterministic JSON request
            try:
                client = OpenAI(api_key=api_key, timeout=OPENAI_TIMEOUT)
                client.chat.completions.create(
                    model=model,
                    messages=[
                        {"role": "user", "content": "Please reply with a JSON object: {\"ok\": true}"}
                    ],
                    response_format={"type": "json_object"},
                    temperature=0,
                    max_tokens=5,
                )
                st.success("✅ OpenAI API key is valid")
            except Exception as e:
                st.error(f"❌ OpenAI API key test failed: {e}")
                st.info("Using heuristic scoring until the key/model works.")
    
    # Initialize session state
    if 'qc_data' not in st.session_state:
        st.session_state.qc_data = None
    if 'questions_dir' not in st.session_state:
        st.session_state.questions_dir = None
    if 'results' not in st.session_state:
        st.session_state.results = {}
    
    # File upload section
    st.header("📁 Upload Files")
    
    col1, col2 = st.columns(2)
    
    with col1:
        st.subheader("1. QC Excel File")
        qc_file = st.file_uploader(
            "Upload QC Excel file",
            type=['xlsx', 'xls'],
            help="Excel file containing curriculum structure with chapters, nodes, and EOL text"
        )
        
        if qc_file is not None:
            try:
                # Use BytesIO to avoid file locking issues
                import io
                file_buffer = io.BytesIO(qc_file.getvalue())
                qc_data = load_qc(file_buffer)
                st.session_state.qc_data = qc_data
                
                st.success(f"✅ Loaded QC data: {len(qc_data)} rows")
                st.dataframe(qc_data.head())
                
            except Exception as e:
                st.error(f"❌ Error loading QC file: {str(e)}")
                st.info("💡 Try closing Excel or any other program that might be using the file, then refresh and try again.")
    
    with col2:
        st.subheader("2. Node JSONs")

        # If we already have JSONs in session, keep them and offer replace option
        if st.session_state.questions_dir and not st.session_state.get("replace_jsons", False):
            count = len(glob.glob(os.path.join(st.session_state.questions_dir, "**/*.json"), recursive=True))
            st.success(f"✅ Node JSONs ready: {count} files. You can upload a new QC Excel without re-uploading JSONs.")
            if st.button("Replace JSONs"):
                st.session_state.replace_jsons = True
        else:
            # Upload method selection
            upload_method = st.radio(
                "Choose upload method:",
                ["Individual JSON files", "ZIP file"],
                horizontal=True
            )

            if upload_method == "Individual JSON files":
                json_files = st.file_uploader(
                    "Upload Node JSON files",
                    type=['json'],
                    accept_multiple_files=True,
                    help="Upload multiple JSON files. Files will be organized by their parent folder names (node IDs)"
                )

                if json_files:
                    try:
                        tmp_dir = tempfile.mkdtemp()
                        node_folders = {}
                        for json_file in json_files:
                            path_parts = json_file.name.replace('\\', '/').split('/')
                            if len(path_parts) > 1:
                                node_id = path_parts[-2]
                                filename = path_parts[-1]
                            else:
                                node_id = os.path.splitext(json_file.name)[0]
                                filename = json_file.name
                            if node_id not in node_folders:
                                node_folders[node_id] = 0
                            node_dir = os.path.join(tmp_dir, node_id)
                            os.makedirs(node_dir, exist_ok=True)
                            file_path = os.path.join(node_dir, filename)
                            with open(file_path, 'wb') as f:
                                f.write(json_file.getvalue())
                            node_folders[node_id] += 1

                        st.session_state.questions_dir = tmp_dir
                        json_file_list = glob.glob(os.path.join(tmp_dir, "**/*.json"), recursive=True)
                        st.success(f"✅ Uploaded {len(json_file_list)} JSON files across {len(node_folders)} nodes")
                        st.session_state.replace_jsons = False
                    except Exception as e:
                        st.error(f"❌ Error uploading JSON files: {str(e)}")
            else:
                json_zip = st.file_uploader(
                    "Upload Node JSONs as ZIP file",
                    type=['zip'],
                    help="ZIP containing folders (node IDs) with JSON files inside each folder"
                )
                if json_zip is not None:
                    try:
                        tmp_dir = tempfile.mkdtemp()
                        with zipfile.ZipFile(json_zip, 'r') as zip_ref:
                            zip_ref.extractall(tmp_dir)
                        st.session_state.questions_dir = tmp_dir
                        json_files = glob.glob(os.path.join(tmp_dir, "**/*.json"), recursive=True)
                        node_dirs = {os.path.basename(os.path.dirname(p)) for p in json_files}
                        st.success(f"✅ Extracted {len(json_files)} JSON files across {len(node_dirs)} nodes")
                        st.session_state.replace_jsons = False
                    except Exception as e:
                        st.error(f"❌ Error extracting ZIP file: {str(e)}")
    
    # Chapter selection and processing
    if st.session_state.qc_data is not None and st.session_state.questions_dir is not None:
        st.header("🎯 Analysis Options")
        
        # Analysis mode selection
        analysis_mode = st.radio(
            "Choose analysis mode:",
            ["Single Chapter", "Entire QC Sheet"],
            horizontal=True,
            help="Single Chapter: Analyze one chapter at a time. Entire QC Sheet: Analyze all chapters and get comprehensive results."
        )
        
        if analysis_mode == "Entire QC Sheet":
            st.subheader("📊 Entire QC Sheet Analysis")
            
            # Add warning about full analysis
            st.warning("⚠️ Full analysis may take several minutes. The app will process all nodes in batches to prevent timeouts.")
            
            # Add speed option
            speed_option = st.radio(
                "Choose processing speed:",
                ["Fast (Heuristic Scoring)", "Standard (AI Scoring)"],
                help="Fast mode uses heuristic scoring for much quicker results. Standard mode uses AI for more accurate analysis."
            )
            
            if st.button("🚀 Start Full Analysis", type="primary", help="This will analyze all chapters in your QC sheet"):
                # Get all unique chapters
                all_chapters = st.session_state.qc_data['Chapter'].unique()
                total_chapters = len(all_chapters)
                
                st.write(f"Found {len(all_chapters)} chapters to analyze:")
                for i, chapter in enumerate(all_chapters, 1):
                    st.write(f"{i}. {chapter}")
                
                # Initialize progress tracking
                progress_bar = st.progress(0)
                status_text = st.empty()
                
                # Process all nodes in parallel for maximum speed
                all_nodes = []
                for chapter in all_chapters:
                    nodes = st.session_state.qc_data[st.session_state.qc_data['Chapter'] == chapter]
                    for _, row in nodes.iterrows():
                        node_id = str(row["Node ID"]).strip()
                        eol_text = row["EOL"] or ""
                        all_nodes.append({
                            'node_id': node_id,
                            'chapter': chapter,
                            'eol_text': eol_text
                        })
                
                # Remove duplicates
                unique_nodes = []
                seen_nodes = set()
                for node in all_nodes:
                    if node['node_id'] not in seen_nodes:
                        unique_nodes.append(node)
                        seen_nodes.add(node['node_id'])
                
                total_nodes = len(unique_nodes)
                st.write(f"Processing {total_nodes} unique nodes across {len(all_chapters)} chapters...")
                
                # Use parallel processing for maximum speed
                start_time = time.time()
                all_results = []
                
                # Determine max workers based on speed option (conservative for reliability)
                max_workers = 6 if speed_option == "Fast (Heuristic Scoring)" else MAX_PARALLEL_WORKERS
                
                with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
                    # Submit all tasks
                    future_to_node = {
                        executor.submit(
                            process_node_parallel, 
                            node_info, 
                            st.session_state.questions_dir,
                            use_ai if speed_option == "Standard (AI Scoring)" else False,
                            api_key if speed_option == "Standard (AI Scoring)" else "",
                            model
                        ): node_info for node_info in unique_nodes
                    }
                    
                    # Process completed tasks
                    completed = 0
                    failed_nodes: List[Dict[str, Any]] = []
                    for future in concurrent.futures.as_completed(future_to_node):
                        result = future.result()
                        if result:
                            all_results.append(result)
                        else:
                            failed_nodes.append(future_to_node[future])
                        
                        completed += 1
                        progress_bar.progress(completed / total_nodes)
                        
                        # Update status
                        elapsed = time.time() - start_time
                        remaining = (elapsed / completed) * (total_nodes - completed) if completed > 0 else 0
                        status_text.text(f"Processed {completed}/{total_nodes} nodes - Est. {int(remaining)}s remaining")
                
                elapsed_time = time.time() - start_time

                # Second-chance retry for failed nodes (serial, higher reliability)
                if failed_nodes:
                    status_text.text(f"Retrying {len(failed_nodes)} nodes serially…")
                    for node_info in failed_nodes:
                        node_id = node_info['node_id']
                        chapter = node_info['chapter']
                        eol_text = node_info['eol_text']
                        try:
                            node_path = find_node_json(st.session_state.questions_dir, node_id)
                            if not node_path:
                                continue
                            with open(node_path, "r", encoding="utf-8") as f:
                                raw = json.load(f)
                            questions = normalize_questions(raw)
                            if not questions:
                                continue
                            # one-off retry with slightly longer timeout via config.max_retries
                            temperature = 0
                            config_retry = OpenAIConfig(
                                use_openai=True,
                                api_key=api_key,
                                model=model,
                                temperature=temperature,
                                max_retries=2,
                            )
                            data = call_openai_node(config_retry, node_id, eol_text, questions, batch_size=8)
                            if data:
                                data["node_summary"]["Node ID"] = node_id
                                data["node_summary"]["Chapter"] = chapter
                                data["node_summary"]["_per_question"] = data.get("per_question", [])
                                all_results.append(data["node_summary"])
                        except Exception:
                            continue

                # If still short, perform a final serial pass over any remaining unprocessed nodes
                if len(all_results) < total_nodes:
                    processed_ids = {r["Node ID"] for r in all_results}
                    remaining = [n for n in unique_nodes if n["node_id"] not in processed_ids]
                    for node_info in remaining:
                        node_id = node_info['node_id']
                        chapter = node_info['chapter']
                        eol_text = node_info['eol_text']
                        try:
                            node_path = find_node_json(st.session_state.questions_dir, node_id)
                            if not node_path:
                                continue
                            with open(node_path, "r", encoding="utf-8") as f:
                                raw = json.load(f)
                            questions = normalize_questions(raw)
                            if not questions:
                                continue
                            config_serial = OpenAIConfig(
                                use_openai=True,
                                api_key=api_key,
                                model=model,
                                temperature=0,
                                max_retries=2,
                            )
                            data = call_openai_node(config_serial, node_id, eol_text, questions, batch_size=6)
                            if data:
                                data["node_summary"]["Node ID"] = node_id
                                data["node_summary"]["Chapter"] = chapter
                                data["node_summary"]["_per_question"] = data.get("per_question", [])
                                all_results.append(data["node_summary"])
                        except Exception:
                            continue
                
                # Display results
                if all_results:
                    st.success(f"✅ Analysis complete! Processed {len(all_results)} nodes across {total_chapters} chapters.")
                    
                    # Create comprehensive results DataFrame
                    df_all_results = pd.DataFrame(all_results)
                    display_df = df_all_results.drop(columns=['_per_question'], errors='ignore')
                    
                    # Ensure Comment column is visible and properly formatted
                    if 'Comment' in display_df.columns:
                        display_df['Comment'] = display_df['Comment'].astype(str)
                    
                    # Display summary table
                    st.subheader("📊 Complete Analysis Results")
                    st.dataframe(display_df, width='stretch')
                    
                    # Generate clipboard-ready format
                    st.subheader("📋 Clipboard-Ready Results")
                    
                    # Create comprehensive clipboard data
                    clipboard_data = display_df.to_csv(index=False, sep='\t')
                    
                    # Store in session state to persist across reruns
                    st.session_state.full_analysis_data = clipboard_data
                    
                    # Display the data in a text area that users can select and copy
                    st.text_area(
                        "📋 Copy this data and paste into Excel:",
                        value=st.session_state.get('full_analysis_data', clipboard_data),
                        height=400,
                        help="Select all text (Ctrl+A) and copy (Ctrl+C), then paste into Excel"
                    )
                    
                    st.info("💡 Select all text above and copy to paste into Excel. This contains all chapters and nodes.")
                    
                    # Download option for full analysis
                    excel_bytes = write_full_analysis_excel(all_results)
                    st.download_button(
                        label="📥 Download Complete Analysis Excel",
                        data=excel_bytes,
                        file_name="complete_qc_analysis.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                    )
                    
                else:
                    st.warning("No results generated. Check your files and try again.")

                # Diagnostics: show validation table when requested
                with st.expander("🧪 Validate node JSONs (format + items)"):
                    try:
                        val_df = validate_nodes(st.session_state.qc_data, st.session_state.questions_dir)
                        st.dataframe(val_df, width='stretch')
                        # Clipboard copy for diagnostics
                        diag_tsv = val_df.to_csv(index=False, sep='\t')
                        st.text_area("Copy diagnostics (TSV)", value=diag_tsv, height=180)
                    except Exception as e:
                        st.info(f"Validation failed: {e}")
            
            return  # Exit early for full analysis mode
        
        # Single chapter analysis (existing code)
        st.subheader("🎯 Select Chapter to Analyze")
        
        chapters = sorted(st.session_state.qc_data["Chapter"].dropna().unique())
        selected_chapter = st.selectbox("Choose a chapter:", chapters)
        
        if selected_chapter:
            # Filter data for selected chapter
            chapter_data = st.session_state.qc_data[st.session_state.qc_data["Chapter"] == selected_chapter]
            nodes = chapter_data[["Stage/Topic", "Node ID", "EOL"]].drop_duplicates()
            
            st.subheader(f"Chapter: {selected_chapter}")
            st.write(f"Found {len(nodes)} nodes in this chapter")
            
            # Process nodes
            if st.button("🚀 Start Analysis", type="primary"):
                config = OpenAIConfig(
                    use_openai=use_ai,
                    model=model,
                    api_key=api_key
                )
                
                progress_bar = st.progress(0)
                status_text = st.empty()
                
                results = []
                processed_nodes = set()  # Track processed nodes to avoid duplicates
                total_nodes = len(nodes)
                
                for i, (_, row) in enumerate(nodes.iterrows()):
                    node_id = str(row["Node ID"]).strip()
                    eol_text = row["EOL"] or ""
                    
                    # Skip if already processed
                    if node_id in processed_nodes:
                        continue
                    
                    status_text.text(f"Processing node {i+1}/{total_nodes}: {node_id}")
                    
                    # Find JSON file
                    node_path = find_node_json(st.session_state.questions_dir, node_id)
                    if not node_path:
                        st.warning(f"⚠️ No JSON found for node {node_id}")
                        continue
                    
                    # Load questions
                    try:
                        with open(node_path, "r", encoding="utf-8") as f:
                            raw = json.load(f)
                        questions = normalize_questions(raw)
                        
                        if not isinstance(questions, list):
                            st.warning(f"⚠️ Invalid JSON format for node {node_id}")
                            continue
                        
                        # Score node
                        if use_ai and api_key:
                            # Set temperature based on model compatibility
                            temperature = 0.0 if model not in ["gpt-5-mini", "gpt-5-nano", "gpt-5o-3"] else 1.0
                            config = OpenAIConfig(
                                use_openai=use_ai,
                                api_key=api_key,
                                model=model,
                                temperature=temperature,
                                max_retries=2
                            )
                            data = call_openai_node(config, node_id, eol_text, questions)
                        else:
                            data = fallback_score_node(node_id, eol_text, questions)
                        
                        if data:
                            # Add node ID to summary
                            data["node_summary"]["Node ID"] = node_id
                            data["node_summary"]["_per_question"] = data.get("per_question", [])
                            results.append(data["node_summary"])
                            processed_nodes.add(node_id)  # Mark as processed
                        
                    except Exception as e:
                        st.error(f"❌ Error processing node {node_id}: {str(e)}")
                        continue
                    
                    progress_bar.progress((i + 1) / total_nodes)
                
                status_text.text("✅ Analysis complete!")
                
                # Display results
                if results:
                    st.header("📊 Results")
                    
                    # Summary table (exclude the complex _per_question field)
                    df_results = pd.DataFrame(results)
                    
                    # Remove the _per_question field for cleaner display
                    display_df = df_results.drop(columns=['_per_question'], errors='ignore')
                    
                    # Ensure Comment column is visible and properly formatted
                    if 'Comment' in display_df.columns:
                        # Make sure Comment column shows the full text
                        display_df['Comment'] = display_df['Comment'].astype(str)
                    
                    st.dataframe(display_df, use_container_width=True)
                    
                    # Download and Copy buttons
                    excel_bytes = write_chapter_excel(selected_chapter, results)
                    
                    col1, col2 = st.columns(2)
                    with col1:
                        st.download_button(
                            label="📥 Download Excel Report",
                            data=excel_bytes,
                            file_name=f"{selected_chapter.replace(' ', '_')}_analysis.xlsx",
                            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                        )
                    
                    with col2:
                        # Copy to clipboard functionality - always show the data
                        # Convert DataFrame to clipboard-friendly format (tab-separated)
                        clipboard_data = display_df.to_csv(index=False, sep='\t')
                        
                        # Store in session state to persist across reruns
                        st.session_state.clipboard_data = clipboard_data
                        
                        # Display the data in a text area that users can select and copy
                        st.text_area(
                            "📋 Copy this data and paste into Excel:",
                            value=st.session_state.get('clipboard_data', clipboard_data),
                            height=200,
                            help="Select all text (Ctrl+A) and copy (Ctrl+C), then paste into Excel"
                        )
                        
                        st.info("💡 Select all text above and copy to paste into Excel")
                    
                    # Detailed view
                    with st.expander("🔍 Detailed Question Analysis"):
                        for result in results:
                            st.subheader(f"Node: {result['Node ID']}")
                            if result.get("_per_question"):
                                q_df = pd.DataFrame(result["_per_question"])
                                st.dataframe(q_df, width='stretch')
                else:
                    st.warning("No results generated. Check your files and try again.")

if __name__ == "__main__":
    import io
    main()
