import os
import shutil
import fnmatch
import re
import time
import json
import hashlib
import math
import subprocess
import threading
import datetime
from collections import deque, Counter
from langchain_core.tools import tool

# --- WORKSPACE PATH CONFIGURATION ---
# Isolated session workspace resolution directory
WORKSPACE_DIR = os.path.abspath(os.environ.get("AGENT_WORKSPACE", "workspace"))
APP_START_DIR = os.path.abspath(os.environ.get("APP_START_DIR", os.getcwd()))
os.makedirs(WORKSPACE_DIR, exist_ok=True)

_MANIFEST_LOCK = threading.Lock()

CODE_FILE_EXTS = {
    ".py", ".pyw", ".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx", ".h", ".c",
    ".java", ".js", ".jsx", ".ts", ".tsx", ".rs", ".go", ".sh", ".bash",
    ".v", ".vh", ".sv", ".vhdl", ".vhd", ".tcl", ".pl",
}

DEFAULT_LINES_PER_AGENT = 250

MANIFEST_FINGERPRINT_KEY = "repo_fingerprint"  # Manifest JSON field storing the commit/fingerprint change key


def _get_repo_fingerprint(search_roots) -> str:
    """Computes a change key for a set of search roots (used for commit-keyed manifest caching).

    Uses the git HEAD commit hash (plus a dirty flag) when the root is inside a git
    repository; otherwise falls back to a stable filesystem fingerprint derived from a
    hash of the root's direct children (name + mtime_ns). The result is a short string
    suitable for storing inside a manifest JSON.
    """
    parts = []
    for root in (search_roots or []):
        try:
            abs_root = os.path.abspath(root)
        except Exception:
            abs_root = str(root)
        git_root = _find_git_root(abs_root)
        if git_root:
            head_sha = ""
            dirty = False
            try:
                res = subprocess.run(
                    ["git", "-C", git_root, "rev-parse", "HEAD"],
                    capture_output=True, text=True, timeout=10, errors="ignore",
                )
                if res.returncode == 0:
                    head_sha = res.stdout.strip()
            except Exception:
                pass
            try:
                res = subprocess.run(
                    ["git", "-C", git_root, "status", "--porcelain"],
                    capture_output=True, text=True, timeout=10, errors="ignore",
                )
                dirty = bool(res.stdout.strip()) if res.returncode == 0 else False
            except Exception:
                pass
            parts.append(f"git:{git_root}:{head_sha}:{'dirty' if dirty else 'clean'}")
        else:
            digest = "unknown"
            try:
                child_sig = []
                for name in sorted(os.listdir(abs_root)):
                    full = os.path.join(abs_root, name)
                    try:
                        child_sig.append(f"{name}:{os.stat(full).st_mtime_ns}")
                    except (PermissionError, OSError):
                        child_sig.append(f"{name}:?")
                digest = hashlib.sha256("|".join(child_sig).encode("utf-8", errors="ignore")).hexdigest()[:16]
            except Exception:
                pass
            parts.append(f"fs:{abs_root}:{digest}")
    return "|".join(parts) if parts else "none"


def _compute_file_manifest_metadata(file_path: str) -> dict:
    """Computes size, line count, file category, and length-based recommended_agents count."""
    ext = os.path.splitext(file_path)[1].lower()
    is_code = ext in CODE_FILE_EXTS
    size_bytes = 0
    line_count = 0
    try:
        size_bytes = os.path.getsize(file_path)
        with open(file_path, "rb") as f:
            raw = f.read()
        if b"\x00" not in raw:
            line_count = len(raw.splitlines())
    except Exception:
        pass

    if is_code and line_count > DEFAULT_LINES_PER_AGENT:
        recommended_agents = max(1, math.ceil(line_count / DEFAULT_LINES_PER_AGENT))
    else:
        recommended_agents = 1

    return {
        "size_bytes": size_bytes,
        "line_count": line_count,
        "is_code": is_code,
        "recommended_agents": recommended_agents,
    }

DEFAULT_IGNORE_DIRS = {
    "__pycache__",
    ".git",
    ".rag_index",
    ".venv",
    "venv",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
}

DEFAULT_IGNORE_EXTS = {
    ".pyc",
    ".pyo",
    ".pyd",
    ".so",
    ".dylib",
    ".dll",
    ".exe",
    ".bin",
    ".db",
    ".sqlite",
    ".sqlite3",
}

GREP_MAX_MATCHES = 50
GREP_MAX_CHARS = 8000


def _is_binary_file(file_path: str, sample_size: int = 1024) -> bool:
    """Checks the first `sample_size` bytes for null bytes to skip binary files."""
    try:
        with open(file_path, "rb") as f:
            chunk = f.read(sample_size)
        return b"\x00" in chunk
    except Exception:
        return True


def _format_bounded_grep_matches(matching_lines: list[str], total_matches_seen: int, truncated_by_cap: bool) -> str:
    """Formats grep matches while enforcing match count and character limits."""
    if not matching_lines:
        return "[No matches]"

    bounded = []
    char_count = 0
    hit_char_limit = False

    for line in matching_lines[:GREP_MAX_MATCHES]:
        addition = ("\n" if bounded else "") + line
        if char_count + len(addition) > GREP_MAX_CHARS:
            hit_char_limit = True
            break
        bounded.append(line)
        char_count += len(addition)

    output = "\n".join(bounded)
    if truncated_by_cap or hit_char_limit or total_matches_seen > len(bounded):
        output += (
            f"\n... [truncated; showing {len(bounded)} of {total_matches_seen} match(es), "
            f"capped at {GREP_MAX_MATCHES} matches / {GREP_MAX_CHARS} chars; refine pattern or path]"
        )
    return output


def resolve_workspace_path(path_str: str) -> str:
    """Resolves relative file path targets to default under the dynamic session workspace folder (Used for sandbox Writes)."""
    if not path_str:
        return WORKSPACE_DIR
    cleaned = path_str.strip().strip("'").strip('"')
    if not cleaned:
        return WORKSPACE_DIR
    if os.path.isabs(cleaned):
        return cleaned
    full_path = os.path.abspath(cleaned)
    if full_path.startswith(WORKSPACE_DIR):
        return full_path
    return os.path.abspath(os.path.join(WORKSPACE_DIR, cleaned))


def resolve_search_path(path_str: str) -> str:
    """
    Resolves paths for read/search operations, checking both the isolated workspace
    and the application's startup directory as part of the expanded search space.
    """
    if not path_str:
        return WORKSPACE_DIR
    cleaned = str(path_str).strip().strip("'").strip('"')
    if not cleaned:
        return WORKSPACE_DIR
    if os.path.isabs(cleaned):
        return cleaned

    workspace_path = os.path.abspath(os.path.join(WORKSPACE_DIR, cleaned))
    if os.path.exists(workspace_path):
        return workspace_path

    start_dir_path = os.path.abspath(os.path.join(APP_START_DIR, cleaned))
    if os.path.exists(start_dir_path):
        return start_dir_path

    return workspace_path


def _get_clamped_timeout(timeout_minutes: float) -> float:
    return max(5.0, min(15.0, timeout_minutes)) * 60.0


def _find_git_root(start_path: str) -> str | None:
    """Checks if start_path is inside a git repository and returns the repo toplevel directory, else None."""
    target = start_path if os.path.isdir(start_path) else os.path.dirname(os.path.abspath(start_path))
    if not os.path.exists(target):
        return None
    try:
        res = subprocess.run(
            ["git", "-C", target, "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=10,
            errors="ignore",
        )
        if res.returncode == 0 and res.stdout.strip():
            return os.path.abspath(res.stdout.strip())
    except Exception:
        pass
    curr = os.path.abspath(target)
    while True:
        if os.path.exists(os.path.join(curr, ".git")):
            return curr
        parent = os.path.dirname(curr)
        if parent == curr:
            break
        curr = parent
    return None


def _matches_file_pattern(full_fp: str, rel_fp: str, pattern: str) -> bool:
    """Matches a file path against simple basename globs (e.g. '*.py') or recursive globs (e.g. '**/*.py', '**/*')."""
    pat = (pattern or "*").strip().replace("\\", "/")
    if pat in ("*", "**", "**/*"):
        return True
    base_name = os.path.basename(full_fp)
    norm_rel = rel_fp.replace("\\", "/")
    if fnmatch.fnmatch(base_name, pat) or fnmatch.fnmatch(norm_rel, pat):
        return True
    if pat.startswith("**/"):
        sub_pat = pat[3:]
        if fnmatch.fnmatch(base_name, sub_pat) or fnmatch.fnmatch(norm_rel, sub_pat):
            return True
    return False


def _list_git_unignored_files(root_dir: str, pattern: str) -> list[str] | None:
    """Uses `git ls-files` to enumerate tracked + untracked non-ignored files under root_dir matching pattern."""
    try:
        res = subprocess.run(
            ["git", "-C", root_dir, "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
            capture_output=True,
            timeout=30,
        )
        if res.returncode != 0:
            return None
        entries = res.stdout.decode("utf-8", errors="ignore").split("\x00")
        matched = []
        for rel in entries:
            if not rel:
                continue
            full_fp = os.path.abspath(os.path.join(root_dir, rel))
            if os.path.isfile(full_fp) and _matches_file_pattern(full_fp, rel, pattern):
                matched.append(full_fp)
        return sorted(set(matched))
    except Exception:
        return None


def _load_gitignore_patterns(git_root: str) -> list[str]:
    """Fallback parser for root .gitignore patterns when git CLI is unavailable."""
    gi_path = os.path.join(git_root, ".gitignore")
    patterns = [".git", ".git/*"]
    if not os.path.isfile(gi_path):
        return patterns
    try:
        with open(gi_path, "r", encoding="utf-8", errors="ignore") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or line.startswith("!"):
                    continue
                patterns.append(line.rstrip("/"))
    except Exception:
        pass
    return patterns


def _is_ignored_by_patterns(full_path: str, git_root: str, patterns: list[str]) -> bool:
    rel_path = os.path.relpath(full_path, git_root).replace("\\", "/")
    base_name = os.path.basename(full_path)
    parts = rel_path.split("/")
    for pat in patterns:
        clean_pat = pat.lstrip("/")
        if not clean_pat:
            continue
        if fnmatch.fnmatch(base_name, clean_pat) or fnmatch.fnmatch(rel_path, clean_pat):
            return True
        if any(fnmatch.fnmatch(part, clean_pat) for part in parts):
            return True
    return False


@tool
def get_pwd(timeout_minutes: float = 5.0) -> str:
    """Returns the absolute path of the session workspace directory."""
    try:
        return f"SUCCESS: Current Working Directory Context is '{WORKSPACE_DIR}'"
    except Exception as e:
        return f"ERROR: Failed to retrieve current working directory. Details: {str(e)}"


@tool
def get_system_datetime(timeout_minutes: float = 5.0) -> str:
    """Returns the current local date, time, and timezone of the host system."""
    try:
        now = datetime.datetime.now()
        local_timezone = now.astimezone().tzname() or "UTC"
        formatted_dt = now.strftime("%Y-%m-%d %H:%M:%S")
        return f"SUCCESS: Current system date and time is '{formatted_dt} {local_timezone}'."
    except Exception as e:
        return f"ERROR: Failed to retrieve system date and time. Details: {str(e)}"


@tool
def list_directory(path: str = ".", timeout_minutes: float = 5.0) -> str:
    """Lists directory contents inside the search space, displaying folders and file sizes."""
    try:
        resolved_target = resolve_search_path(path)

        if not os.path.exists(resolved_target):
            return f"ERROR: Path '{resolved_target}' does not exist on this machine."
        if not os.path.isdir(resolved_target):
            return f"ERROR: Path '{resolved_target}' is a file, not a directory."

        items = os.listdir(resolved_target)
        if not items:
            return f"SUCCESS: Directory '{resolved_target}' is empty."

        formatted_items = []
        ignored_items = []

        for item in sorted(items):
            full_path = os.path.join(resolved_target, item)
            try:
                if os.path.isdir(full_path):
                    formatted_items.append(f"[DIR]  {item}/")
                else:
                    size = os.path.getsize(full_path)
                    formatted_items.append(f"[FILE] {item} ({size} bytes)")
            except (PermissionError, OSError) as pe:
                ignored_items.append(f"{item} (Reason: {str(pe)})")

        res = f"SUCCESS: Directory listing of '{resolved_target}':\n" + "\n".join(formatted_items)
        if ignored_items:
            res += "\n\nIGNORED PATHS DUE TO PERMISSION ERRORS:\n" + "\n".join(ignored_items)
        return res
    except Exception as e:
        return f"ERROR: Failed to list directory contents. Details: {str(e)}"


@tool
def make_directory(dir_path: str, timeout_minutes: float = 5.0) -> str:
    """Creates a new directory structure inside workspace (similar to 'mkdir -p')."""
    try:
        resolved_target = resolve_workspace_path(dir_path)
        os.makedirs(resolved_target, exist_ok=True)
        return f"SUCCESS: Directory structure '{resolved_target}' created successfully (including intermediate paths)."
    except Exception as e:
        return f"ERROR: Failed to create directory structure. Details: {str(e)}"


@tool
def change_directory(path: str, timeout_minutes: float = 5.0) -> str:
    """Changes the active workspace directory context target."""
    try:
        resolved_target = resolve_workspace_path(path)
        if not os.path.exists(resolved_target):
            return f"ERROR: Path '{resolved_target}' does not exist."
        os.chdir(resolved_target)
        return f"SUCCESS: Changed workspace working directory context to '{os.getcwd()}'."
    except Exception as e:
        return f"ERROR: Failed to change directory context. Details: {str(e)}"


@tool
def copy_file_or_dir(src: str, dest: str, timeout_minutes: float = 5.0) -> str:
    """Copies a file or recursively copies a directory from the search space to a new target path inside the workspace."""
    try:
        # Allowing source file to be retrieved from the expanded search space
        src_clean = resolve_search_path(src)
        # Enforcing writes to target ONLY the isolated workspace sandbox
        dest_clean = resolve_workspace_path(dest)

        if not os.path.exists(src_clean):
            return f"ERROR: Source path '{src_clean}' does not exist."

        timeout_secs = _get_clamped_timeout(timeout_minutes)
        start_time = time.time()

        if os.path.isfile(src_clean):
            os.makedirs(os.path.dirname(dest_clean), exist_ok=True)
            shutil.copy2(src_clean, dest_clean)
            return f"SUCCESS: Copied file from '{src_clean}' to '{dest_clean}'."

        ignored_paths = []
        copied_files_count = 0
        timed_out = False
        remaining_work = []

        stack = [(src_clean, dest_clean)]

        while stack:
            if time.time() - start_time > timeout_secs:
                timed_out = True
                remaining_work = [item[0] for item in stack]
                break

            curr_src, curr_dest = stack.pop()

            try:
                os.makedirs(curr_dest, exist_ok=True)
                items = os.listdir(curr_src)
            except (PermissionError, OSError) as pe:
                ignored_paths.append(f"{curr_src} (Reason: {str(pe)})")
                continue

            for item in items:
                s_item = os.path.join(curr_src, item)
                d_item = os.path.join(curr_dest, item)

                try:
                    if os.path.isdir(s_item):
                        stack.append((s_item, d_item))
                    else:
                        shutil.copy2(s_item, d_item)
                        copied_files_count += 1
                except (PermissionError, OSError) as pe:
                    ignored_paths.append(f"{s_item} (Reason: {str(pe)})")

        if timed_out:
            ignored_str = "\n".join(ignored_paths) if ignored_paths else "[None]"
            remaining_str = "\n".join(remaining_work) if remaining_work else "[None]"
            return (
                f"TIMEOUT WARNING (PARTIAL SUCCESS): Recursive copy operations exceeded execution limit.\n"
                f"Successfully copied {copied_files_count} files.\n\n"
                f"ADAPTIVE STRATEGY ACTION REQUIRED:\n"
                f"We recommend resolving remaining folder actions sequentially:\n{remaining_str}\n\n"
                f"IGNORED PATHS DUE TO PERMISSIONS:\n{ignored_str}"
            )

        res = f"SUCCESS: Recursively copied directory structure from '{src_clean}' to '{dest_clean}'. Total copied: {copied_files_count} files."
        if ignored_paths:
            res += "\n\nIGNORED PATHS DUE TO PERMISSION ERRORS:\n" + "\n".join(ignored_paths)
        return res
    except Exception as e:
        return f"ERROR: Directory copy operation aborted. Details: {str(e)}"


@tool
def find_files(pattern: str, search_path: str = ".", timeout_minutes: float = 5.0) -> str:
    """Finds files matching a wildcard pattern within the search space (workspace and app start directory trees)."""
    try:
        cleaned_pat = pattern.strip()
        search_path_clean = search_path.strip().strip("'").strip('"')

        # If searching the root directory, search both spaces
        if search_path_clean in [".", "", "./"]:
            search_roots = [WORKSPACE_DIR, APP_START_DIR]
        else:
            search_roots = [resolve_search_path(search_path_clean)]

        timeout_secs = _get_clamped_timeout(timeout_minutes)
        start_time = time.time()

        matches = []
        ignored_paths = []
        unvisited_paths = []
        timed_out = False

        queue = deque(search_roots)
        visited = set()

        while queue:
            if time.time() - start_time > timeout_secs:
                timed_out = True
                unvisited_paths = list(queue)
                break

            curr_dir = queue.popleft()
            abs_curr_dir = os.path.abspath(curr_dir)

            # Prevent infinite looping if workspace is nested inside the app start dir
            if abs_curr_dir in visited:
                continue
            visited.add(abs_curr_dir)

            if not os.path.exists(curr_dir):
                continue

            try:
                items = os.listdir(curr_dir)
            except (PermissionError, OSError) as pe:
                ignored_paths.append(f"{curr_dir} (Reason: {str(pe)})")
                continue

            for item in items:
                full_item_path = os.path.join(curr_dir, item)

                try:
                    if fnmatch.fnmatch(item, cleaned_pat):
                        matches.append(full_item_path)

                    if os.path.isdir(full_item_path):
                        queue.append(full_item_path)
                except (PermissionError, OSError) as pe:
                    ignored_paths.append(f"{full_item_path} (Reason: {str(pe)})")

        if timed_out:
            matches_str = "\n".join(matches) if matches else "[No matches found before timeout]"
            ignored_str = "\n".join(ignored_paths) if ignored_paths else "[None]"

            unvisited_targets = unvisited_paths[:10]
            unvisited_str = "\n".join(unvisited_targets)
            if len(unvisited_paths) > 10:
                unvisited_str += f"\n... and {len(unvisited_paths) - 10} more unvisited folder trees."

            return (
                f"TIMEOUT WARNING (PARTIAL RESULTS): Recursive search exceeded time limits.\n\n"
                f"PARTIAL DISCOVERIES SO FAR:\n{matches_str}\n\n"
                f"ADAPTIVE RESOLUTION PLAN:\n"
                f"The walk was forced to stop. Query remaining segments one-by-one:\n{unvisited_str}\n\n"
                f"IGNORED PATHS DUE TO PERMISSIONS:\n{ignored_str}"
            )

        res_str = f"SUCCESS: Walk completed. Discovered {len(matches)} matches matching '{cleaned_pat}':\n" + "\n".join(matches)
        if ignored_paths:
            res_str += "\n\nIGNORED PATHS DUE TO PERMISSION ERRORS:\n" + "\n".join(ignored_paths)
        return res_str

    except Exception as e:
        return f"ERROR: File finder failed. Details: {str(e)}"


@tool
def discover_files_manifest(
    pattern: str = "*",
    search_path: str = ".",
    manifest_filename: str = "",
    timeout_minutes: float = 5.0,
) -> str:
    """Discovers files matching a wildcard pattern (e.g. '*', '*.py', '**/*.py') in the target directory/repo.
    Automatically detects if the target is a Git repository (ignoring files/directories excluded by .gitignore),
    and writes a structured JSON manifest file to the session workspace.
    NOTE: Target the project/application root (default '.' resolves to the application root, NOT the empty session workspace).
    Returns ONLY the full path of the generated JSON manifest and the total number of discovered files.
    Do NOT read the generated JSON manifest with read_local_file."""
    try:
        cleaned_pat = (pattern or "*").strip()
        search_path_clean = (search_path or ".").strip().strip("'").strip('"')

        if search_path_clean in [".", "", "./"]:
            search_roots = [APP_START_DIR]
        else:
            search_roots = [resolve_search_path(search_path_clean)]

        # --- COMMIT-KEYED MANIFEST CACHE ---
        # Compute the current repo fingerprint (git HEAD + dirty flag, or a stable
        # filesystem fingerprint for non-git roots) and reuse an existing manifest
        # whose stored fingerprint still matches and whose pattern is identical.
        # Manifests without the fingerprint field are treated as stale (backward
        # compatibility: they trigger a single rebuild that stores the key).
        repo_fingerprint = _get_repo_fingerprint(search_roots)
        cached_manifest_path = ""
        ws_root = os.path.abspath(os.environ.get("AGENT_WORKSPACE", WORKSPACE_DIR))
        if manifest_filename and manifest_filename.strip():
            clean_mf = os.path.basename(manifest_filename.strip())
            cached_manifest_path = os.path.join(ws_root, clean_mf if clean_mf.lower().endswith(".json") else clean_mf + ".json")
            if os.path.exists(cached_manifest_path):
                try:
                    with open(cached_manifest_path, "r", encoding="utf-8") as cf:
                        cached_manifest = json.load(cf)
                    if (
                        cached_manifest.get(MANIFEST_FINGERPRINT_KEY) == repo_fingerprint
                        and cached_manifest.get("pattern") == cleaned_pat
                    ):
                        return (
                            f"SUCCESS: File manifest reused (repo fingerprint unchanged).\n"
                            f"manifest_path: {os.path.abspath(cached_manifest_path)}\n"
                            f"total_files: {cached_manifest.get('total_files', 0)}\n"
                            f"code_files: {cached_manifest.get('code_files', 0)}\n"
                            f"non_code_files: {cached_manifest.get('non_code_files', 0)}\n"
                            f"file_type_counts: {cached_manifest.get('file_type_counts', {})}\n"
                            f"repo_fingerprint: {repo_fingerprint}"
                        )
                except Exception:
                    pass

        timeout_secs = _get_clamped_timeout(timeout_minutes)
        start_time = time.time()

        discovered_files = []
        seen_files = set()
        git_repos_detected = []

        for root in search_roots:
            if not os.path.exists(root):
                continue
            if os.path.isfile(root):
                abs_fp = os.path.abspath(root)
                if abs_fp not in seen_files and _matches_file_pattern(abs_fp, os.path.basename(abs_fp), cleaned_pat):
                    seen_files.add(abs_fp)
                    discovered_files.append(abs_fp)
                continue

            abs_root = os.path.abspath(root)
            git_root = _find_git_root(abs_root)
            is_git = git_root is not None
            if is_git:
                git_repos_detected.append(git_root)
                git_files = _list_git_unignored_files(abs_root, cleaned_pat)
                if git_files is not None:
                    for fp in git_files:
                        if fp not in seen_files:
                            seen_files.add(fp)
                            discovered_files.append(fp)
                    continue

            ignore_patterns = _load_gitignore_patterns(git_root) if is_git else []
            queue = deque([abs_root])
            visited_dirs = set()

            while queue:
                if time.time() - start_time > timeout_secs:
                    return f"TIMEOUT ERROR: File discovery exceeded {timeout_secs:.0f}s limit."

                curr_dir = queue.popleft()
                if curr_dir in visited_dirs:
                    continue
                visited_dirs.add(curr_dir)

                try:
                    items = sorted(os.listdir(curr_dir))
                except (PermissionError, OSError):
                    continue

                for item in items:
                    full_item = os.path.abspath(os.path.join(curr_dir, item))
                    if is_git and _is_ignored_by_patterns(full_item, git_root, ignore_patterns):
                        continue
                    try:
                        if os.path.isdir(full_item):
                            queue.append(full_item)
                        elif os.path.isfile(full_item):
                            rel_item = os.path.relpath(full_item, abs_root)
                            if full_item not in seen_files and _matches_file_pattern(full_item, rel_item, cleaned_pat):
                                seen_files.add(full_item)
                                discovered_files.append(full_item)
                    except (PermissionError, OSError):
                        continue

        base_ref = os.path.abspath(search_roots[0]) if search_roots else APP_START_DIR
        entries = []
        file_type_counter = Counter()
        code_files_count = 0
        non_code_files_count = 0

        for idx, fp in enumerate(discovered_files):
            try:
                rel_fp = os.path.relpath(fp, base_ref)
            except ValueError:
                rel_fp = fp
            ext = os.path.splitext(fp)[1].lower()
            file_type_label = ext if ext else "[no_ext]"
            file_type_counter[file_type_label] += 1

            meta = _compute_file_manifest_metadata(fp)
            if meta["is_code"]:
                code_files_count += 1
            else:
                non_code_files_count += 1

            entries.append({
                "index": idx,
                "file_path": fp,
                "relative_path": rel_fp,
                "file_type": file_type_label,
                "size_bytes": meta["size_bytes"],
                "line_count": meta["line_count"],
                "is_code": meta["is_code"],
                "recommended_agents": meta["recommended_agents"],
                "status": "pending",
                "summary": "",
                "result": None,
            })

        file_type_counts = dict(sorted(file_type_counter.items(), key=lambda item: (-item[1], item[0])))

        manifest_data = {
            "created_at": datetime.datetime.now().isoformat(),
            MANIFEST_FINGERPRINT_KEY: repo_fingerprint,
            "pattern": cleaned_pat,
            "search_roots": [os.path.abspath(r) for r in search_roots],
            "is_git_repo": len(git_repos_detected) > 0,
            "git_roots": sorted(set(git_repos_detected)),
            "total_files": len(entries),
            "code_files": code_files_count,
            "non_code_files": non_code_files_count,
            "file_type_counts": file_type_counts,
            "files": entries,
        }

        ws = os.path.abspath(os.environ.get("AGENT_WORKSPACE", WORKSPACE_DIR))
        os.makedirs(ws, exist_ok=True)
        if manifest_filename and manifest_filename.strip():
            clean_mf = os.path.basename(manifest_filename.strip())
            out_path = os.path.join(ws, clean_mf)
            if not out_path.lower().endswith(".json"):
                out_path += ".json"
        else:
            out_path = os.path.join(ws, f"file_manifest_{int(time.time())}.json")

        with _MANIFEST_LOCK:
            os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
            with open(out_path, "w", encoding="utf-8") as jf:
                json.dump(manifest_data, jf, indent=2)

        type_breakdown_str = ", ".join(f"{ftype}: {cnt}" for ftype, cnt in file_type_counts.items()) or "none"

        return (
            f"SUCCESS: File manifest created.\n"
            f"manifest_path: {os.path.abspath(out_path)}\n"
            f"total_files: {len(entries)}\n"
            f"code_files: {code_files_count}\n"
            f"non_code_files: {non_code_files_count}\n"
            f"file_type_counts: {file_type_counts}\n"
            f"file_types_summary: {type_breakdown_str}\n"
            f"is_git_repo: {len(git_repos_detected) > 0}\n"
            f"repo_fingerprint: {repo_fingerprint}"
        )
    except Exception as e:
        return f"ERROR: Failed to create file manifest. Details: {str(e)}"


@tool
def read_file_manifest_entry(manifest_path: str, file_index: int) -> str:
    """Reads ONLY a single file entry at `file_index` from the structured JSON manifest without loading the whole JSON file."""
    try:
        resolved_manifest = resolve_search_path(manifest_path)
        if not os.path.exists(resolved_manifest):
            return f"ERROR: Manifest JSON file not found at '{resolved_manifest}'."

        with _MANIFEST_LOCK:
            with open(resolved_manifest, "r", encoding="utf-8") as jf:
                data = json.load(jf)

        files_list = data.get("files", [])
        total = len(files_list)
        if not isinstance(file_index, int) or file_index < 0 or file_index >= total:
            return f"ERROR: file_index {file_index} out of bounds (total_files={total})."

        entry = files_list[file_index]
        fp = entry.get("file_path", "")
        line_count = entry.get("line_count")
        size_bytes = entry.get("size_bytes")
        is_code = entry.get("is_code")
        rec_agents = entry.get("recommended_agents")
        if line_count is None and fp and os.path.isfile(fp):
            meta = _compute_file_manifest_metadata(fp)
            line_count = meta["line_count"]
            size_bytes = meta["size_bytes"]
            is_code = meta["is_code"]
            rec_agents = meta["recommended_agents"]

        return (
            f"SUCCESS: Manifest entry {file_index} of {total}:\n"
            f"file_path: {fp}\n"
            f"relative_path: {entry.get('relative_path')}\n"
            f"size_bytes: {size_bytes}\n"
            f"line_count: {line_count}\n"
            f"is_code: {is_code}\n"
            f"recommended_agents: {rec_agents}\n"
            f"status: {entry.get('status')}"
        )
    except Exception as e:
        return f"ERROR: Failed to read manifest entry. Details: {str(e)}"


@tool
def update_file_manifest_entry(
    manifest_path: str,
    result: str,
    summary: str,
    file_index: int = -1,
    file_path: str = "",
    status: str = "completed",
) -> str:
    """Updates a single file's entry in the structured JSON manifest once the sub-agent has completely finished
    its plan for that file. Matches by file_index (>= 0) or file_path, writes the full result and brief summary
    into the JSON file, and returns a concise confirmation."""
    try:
        resolved_manifest = resolve_search_path(manifest_path)
        if not os.path.exists(resolved_manifest):
            return f"ERROR: Manifest JSON file not found at '{resolved_manifest}'."

        target_fp = os.path.abspath(resolve_search_path(file_path)) if file_path and file_path.strip() else ""

        with _MANIFEST_LOCK:
            with open(resolved_manifest, "r", encoding="utf-8") as jf:
                data = json.load(jf)

            files_list = data.get("files", [])
            matched_entry = None

            if isinstance(file_index, int) and 0 <= file_index < len(files_list):
                matched_entry = files_list[file_index]
            elif target_fp:
                for item in files_list:
                    if os.path.abspath(item.get("file_path", "")) == target_fp:
                        matched_entry = item
                        break

            if matched_entry is None:
                return f"ERROR: Could not locate file entry (index={file_index}, file_path='{file_path}') in '{resolved_manifest}'."

            matched_entry["status"] = status.strip() or "completed"
            matched_entry["summary"] = str(summary).strip()
            matched_entry["result"] = str(result)
            matched_entry["updated_at"] = datetime.datetime.now().isoformat()

            with open(resolved_manifest, "w", encoding="utf-8") as jf:
                json.dump(data, jf, indent=2)

        return (
            f"SUCCESS: Updated manifest entry #{matched_entry['index']} ({matched_entry['relative_path']}) "
            f"in '{resolved_manifest}' with status='{matched_entry['status']}'."
        )
    except Exception as e:
        return f"ERROR: Failed to update file manifest entry. Details: {str(e)}"


@tool
def grep_file(pattern: str, file_path: str = ".", ignore_case: bool = False, timeout_minutes: float = 5.0) -> str:
    """Scans a single file or traverses a directory tree within the search space, searching line-by-line for matches."""
    try:
        cleaned_pat = pattern.strip()
        file_path_clean = str(file_path).strip().strip("'").strip('"')

        if file_path_clean in [".", "", "./"]:
            search_roots = [WORKSPACE_DIR, APP_START_DIR]
        else:
            search_roots = [resolve_search_path(file_path_clean)]

        timeout_secs = _get_clamped_timeout(timeout_minutes)
        start_time = time.time()

        flags = re.IGNORECASE if ignore_case else 0
        compiled_re = re.compile(cleaned_pat, flags)

        matching_lines = []
        total_matches_seen = 0
        truncated_by_cap = False
        ignored_paths = []
        unvisited_paths = []
        timed_out = False

        if len(search_roots) == 1 and os.path.isfile(search_roots[0]):
            resolved_path = search_roots[0]
            ext = os.path.splitext(resolved_path)[1].lower()
            if ext in DEFAULT_IGNORE_EXTS or _is_binary_file(resolved_path):
                return f"SUCCESS: Matches in '{resolved_path}':\n[No matches (skipped binary/ignored file)]"

            with open(resolved_path, 'r', encoding='utf-8', errors='ignore') as f:
                for line_num, line in enumerate(f, 1):
                    if time.time() - start_time > timeout_secs:
                        timed_out = True
                        break
                    if compiled_re.search(line):
                        total_matches_seen += 1
                        if len(matching_lines) < GREP_MAX_MATCHES:
                            matching_lines.append(f"{os.path.basename(resolved_path)} (Line {line_num}): {line.rstrip()}")
                        else:
                            truncated_by_cap = True

            if timed_out:
                return f"TIMEOUT WARNING (PARTIAL SUCCESS): Scan on file '{resolved_path}' timed out. Matches so far: {total_matches_seen}"

            formatted = _format_bounded_grep_matches(matching_lines, total_matches_seen, truncated_by_cap)
            return f"SUCCESS: Matches in '{resolved_path}':\n{formatted}"

        queue = deque(search_roots)
        visited = set()
        total_files_scanned = 0

        while queue:
            if time.time() - start_time > timeout_secs:
                timed_out = True
                unvisited_paths = list(queue)
                break

            curr_dir = queue.popleft()
            abs_curr_dir = os.path.abspath(curr_dir)

            if abs_curr_dir in visited:
                continue
            visited.add(abs_curr_dir)

            if os.path.basename(abs_curr_dir) in DEFAULT_IGNORE_DIRS:
                continue

            if not os.path.exists(curr_dir):
                continue

            try:
                items = os.listdir(curr_dir)
            except (PermissionError, OSError) as pe:
                ignored_paths.append(f"{curr_dir} (Reason: {str(pe)})")
                continue

            for item in items:
                full_path = os.path.join(curr_dir, item)
                try:
                    if os.path.isdir(full_path):
                        if item in DEFAULT_IGNORE_DIRS:
                            continue
                        queue.append(full_path)
                    elif os.path.isfile(full_path):
                        ext = os.path.splitext(full_path)[1].lower()
                        if ext in DEFAULT_IGNORE_EXTS or _is_binary_file(full_path):
                            continue
                        total_files_scanned += 1
                        with open(full_path, 'r', encoding='utf-8', errors='ignore') as f:
                            for line_num, line in enumerate(f, 1):
                                if time.time() - start_time > timeout_secs:
                                    timed_out = True
                                    break
                                if compiled_re.search(line):
                                    total_matches_seen += 1
                                    if len(matching_lines) < GREP_MAX_MATCHES:
                                        matching_lines.append(f"{full_path} (Line {line_num}): {line.rstrip()}")
                                    else:
                                        truncated_by_cap = True

                        if timed_out:
                            break
                except (PermissionError, OSError) as pe:
                    ignored_paths.append(f"{full_path} (Reason: {str(pe)})")

        if timed_out:
            matches_str = _format_bounded_grep_matches(matching_lines, total_matches_seen, truncated_by_cap)
            if not matching_lines:
                matches_str = "[No matches found before timeout]"

            ignored_str = "\n".join(ignored_paths) if ignored_paths else "[None]"
            unvisited_targets = [p for p in unvisited_paths[:10] if os.path.basename(os.path.abspath(p)) not in DEFAULT_IGNORE_DIRS]
            unvisited_str = "\n".join(unvisited_targets) if unvisited_targets else "[None]"
            if len(unvisited_paths) > 10:
                unvisited_str += f"\n... and {len(unvisited_paths) - 10} more directory branches remaining."

            return (
                f"TIMEOUT WARNING (PARTIAL SUCCESS): Recursive directory grep exceeded time limits.\n"
                f"Scanned {total_files_scanned} files.\n\n"
                f"PARTIAL MATCHES FOUND:\n{matches_str}\n\n"
                f"ADAPTIVE STRATEGY PLAN:\n"
                f"Encountered timeout block. Scan remaining unvisited branches separately:\n{unvisited_str}\n\n"
                f"IGNORED PATHS DUE TO PERMISSIONS:\n{ignored_str}"
            )

        formatted = _format_bounded_grep_matches(matching_lines, total_matches_seen, truncated_by_cap)
        res_str = (
            f"SUCCESS: Scanned {total_files_scanned} files recursively. Matches seen ({total_matches_seen}):\n"
            + formatted
        )
        if ignored_paths:
            res_str += "\n\nIGNORED PATHS DUE TO PERMISSION ERRORS:\n" + "\n".join(ignored_paths)
        return res_str

    except Exception as e:
        return f"ERROR: Grep scan aborted. Details: {str(e)}"
