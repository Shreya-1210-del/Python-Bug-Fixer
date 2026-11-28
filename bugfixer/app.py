"""BugFixer backend: test runner/sandbox, fixers (Claude or local search), FastAPI API."""
import ast, difflib, io, json, os, platform, re, shutil, subprocess, sys, tempfile, time, tokenize
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent.parent
WS = Path(os.environ.get("BUGFIXER_WORKSPACE", ROOT / "workspace")).resolve()
MODEL = os.environ.get("BUGFIXER_MODEL", "claude-sonnet-5-5")
DOCKER = os.environ.get("BUGFIXER_DOCKER") == "1"
MAX_CHANGED_LINES = 40


def is_test(p):
    return Path(p).name.startswith("test_") or "tests" in Path(p).parts[:-1]


def read_tree(b):
    b = Path(b)
    return {p.relative_to(b).as_posix(): p.read_text() for p in sorted(b.rglob("*.py"))
            if not {"__pycache__", ".pytest_cache"} & set(p.relative_to(b).parts)}


def write_tree(b, files):
    for p, s in files.items():
        q = Path(b) / p
        q.parent.mkdir(parents=True, exist_ok=True)
        q.write_text(s)


# ---------------------------------------------------------------- running code
def run_cmd(args, cwd, timeout=30):
    if DOCKER:
        cmd = ["docker", "run", "--rm", "--network", "none", "--memory", "256m", "--cpus", "1",
               "-e", "PYTHONPATH=/work", "-e", "PYTHONDONTWRITEBYTECODE=1",
               "-v", f"{cwd}:/work", "-w", "/work", "bugfixer-sandbox", "python", *args]
    else:
        cmd = [sys.executable, *args]
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(cwd), "PYTHONDONTWRITEBYTECODE": "1"}
    env.update({k: os.environ[k] for k in ("SYSTEMROOT", "TEMP", "TMP") if k in os.environ})
    try:
        r = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout + r.stderr
    except subprocess.TimeoutExpired:
        return 124, f"TIMEOUT after {timeout}s"


def check(files, extra=(), lint=True):
    d = Path(tempfile.mkdtemp(prefix="bf_"))
    try:
        write_tree(d, files)
        rc, out = run_cmd(["-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=short",
                           "--junitxml=_r.xml", *extra], d)
        tests = []
        try:
            for tc in ET.parse(d / "_r.xml").getroot().iter("testcase"):
                f = tc.find("failure")
                if f is None:
                    f = tc.find("error")
                tests.append({"name": tc.get("name"), "status": "FAILED" if f is not None else "PASSED"})
        except Exception:
            pass
        ruff = []
        if lint:
            try:
                r = subprocess.run([sys.executable, "-m", "ruff", "check", "--isolated", "--select", "E9,F",
                                    "--output-format", "concise", "."], cwd=d, capture_output=True, text=True, timeout=20)
                ruff = [l for l in (r.stdout + r.stderr).splitlines() if re.match(r"^\S+:\d+:\d+:", l)]
            except Exception:
                pass
        return {"ok": rc == 0 and bool(tests), "tests": tests, "output": out[-6000:], "ruff": ruff}
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- patching
def apply_edits(files, edits):
    new = dict(files)
    if not edits:
        raise ValueError("no edits proposed")
    for e in edits:
        f, s, r = e["file"], e["search"], e["replace"]
        if f not in new or is_test(f):
            raise ValueError(f"cannot edit {f!r} (missing or a test file)")
        if new[f].count(s) != 1:
            raise ValueError(f"'search' text must match exactly once in {f} (matched {new[f].count(s)})")
        new[f] = new[f].replace(s, r)
    changed = 0
    for f in new:
        if new[f] != files[f]:
            ast.parse(new[f])  # must still be valid Python
            changed += sum(1 for l in difflib.ndiff(files[f].splitlines(), new[f].splitlines()) if l[:1] in "+-")
    if changed > MAX_CHANGED_LINES:
        raise ValueError(f"patch too large ({changed} changed lines > {MAX_CHANGED_LINES})")
    return new


def udiff(a, b, name):
    return "".join(difflib.unified_diff(a.splitlines(True), b.splitlines(True), f"a/{name}", f"b/{name}"))


# ---------------------------------------------------------------- fixer 1: Claude
TOOL = {"name": "submit_fix", "description": "Submit the minimal fix.",
        "input_schema": {"type": "object", "properties": {
            "root_cause": {"type": "string", "description": "1-2 sentences"},
            "edits": {"type": "array", "items": {"type": "object", "properties": {
                "file": {"type": "string"}, "search": {"type": "string"}, "replace": {"type": "string"}},
                "required": ["file", "search", "replace"]}}},
            "required": ["root_cause", "edits"]}}


def llm_propose(files, report, history):
    import anthropic
    code = "\n\n".join(f"### {p}\n" + "".join(f"{i + 1}: {l}" for i, l in enumerate(s.splitlines(True)))
                       for p, s in files.items())
    r = anthropic.Anthropic().messages.create(
        model=MODEL, max_tokens=2000, tools=[TOOL], tool_choice={"type": "tool", "name": "submit_fix"},
        system="You fix bugs in Python code. Make the smallest change that fixes the root cause. Never edit test "
               "files and never special-case test inputs. Each 'search' must be copied exactly from the file "
               "WITHOUT the line-number prefixes and must occur exactly once.",
        messages=[{"role": "user", "content": f"{code}\n\n## Test output\n{report['output'][-3000:]}\n\n"
                                              f"## Previous failed attempts\n{json.dumps(history)[-3000:]}"}])
    return next(b for b in r.content if b.type == "tool_use").input


# ---------------------------------------------------------------- fixer 2: local mutation search
SWAP = {"<": ["<=", ">"], "<=": ["<", ">="], ">": [">=", "<"], ">=": [">", "<="], "==": ["!="], "!=": ["=="],
        "+": ["-"], "-": ["+"], "+=": ["-="], "-=": ["+="], "*": ["+"], "//": ["/"], "and": ["or"], "or": ["and"],
        "min": ["max"], "max": ["min"], "True": ["False"], "False": ["True"]}


def mutants(src):
    starts = [0]
    for l in src.splitlines(True):
        starts.append(starts[-1] + len(l))
    off = lambda r, c: starts[r - 1] + c
    out = []
    for t in tokenize.generate_tokens(io.StringIO(src).readline):
        if t.type in (tokenize.OP, tokenize.NAME) and t.string in SWAP:
            alts = SWAP[t.string]
        elif t.type == tokenize.NUMBER and t.string.isdigit():
            n = int(t.string)
            alts = [str(n + 1)] + ([str(n - 1)] if n else [])
        else:
            continue
        k = 0 if t.string in ("<", "<=", ">", ">=", "==", "!=") else 3 if t.type == tokenize.NUMBER else 2
        for a in alts:
            out.append((t.start[0], src[:off(*t.start)] + a + src[off(*t.end):], k))
    for n in ast.walk(ast.parse(src)):
        tgt = None
        if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "range" and n.args:
            tgt = n.args[-1]
        elif isinstance(n, ast.Slice):
            tgt = n.upper
        elif isinstance(n, ast.Subscript) and not isinstance(n.slice, ast.Slice):
            tgt = n.slice
        if tgt is not None:
            e = off(tgt.end_lineno, tgt.end_col_offset)
            out += [(tgt.lineno, src[:e] + d + src[e:], 1) for d in (" + 1", " - 1")]
    good = []
    for line, new, k in out:
        try:
            ast.parse(new)
            good.append((line, new, k))
        except SyntaxError:
            pass
    return good


def focus_lines(files, failed):
    names = set()
    for p, s in files.items():
        if is_test(p):
            for n in ast.walk(ast.parse(s)):
                if isinstance(n, ast.FunctionDef) and n.name in failed:
                    names |= {c.func.id for c in ast.walk(n) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
    return {p: {l for n in ast.walk(ast.parse(s)) if isinstance(n, ast.FunctionDef) and n.name in names
                for l in range(n.lineno, n.end_lineno + 1)} for p, s in files.items() if not is_test(p)}


def local_fix(files, failed, budget=90):
    focus, cands, seen = focus_lines(files, failed), [], set()
    for p, s in files.items():
        if is_test(p):
            continue
        for line, new, k in mutants(s):
            if (p, new) not in seen:
                seen.add((p, new))
                cands.append((0 if line in focus[p] else 1, line, p, new, k))
    cands.sort(key=lambda c: (c[0], c[4], c[1]))  # focus first, then comparisons > range/index > operators > constants
    t0, tried = time.time(), 0
    chk = lambda c: check({**files, c[2]: c[3]}, ("-x",), lint=False)["ok"]
    with ThreadPoolExecutor(4) as ex:
        for i in range(0, len(cands), 4):
            if time.time() - t0 > budget:
                break
            batch = cands[i:i + 4]
            res = list(ex.map(chk, batch))
            tried += len(batch)
            for c, ok in zip(batch, res):
                if ok:
                    return c, tried
    return None, tried


# ---------------------------------------------------------------- engine
def fix(provider, max_attempts):
    files = read_tree(WS)
    base = check(files)
    res = {"provider": provider, "baseline": base, "after": None, "attempts": [], "max_attempts": max_attempts,
           "status": "no_failures", "root_cause": "", "diff": "", "fixed": {}}
    if not base["tests"]:
        res["status"] = "no_tests"
        res["root_cause"] = "No pytest tests found. Add tests/test_*.py so fixes can be verified."
        return res
    if base["ok"]:
        res["root_cause"] = "All tests already pass."
        return res
    failed = [t["name"] for t in base["tests"] if t["status"] == "FAILED"]
    new = None
    if provider == "local":
        c, tried = local_fix(files, failed)
        if c:
            new = {**files, c[2]: c[3]}
            res["root_cause"] = f"Local search: a one-token change near line {c[1]} of {c[2]} makes all tests pass ({tried} candidates tried)."
            res["attempts"].append({"n": 1, "ok": True, "error": ""})
        else:
            res["attempts"].append({"n": 1, "ok": False, "error": f"No single-token change fixed it ({tried} tried)."})
            res["root_cause"] = "Local search found nothing. Set ANTHROPIC_API_KEY to use Claude."
    else:
        hist = []
        for n in range(1, max_attempts + 1):
            p, cand, err = {"edits": [], "root_cause": ""}, None, ""
            try:
                p = llm_propose(files, base if not hist else hist[-1]["report"], [{k: v for k, v in h.items() if k != "report"} for h in hist])
                cand = apply_edits(files, p["edits"])
                rep = check(cand, lint=False)
                if not rep["ok"]:
                    err, cand = rep["output"][-1500:], None
                    hist.append({"edits": p["edits"], "result": err, "report": rep})
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
                hist.append({"edits": p.get("edits"), "result": err, "report": base})
            res["attempts"].append({"n": n, "ok": cand is not None, "error": err})
            if cand is not None:
                new, res["root_cause"] = cand, p["root_cause"]
                break
        if new is None:
            res["root_cause"] = "No verified fix after all attempts."
    if new is not None:
        res["status"] = "fixed"
        res["after"] = check(new)
        res["fixed"] = {p: s for p, s in new.items() if s != files[p]}
        res["diff"] = "".join(udiff(files[p], s, p) for p, s in res["fixed"].items())
    else:
        res["status"] = "unfixed"
    return res


# ---------------------------------------------------------------- API
app = FastAPI(title="BugFixer")


def safe(rel):
    p = (WS / rel).resolve()
    if WS not in p.parents or p.suffix != ".py":
        raise HTTPException(400, "path must be a .py file inside the workspace")
    return p


def load_sample(name):
    src = ROOT / "samples" / name
    if not src.is_dir():
        raise HTTPException(404, "unknown sample")
    shutil.rmtree(WS, ignore_errors=True)
    shutil.copytree(src, WS)


def resolve(p):
    return ("claude" if os.environ.get("ANTHROPIC_API_KEY") else "local") if p == "auto" else p


class FileBody(BaseModel):
    path: str
    content: str


class FixBody(BaseModel):
    provider: str = "auto"
    attempts: int = 3


class ApplyBody(BaseModel):
    files: dict[str, str]


@app.get("/api/state")
def state():
    if not WS.exists() or not any(WS.rglob("*.py")):
        load_sample("binary_search")
    return {"files": read_tree(WS), "provider": resolve("auto"), "python": platform.python_version(),
            "sandbox": "Docker (no network)" if DOCKER else "local subprocess (not isolated)",
            "samples": sorted(p.name for p in (ROOT / "samples").iterdir() if p.is_dir())}


@app.put("/api/file")
def put_file(b: FileBody):
    p = safe(b.path)
    if len(b.content) > 200_000:
        raise HTTPException(413, "file too large")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(b.content)
    return {"ok": True}


@app.delete("/api/file")
def del_file(path: str):
    safe(path).unlink(missing_ok=True)
    return {"ok": True}


@app.post("/api/sample/{name}")
def sample(name: str):
    load_sample(name)
    return state()


@app.post("/api/run")
def run():
    return check(read_tree(WS))


@app.post("/api/fix")
def fix_endpoint(b: FixBody):
    prov = resolve(b.provider)
    if prov not in ("claude", "local"):
        raise HTTPException(400, "provider must be auto, claude or local")
    if prov == "claude" and not os.environ.get("ANTHROPIC_API_KEY"):
        raise HTTPException(400, "ANTHROPIC_API_KEY is not set; use the local fixer or set the key")
    return fix(prov, max(1, min(b.attempts, 6)))


@app.post("/api/apply")
def apply(b: ApplyBody):
    for p, s in b.files.items():
        ast.parse(s)
        q = safe(p)
        q.parent.mkdir(parents=True, exist_ok=True)
        q.write_text(s)
    return {"ok": True}


app.mount("/", StaticFiles(directory=ROOT / "static", html=True), name="static")
