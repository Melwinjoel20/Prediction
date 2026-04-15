import os
import re
import ast
import sys
import json
import joblib
import time
import uuid
import zipfile
import tempfile
import subprocess
import numpy as np
import xml.etree.ElementTree as ET

from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS
from datetime import datetime
from collections import Counter

app = Flask(__name__, static_folder=".", static_url_path="")
CORS(app)

# =========================
# CONFIG
# =========================
MODEL_DIR     = "models"
FEATURE_STORE = "feature_store"

os.makedirs(MODEL_DIR,     exist_ok=True)
os.makedirs(FEATURE_STORE, exist_ok=True)

_cache = {}

# =========================
# EXACT TRAINING FEATURE ORDER
# (matches train_defect_model.py FEATURES list — all 16 features including
#  code_churn which the model was trained with)
# =========================
TRAINING_FEATURES = [
    "lines_of_code",             # raw count        dataset range  50–4999
    "cyclomatic_complexity",     # scaled 1–49      dataset mean   25
    "num_functions",             # raw count        dataset range  1–199
    "num_classes",               # raw count        dataset range  0–99
    "code_churn",                # scaled 0–99      dataset mean   50
    "comment_density",           # ratio 0.0–1.0    dataset mean   0.30
    "test_coverage",             # ratio 0.0–1.0    dataset mean   0.55
    "duplication_percentage",    # ratio 0.0–0.40   dataset mean   0.20
    "avg_function_length",       # scaled 5–199     dataset mean   102
    "depth_of_inheritance",      # integer 0–9      dataset mean   4.5
    "response_for_class",        # scaled 1–99      dataset mean   50
    "coupling_between_objects",  # scaled 1–49      dataset mean   25
    "lack_of_cohesion",          # ratio 0.0–1.0    dataset mean   0.50
    "static_analysis_warnings",  # scaled 0–499     dataset mean   248
    "security_vulnerabilities",  # scaled 0–49      dataset mean   24
    "performance_issues",        # scaled 0–29      dataset mean   14
]

# =========================
# LOAD MODEL
# =========================
def load_model():
    if "xgb" not in _cache:
        path = os.path.join(MODEL_DIR, "xgboost.pkl")
        if not os.path.exists(path):
            return None
        _cache["xgb"] = joblib.load(path)
    return _cache["xgb"]

# =========================
# PYTHON AST ANALYSIS
# =========================
def analyze_python_file(source_code):
    num_functions = 0
    num_classes   = 0
    complexity    = 0
    func_lengths  = []
    max_inherit   = 0
    comment_lines = 0
    total_lines   = len(source_code.splitlines())

    for line in source_code.splitlines():
        s = line.strip()
        if s.startswith("#"):
            comment_lines += 1
        for kw in ("if ", "elif ", "for ", "while ", "except", "with ", " and ", " or "):
            if kw in s:
                complexity += 1

    try:
        tree = ast.parse(source_code)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                num_functions += 1
                end = getattr(node, "end_lineno", None)
                if end:
                    func_lengths.append(end - node.lineno + 1)
            elif isinstance(node, ast.ClassDef):
                num_classes += 1
                max_inherit = max(max_inherit, len(node.bases))
    except SyntaxError:
        pass

    avg_func_len = (
        round(sum(func_lengths) / len(func_lengths), 2) if func_lengths else 0
    )
    return {
        "num_functions": num_functions,
        "num_classes":   num_classes,
        "complexity":    complexity,
        "avg_func_len":  avg_func_len,
        "depth_of_inh":  max_inherit,
        "comment_lines": comment_lines,
        "total_lines":   total_lines,
    }

# =========================
# CODE CHURN  →  scaled 0–99
# Measures how frequently code changes. With only a static ZIP (no git
# history) we estimate from file count and complexity density. If a
# .git/COMMIT_EDITMSG or similar git artefact is present we use it to
# scale higher, otherwise we blend a file-proportional estimate toward
# the dataset mean of 50 so a clean repo isn't unfairly penalised.
# =========================
def estimate_code_churn(tmpdir, py_files, raw_complexity, loc):
    # Check for any git history artefacts
    git_dir = os.path.join(tmpdir, ".git")
    has_git = os.path.isdir(git_dir)

    num_py = len(py_files) if py_files else 1

    if has_git:
        # Count commit messages as a proxy for churn depth
        commit_msg = os.path.join(git_dir, "COMMIT_EDITMSG")
        logs_dir   = os.path.join(git_dir, "logs")
        log_lines  = 0
        if os.path.isdir(logs_dir):
            for root, _, files in os.walk(logs_dir):
                for fname in files:
                    try:
                        with open(os.path.join(root, fname), "r", errors="ignore") as fh:
                            log_lines += sum(1 for _ in fh)
                    except Exception:
                        pass
        churn = min(log_lines * 2, 99)
        if churn == 0:
            churn = min(num_py * 2, 99)
    else:
        # No git history — estimate from complexity density and file count,
        # then blend toward dataset mean (50) so small/clean repos stay fair
        if loc > 0:
            density_score = round((raw_complexity / loc) * 100, 2)
        else:
            density_score = 0
        file_score = min(num_py * 1.5, 60)
        raw_churn  = round(density_score * 0.4 + file_score * 0.6, 2)
        # Blend 40% raw estimate + 60% dataset mean → avoids extreme predictions
        churn = round(raw_churn * 0.4 + 50 * 0.6, 2)

    return round(min(max(churn, 0), 99), 2)

# =========================
# COVERAGE  →  ratio 0.0–1.0
# =========================
def extract_coverage(tmpdir):
    for root, _, files in os.walk(tmpdir):
        for fname in files:
            if fname in ("coverage.xml", "cobertura.xml"):
                try:
                    tree = ET.parse(os.path.join(root, fname))
                    rate = float(tree.getroot().attrib.get("line-rate", 0))
                    print(f"✅ Coverage from {fname}: {round(rate*100,1)}%  →  stored as {rate}")
                    return round(rate, 4)
                except Exception as e:
                    print("Coverage XML parse error:", e)
            if fname == "coverage.json":
                try:
                    with open(os.path.join(root, fname)) as fh:
                        data = json.load(fh)
                    pct = data.get("totals", {}).get("percent_covered", None)
                    if pct is not None:
                        rate = round(float(pct) / 100, 4)
                        print(f"✅ Coverage from coverage.json: {pct}%  →  stored as {rate}")
                        return rate
                except Exception:
                    pass
    print("⚠️  No coverage file — using dataset-mean fallback 0.55")
    return 0.55

# =========================
# CYCLOMATIC COMPLEXITY  →  1–49
# =========================
def scale_complexity(raw, total_lines):
    if total_lines == 0:
        return 1
    density = (raw / total_lines) * 100      # branch keywords per 100 lines
    scaled  = round(density * (49 / 20), 2)  # 20 density → 49 (cap)
    return int(min(max(scaled, 1), 49))

# =========================
# AVG FUNCTION LENGTH  →  5–199
# =========================
def scale_avg_func_len(raw_avg):
    if raw_avg == 0:
        return 50
    # Real functions are typically 10-40 lines; dataset mean is 102
    # Scale factor ≈ 5 maps 20-line average to dataset median
    scaled = round(raw_avg * 5.0, 2)
    return int(min(max(scaled, 5), 199))

# =========================
# RESPONSE FOR CLASS  →  1–99
# =========================
def estimate_rfc(num_functions, num_classes, import_count):
    base = (num_functions / num_classes) if num_classes > 0 else num_functions * 0.5
    rfc  = base + (import_count * 0.5)
    return round(min(max(rfc, 1), 99), 2)

# =========================
# COUPLING  →  1–49
# =========================
def estimate_coupling(import_count):
    scaled = round(import_count * 0.4, 2)
    return int(min(max(scaled, 1), 49))

# =========================
# DUPLICATION  →  ratio 0.0–0.40
# =========================
def estimate_duplication(all_lines):
    meaningful = [
        l.strip() for l in all_lines
        if l.strip() and not l.strip().startswith("#") and len(l.strip()) > 5
    ]
    if not meaningful:
        return 0.0
    counts     = Counter(meaningful)
    duplicated = sum(c - 1 for c in counts.values() if c > 1)
    return round(min(duplicated / len(meaningful), 0.40), 4)

# =========================
# PYLINT RUNNER
# Runs pylint on a directory, using a .pylintrc if found inside it.
# Returns a dict: {messages, error_count, warning_count, refactor_count,
#                  convention_count, score, security_message_ids}
# =========================
PYLINT_SECURITY_IDS = {
    # Dangerous calls
    "W0123",  # eval-used
    "W0603",  # global-statement
    "W0611",  # unused-import (can mask injected code)
    "E1120",  # no-value-for-argument
    # SQL / injection
    "W0702",  # bare-except — often hides injection fallout
    # Subprocess / shell
    "W1510",  # subprocess-run-check
    "E1310",  # bad-str-strip-call
    # Pickle / deserialization
    "E0611",  # no-name-in-module (can surface bad imports)
    # Hardcoded secrets (custom / W-range)
    "W0107",  # unnecessary-pass
    # Generic dangerous patterns caught as errors
    "E0401",  # import-error (missing deps — potential supply-chain risk)
}


# =========================
# BANDIT RUNNER
# Bandit is a dedicated Python security linter — far more accurate than regex
# for detecting real vulnerabilities (hardcoded secrets, SQL injection,
# dangerous calls, weak crypto, shell injection, pickle, etc.)
# Returns a dict: {high, medium, low, total, weighted_score}
# weighted_score = high*10 + medium*3 + low*1  (capped at 49)
# =========================
BANDIT_SEVERITY_WEIGHTS = {"HIGH": 10, "MEDIUM": 3, "LOW": 1}


def run_bandit(tmpdir, py_files):
    result = {"high": 0, "medium": 0, "low": 0, "total": 0, "weighted_score": 0}
    if not py_files:
        return result

    cmd = [
        sys.executable, "-m", "bandit",
        "-r", tmpdir,
        "-f", "json",
        "-q",          # suppress progress output
        "--exit-zero", # don't fail on findings
    ]

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
            cwd=tmpdir,
        )
        stdout = proc.stdout.strip()
        if not stdout:
            print("⚠️  bandit returned no output")
            return result

        data = json.loads(stdout)
        findings = data.get("results", [])
        for f in findings:
            sev = f.get("issue_severity", "LOW").upper()
            if sev == "HIGH":
                result["high"] += 1
            elif sev == "MEDIUM":
                result["medium"] += 1
            else:
                result["low"] += 1

        result["total"] = len(findings)
        weighted = (
            result["high"]   * BANDIT_SEVERITY_WEIGHTS["HIGH"]
            + result["medium"] * BANDIT_SEVERITY_WEIGHTS["MEDIUM"]
            + result["low"]    * BANDIT_SEVERITY_WEIGHTS["LOW"]
        )
        result["weighted_score"] = min(weighted, 49)
        print(
            f"🔐 bandit — HIGH:{result['high']} MED:{result['medium']} "
            f"LOW:{result['low']}  weighted={result['weighted_score']}"
        )

    except FileNotFoundError:
        print("⚠️  bandit not installed — skipping bandit analysis")
    except subprocess.TimeoutExpired:
        print("⚠️  bandit timed out — using partial results")
    except (json.JSONDecodeError, Exception) as exc:
        print(f"⚠️  bandit error: {exc}")

    return result


def run_pylint(tmpdir, py_files):
    """
    Run pylint over the extracted repo directory.
    Discovers the first .pylintrc found inside the repo and passes it via
    --rcfile; falls back to a minimal inline config if none exists.

    Returns
    -------
    dict with keys:
      messages        – list of pylint message dicts (full JSON output)
      error_count     – int
      warning_count   – int
      refactor_count  – int
      convention_count– int
      score           – float (0–10); 5.0 if pylint unavailable
      security_count  – int  (messages whose id is in PYLINT_SECURITY_IDS)
      raw_warning_total – int (E+W+R+C combined, used for static_warnings)
    """
    result = {
        "messages":         [],
        "error_count":      0,
        "warning_count":    0,
        "refactor_count":   0,
        "convention_count": 0,
        "score":            5.0,
        "security_count":   0,
        "raw_warning_total": 0,
    }

    if not py_files:
        return result

    # ── Find .pylintrc inside the extracted repo ──────────────────
    rcfile_arg = []
    for root, _, files in os.walk(tmpdir):
        if ".pylintrc" in files:
            rcfile_arg = [f"--rcfile={os.path.join(root, '.pylintrc')}"]
            print(f"🔧 pylint: using rcfile at {os.path.join(root, '.pylintrc')}")
            break

    if not rcfile_arg:
        print("🔧 pylint: no .pylintrc found — using default config")

    # ── Build pylint command ──────────────────────────────────────
    # Run on the whole tmpdir so pylint resolves intra-package imports
    cmd = (
        [sys.executable, "-m", "pylint"]
        + rcfile_arg
        + ["--output-format=json", "--score=yes", tmpdir]
    )

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
            cwd=tmpdir,
        )
        stdout = proc.stdout.strip()
        stderr = proc.stderr.strip()

        if stderr:
            print(f"⚠️  pylint stderr: {stderr[:500]}")

        # ── Parse JSON messages ───────────────────────────────────
        if stdout.startswith("["):
            try:
                messages = json.loads(stdout)
                result["messages"] = messages
                for m in messages:
                    t = m.get("type", "")
                    mid = m.get("message-id", "")
                    if t == "error":
                        result["error_count"] += 1
                    elif t == "warning":
                        result["warning_count"] += 1
                    elif t == "refactor":
                        result["refactor_count"] += 1
                    elif t == "convention":
                        result["convention_count"] += 1
                    if mid in PYLINT_SECURITY_IDS:
                        result["security_count"] += 1
            except json.JSONDecodeError as exc:
                print(f"⚠️  pylint JSON parse error: {exc}")

        # ── Extract pylint score from stderr or stdout ────────────
        # pylint prints "Your code has been rated at X.XX/10" to stdout
        # even in JSON mode (after the JSON block)
        score_src = proc.stdout + proc.stderr
        m = re.search(r"rated at\s+([\-\d.]+)/10", score_src)
        if m:
            result["score"] = float(m.group(1))
            print(f"📊 pylint score: {result['score']}/10")

    except FileNotFoundError:
        print("⚠️  pylint not installed — skipping pylint analysis")
    except subprocess.TimeoutExpired:
        print("⚠️  pylint timed out after 120 s — using partial results")
    except Exception as exc:
        print(f"⚠️  pylint error: {exc}")

    result["raw_warning_total"] = (
        result["error_count"]
        + result["warning_count"]
        + result["refactor_count"]
        + result["convention_count"]
    )
    print(
        f"📋 pylint counts — E:{result['error_count']} W:{result['warning_count']} "
        f"R:{result['refactor_count']} C:{result['convention_count']} "
        f"sec:{result['security_count']}"
    )
    return result


# =========================
# STATIC WARNINGS  →  0–499
# Uses pylint message counts as primary signal; regex patterns as supplement.
# =========================
def count_static_warnings(tmpdir, py_files, pylint_result=None):
    # ── Regex-based baseline (always run) ────────────────────────
    regex_warnings = 0
    for fpath in py_files:
        try:
            with open(fpath, "r", errors="ignore") as fh:
                code = fh.read()
            regex_warnings += len(re.findall(r"#\s*(TODO|FIXME|HACK|XXX)", code))
            regex_warnings += len(re.findall(r"except\s*:", code)) * 5
            regex_warnings += len(re.findall(r"^import\s+\w+\s*$", code, re.MULTILINE)) * 2
        except Exception:
            pass

    # ── Parse any lint report files shipped in the repo ──────────
    for root, _, files in os.walk(tmpdir):
        for fname in files:
            if fname.endswith((".txt", ".log")) and any(
                k in fname.lower() for k in ("lint", "flake", "pylint", "report")
            ):
                try:
                    with open(os.path.join(root, fname), "r", errors="ignore") as fh:
                        regex_warnings += sum(1 for ln in fh if ln.strip())
                except Exception:
                    pass

    # ── Combine with pylint output ────────────────────────────────
    if pylint_result and pylint_result["raw_warning_total"] > 0:
        pylint_total = pylint_result["raw_warning_total"]
        # Weight pylint heavily (80%) over regex (20%) when pylint ran successfully
        combined = int(pylint_total * 0.8 + regex_warnings * 0.2)
        print(f"📋 static_warnings: pylint={pylint_total}  regex={regex_warnings}  combined={combined}")
    else:
        # Pylint unavailable — blend regex with file-proportional estimate
        num_py  = len(py_files) if py_files else 1
        combined = int(regex_warnings * 0.4 + num_py * 3 * 0.6)
        print(f"📋 static_warnings (regex-only): regex={regex_warnings}  combined={combined}")

    return min(max(combined, 0), 499)


# =========================
# SECURITY  →  0–49
# Priority: bandit (purpose-built security linter) > pylint security IDs > regex
# =========================
def count_security_issues(py_files, pylint_result=None, bandit_result=None):
    # ── Regex fallback (always run — catches things bandit misses for non-.py) ──
    sec_pat = re.compile(
        r"(eval\s*\(|exec\s*\(|__import__\s*\(|pickle\.loads"
        r"|subprocess\.call|subprocess\.Popen|os\.system\s*\("
        r"|os\.popen\s*\(|\.format\s*\(.*sql|f['\"].*SELECT"
        r"|hashlib\.md5|hashlib\.sha1|random\.random"
        r"|SECRET_KEY\s*=\s*['\"][^'\"]{1,20}['\"])",
        re.IGNORECASE,
    )
    regex_count = 0
    for fpath in py_files:
        try:
            with open(fpath, "r", errors="ignore") as fh:
                regex_count += len(sec_pat.findall(fh.read()))
        except Exception:
            pass

    pylint_sec = pylint_result["security_count"] if pylint_result else 0

    # ── Bandit is authoritative when available ────────────────────
    if bandit_result and bandit_result["total"] > 0:
        # Use bandit weighted score as the main signal
        # Blend: 70% bandit + 20% pylint security IDs + 10% regex
        combined = int(
            bandit_result["weighted_score"] * 0.70
            + pylint_sec                    * 0.20
            + regex_count                   * 0.10
        )
        print(
            f"🔐 security: bandit_weighted={bandit_result['weighted_score']} "
            f"pylint_sec={pylint_sec} regex={regex_count}  → combined={combined}"
        )
    else:
        # Bandit unavailable — fall back to pylint + regex
        combined = regex_count + pylint_sec
        print(f"🔐 security (no bandit): regex={regex_count} pylint_sec={pylint_sec} total={combined}")

    # ── Extra penalty for very low pylint score ───────────────────
    if pylint_result:
        score = pylint_result.get("score", 5.0)
        if score < 5.0:
            penalty = int((5.0 - score) * 2)
            combined += penalty
            print(f"🔐 pylint-score penalty ({score}/10): +{penalty}")

    return min(combined, 49)

# =========================
# PERFORMANCE  →  0–29
# =========================
def count_performance_issues(py_files):
    """
    Multi-pattern performance anti-pattern detector.
    Each category is weighted so one bad pattern doesn't dominate.
    Cap at 29 to match training data range.
    """
    patterns = [
        # ── Classic anti-patterns ─────────────────────────────────
        # time.sleep in production code (blocking I/O)
        (re.compile(r"time\.sleep\s*\("), 2),
        # String concatenation in loops  (O(n²) memory)
        (re.compile(r"\+=\s*['\"]"), 1),
        # range(len(x)) — should use enumerate
        (re.compile(r"\brange\s*\(\s*len\s*\("), 1),
        # map(lambda — usually slower than list comp
        (re.compile(r"\bmap\s*\(\s*lambda"), 1),
        # global variables (threading / cache-busting risk)
        (re.compile(r"^\s*global\s+\w+", re.MULTILINE), 1),

        # ── Django / ORM N+1 and inefficiency patterns ────────────
        # Unguarded .objects.all() — loads entire table
        (re.compile(r"\.objects\.all\(\)"), 2),
        # .save() — each call hits the DB; many in a loop = N+1
        (re.compile(r"\.save\s*\(\s*\)"), 1),
        # .objects.filter() without select_related/prefetch hint
        (re.compile(r"\.objects\.filter\("), 1),
        # Missing select_related (proxy: filter/all with no optimisation nearby)
        (re.compile(r"\.objects\.(all|filter)\(\)"), 1),

        # ── Debug / logging overhead left in prod ─────────────────
        # bare print() statements left in production views/models
        (re.compile(r"^\s*print\s*\(", re.MULTILINE), 1),

        # ── Algorithmic anti-patterns ─────────────────────────────
        # pd.concat inside a loop (quadratic DataFrame growth)
        (re.compile(r"pd\.concat\s*\(.*\bfor\b"), 2),
        # broad except Exception (hides perf errors silently)
        (re.compile(r"except\s+Exception\s*:"), 1),
    ]

    count = 0
    for fpath in py_files:
        try:
            with open(fpath, "r", errors="ignore") as fh:
                source = fh.read()
        except Exception:
            continue
        for pat, weight in patterns:
            hits = len(pat.findall(source))
            count += hits * weight

    print(f"⚡ performance_issues raw={count}  capped={min(count, 29)}")
    return min(count, 29)

# =========================
# MAIN FEATURE EXTRACTION
# =========================
def extract_features_from_repo(zip_path):
    totals = {
        "lines_of_code":        0,
        "raw_complexity":       0,
        "num_functions":        0,
        "num_classes":          0,
        "comment_lines":        0,
        "avg_func_lengths":     [],
        "depth_of_inheritance": 0,
        "import_count":         0,
    }
    all_source_lines = []
    py_files         = []

    with tempfile.TemporaryDirectory() as tmpdir:
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(tmpdir)

        for root, _, files in os.walk(tmpdir):
            for fname in files:
                if not fname.endswith((".py", ".js", ".java")):
                    continue
                fpath = os.path.join(root, fname)
                try:
                    with open(fpath, "r", errors="ignore") as fh:
                        source = fh.read()
                except Exception:
                    continue

                all_source_lines.extend(source.splitlines())

                if fname.endswith(".py"):
                    py_files.append(fpath)
                    info = analyze_python_file(source)
                    totals["lines_of_code"]        += info["total_lines"]
                    totals["raw_complexity"]        += info["complexity"]
                    totals["num_functions"]         += info["num_functions"]
                    totals["num_classes"]           += info["num_classes"]
                    totals["comment_lines"]         += info["comment_lines"]
                    totals["depth_of_inheritance"]   = max(
                        totals["depth_of_inheritance"], info["depth_of_inh"]
                    )
                    if info["avg_func_len"] > 0:
                        totals["avg_func_lengths"].append(info["avg_func_len"])
                    for line in source.splitlines():
                        s = line.strip()
                        if s.startswith("import ") or s.startswith("from "):
                            totals["import_count"] += 1
                else:
                    lines = source.splitlines()
                    totals["lines_of_code"] += len(lines)
                    for line in lines:
                        for kw in ("if ", "for ", "while ", "catch ", "&&", "||"):
                            if kw in line:
                                totals["raw_complexity"] += 1

        # ── Compute all features ──────────────────────────────────────
        loc           = totals["lines_of_code"]
        import_count  = totals["import_count"]
        num_functions = totals["num_functions"]
        num_classes   = totals["num_classes"]
        comment_lines = totals["comment_lines"]

        comment_density      = round(min(comment_lines / loc, 0.60), 4) if loc > 0 else 0.0
        cyclomatic_complexity = scale_complexity(totals["raw_complexity"], loc)

        raw_avg = (
            round(sum(totals["avg_func_lengths"]) / len(totals["avg_func_lengths"]), 2)
            if totals["avg_func_lengths"] else 0
        )
        avg_func_len         = scale_avg_func_len(raw_avg)
        depth_inh            = min(totals["depth_of_inheritance"], 9)
        test_coverage        = extract_coverage(tmpdir)
        duplication_pct      = estimate_duplication(all_source_lines)
        response_for_class   = estimate_rfc(num_functions, num_classes, import_count)
        coupling             = estimate_coupling(import_count)
        lack_of_cohesion     = round(
            min(max(1.0 - comment_density - test_coverage * 0.5, 0.0), 1.0), 4
        )
        pylint_result        = run_pylint(tmpdir, py_files)
        bandit_result        = run_bandit(tmpdir, py_files)
        static_warnings      = count_static_warnings(tmpdir, py_files, pylint_result)
        security_vulns       = count_security_issues(py_files, pylint_result, bandit_result)
        perf_issues          = count_performance_issues(py_files)
        code_churn           = estimate_code_churn(
            tmpdir, py_files, totals["raw_complexity"], loc
        )

    feature_dict = {
        "lines_of_code":            loc,
        "cyclomatic_complexity":    cyclomatic_complexity,
        "num_functions":            num_functions,
        "num_classes":              num_classes,
        "code_churn":               code_churn,
        "comment_density":          comment_density,
        "test_coverage":            test_coverage,
        "duplication_percentage":   duplication_pct,
        "avg_function_length":      avg_func_len,
        "depth_of_inheritance":     depth_inh,
        "response_for_class":       response_for_class,
        "coupling_between_objects": coupling,
        "lack_of_cohesion":         lack_of_cohesion,
        "static_analysis_warnings": static_warnings,
        "security_vulnerabilities": security_vulns,
        "performance_issues":       perf_issues,
    }

    feature_vector = [feature_dict[f] for f in TRAINING_FEATURES]

    print("\n📊 Extracted Features (scaled to match training data):")
    for k, v in feature_dict.items():
        print(f"   {k:35s}: {v}")

    return feature_vector, feature_dict

# =========================
# SAVE / LOAD FEATURES
# =========================
def save_features(feature_vector, feature_dict):
    feature_id = str(uuid.uuid4())
    path = os.path.join(FEATURE_STORE, f"{feature_id}.json")
    with open(path, "w") as f:
        json.dump({
            "id":           feature_id,
            "features":     feature_vector,
            "feature_dict": feature_dict,
            "timestamp":    datetime.utcnow().isoformat(),
        }, f, indent=4)
    return feature_id

def load_features(feature_id):
    path = os.path.join(FEATURE_STORE, f"{feature_id}.json")
    if not os.path.exists(path):
        return None, None
    with open(path) as f:
        data = json.load(f)
    return data["features"], data.get("feature_dict", {})

# =========================
# PREDICTION
# =========================
def run_prediction(values):
    model = load_model()
    if model is None:
        return {"error": "Model not found. Ensure models/xgboost.pkl exists."}

    X       = np.array(values, dtype=float).reshape(1, -1)
    start   = time.perf_counter()
    pred    = int(model.predict(X)[0])
    latency = round((time.perf_counter() - start) * 1000, 3)
    prob    = model.predict_proba(X)[0]
    score   = round(float(prob[1]) * 100, 1)

    return {
        "prediction": pred,
        "result":     "Risky" if pred == 1 else "Safe",
        "risk_score": score,
        "latency_ms": latency,
    }

# =========================
# ROUTES
# =========================
@app.route("/")
def index():
    return send_from_directory(".", "index.html")

@app.route("/api/upload-zip", methods=["POST"])
def upload_zip():
    if "file" not in request.files:
        return jsonify({"error": "No file uploaded"}), 400

    file = request.files["file"]
    if not file.filename.endswith(".zip"):
        return jsonify({"error": "Only ZIP files are allowed"}), 400

    temp_path = os.path.join("/tmp", f"{uuid.uuid4()}_{file.filename}")
    file.save(temp_path)

    try:
        feature_vector, feature_dict = extract_features_from_repo(temp_path)
        feature_id                   = save_features(feature_vector, feature_dict)
        loaded_vector, loaded_dict   = load_features(feature_id)
        result                       = run_prediction(loaded_vector)
        result["feature_id"]         = feature_id
        result["feature_dict"]       = loaded_dict
        return jsonify(result)

    except zipfile.BadZipFile:
        return jsonify({"error": "Invalid or corrupted ZIP file"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)

@app.route("/api/features/<feature_id>", methods=["GET"])
def get_features(feature_id):
    _, feature_dict = load_features(feature_id)
    if feature_dict is None:
        return jsonify({"error": "Feature ID not found"}), 404
    return jsonify(feature_dict)

@app.route("/health")
def health():
    model_ok = os.path.exists(os.path.join(MODEL_DIR, "xgboost.pkl"))
    return jsonify({"status": "ok", "model_loaded": model_ok})

@app.route("/api/version")
def version():
    """Confirm which version of app.py is running."""
    import shutil, sys
    def tool_available(name):
        r = __import__("subprocess").run(
            [sys.executable, "-m", name, "--version"],
            capture_output=True
        )
        return r.returncode == 0
    return jsonify({
        "version":           "2.0-pylint-bandit",
        "python":            sys.executable,
        "bandit_available":  tool_available("bandit"),
        "pylint_available":  tool_available("pylint"),
    })

# =========================
# RUN
# =========================
if __name__ == "__main__":
    print("=" * 60)
    print("  ProdGuard v2.0 — pylint + bandit security analysis")
    print("=" * 60)

    # Confirm tool availability at startup
    import shutil, sys
    for tool in ("pylint", "bandit"):
        found = subprocess.run(
            [sys.executable, "-m", tool, "--version"], capture_output=True
        ).returncode == 0
        status = "✅ found" if found else "❌ NOT FOUND — install with: pip install " + tool
        print(f"  {tool:10s}: {status}")
    print("=" * 60)

    app.run(host="0.0.0.0", port=5002, debug=True)