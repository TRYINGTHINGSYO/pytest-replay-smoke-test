#!/usr/bin/env python3
"""Compare pytest observations for two Git commits."""
import argparse
import ast
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import subprocess as sp
import sys
import tempfile
import venv

from judge import compare, MAX_BYTES, REPEATS

HERE = Path(__file__).resolve().parent
PYTHON = (3, 12, 16)
SEED = 1729
SAFE = re.compile(r"[A-Za-z0-9_.+/-]+\Z")
PACKAGE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
OID = re.compile(r"[0-9a-f]{40}\Z")

def rel(s):
    p = PurePosixPath(s)
    if not SAFE.fullmatch(s) or p.is_absolute() or ".." in p.parts or p.as_posix() != s:
        raise ValueError("unsupported repository path")
    return s

def git(repo, *args):
    return sp.check_output(["git","-C",str(repo),*args], timeout=60)

def oid(repo, rev):
    result = git(repo, "rev-parse","--verify","--end-of-options",rev+"^{commit}").decode().strip()
    if not OID.fullmatch(result):
        raise ValueError("expected a SHA-1 commit")
    return result

def pattern(path):
    p = PurePosixPath(path)
    return path.startswith("tests/") and (p.name.startswith("test_") or p.name.endswith("_test.py")) and p.suffix == ".py"

def fingerprint(data, name):
    node = ast.parse(data, filename=name)
    found = {}
    def strip(body, prefix=""):
        static = []
        for stmt in body:
            if isinstance(stmt,(ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name.startswith("test_"):
                key = name + "::" + prefix + stmt.name
                if key in found:
                    raise ValueError("duplicate test definition")
                found[key] = ast.dump(stmt)
            else:
                if isinstance(stmt, ast.ClassDef) and stmt.name.startswith("Test"):
                    stmt.body = strip(stmt.body, prefix + stmt.name + "::")
                static.append(stmt)
        return static
    node.body = strip(node.body)
    return found, ast.dump(node)

def read_blob(repo, sha, path):
    size = int(git(repo,"cat-file","-s",sha+":"+path))
    if size > MAX_BYTES:
        raise ValueError(f"file exceeds input budget: {path}")
    return git(repo,"show",sha+":"+path)

def make_plan(a):
    repo = Path(a.repo).resolve()
    base_ref, head = oid(repo,a.base),oid(repo,a.head)
    bases = git(repo,"merge-base","--all",base_ref,head).decode().split()
    if len(bases) != 1 or not OID.fullmatch(bases[0]):
        raise ValueError("no unique merge base")
    base = bases[0]
    plan = dict(base=base,head=head,files=[],whole=[],changed=[],helpers=[], layout=a.source_root,
                packages=a.package, lock=a.lock, timeout=a.timeout)
    if getattr(a,"wheelhouse",None):
        plan["wheelhouse"] = str(Path(a.wheelhouse).resolve())
    if HERE.is_relative_to(repo):
        plan["script"] = (HERE / "replay.py").relative_to(repo).as_posix()
    else:
        plan["script"] = str(HERE / "replay.py")
        plan["repro_repo"] = str(repo)
    try:
        rel(a.source_root); rel(a.lock)
        if not a.package or not all(PACKAGE.fullmatch(p) for p in a.package):
            raise ValueError("configure one or more top-level --package names")
        if not 1 <= a.timeout <= 600:
            raise ValueError("timeout must be 1–600 seconds")
        helpers = set()
        for h in a.helper:
            rel(h)
            if not h.startswith("tests/") or pattern(h) or h==a.lock:
                raise ValueError("helper allowlist accepts non-test files under tests/ only")
            helpers.add(h)
        changes = git(repo,"diff","--name-status","-z","--no-renames",base,head,"--","tests/",a.lock,
                      "pytest.ini","pyproject.toml","tox.ini","setup.cfg","conftest.py").decode().split("\0")
        files, whole, changed, overlay = [],[],[],[]
        for status,path in zip(changes[0:-1:2],changes[1:-1:2]):
            rel(path)
            if path in helpers and status in ("A","M","D"):
                overlay.append([path,status]); continue
            if pattern(path):
                if status == "D":
                    continue
                if status not in ("A","M"):
                    raise ValueError("unsupported test file change: "+path)
                files.append(path)
                new_tests, new_context = fingerprint(read_blob(repo,head,path),path)
                if status=="A":
                    whole.append(path); changed.extend(new_tests); continue
                old_tests,old_context = fingerprint(read_blob(repo,base,path),path)
                if new_context != old_context:
                    whole.append(path); changed.extend(new_tests)
                else:
                    changed.extend(n for n,v in new_tests.items() if old_tests.get(n)!=v)
            else:
                # Fail closed on changed test support/configuration instead of attributing it to the fix.
                raise ValueError("changed support/config file not comparable: "+path)
        plan.update(files=sorted(files),whole=sorted(files if overlay else whole),changed=sorted(changed),helpers=sorted(overlay))
        if files:
            read_blob(repo,base,a.lock)
    except (ValueError,SyntaxError,sp.SubprocessError) as e:
        plan["problem"] = str(e)[:700]
    return plan

def unpack(repo, sha, tree):
    tree.mkdir()
    # Read exact Git blobs, ignoring hooks, filters, export attributes, and working-tree contents.
    listing = git(repo,"ls-tree","-rz",sha).split(b"\0")
    if len(listing) > 20_001:
        raise ValueError("snapshot exceeds 20,000 tracked files")
    process = sp.Popen(["git","-C",str(repo),"cat-file","--batch"],stdin=sp.PIPE,stdout=sp.PIPE)
    size_total=0
    try:
        for entry in listing:
            if not entry:
                continue
            meta, sep, raw_path = entry.partition(b"\t")
            mode, kind, object_id = meta.split()
            if not sep or kind!=b"blob" or mode not in {b"100644",b"100755"}:
                raise ValueError("snapshot contains a symlink, submodule, or special file")
            name = raw_path.decode("utf-8")
            path = PurePosixPath(name)
            if path.is_absolute() or any(x in path.parts for x in ("..",".git","__pycache__")) or path.suffix in {".pyc",".pyo"}:
                raise ValueError("snapshot contains an unsafe path or tracked Python bytecode")
            if os.name=="nt" and any("\\" in x or ":" in x or Path(x).is_reserved() for x in path.parts):
                raise ValueError("snapshot path unsupported on Windows")
            dest = tree/path
            if not dest.resolve().is_relative_to(tree):
                raise ValueError("snapshot path escapes its tree")
            process.stdin.write(object_id+b"\n")
            process.stdin.flush()
            header=process.stdout.readline().split()
            if len(header)!=3 or header[0]!=object_id or header[1]!=b"blob":
                raise ValueError("cannot read exact Git blob")
            size=int(header[2])
            size_total+=size
            if size_total > 200_000_000:
                raise ValueError("snapshot exceeds 200 MB")
            dest.parent.mkdir(parents=True,exist_ok=True)
            with dest.open("xb") as out:
                remaining=size
                while remaining:
                    data=process.stdout.read(min(remaining,1024*1024))
                    if not data:
                        raise ValueError("incomplete Git blob")
                    out.write(data)
                    remaining-=len(data)
            if process.stdout.read(1)!=b"\n":
                raise ValueError("invalid Git batch response")
            if mode==b"100755":
                dest.chmod(0o755)
    finally:
        process.stdin.close()
        process.stdout.close()
        try:
            process.wait(timeout=3)
        except sp.TimeoutExpired:
            process.kill()
            process.wait()

def env_for(scratch):
    # Minimal env: no GitHub env-file paths, token, or inherited project imports.
    keys = ("PATH","SYSTEMROOT","WINDIR","COMSPEC","PATHEXT","LANG","LC_ALL")
    env = {k:os.environ[k] for k in keys if k in os.environ}
    runtime = scratch / "runtime"
    runtime.mkdir(exist_ok=True)
    env.update(HOME=str(runtime), USERPROFILE=str(runtime), TMPDIR=str(runtime), TEMP=str(runtime),
               TMP=str(runtime), PYTHONHASHSEED=str(SEED), PYTHONDONTWRITEBYTECODE="1",
               PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK="1")
    return env

def pack_side(plan,side,runs=None,problem=""):
    return {**{k:plan[k] for k in ("base","head")}, "side":side,"problem":problem,"runs":runs or []}

def load(path):
    try:
        with Path(path).open("rb") as f:
            data = f.read(MAX_BYTES+1)
        if len(data)>MAX_BYTES:
            return None
        return json.loads(data)
    except (OSError,ValueError,RecursionError):
        return None

def run_side(a,plan,side):
    if plan.get("problem") or not plan["files"]:
        return pack_side(plan,side,problem=plan.get("problem",""))
    repo = Path(a.repo).resolve()
    runs=[]
    try:
        if tuple(sys.version_info[:3]) != PYTHON:
            raise ValueError("expected Python "+".".join(map(str,PYTHON)))
        lock = read_blob(repo,plan["base"],plan["lock"])
        with tempfile.TemporaryDirectory(prefix="pytest-replay-") as tmp:
            tmp = Path(tmp).resolve()
            for index in range(REPEATS):
                root = tmp / str(index)
                root.mkdir()
                env = env_for(root)
                tree = root / "tree"
                unpack(repo,plan["base" if side=="before" else "head"],tree)
                if side=="before":
                    overlay = [(x,"A") for x in plan["files"]] + [tuple(x) for x in plan["helpers"]]
                    for path,status in overlay:
                        dest = tree / path
                        if status=="D":
                            dest.unlink(missing_ok=True)
                        else:
                            dest.parent.mkdir(parents=True,exist_ok=True)
                            dest.write_bytes(read_blob(repo,plan["head"],path))
                else:
                    if any((tree/path).read_bytes()!=read_blob(repo,plan["head"],path) for path in plan["files"]):
                        raise ValueError("head snapshot differs from test blobs")
                if not (tree/plan["layout"]).is_dir():
                    raise ValueError("configured source root missing")
                deps = root / "trusted.lock"; deps.write_bytes(lock)
                conf = root / "pytest.ini"; conf.write_text("[pytest]\n")
                result = root / "observation.json"
                interpreter = a.test_python if getattr(a,"test_python",None) else None
                if interpreter is None:
                    venv.EnvBuilder(with_pip=True).create(root/"venv")
                    bindir = "Scripts" if os.name=="nt" else "bin"
                    interpreter = str(root/"venv"/bindir/("python.exe" if os.name=="nt" else "python"))
                    options = ["--no-index","--find-links",plan["wheelhouse"]] if plan.get("wheelhouse") else []
                    install_env = {**env, **{k:os.environ[k] for k in
                        ("HTTP_PROXY","HTTPS_PROXY","NO_PROXY","SSL_CERT_FILE","REQUESTS_CA_BUNDLE") if k in os.environ}}
                    proc = sp.run([interpreter,"-I","-m","pip","--isolated","install","--no-cache-dir","--require-hashes",
                                   "--only-binary=:all:",*options,"-r",str(deps)],cwd=root,env=install_env,timeout=180,
                                  stdout=sp.DEVNULL,stderr=sp.DEVNULL)
                    if proc.returncode:
                        raise ValueError(f"dependency install failed in run {index+1} (pip exit {proc.returncode})")
                proc = sp.run([str(Path(interpreter).absolute()),"-s","-P","-B",str(HERE/"probe.py"),
                    str(tree),plan["layout"],json.dumps(plan["packages"]),str(result),str(conf),str(SEED),json.dumps(plan["files"])],
                    cwd=tree,env=env,timeout=plan["timeout"],stdout=sp.DEVNULL,stderr=sp.DEVNULL)
                result_doc = load(result) if proc.returncode == 0 else None
                if result_doc is None:
                    raise ValueError(f"missing, oversized or invalid pytest observations in run {index+1}")
                runs.append(result_doc)
    except (OSError, ValueError,sp.SubprocessError) as e:
        return pack_side(plan,side,problem=str(e)[:800])
    return pack_side(plan,side,runs)

def report(plan,before,after):
    result, rows, problems = compare(plan,before,after)
    args = ["python",plan.get("script","replay.py"),"local","--base",plan["base"],"--head",plan["head"],
            "--source-root",plan["layout"],"--lock",plan["lock"],"--timeout",str(plan["timeout"])]
    if "wheelhouse" in plan:
        args += ["--wheelhouse",plan["wheelhouse"]]
    if "repro_repo" in plan:
        args += ["--repo",plan["repro_repo"]]
    for pkg in plan["packages"]:
        args += ["--package",pkg]
    for h,_ in plan["helpers"]:
        args += ["--helper",h]
    out = [f"Overall: {result}",f"Merge base: {plan['base']}",f"PR head: {plan['head']}","",
           "Reproduce locally (trusted code only): "+shlex.join(args),""]
    out.extend("! "+str(p) for p in problems)
    ambiguous = [r for r in rows if r["why"].startswith("AMBIGUOUS")]
    if ambiguous:
        out.append(f"WARNING: {len(ambiguous)} ambiguous API error(s). Not counted as proof.")
    for row in rows:
        out.append(f"{row['verdict']} {'[changed]' if row['changed'] else '[unchanged]'} {row['id']}: "
                   f"{'/'.join(row['before'])} -> {'/'.join(row['after'])}")
        for label in ("before", "after"):
            if kinds := row.get(label+"_types"):
                out.append(f"  exception ({label}): {', '.join(kinds)}")
        if row["why"]:
            out.append("  "+row["why"])
        out.extend("  "+detail.replace("\n","\n  ") for detail in row["details"])
    # Neutralize controls, Markdown fences and workflow command syntax in display output.
    return "\n".join("".join(ch if ch in "\n\t" or ch.isprintable() else "?" for ch in line)
                     for line in out).replace("`","'")[:350_000]

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode",choices=["local","before","after","summary"])
    p.add_argument("--repo",default=".")
    p.add_argument("--base",required=True)
    p.add_argument("--head",required=True)
    p.add_argument("--source-root",default="src")
    p.add_argument("--package",action="append",default=[])
    p.add_argument("--helper",action="append",default=[])
    p.add_argument("--lock",default="requirements.lock")
    p.add_argument("--wheelhouse",help="trusted local wheel directory; disable package index")
    p.add_argument("--timeout",type=int,default=90)
    p.add_argument("--output",default="observation.json")
    p.add_argument("--before-file",default="before.json")
    p.add_argument("--after-file",default="after.json")
    a=p.parse_args()
    try:
        plan=make_plan(a)
    except (OSError,sp.SubprocessError,ValueError) as e:
        message=f"INCONCLUSIVE: cannot resolve Git commits: {e}"
        if a.mode=="summary" and os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"],"a",encoding="utf-8") as f:
                f.write("## INCONCLUSIVE\nCould not resolve both Git commits.\n")
        print(message)
        return 2
    if a.mode in {"before","after"}:
        Path(a.output).write_text(json.dumps(run_side(a,plan,a.mode)),encoding="utf-8")
    elif a.mode=="local":
        print(report(plan,run_side(a,plan,"before"),run_side(a,plan,"after")))
    else:
        rendered=report(plan,load(a.before_file),load(a.after_file))
        if dest:=os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(dest,"a",encoding="utf-8") as f:
                f.write("## Pytest regression replay\n\n```text\n"+rendered+"\n```\n")
        else:
            print(rendered)
    return 0

if __name__=="__main__":
    sys.exit(main())
