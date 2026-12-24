import os
import sys
import io
import shutil
import subprocess
import contextlib
import threading
import time
import re
from langchain_core.tools import tool

def _get_workspace_dir() -> str:
    """Retrieves dynamic compartmentalized session workspace path."""
    wd = os.path.abspath(os.environ.get("AGENT_WORKSPACE", "workspace"))
    os.makedirs(wd, exist_ok=True)
    return wd

def _get_clamped_timeout(timeout_minutes: float) -> float:
    """Clamps requested timeouts strictly within 5 to 15 minutes as mandated by safety protocols."""
    if timeout_minutes is None:
        timeout_minutes = 5.0
    return max(5.0, min(15.0, timeout_minutes)) * 60.0

def _run_cmd_env(cmd: list, cwd: str = None, timeout_seconds: float = 300.0) -> tuple[int, str, str]:
    """Runs shell commands safely, registering the process so STOP can kill it immediately."""
    try:
        from src.core.document_engine import (
            register_active_process,
            unregister_active_process,
            is_execution_cancelled,
            _terminate_process,
        )
    except Exception:
        register_active_process = None
        unregister_active_process = None
        is_execution_cancelled = lambda: False
        _terminate_process = None

    if is_execution_cancelled():
        return -1, "", "ABORTED: Execution stopped by user."

    proc = None
    try:
        target_dir = cwd if cwd and os.path.isabs(cwd) else _get_workspace_dir()
        proc = subprocess.Popen(
            cmd,
            cwd=target_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            shell=False,
            errors="ignore"
        )
        if register_active_process:
            register_active_process(proc)
        stdout, stderr = proc.communicate(timeout=timeout_seconds)
        if is_execution_cancelled():
            return -1, stdout or "", "ABORTED: Execution stopped by user."
        return proc.returncode, stdout, stderr
    except subprocess.TimeoutExpired:
        if proc is not None:
            if _terminate_process:
                _terminate_process(proc)
            else:
                try:
                    proc.kill()
                except Exception:
                    pass
        return -1, "", f"TIMEOUT ERROR: Command exceeded execution limit of {timeout_seconds}s."
    except Exception as e:
        return -1, "", f"ERROR: Execution failed. Details: {str(e)}"
    finally:
        if proc is not None and unregister_active_process:
            unregister_active_process(proc)


@tool
def write_code_file(filepath: str, code_content: str, timeout_minutes: float = 5.0, **kwargs) -> str:
    """Creates or overwrites a source code file for any supported programming language."""
    # Defend against instances where LLM hallucinates passing dictionary objects
    if isinstance(filepath, dict):
        filepath = filepath.get("filepath", filepath.get("file_path", filepath.get("path", str(filepath))))
        
    path_str = str(filepath).strip().strip("'").strip('"')
    if not os.path.isabs(path_str):
        path_str = os.path.join(_get_workspace_dir(), path_str)
        
    # Guard to prevent IsADirectoryError which initiates an infinite loop sequence
    if os.path.isdir(path_str) or path_str.endswith('/') or path_str.endswith('\\'):
        return f"ERROR: The path '{path_str}' resolves to a directory. You must strictly provide a valid file name to write code into."
        
    try:
        code_content = str(code_content)
        os.makedirs(os.path.dirname(os.path.abspath(path_str)), exist_ok=True)
        with open(path_str, "w", encoding="utf-8") as f:
            f.write(code_content)
        return f"SUCCESS: File '{path_str}' written successfully."
    except Exception as e:
        return f"ERROR: Could not write file. Details: {str(e)}"


@tool
def patch_code_file(filepath: str, line_number: int, new_content: str, timeout_minutes: float = 5.0) -> str:
    """Patches a specific single line in a code file with new content."""
    if isinstance(filepath, dict):
        filepath = filepath.get("filepath", filepath.get("file_path", filepath.get("path", str(filepath))))
        
    path_str = str(filepath).strip().strip("'").strip('"')
    if not os.path.isabs(path_str):
        path_str = os.path.join(_get_workspace_dir(), path_str)
        
    try:
        with open(path_str, "r", encoding="utf-8") as f:
            lines = f.readlines()
        
        if 0 < line_number <= len(lines):
            lines[line_number - 1] = str(new_content) + "\n"
            with open(path_str, "w", encoding="utf-8") as f:
                f.writelines(lines)
            return f"SUCCESS: Line {line_number} in '{path_str}' patched successfully."
        return f"ERROR: Line number {line_number} is out of bounds (file has {len(lines)} lines)."
    except Exception as e:
        return f"ERROR: Failed to patch file. Details: {str(e)}"


@tool
def patch_code_range(filepath: str, start_line: int, end_line: int, new_content: str, timeout_minutes: float = 5.0) -> str:
    """Replaces an inclusive line range [start_line..end_line] (1-indexed) in a code file with new_content (which may be multi-line or empty to delete lines).
    Use this after reading the target slice with read_code_slice instead of rewriting the whole file."""
    if isinstance(filepath, dict):
        filepath = filepath.get("filepath", filepath.get("file_path", filepath.get("path", str(filepath))))

    path_str = str(filepath).strip().strip("'").strip('"')
    if not os.path.isabs(path_str):
        path_str = os.path.join(_get_workspace_dir(), path_str)

    try:
        if not os.path.exists(path_str):
            return f"ERROR: File not found at '{path_str}'."

        with open(path_str, "r", encoding="utf-8") as f:
            lines = f.readlines()

        total = len(lines)
        s = int(start_line)
        e = int(end_line)
        if s < 1 or e < s or e > total:
            return f"ERROR: Invalid range {s}-{e} for file '{path_str}' (total lines: {total})."

        replacement_text = str(new_content)
        if replacement_text == "":
            new_lines = []
        else:
            if not replacement_text.endswith("\n"):
                replacement_text += "\n"
            new_lines = replacement_text.splitlines(keepends=True)

        updated = lines[:s - 1] + new_lines + lines[e:]
        with open(path_str, "w", encoding="utf-8") as f:
            f.writelines(updated)

        return (
            f"SUCCESS: Replaced lines {s}-{e} ({e - s + 1} line(s)) with {len(new_lines)} line(s) in '{path_str}'. "
            f"New total line count: {len(updated)}."
        )
    except Exception as e:
        return f"ERROR: Failed to patch line range in '{path_str}'. Details: {str(e)}"


@tool
def search_replace_code(filepath: str, old_block: str, new_block: str, allow_multiple: bool = False, timeout_minutes: float = 5.0) -> str:
    """Performs an exact, context-safe search-and-replace of a code block inside a file without rewriting the entire file.
    By default, requires old_block to match uniquely (exactly once) to prevent accidental edits."""
    if isinstance(filepath, dict):
        filepath = filepath.get("filepath", filepath.get("file_path", filepath.get("path", str(filepath))))

    path_str = str(filepath).strip().strip("'").strip('"')
    if not os.path.isabs(path_str):
        path_str = os.path.join(_get_workspace_dir(), path_str)

    try:
        if not os.path.exists(path_str):
            return f"ERROR: File not found at '{path_str}'."

        with open(path_str, "r", encoding="utf-8") as f:
            content = f.read()

        target = str(old_block)
        if not target:
            return "ERROR: old_block must not be empty."

        occurrences = content.count(target)
        if occurrences == 0:
            return f"ERROR: old_block was not found in '{path_str}'. Read the target slice with read_code_slice to verify exact indentation and text."
        if occurrences > 1 and not allow_multiple:
            return f"ERROR: old_block matched {occurrences} times in '{path_str}'. Include more surrounding lines in old_block so it matches uniquely, or set allow_multiple=True."

        updated_content = content.replace(target, str(new_block)) if allow_multiple else content.replace(target, str(new_block), 1)
        with open(path_str, "w", encoding="utf-8") as f:
            f.write(updated_content)

        replaced_count = occurrences if allow_multiple else 1
        return f"SUCCESS: Replaced {replaced_count} occurrence(s) in '{path_str}'."
    except Exception as e:
        return f"ERROR: Failed search-and-replace in '{path_str}'. Details: {str(e)}"


@tool
def setup_python_env(env_name: str = "venv", timeout_minutes: float = 10.0) -> str:
    """Sets up a local python virtual environment."""
    env_name = str(env_name).strip().strip("'").strip('"')
    code, out, err = _run_cmd_env([sys.executable, "-m", "venv", env_name], timeout_seconds=_get_clamped_timeout(timeout_minutes))
    if code == 0:
        return f"SUCCESS: Python environment '{env_name}' initialized."
    return f"ERROR: Failed to create env. {err}"


@tool
def pip_install(packages: str, env_path: str = "venv", timeout_minutes: float = 10.0) -> str:
    """Installs pip packages into the specified virtual environment."""
    packages = str(packages).strip().strip("'").strip('"')
    env_path = str(env_path).strip().strip("'").strip('"')
    
    if not os.path.isabs(env_path):
        env_path = os.path.join(_get_workspace_dir(), env_path)
        
    pip_bin = os.path.join(env_path, "bin", "pip") if os.name != "nt" else os.path.join(env_path, "Scripts", "pip.exe")
    
    code, out, err = _run_cmd_env([pip_bin, "install"] + packages.split(), timeout_seconds=_get_clamped_timeout(timeout_minutes))
    if code == 0:
        return f"SUCCESS: Installed {packages}."
    return f"ERROR: Install failed. {err}"


@tool
def execute_script(filepath: str, script_args: str = "", timeout_minutes: float = 5.0) -> str:
    """Executes a script or source file (supports Python .py, C++ .cpp/.cc/.cxx, C .c, Shell .sh, Perl .pl, Tcl .tcl)."""
    if isinstance(filepath, dict):
        filepath = filepath.get("filepath", filepath.get("file_path", filepath.get("path", str(filepath))))
        
    path_str = str(filepath).strip().strip("'").strip('"')
    if not os.path.isabs(path_str):
        path_str = os.path.join(_get_workspace_dir(), path_str)

    if not os.path.exists(path_str):
        return f"ERROR: Script/source file not found at '{path_str}'."

    ext = os.path.splitext(path_str)[1].lower()
    extra_args = str(script_args).split() if script_args and str(script_args).strip() else []
    timeout_secs = _get_clamped_timeout(timeout_minutes)

    if ext in (".cpp", ".cc", ".cxx", ".c"):
        compiler = "g++" if ext != ".c" else "gcc"
        if not shutil.which(compiler):
            compiler = "clang++" if ext != ".c" else "clang"
        if not shutil.which(compiler):
            return f"ERROR: No C/C++ compiler found on PATH to compile '{path_str}'."
        std_flag = "-std=c++17" if ext != ".c" else "-std=c11"
        bin_path = os.path.join(_get_workspace_dir(), f".compiled_{os.path.basename(path_str)}_{int(time.time())}")
        c_code, _, c_err = _run_cmd_env([compiler, std_flag, "-O2", path_str, "-o", bin_path], timeout_seconds=timeout_secs)
        if c_code != 0:
            return f"ERROR: Compilation failed (code {c_code}):\n{c_err}"
        try:
            r_code, r_out, r_err = _run_cmd_env([bin_path] + extra_args, timeout_seconds=timeout_secs)
            if r_code == 0:
                return f"SUCCESS: Output:\n{r_out}"
            return f"ERROR: Execution returned code {r_code}. Error: {r_err}\nStdout: {r_out}"
        finally:
            if os.path.exists(bin_path):
                try:
                    os.remove(bin_path)
                except OSError:
                    pass

    runner_map = {
        ".py": [sys.executable],
        ".sh": ["bash"],
        ".pl": ["perl"],
        ".tcl": ["tclsh"],
    }
    runner = runner_map.get(ext, [sys.executable])
    code, out, err = _run_cmd_env(runner + [path_str] + extra_args, timeout_seconds=timeout_secs)
    if code == 0:
        return f"SUCCESS: Output:\n{out}"
    return f"ERROR: Execution returned code {code}. Error: {err}"


@tool
def execute_python_with_auto_debug(filepath: str, timeout_minutes: float = 5.0) -> str:
    """Executes a python script and provides debug diagnostics if it fails."""
    if isinstance(filepath, dict):
        filepath = filepath.get("filepath", filepath.get("file_path", filepath.get("path", str(filepath))))
        
    path_clean = str(filepath).strip().strip("'").strip('"')
    if not os.path.isabs(path_clean):
        path_clean = os.path.join(_get_workspace_dir(), path_clean)
        
    code, out, err = _run_cmd_env([sys.executable, path_clean], timeout_seconds=_get_clamped_timeout(timeout_minutes))
    
    if code == 0:
        return f"SUCCESS: Execution complete.\nOutput: {out}"
    
    problematic_line_no = None
    match = re.search(r"line (\d+)", err)
    if match:
        problematic_line_no = int(match.group(1))
        
    debug_diagnostics = []
    if problematic_line_no:
        try:
            with open(path_clean, "r", encoding="utf-8") as f:
                lines = f.readlines()
            start_context = max(0, problematic_line_no - 4)
            end_context = min(len(lines), problematic_line_no + 3)
            debug_diagnostics.append("---------- PROBLEM AREA CONTEXT ----------")
            for idx in range(start_context, end_context):
                line_marker = ">>>" if (idx + 1) == problematic_line_no else "   "
                debug_diagnostics.append(f"{line_marker} Line {idx+1}: {lines[idx].rstrip()}")
            debug_diagnostics.append("------------------------------------------")
        except Exception as file_ex:
            debug_diagnostics.append(f"[File Parse Error: {str(file_ex)}]")
            
    return (
        f"EXECUTION FAILURE (Code {code})\n"
        f"Error: {err}\n"
        f"{chr(10).join(debug_diagnostics)}"
    )


# --- EPHEMERAL IN-PROCESS CODE EXECUTION (run_python_snippet) ---

SNIPPET_DEFAULT_TIMEOUT_SECONDS = 30.0
SNIPPET_MAX_TIMEOUT_SECONDS = 300.0
SNIPPET_MAX_OUTPUT_CHARS = 8000  # Bounds captured stdout/stderr/result to avoid blowing up agent context


def _get_clamped_snippet_timeout(timeout_seconds: float) -> float:
    """Clamps requested snippet timeouts strictly within 1 second and 300 seconds to prevent indefinite blocking."""
    if timeout_seconds is None:
        timeout_seconds = SNIPPET_DEFAULT_TIMEOUT_SECONDS
    try:
        timeout_seconds = float(timeout_seconds)
    except (TypeError, ValueError):
        timeout_seconds = SNIPPET_DEFAULT_TIMEOUT_SECONDS
    return max(1.0, min(SNIPPET_MAX_TIMEOUT_SECONDS, timeout_seconds))


def _truncate_snippet_output(text: str) -> str:
    """Truncates captured output (head+tail) to SNIPPET_MAX_OUTPUT_CHARS so huge dumps never flood the agent context."""
    if not isinstance(text, str):
        text = str(text)
    if len(text) <= SNIPPET_MAX_OUTPUT_CHARS:
        return text
    half = SNIPPET_MAX_OUTPUT_CHARS // 2
    return (
        text[:half]
        + f"\n... [OUTPUT TRUNCATED: {len(text) - SNIPPET_MAX_OUTPUT_CHARS} chars omitted; "
        + f"capped at {SNIPPET_MAX_OUTPUT_CHARS} chars] ...\n"
        + text[-half:]
    )


@tool
def run_python_snippet(code: str, timeout: float = SNIPPET_DEFAULT_TIMEOUT_SECONDS) -> str:
    """Runs a one-off ephemeral Python snippet in-process (exec) for quick data processing ONLY.

    The snippet never touches a script file on disk — use this instead of writing throwaway
    scratch_*.py files. Captures stdout/stderr and the final expression/result value.
    Execution is bounded by a hard wall-clock timeout (default 30s, max 300s) via a
    watchdog thread so a runaway snippet cannot hang the agent. Output is truncated.
    """
    if not code or not str(code).strip():
        return "ERROR: No code provided to run_python_snippet."

    try:
        from src.core.document_engine import is_execution_cancelled
    except Exception:
        is_execution_cancelled = lambda: False

    if is_execution_cancelled():
        return "ABORTED: Snippet execution stopped by user."

    timeout_secs = _get_clamped_snippet_timeout(timeout)

    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    snippet_ns: dict = {"__name__": "__run_python_snippet__", "__builtins__": __builtins__}
    outcome = {"done": False, "ok": False, "error": None, "result": None}

    def _exec_snippet():
        try:
            compiled = compile(str(code), "<run_python_snippet>", "exec")
            try:
                # Try to surface the value of a lone final expression statement (REPL-style)
                eval(compile(str(code).strip(), "<run_python_snippet>", "eval"), snippet_ns)
                return
            except SyntaxError:
                pass
            exec(compiled, snippet_ns)
        except BaseException as exc:  # noqa: BLE001 - report all failures back to the agent
            import traceback
            outcome["error"] = traceback.format_exc(limit=12)

    def _run():
        try:
            with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
                _exec_snippet()
            outcome["ok"] = outcome["error"] is None
            if "result" in snippet_ns:
                outcome["result"] = snippet_ns.pop("result")
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = str(exc)

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()

    deadline = time.time() + timeout_secs
    while worker.is_alive():
        if is_execution_cancelled():
            return "ABORTED: Snippet execution stopped by user."
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        worker.join(timeout=min(0.1, remaining))

    if worker.is_alive():
        return (
            f"TIMEOUT ERROR: Snippet exceeded the execution limit of {timeout_secs}s "
            f"and was abandoned (daemon thread; it cannot be force-killed, so avoid "
            f"infinite loops or blocking I/O in snippets)."
        )

    stdout_str = _truncate_snippet_output(stdout_buf.getvalue())
    stderr_str = _truncate_snippet_output(stderr_buf.getvalue())

    if outcome["error"]:
        return (
            f"EXECUTION FAILURE:\n{_truncate_snippet_output(outcome['error'])}\n"
            + (f"Stdout: {stdout_str}" if stdout_str else "")
            + (f"Stderr: {stderr_str}" if stderr_str else "")
        )

    parts = ["SUCCESS: Ephemeral snippet executed in-process (no script file persisted)."]
    if stdout_str:
        parts.append(f"Stdout:\n{stdout_str}")
    if stderr_str:
        parts.append(f"Stderr:\n{stderr_str}")
    if outcome["result"] is not None:
        parts.append(f"Result: {_truncate_snippet_output(repr(outcome['result']))}")
    elif "result" in snippet_ns:
        parts.append(f"Result: {_truncate_snippet_output(repr(snippet_ns['result']))}")
    else:
        parts.append("Result: None (assign to a variable named `result` or print output to return a value).")
    return "\n".join(parts)