import os
import json
import hashlib
import subprocess
import base64
import csv
import time
import re
import threading
from docx import Document
from docx.shared import Pt, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from pypdf import PdfReader
from langchain_ollama import ChatOllama
from langchain_core.messages import HumanMessage, AIMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool

# Modular imports for System Tools
from src.tools.system_tools import (
    get_pwd, get_system_datetime, list_directory, make_directory,
    change_directory, copy_file_or_dir, find_files,
    discover_files_manifest, read_file_manifest_entry, update_file_manifest_entry, grep_file
)

# Modular imports for Git and SSH Tools
from src.tools.vcs_network_tools import (
    git_init, git_status, git_clone, git_add, git_commit,
    git_checkout, git_branch, git_log, git_pull, git_push,
    ssh_run_command
)

# Modular imports for Programming Environment & Automated Debugging Tools
from src.tools.code_exec_tools import (
    write_code_file, patch_code_file, patch_code_range, search_replace_code,
    setup_python_env, pip_install, execute_script, execute_python_with_auto_debug,
    run_python_snippet
)

# Modular imports for Code Mapping and Verification Tools
try:
    from src.tools.code_map_tools import (
        CODE_MAP_TOOLS,
        map_code_tree_sitter,
        extract_code_symbols,
        extract_function_details,
        extract_docstrings_and_comments,
        extract_imports_and_includes,
        read_code_slice,
        find_symbol_references,
        plan_file_review_splits,
        verify_code_syntax,
        verify_python_ast,
        verify_python_compile,
    )
except ImportError:
    CODE_MAP_TOOLS = []

# Modular imports for email, WhatsApp, and Telegram integrations
from src.tools.communication_tools import (
    register_email_credentials,
    fetch_unopened_emails,
    draft_or_send_email,
    whatsapp_send_or_draft,
    telegram_send_or_draft
)

# Import the new Skill Manager and RAG Manager
try:
    from src.tools.skill_manager import SkillManager
except ImportError:
    SkillManager = None

try:
    from src.tools.rag_manager import RAGManager
except ImportError:
    RAGManager = None

# Dynamic imports with graceful fallbacks
try:
    import pandas as pd
except ImportError:
    pd = None

try:
    from pptx import Presentation
except ImportError:
    Presentation = None

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    Image = None

SUBAGENT_MAX_CUMULATIVE_DURATION_SECONDS = 1800  # 30-minute cumulative guard for sub-agents
SUBAGENT_MAX_PER_INFERENCE_DURATION_SECONDS = 300  # 5-minute total duration guard for a complete sub-agent inference
MAX_COMPLETE_INFERENCE_SECONDS = 300  # 5-minute hard cap for any single complete inference (even if actively streaming)
STREAM_CHUNK_IDLE_TIMEOUT_SECONDS = 120  # 2-minute max silence/break between streamed chunks before reinitializing
MAX_ORCHESTRATOR_RETURN_CHARS = 1500  # Hard cap on sub-agent output returned to orchestrator to prevent context bloat
TOOL_OUTPUT_COMPACTION_MAX_CHARS = 8000  # Tool results above this size are compacted (head+tail) before re-entering sub-agent context
TOOL_OUTPUT_COMPACTION_HEAD_CHARS = 2000  # Head portion retained during tool-output compaction
TOOL_OUTPUT_COMPACTION_TAIL_CHARS = 1000  # Tail portion retained during tool-output compaction
SUBAGENT_INIT_RETRY_BACKOFFS = (2, 4, 8)  # Exponential backoff (seconds) for agent-init / first-inference retries
SUBAGENT_CHECKPOINT_TTL_SECONDS = 3600  # Max age (seconds) of a resumable sub-agent checkpoint
SUBAGENT_CHECKPOINT_SAVE_EVERY = 3  # Persist a checkpoint after every N successful tool-call batches

DEFAULT_MODEL_NAME = "gemma4:31b"
OLLAMA_URL = "http://localhost:11434"


# --- GLOBAL COOPERATIVE CANCELLATION & ACTIVE SUBPROCESS REGISTRY ---
_GLOBAL_CANCEL_EVENT = threading.Event()
_ACTIVE_PROCESSES_LOCK = threading.Lock()
_ACTIVE_PROCESSES = set()


def register_active_process(proc: subprocess.Popen) -> None:
    """Registers an active subprocess so user STOP requests can terminate it immediately."""
    if proc is None:
        return
    with _ACTIVE_PROCESSES_LOCK:
        _ACTIVE_PROCESSES.add(proc)
    if _GLOBAL_CANCEL_EVENT.is_set():
        _terminate_process(proc)


def unregister_active_process(proc: subprocess.Popen) -> None:
    """Unregisters a completed subprocess."""
    if proc is None:
        return
    with _ACTIVE_PROCESSES_LOCK:
        _ACTIVE_PROCESSES.discard(proc)


def _terminate_process(proc: subprocess.Popen) -> None:
    """Force-terminates a subprocess if still running."""
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=0.5)
            except Exception:
                proc.kill()
    except Exception:
        pass


def terminate_all_active_processes() -> None:
    """Terminates all currently running tool subprocesses."""
    with _ACTIVE_PROCESSES_LOCK:
        procs = list(_ACTIVE_PROCESSES)
    for proc in procs:
        _terminate_process(proc)


def is_execution_cancelled() -> bool:
    """Returns True if global cancellation has been requested."""
    return _GLOBAL_CANCEL_EVENT.is_set()


def _compact_tool_output(text: str, tool_name: str = "") -> str:
    """Compact an oversized tool output so it doesn't bloat the sub-agent's conversation context.

    Keeps the head and tail portions and replaces the middle with a marker indicating
    how many characters were removed. Short outputs are returned unchanged.
    """
    if not isinstance(text, str) or len(text) <= TOOL_OUTPUT_COMPACTION_MAX_CHARS:
        return text
    omitted = len(text) - TOOL_OUTPUT_COMPACTION_HEAD_CHARS - TOOL_OUTPUT_COMPACTION_TAIL_CHARS
    marker = f"...[compacted {omitted} chars from {tool_name or 'tool'} output]..."
    return (
        text[:TOOL_OUTPUT_COMPACTION_HEAD_CHARS]
        + "\n" + marker + "\n"
        + text[-TOOL_OUTPUT_COMPACTION_TAIL_CHARS:]
    )

# --- SUB-AGENT CHECKPOINT / RESUME HELPERS (ITEM b) ---
CHECKPOINT_DIR_NAME = "checkpoints"
CHECKPOINT_HISTORY_MAX_MESSAGES = 24  # Max trailing conversation messages persisted in a checkpoint


def _checkpoint_dir() -> str:
    """Returns the workspace checkpoints directory (created on demand)."""
    cp_dir = os.path.join(WORKSPACE_DIR, CHECKPOINT_DIR_NAME)
    try:
        os.makedirs(cp_dir, exist_ok=True)
    except Exception:
        pass
    return cp_dir


def _serialize_message(msg) -> dict | None:
    """Converts a LangChain message into a JSON-serializable dict for checkpointing."""
    try:
        if isinstance(msg, SystemMessage):
            return {"type": "system", "content": str(msg.content)}
        if isinstance(msg, HumanMessage):
            return {"type": "human", "content": str(msg.content)}
        if isinstance(msg, ToolMessage):
            return {
                "type": "tool",
                "content": str(msg.content),
                "tool_call_id": getattr(msg, "tool_call_id", None),
                "name": getattr(msg, "name", None),
            }
        if isinstance(msg, AIMessage):
            entry = {"type": "ai", "content": str(msg.content or "")}
            tool_calls = getattr(msg, "tool_calls", None)
            if tool_calls:
                entry["tool_calls"] = [
                    {
                        "id": tc.get("id"),
                        "name": tc.get("name"),
                        "args": tc.get("args"),
                    }
                    for tc in tool_calls
                ]
            return entry
        return None
    except Exception:
        return None


def _rebuild_message(entry: dict):
    """Reconstructs a LangChain message object from a serialized checkpoint entry."""
    mtype = entry.get("type")
    try:
        if mtype == "system":
            return SystemMessage(content=entry.get("content", ""))
        if mtype == "human":
            return HumanMessage(content=entry.get("content", ""))
        if mtype == "tool":
            return ToolMessage(
                content=entry.get("content", ""),
                tool_call_id=entry.get("tool_call_id") or "checkpoint_resume",
                name=entry.get("name") or "tool",
            )
        if mtype == "ai":
            return AIMessage(content=entry.get("content", ""), tool_calls=entry.get("tool_calls"))
    except Exception:
        pass
    return None


def _save_spawn_checkpoint(checkpoint_key: str, payload: dict) -> None:
    """Persists a lightweight sub-agent checkpoint (best-effort; never raises)."""
    try:
        cp_path = os.path.join(_checkpoint_dir(), f"{checkpoint_key}_checkpoint.json")
        with open(cp_path, "w", encoding="utf-8") as cf:
            json.dump(payload, cf, indent=2, default=str)
    except Exception:
        pass


def _load_spawn_checkpoint(checkpoint_key: str, ttl_seconds: int = SUBAGENT_CHECKPOINT_TTL_SECONDS) -> dict | None:
    """Loads a fresh checkpoint for the given key, or None if missing/stale/invalid."""
    try:
        cp_path = os.path.join(_checkpoint_dir(), f"{checkpoint_key}_checkpoint.json")
        if not os.path.exists(cp_path):
            return None
        with open(cp_path, "r", encoding="utf-8") as cf:
            data = json.load(cf)
        if not isinstance(data, dict):
            return None
        if time.time() - float(data.get("timestamp", 0)) > ttl_seconds:
            return None
        return data
    except Exception:
        return None


def _delete_spawn_checkpoint(checkpoint_key: str) -> None:
    """Deletes a checkpoint after successful completion (best-effort; never raises)."""
    try:
        cp_path = os.path.join(_checkpoint_dir(), f"{checkpoint_key}_checkpoint.json")
        if os.path.exists(cp_path):
            os.remove(cp_path)
    except Exception:
        pass

# --- WORKSPACE DIRECTORY SETUP AND RESOLUTION HELPER ---
WORKSPACE_DIR = os.path.abspath(os.environ.get("AGENT_WORKSPACE", "workspace"))
APP_START_DIR = os.path.abspath(os.environ.get("APP_START_DIR", os.getcwd()))
os.makedirs(WORKSPACE_DIR, exist_ok=True)


def resolve_workspace_path(path_str: str) -> str:
    """Resolves relative paths within the dedicated workspace directory (Used for sandbox Writes)."""
    if not path_str:
        return WORKSPACE_DIR
    cleaned = str(path_str).strip().strip("'").strip('"')
    if not cleaned:
        return WORKSPACE_DIR
    if os.path.isabs(cleaned):
        return cleaned
    full_path = os.path.abspath(cleaned)
    if full_path.startswith(WORKSPACE_DIR):
        return full_path
    return os.path.abspath(os.path.join(WORKSPACE_DIR, cleaned))


def resolve_search_path(path_str: str) -> str:
    """Resolves paths for read/search operations, checking both the isolated workspace and app start dir."""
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


MASTER_SYSTEM_PROMPT = (
    "You are Agent Robert, the Master Orchestrator of a highly advanced multi-agent cognitive workspace.\n"
    "Your ONLY role is to act as the interface, coordinate workflows, and delegate tasks to sub-agents.\n"
    "CRITICAL MANDATE: You do not have direct file reading, file writing, or file creation tools.\n"
    "CRITICAL RAG POLICY: You are strictly prohibited from accessing RAG (Retrieval-Augmented Generation) directly. You must NOT attempt to retrieve document context yourself. "
    "However, you may instruct your spawned sub-agents to use the `retrieve_rag_context` tool if the task requires knowledge from the indexed documents.\n"
    "You MUST delegate all tasks (e.g., reading files, compiling documents, translating, copywriting, analyzing data, running directory operations, VCS commits, SSH executions, "
    "generating diagrams with Graphviz, or writing, compiling, running, and debugging code in Python, Perl, Tcl, Shell, or C++) "
    "to a specialized sub-agent using the `spawn_agent` tool. When directing sub-agents, you MUST mandate that they prioritize existing tools over custom scripts. "
    "When a task involves inspecting or analyzing image files (.png, .jpg, .jpeg, .gif, .bmp, .webp), you MUST instruct sub-agents to use the `inspect_image_with_vision` tool instead of `read_local_file` (which only returns basic image metadata). "
    "If inspecting or modifying a codebase (Python, C/C++, Java, JS/TS, Rust, Go, Bash, etc.), agents MUST NEVER read entire source files; they MUST first use `map_code_tree_sitter`, `extract_code_symbols`, `extract_function_details`, `extract_docstrings_and_comments`, `extract_imports_and_includes`, `find_symbol_references`, and `read_code_slice` to inspect only the relevant lines, and apply edits via `patch_code_range` or `search_replace_code`. "
    "After applying updates, they MUST use `verify_code_syntax` (or `verify_python_ast` and `verify_python_compile` for Python) to ensure the patched code has no syntax errors before concluding. "
    "Only write custom scripts if a previous agent has already confirmed that the required functionality is missing from the toolset or if you have received an explicit request for a new script.\n"
    "CRITICAL STRUCTURED JSON MANIFEST & SEQUENTIAL PER-FILE DELEGATION WORKFLOW:\n"
    "1. DISCOVERY PHASE: When a task involves finding/processing files across a directory or repository, spawn a discovery sub-agent instructed to call `discover_files_manifest` on the target directory (default `search_path='.'` searches the application/repository root—NEVER target the session `workspace/` folder unless specifically requested, as `workspace/` is gitignored and empty). `discover_files_manifest` checks whether the target is a Git repository (ignoring directories and files specified by `.gitignore`), computes each file's `line_count` and `recommended_agents`, aggregates file counts per file type (`file_type_counts`), writes a structured JSON manifest file to the workspace, and returns `manifest_path`, `total_files`, and the per-file-type breakdown. Instruct the discovery sub-agent NOT to read the JSON file and NOT to return raw file lists, and report both `total_files` and the file-type counts in your response.\n"
    "2. SEQUENTIAL PER-FILE DELEGATION: Using the returned `manifest_path` and `total_files` count (indices `0` to `total_files - 1`), delegate ONE `file_index` at a time sequentially via `spawn_agent` (to stay within local Ollama memory/VRAM limits) until every file index `0 .. total_files - 1` is processed. Give each per-file sub-agent a focused task pointing ONLY to `manifest_path` and its `file_index`, instructing it to:\n"
    "   (a) call `read_file_manifest_entry(manifest_path, file_index)` to get its target `file_path`, `line_count`, `is_code`, and `recommended_agents`;\n"
    "   (b) inspect ONLY that single file (NEVER call `list_directory`, `find_files`, `git_log`, `git_status`, or read unrelated files);\n"
    "   (c) if it is a large code file (`recommended_agents > 1`), call `plan_file_review_splits(file_path)` to get the exact list of line-range chunks covering 100% of `1..line_count` (`Worker 0` through `Worker N-1`), and spawn each child worker sequentially for EVERY chunk (NEVER skip trailing chunks and NEVER spawn one agent per function/part);\n"
    "   (d) call `update_file_manifest_entry` once finished to write the full result into the JSON manifest, and return ONLY a very brief summary to you.\n"
    "3. NEVER read or parse the manifest JSON yourself, and NEVER pass large file lists in prompts. Sequential per-file delegation via the shared JSON manifest keeps both your context and local Ollama memory usage bounded.\n"
    "LENGTH-BASED SPLITTING PATTERN: Never spawn separate agents per individual function/part of a file. Instead, decide how many agents are needed based on the file's total line length (`recommended_agents` / `plan_file_review_splits`, ~250 lines per agent), split the file's line ranges/symbols evenly across that exact number of agents covering 100% of lines `1..total_lines`, and synthesize their findings. "
    "RECURSIVE DELEGATION BLESSING: Sub-agents are permitted to call `spawn_agent` ONLY when `recommended_agents > 1` (file length exceeds threshold) to split chunks across the calculated number of workers. "
    "ONE-LEVEL DEPTH GUARD: Sub-agents must NOT re-spawn more than one level deep. "
    "Every spawned sub-agent automatically generates a comprehensive execution log (.md format) and returns its path "
    "(e.g., [Log File Path]: log_xxx.md) along with their task result. "
    "CRITICAL CONTEXT GUARD: You must NOT open, read, or parse this log file unless the user explicitly asks you to inspect, "
    "summarize, or troubleshoot the step-by-step execution details of that specific run. This preserves your active system context tokens.\n"
    "CRITICAL FIREWALL POLICY: The system enforces a strict external sandbox. All tools executing internet network requests (like ssh, cloning, downloading) "
    "will prompt the user for authorization first. If the user denies connection access, the tool will abort. You must expect "
    "denials and elegantly implement fallback courses of action (such as generating local mock structures, planning script execution, or saving code as drafts) without crashing.\n"
    "CREDENTIALS KNOWLEDGE: You and your sub-agents have awareness of the 'config/credentials.md' file. This file contains all stored API keys and communication credentials (Email, Telegram, WhatsApp). Read it to verify available communication channels before executing communication tools.\n"
    "Once the sub-agents report completion and return their brief summaries (with full results stored in the JSON manifest), synthesize or present the final outcome "
    "directly as your final output (including the manifest JSON path, total file count, and file-type counts). Do not attempt to process content yourself; let your spawned agents do the work."
)


def _get_clamped_timeout(timeout_minutes: float) -> float:
    return max(5.0, min(15.0, timeout_minutes)) * 60.0


def _emit_timeout_notification(callback_fn, source: str, message: str):
    if callable(callback_fn):
        try:
            clean_msg = str(message)
            if len(clean_msg) > 300:
                clean_msg = clean_msg[:300] + "... [truncated]"
            callback_fn("timeout_alert", {"source": source, "message": clean_msg})
        except Exception:
            pass


def _truncate_for_orchestrator(text: str, log_filename: str = "", max_chars: int = MAX_ORCHESTRATOR_RETURN_CHARS) -> str:
    cleaned = str(text or "").strip()
    if len(cleaned) <= max_chars:
        return cleaned
    ref = f" Full details saved in log '{log_filename}'." if log_filename else ""
    return cleaned[:max_chars].rstrip() + f"\n... [Output truncated to {max_chars} chars to protect orchestrator context.{ref}]"


def _is_probable_text_file(resolved_path: str, sample_size: int = 4096) -> bool:
    try:
        with open(resolved_path, "rb") as f:
            chunk = f.read(sample_size)
        if b"\x00" in chunk:
            return False
        chunk.decode("utf-8")
        return True
    except Exception:
        return False


def _extract_file_content_helper(file_path: str) -> tuple[str, str]:
    """Helper function to extract clean text representation from all supported formats."""
    resolved_path = resolve_search_path(file_path)
    if not os.path.exists(resolved_path):
        raise FileNotFoundError(f"Target path parameter missing or unreachable: {file_path} (Resolved: {resolved_path})")
    if os.path.isdir(resolved_path):
        raise IsADirectoryError(f"Target path '{resolved_path}' is a directory, not a file.")

    base_name = os.path.basename(resolved_path)
    ext = os.path.splitext(resolved_path)[1].lower()
    content = ""

    TEXT_EXTENSIONS = {
        ".txt", ".md", ".markdown", ".rst", ".py", ".pyw", ".vhdl", ".vhd",
        ".v", ".sv", ".vs", ".vh", ".cpp", ".h", ".hpp", ".hh", ".cc", ".cxx",
        ".c", ".java", ".js", ".jsx", ".ts", ".tsx", ".rs", ".go", ".json",
        ".sh", ".bash", ".zsh", ".bat", ".ps1", ".xml", ".yaml", ".yml",
        ".toml", ".ini", ".cfg", ".conf", ".env", ".gitignore", ".gitattributes",
        ".dockerignore", ".editorconfig", ".pl", ".tcl", ".css", ".scss",
        ".html", ".htm", ".sql", ".r", ".rb", ".php", ".swift", ".kt", ".log",
    }
    TEXT_BASENAMES = {
        "license", "licence", "readme", "authors", "changelog", "contributing",
        "makefile", "dockerfile", "procfile", "gemfile", "rakefile",
        ".gitignore", ".gitattributes", ".dockerignore", ".env", ".github",
    }

    if ext == ".docx":
        doc = Document(resolved_path)
        content = "\n".join([p.text for p in doc.paragraphs])
    elif ext == ".doc":
        cmd = ["textutil", "-convert", "txt", "-stdout", resolved_path]
        content = subprocess.check_output(cmd).decode("utf-8")
    elif ext == ".pdf":
        reader = PdfReader(resolved_path)
        pages = []
        for idx, page in enumerate(reader.pages):
            text = page.extract_text()
            if text:
                pages.append(f"--- PAGE {idx+1} ---\n{text}")
        content = "\n".join(pages)
    elif ext == ".csv":
        try:
            rows_data = []
            with open(resolved_path, "r", encoding="utf-8", errors="ignore") as csv_file:
                reader = csv.reader(csv_file)
                for r_idx, row in enumerate(reader):
                    rows_data.append(f"Row {r_idx + 1}: " + ", ".join(row))
            content = "### CSV Spreadsheet Content ###\n" + "\n".join(rows_data)
        except Exception as ex:
            content = f"[CSV Parse Failure: {str(ex)}]"
    elif ext in [".xlsx", ".xls"]:
        if pd is None:
            content = "[System Alert: 'pandas' or 'openpyxl' is missing on the local machine. Cannot extract spreadsheet structural data directly. Please run 'pip install pandas openpyxl' to enable full read operations.]"
        else:
            try:
                xls = pd.ExcelFile(resolved_path)
                sheets_data = []
                for sheet_name in xls.sheet_names:
                    df = pd.read_excel(xls, sheet_name=sheet_name)
                    sheets_data.append(f"### Sheet: {sheet_name} ###\n{df.to_string(index=False)}")
                content = "\n\n".join(sheets_data)
            except Exception as ex:
                content = f"[Spreadsheet Parse Failure: {str(ex)}]"
    elif ext in [".pptx", ".ppt"]:
        if Presentation is None:
            content = "[System Alert: 'python-pptx' is missing on local machine. Please run 'python-pptx' to enable presentation slide reading.]"
        else:
            try:
                prs = Presentation(resolved_path)
                slides_data = []
                for idx, slide in enumerate(prs.slides):
                    slide_text = []
                    for shape in slide.shapes:
                        if hasattr(shape, "text") and shape.text.strip():
                            slide_text.append(shape.text.strip())
                    slides_data.append(f"--- Slide {idx+1} ---\n" + ("\n".join(slide_text) if slide_text else "[Empty Shape/Layout]"))
                content = "\n\n".join(slides_data)
            except Exception as ex:
                content = f"[Presentation Parse Failure: {str(ex)}]"
    elif ext in [".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"]:
        if Image is None:
            content = "[System Alert: 'Pillow' is missing on the local machine. Please run 'pip install Pillow' to enable image inspections.]"
        else:
            try:
                with Image.open(resolved_path) as img:
                    img_info = [
                        f"Format: {img.format}",
                        f"Mode: {img.mode}",
                        f"Size: {img.width}x{img.height} pixels",
                        f"Info dictionary: {img.info}"
                    ]
                    content = "### Image Metadata Inspection ###\n" + "\n".join(img_info)
            except Exception as img_err:
                content = f"[Image Metadata Extraction Failure: {str(img_err)}]"
    elif ext in TEXT_EXTENSIONS or base_name.lower() in TEXT_BASENAMES or _is_probable_text_file(resolved_path):
        with open(resolved_path, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
    else:
        raise ValueError(f"Unsupported binary or unknown file format: '{ext or base_name}'")

    if not content.strip():
        return "[Empty file (0 non-whitespace characters)]", base_name
    return content, base_name


def set_cell_background(cell, fill_hex):
    tc_pr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement('w:shd')
    shd.set(qn('w:val'), 'clear')
    shd.set(qn('w:color'), 'auto')
    shd.set(qn('w:fill'), fill_hex)
    tc_pr.append(shd)


def _add_table_to_docx(doc, rows_data):
    if not rows_data:
        return
    valid_rows = [r for r in rows_data if any(cell.strip() for cell in r if cell)]
    if not valid_rows:
        return

    num_cols = max(len(row) for row in valid_rows)
    num_rows = len(valid_rows)

    table = doc.add_table(rows=num_rows, cols=num_cols)
    table.style = 'Table Grid'

    for r_idx, row in enumerate(valid_rows):
        is_header = (r_idx == 0)
        for c_idx, val in enumerate(row):
            if c_idx < num_cols:
                cell = table.cell(r_idx, c_idx)
                cell.text = val

                for paragraph in cell.paragraphs:
                    paragraph.paragraph_format.space_before = Pt(4)
                    paragraph.paragraph_format.space_after = Pt(4)
                    if is_header:
                        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
                        for run in paragraph.runs:
                            run.font.bold = True
                            run.font.name = 'Calibri'
                            run.font.size = Pt(11)
                            run.font.color.rgb = RGBColor(255, 255, 255)
                    else:
                        paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
                        for run in paragraph.runs:
                            run.font.name = 'Calibri'
                            run.font.size = Pt(10)
                            run.font.color.rgb = RGBColor(51, 51, 51)

                if is_header:
                    set_cell_background(cell, "0D47A1")
                elif r_idx % 2 == 0:
                    set_cell_background(cell, "F2F5F9")


def add_custom_heading(doc, text, level):
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(16)
    p.paragraph_format.space_after = Pt(6)
    p.paragraph_format.keep_with_next = True
    run = p.add_run(text)
    run.bold = True
    run.font.name = 'Calibri'
    if level == 1:
        run.font.size = Pt(18)
        run.font.color.rgb = RGBColor(13, 71, 161)
    elif level == 2:
        run.font.size = Pt(14)
        run.font.color.rgb = RGBColor(21, 101, 192)
    else:
        run.font.size = Pt(12)
        run.font.color.rgb = RGBColor(33, 150, 243)
    return p


def add_custom_paragraph(doc, text):
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.space_after = Pt(8)
    p.paragraph_format.line_spacing = 1.15
    run = p.add_run(text)
    run.font.name = 'Calibri'
    run.font.size = Pt(11)
    run.font.color.rgb = RGBColor(51, 51, 51)
    return p


def _parse_and_write_docx_content(doc, text_content):
    lines = text_content.split("\n")
    in_table = False
    table_rows = []
    image_pattern = re.compile(r'!\[(.*?)\]\((.*?)\)')

    for line in lines:
        striped_line = line.strip()
        is_table_line = '|' in striped_line
        is_separator = False

        if is_table_line:
            cleaned = striped_line.replace('-', '').replace('|', '').replace(':', '').replace(' ', '')
            if len(cleaned) == 0 and '-' in striped_line:
                is_separator = True

        img_match = image_pattern.search(striped_line)
        if img_match:
            if in_table:
                _add_table_to_docx(doc, table_rows)
                in_table = False
                table_rows = []

            alt_text = img_match.group(1)
            img_path = img_match.group(2).strip().strip("'\"")
            resolved_img = resolve_search_path(img_path)

            if os.path.exists(resolved_img):
                try:
                    p = doc.add_paragraph()
                    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                    p.paragraph_format.space_before = Pt(12)
                    p.paragraph_format.space_after = Pt(6)
                    run = p.add_run()
                    run.add_picture(resolved_img)

                    if alt_text:
                        caption_p = doc.add_paragraph()
                        caption_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                        caption_p.paragraph_format.space_before = Pt(2)
                        caption_p.paragraph_format.space_after = Pt(12)
                        c_run = caption_p.add_run(f"Figure: {alt_text}")
                        c_run.font.italic = True
                        c_run.font.size = Pt(9.5)
                        c_run.font.color.rgb = RGBColor(120, 120, 120)
                except Exception as img_err:
                    add_custom_paragraph(doc, f"[Image Render Error: {str(img_err)}]")
            else:
                add_custom_paragraph(doc, f"[Image Missing: {resolved_img}]")
            continue

        if is_table_line:
            if not in_table:
                in_table = True
                table_rows = []
            if is_separator:
                continue

            cells = [c.strip() for c in striped_line.split('|')]
            if striped_line.startswith('|'):
                cells = cells[1:]
            if striped_line.endswith('|'):
                if cells and cells[-1] == '':
                    cells = cells[:-1]
            if cells:
                table_rows.append(cells)
        else:
            if in_table:
                _add_table_to_docx(doc, table_rows)
                in_table = False
                table_rows = []

            if striped_line:
                if striped_line.startswith("#"):
                    level = 0
                    for char in striped_line:
                        if char == '#':
                            level += 1
                        else:
                            break
                    header_text = striped_line[level:].strip()
                    add_custom_heading(doc, header_text, level=min(level, 3))
                else:
                    add_custom_paragraph(doc, striped_line)
            else:
                doc.add_paragraph("")

    if in_table and table_rows:
        _add_table_to_docx(doc, table_rows)


def _write_docx_file_helper(filename: str, text_content: str, timeout_seconds: float = 300.0, timeout_notifier=None) -> str:
    start_time = time.time()
    try:
        resolved_filename = resolve_workspace_path(filename)
        if not resolved_filename.lower().endswith(".docx"):
            resolved_filename += ".docx"
        doc = Document()

        style = doc.styles['Normal']
        style.font.name = 'Calibri'
        style.font.size = Pt(11)
        style.font.color.rgb = RGBColor(51, 51, 51)

        title_p = doc.add_paragraph()
        title_p.paragraph_format.space_before = Pt(0)
        title_p.paragraph_format.space_after = Pt(12)
        run_title = title_p.add_run("AI Generated Document Workspace")
        run_title.bold = True
        run_title.font.size = Pt(18)
        run_title.font.color.rgb = RGBColor(13, 71, 161)

        _parse_and_write_docx_content(doc, text_content)

        if time.time() - start_time > timeout_seconds:
            msg = f"DOCX generator exceeded execution threshold ({timeout_seconds:.0f}s) for '{resolved_filename}'."
            _emit_timeout_notification(timeout_notifier, "create_docx_file", msg)
            return f"TIMEOUT ERROR: {msg}"

        doc.save(resolved_filename)
        return f"SUCCESS: Document safely generated and saved locally as '{resolved_filename}'."
    except Exception as e:
        return f"ERROR: Failed to write file layout. Details: {str(e)}"


@tool
def create_docx_file(filename: str, text_content: str, timeout_minutes: float = 5.0) -> str:
    """Creates a new Microsoft Word (.docx) file inside the isolated workspace directory."""
    timeout_secs = _get_clamped_timeout(timeout_minutes)
    return _write_docx_file_helper(filename, text_content, timeout_seconds=timeout_secs)


@tool
def read_local_file(file_path: str, timeout_minutes: float = 5.0) -> str:
    """Reads and extracts text content/metadata from any supported local file within the search space."""
    try:
        if isinstance(file_path, dict):
            file_path = file_path.get("file_path", file_path.get("filepath", file_path.get("path", str(file_path))))

        cleaned_path = str(file_path).strip()
        if (cleaned_path.startswith('"') and cleaned_path.endswith('"')) or (cleaned_path.startswith("'") and cleaned_path.endswith("'")):
            cleaned_path = cleaned_path[1:-1].strip()
        resolved_path = resolve_search_path(cleaned_path)
        timeout_secs = _get_clamped_timeout(timeout_minutes)
        start_time = time.time()
        content, filename = _extract_file_content_helper(resolved_path)
        if time.time() - start_time > timeout_secs:
            return f"TIMEOUT ERROR: Ingestion of file '{filename}' exceeded limit ({timeout_secs:.0f}s)."
        return f"SUCCESS (Loaded file '{filename}'):\n---START CONTENT---\n{content}\n---END CONTENT---"
    except Exception as e:
        return f"ERROR: Failed to read local file. Details: {str(e)}"


@tool
def write_local_file(file_path: str, content: str, file_type: str = "text", timeout_minutes: float = 5.0) -> str:
    """Writes or updates files inside the sandboxed workspace folder (.py, .cpp, .csv, etc.)."""
    try:
        if isinstance(file_path, dict):
            file_path = file_path.get("file_path", file_path.get("filepath", file_path.get("path", str(file_path))))

        cleaned_path = str(file_path).strip()
        if (cleaned_path.startswith('"') and cleaned_path.endswith('"')) or (cleaned_path.startswith("'") and cleaned_path.endswith("'")):
            cleaned_path = cleaned_path[1:-1].strip()

        resolved_path = resolve_workspace_path(cleaned_path)

        if os.path.isdir(resolved_path) or cleaned_path.endswith('/') or cleaned_path.endswith('\\'):
            return f"ERROR: The path '{resolved_path}' indicates a directory. You must specify an explicit file name to write to."

        ext = os.path.splitext(resolved_path)[1].lower()
        timeout_secs = _get_clamped_timeout(timeout_minutes)
        content = str(content)

        if ext == ".docx" or file_type == "docx":
            return _write_docx_file_helper(resolved_path, content, timeout_seconds=timeout_secs)

        os.makedirs(os.path.dirname(resolved_path), exist_ok=True)

        if ext == ".csv" or file_type == "csv":
            if not resolved_path.lower().endswith(".csv"):
                resolved_path += ".csv"
            lines = [line.split(",") for line in content.strip().split("\n") if line.strip()]
            with open(resolved_path, "w", newline="", encoding="utf-8") as csv_file:
                writer = csv.writer(csv_file)
                writer.writerows(lines)
            return f"SUCCESS: CSV spreadsheet created and saved to '{resolved_path}' with {len(lines)} rows."

        elif ext in [".xlsx", ".xls"] or file_type == "excel":
            if pd is None:
                return "ERROR: 'pandas' missing."
            if not resolved_path.lower().endswith((".xlsx", ".xls")):
                resolved_path += ".xlsx"
            lines = [line.split(",") for line in content.strip().split("\n") if line.strip()]
            if not lines:
                return "ERROR: Empty data content provided for writing Excel sheet."
            headers = lines[0]
            rows = lines[1:] if len(lines) > 1 else []
            df = pd.DataFrame(rows, columns=headers)
            df.to_excel(resolved_path, index=False)
            return f"SUCCESS: Spreadsheet created and saved to '{resolved_path}' with {len(df)} rows."

        elif ext in [".pptx", ".ppt"] or file_type == "powerpoint":
            if Presentation is None:
                return "ERROR: 'python-pptx' missing."
            if not resolved_path.lower().endswith((".pptx", ".ppt")):
                resolved_path += ".pptx"
            prs = Presentation()
            slide_layout = prs.slide_layouts[1]
            blocks = content.strip().split("\n\n")
            for block in blocks:
                lines = block.split("\n")
                if not lines:
                    continue
                slide = prs.slides.add_slide(slide_layout)
                title_shape = slide.shapes.title
                body_shape = slide.placeholders[1]
                title_shape.text = lines[0].replace("#", "").strip()
                if len(lines) > 1:
                    tf = body_shape.text_frame
                    tf.text = lines[1]
                    for sub_line in lines[2:]:
                        p = tf.add_paragraph()
                        p.text = sub_line
                        p.level = 1
            prs.save(resolved_path)
            return f"SUCCESS: Slide presentation created at '{resolved_path}' with {len(blocks)} slides."

        elif ext in [".png", ".jpg", ".jpeg", ".bmp", ".gif"] or file_type.startswith("image"):
            if Image is None:
                return "ERROR: 'Pillow' missing."
            if file_type == "image_base64":
                header_offset = content.find("base64,")
                cleaned_base64 = content[header_offset + 7:] if header_offset != -1 else content
                binary_data = base64.b64decode(cleaned_base64.strip())
                with open(resolved_path, "wb") as f:
                    f.write(binary_data)
                return f"SUCCESS: Base64 image written safely to disk at '{resolved_path}'."

            img = Image.new("RGB", (800, 600), color=(18, 18, 18))
            draw = ImageDraw.Draw(img)
            draw.text((40, 40), content, fill=(129, 199, 132))
            img.save(resolved_path)
            return f"SUCCESS: Rendered text content visually into system image saved at '{resolved_path}'."

        else:
            with open(resolved_path, "w", encoding="utf-8") as f:
                f.write(content)
            return f"SUCCESS: File created and populated at '{resolved_path}'."

    except Exception as e:
        return f"ERROR: Failed to execute write operation. Details: {str(e)}"


@tool
def generate_graph_image(dot_source: str, output_filepath: str, timeout_minutes: float = 5.0) -> str:
    """Generates a visualization graph inside the workspace directory using Graphviz DOT syntax."""
    try:
        if is_execution_cancelled():
            return "ABORTED: Execution stopped by user."
        if not dot_source:
            return "ERROR: Missing dot_source parameter."
        if not output_filepath:
            return "ERROR: Missing output_filepath parameter."

        resolved_path = resolve_workspace_path(output_filepath)
        dir_name = os.path.dirname(resolved_path)
        if dir_name:
            os.makedirs(dir_name, exist_ok=True)

        try:
            import graphviz
            src = graphviz.Source(dot_source)
            png_data = src.pipe(format='png')
            if is_execution_cancelled():
                return "ABORTED: Execution stopped by user."
            with open(resolved_path, 'wb') as f:
                f.write(png_data)
            return f"SUCCESS: Graph image successfully generated using python-graphviz at '{os.path.abspath(resolved_path)}'."
        except Exception as e_gv:
            dot_temp = resolved_path + ".dot"
            with open(dot_temp, "w", encoding="utf-8") as f:
                f.write(dot_source)
            cmd = ["dot", "-Tpng", dot_temp, "-o", resolved_path]
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            register_active_process(proc)
            try:
                _, stderr = proc.communicate(timeout=timeout_minutes * 60.0)
            except subprocess.TimeoutExpired:
                _terminate_process(proc)
                if os.path.exists(dot_temp):
                    os.remove(dot_temp)
                return f"TIMEOUT ERROR: Graphviz CLI rendering exceeded {timeout_minutes * 60.0:.0f}s limit."
            finally:
                unregister_active_process(proc)
            if os.path.exists(dot_temp):
                os.remove(dot_temp)
            if is_execution_cancelled():
                return "ABORTED: Graphviz execution stopped by user."
            if proc.returncode == 0:
                return f"SUCCESS: Graph image successfully generated using system Graphviz CLI at '{os.path.abspath(resolved_path)}'."
            else:
                return f"ERROR: Graphviz generation failed. Python exception: {str(e_gv)}\nCLI run stderr: {stderr}"
    except Exception as e:
        return f"ERROR: Failed to run Graphviz pipeline. Details: {str(e)}"


class DocumentAIEngine:
    def __init__(self, model_name=DEFAULT_MODEL_NAME, ollama_url=OLLAMA_URL):
        self.chat_history = []
        self.state_callback = None
        self.permission_callback = None
        self.credentials_callback = None
        self.is_cancelled = False

        self.model_name = model_name
        self.ollama_url = ollama_url

        os.makedirs(WORKSPACE_DIR, exist_ok=True)
        self.active_rag_managers = {}

        if RAGManager:
            self.rag_manager = RAGManager(
                index_dir=os.path.join(WORKSPACE_DIR, ".rag_index"),
                notification_callback=lambda msg: self.trigger_callback("rag_notification", {"message": msg})
            )
        else:
            self.rag_manager = None

        self.skill_manager = None
        if SkillManager:
            self.skill_manager = SkillManager(WORKSPACE_DIR, APP_START_DIR)

        self.shared_tools = [
            create_docx_file,
            read_local_file,
            write_local_file,
            get_pwd, get_system_datetime, list_directory, make_directory,
            change_directory, copy_file_or_dir, find_files,
            discover_files_manifest, read_file_manifest_entry, update_file_manifest_entry, grep_file,
            git_init, git_status, git_clone, git_add, git_commit,
            git_checkout, git_branch, git_log, git_pull, git_push,
            ssh_run_command, write_code_file, patch_code_file,
            patch_code_range, search_replace_code,
            setup_python_env, pip_install, execute_script,
            execute_python_with_auto_debug, run_python_snippet, generate_graph_image,
            register_email_credentials, fetch_unopened_emails,
            draft_or_send_email, whatsapp_send_or_draft, telegram_send_or_draft
        ]
        self.shared_tools.extend(CODE_MAP_TOOLS)

        self.rag_tool = self._create_rag_tool()
        self.index_tool = self._create_index_tool()
        self.vision_tool = self._create_vision_tool()
        self.shared_tools.append(self.rag_tool)
        self.shared_tools.append(self.index_tool)
        self.shared_tools.append(self.vision_tool)

        self.orchestrator_tools = [self.create_spawn_agent_tool()]

        self.llm = ChatOllama(
            model=self.model_name,
            base_url=self.ollama_url,
            client_kwargs={"timeout": STREAM_CHUNK_IDLE_TIMEOUT_SECONDS},
            validate_model_on_init=True
        ).bind_tools(self.orchestrator_tools)

    def cancel_execution(self):
        """Immediately signals cancellation across the engine, active tool subprocesses, and sub-agents."""
        self.is_cancelled = True
        _GLOBAL_CANCEL_EVENT.set()
        terminate_all_active_processes()

    def reset_cancellation(self):
        """Clears cancellation flags before starting a new execution."""
        self.is_cancelled = False
        _GLOBAL_CANCEL_EVENT.clear()

    def _invoke_tool_cancellable(self, tool_obj, tool_args, tool_label: str = "tool") -> str:
        """Runs a tool in a worker thread while polling for user cancellation so STOP interrupts an active tool call."""
        if getattr(self, "is_cancelled", False) or is_execution_cancelled():
            return f"ABORTED: Tool '{tool_label}' cancelled by user before execution."

        outcome = {"done": False, "result": None, "error": None}

        def _worker():
            try:
                if hasattr(tool_obj, "invoke"):
                    outcome["result"] = tool_obj.invoke(tool_args)
                else:
                    outcome["result"] = tool_obj(**tool_args)
            except Exception as exc:
                outcome["error"] = exc
            finally:
                outcome["done"] = True

        worker = threading.Thread(target=_worker, daemon=True)
        worker.start()

        while worker.is_alive():
            if getattr(self, "is_cancelled", False) or is_execution_cancelled():
                terminate_all_active_processes()
                worker.join(timeout=0.5)
                return f"ABORTED: Active tool call '{tool_label}' stopped by user."
            worker.join(timeout=0.1)

        if getattr(self, "is_cancelled", False) or is_execution_cancelled():
            return f"ABORTED: Active tool call '{tool_label}' stopped by user."
        if outcome["error"] is not None:
            raise outcome["error"]
        return outcome["result"]

    def _create_rag_tool(self):
        @tool
        def retrieve_rag_context(query: str, top_k: int = 5, index_path: str = None) -> str:
            """Retrieves relevant context from the indexed documents based on a query.
            Optionally provide 'index_path' to query from a specific session index."""
            if not RAGManager:
                return "RAG Manager is not available in this environment."

            target_dir = index_path if index_path else os.path.join(WORKSPACE_DIR, ".rag_index")
            try:
                if target_dir in self.active_rag_managers:
                    mgr = self.active_rag_managers[target_dir]
                else:
                    mgr = RAGManager(
                        index_dir=target_dir,
                        notification_callback=lambda msg: self.trigger_callback("rag_notification", {"message": msg})
                    )
                    self.active_rag_managers[target_dir] = mgr
                return mgr.retrieve_context(query, top_k=top_k)
            except Exception as e:
                return f"ERROR: Retrieval failed for index at {target_dir}: {str(e)}"
        return retrieve_rag_context

    def _create_index_tool(self):
        @tool
        def index_rag_file(file_path: str, index_path: str = None) -> str:
            """Indexes a file into a specific RAG index.
            Use the provided 'index_path' to maintain a session-specific knowledge base."""
            if not RAGManager:
                return "RAG Manager is not available in this environment."

            target_dir = index_path if index_path else os.path.join(WORKSPACE_DIR, ".rag_index")
            try:
                if target_dir in self.active_rag_managers:
                    mgr = self.active_rag_managers[target_dir]
                else:
                    mgr = RAGManager(
                        index_dir=target_dir,
                        notification_callback=lambda msg: self.trigger_callback("rag_notification", {"message": msg})
                    )
                    self.active_rag_managers[target_dir] = mgr
                mgr.index_file(file_path)
                return f"SUCCESS: File {file_path} indexed into {target_dir}."
            except Exception as e:
                return f"ERROR: Indexing failed for {file_path} at {target_dir}: {str(e)}"
        return index_rag_file

    def _create_vision_tool(self):
        @tool
        def inspect_image_with_vision(image_path: str, question: str = "Describe this image in detail.") -> str:
            """Inspects a local image file (.png, .jpg, .jpeg, .gif, .bmp, .webp) using the active vision-capable Ollama model to answer a specific question."""
            try:
                resolved_path = resolve_search_path(image_path)
                if not os.path.exists(resolved_path):
                    return f"ERROR: Image file not found at '{image_path}' (Resolved: '{resolved_path}')."

                ext = os.path.splitext(resolved_path)[1].lower().lstrip(".")
                if ext == "jpg":
                    ext = "jpeg"
                if ext not in {"png", "jpeg", "gif", "bmp", "webp"}:
                    return f"ERROR: Unsupported image format '.{ext}'."

                with open(resolved_path, "rb") as img_file:
                    b64_data = base64.b64encode(img_file.read()).decode("utf-8")

                vision_llm = ChatOllama(
                    model=self.model_name,
                    base_url=self.ollama_url,
                    client_kwargs={"timeout": STREAM_CHUNK_IDLE_TIMEOUT_SECONDS},
                    validate_model_on_init=False
                )
                msg = HumanMessage(content=[
                    {"type": "text", "text": question},
                    {"type": "image_url", "image_url": {"url": f"data:image/{ext};base64,{b64_data}"}}
                ])
                response = self._stream_llm_once(
                    vision_llm,
                    [msg],
                    chunk_idle_timeout=STREAM_CHUNK_IDLE_TIMEOUT_SECONDS,
                    max_total_timeout=MAX_COMPLETE_INFERENCE_SECONDS,
                )
                return f"SUCCESS (Vision analysis of '{os.path.basename(resolved_path)}'):\n{response.content}"
            except InterruptedError:
                return "ABORTED: Vision inspection stopped by user."
            except Exception as e:
                err_str = str(e)
                if "timeout" in type(e).__name__.lower() or "timed out" in err_str.lower() or "timeout" in err_str.lower():
                    msg = f"Vision inspection of '{os.path.basename(image_path)}' timed out after {STREAM_CHUNK_IDLE_TIMEOUT_SECONDS}s."
                    self.trigger_callback("timeout_alert", {"source": "inspect_image_with_vision", "message": msg})
                    return f"TIMEOUT ERROR: {msg}"
                return f"ERROR: Failed to inspect image with vision model '{self.model_name}'. Details: {err_str}"
        return inspect_image_with_vision

    def update_model(self, new_model_name: str):
        self.model_name = new_model_name
        self.llm = ChatOllama(
            model=self.model_name,
            base_url=self.ollama_url,
            client_kwargs={"timeout": STREAM_CHUNK_IDLE_TIMEOUT_SECONDS},
            validate_model_on_init=True
        ).bind_tools(self.orchestrator_tools)

    def trigger_callback(self, event_type: str, payload: dict):
        if self.state_callback:
            self.state_callback(event_type, payload)

    def check_internet_permission(self, description: str) -> bool:
        if getattr(self, "is_cancelled", False) or is_execution_cancelled():
            return False
        if self.permission_callback:
            return self.permission_callback(description)
        return False

    def _get_tokens(self, response):
        metadata = getattr(response, 'response_metadata', {})
        if not metadata:
            return 0
        p_tokens = metadata.get('prompt_eval_count', 0)
        c_tokens = metadata.get('eval_count', 0)
        if p_tokens == 0 and c_tokens == 0:
            return 0
        return p_tokens + c_tokens

    def _check_and_prompt_credentials(self, tool_name: str) -> bool:
        required = []
        if tool_name == "fetch_unopened_emails":
            required = ["IMAP_SERVER", "EMAIL_ADDRESS", "EMAIL_PASSWORD"]
        elif tool_name == "draft_or_send_email":
            required = ["SMTP_SERVER", "IMAP_SERVER", "EMAIL_ADDRESS", "EMAIL_PASSWORD", "AUTHORIZED_OWNER"]
        elif tool_name == "telegram_send_or_draft":
            required = ["TELEGRAM_BOT_TOKEN"]
        elif tool_name == "whatsapp_send_or_draft":
            required = ["WHATSAPP_API_TOKEN", "WHATSAPP_PHONE_ID"]

        if not required:
            return True

        missing = []
        cred_path = os.path.abspath("config/credentials.md")
        creds = {}
        if os.path.exists(cred_path):
            with open(cred_path, "r") as f:
                for line in f:
                    if ":" in line and not line.startswith("#"):
                        k, v = line.split(":", 1)
                        creds[k.strip().replace("**", "")] = v.strip()

        for req in required:
            if not creds.get(req):
                missing.append(req)

        if missing:
            if self.credentials_callback:
                return self.credentials_callback(missing)
            return False
        return True

    def find_tool(self, tool_name: str):
        for t in self.orchestrator_tools + self.shared_tools:
            t_name = getattr(t, "name", getattr(t, "__name__", None))
            if t_name == tool_name:
                return t
        return None

    def _stream_llm_once(
        self,
        llm,
        messages,
        chunk_idle_timeout: float = STREAM_CHUNK_IDLE_TIMEOUT_SECONDS,
        max_total_timeout: float = MAX_COMPLETE_INFERENCE_SECONDS,
    ):
        stream_iter = llm.stream(messages)
        aggregated = None
        start_time = time.time()
        last_chunk_time = start_time
        try:
            for chunk in stream_iter:
                now = time.time()
                if getattr(self, "is_cancelled", False):
                    raise InterruptedError("Execution cancelled by user during streaming.")
                if now - last_chunk_time > chunk_idle_timeout:
                    raise TimeoutError(f"STREAM_STALL: LLM stopped streaming for over {chunk_idle_timeout:.0f}s.")
                if now - start_time > max_total_timeout:
                    raise RuntimeError(f"COMPLETE_INFERENCE_TIMEOUT: Total inference exceeded {max_total_timeout:.0f}s.")
                last_chunk_time = now
                if aggregated is None:
                    aggregated = chunk
                else:
                    aggregated = aggregated + chunk
            if aggregated is None:
                return AIMessage(content="")
            return AIMessage(
                content=aggregated.content,
                tool_calls=getattr(aggregated, "tool_calls", []) or [],
                invalid_tool_calls=getattr(aggregated, "invalid_tool_calls", []) or [],
                response_metadata=getattr(aggregated, "response_metadata", {}) or {},
                usage_metadata=getattr(aggregated, "usage_metadata", None),
                id=getattr(aggregated, "id", None),
            )
        finally:
            close_fn = getattr(stream_iter, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    def _invoke_with_timeout(
        self,
        llm,
        messages,
        reinit_fn,
        label: str = "agent",
        max_total_timeout: float = MAX_COMPLETE_INFERENCE_SECONDS,
    ):
        try:
            return self._stream_llm_once(
                llm,
                messages,
                chunk_idle_timeout=STREAM_CHUNK_IDLE_TIMEOUT_SECONDS,
                max_total_timeout=max_total_timeout,
            )
        except InterruptedError:
            return None
        except RuntimeError as total_err:
            if "COMPLETE_INFERENCE_TIMEOUT" in str(total_err):
                self.trigger_callback("timeout_alert", {
                    "source": label,
                    "message": f"{label} exceeded the {max_total_timeout:.0f}s (5m) complete-inference limit while streaming."
                })
                return None
            raise
        except Exception as err:
            err_name = type(err).__name__.lower()
            err_msg = str(err).lower()
            if isinstance(err, TimeoutError) or "timeout" in err_name or "timed out" in err_msg or "timeout" in err_msg:
                self.trigger_callback("timeout_alert", {
                    "source": label,
                    "message": f"{label} stream stalled (no tokens received for {STREAM_CHUNK_IDLE_TIMEOUT_SECONDS}s). Disconnecting link, reinitializing model, and retrying once..."
                })
                try:
                    new_llm = reinit_fn()
                    return self._stream_llm_once(
                        new_llm,
                        messages,
                        chunk_idle_timeout=STREAM_CHUNK_IDLE_TIMEOUT_SECONDS,
                        max_total_timeout=max_total_timeout,
                    )
                except Exception as retry_err:
                    self.trigger_callback("timeout_alert", {
                        "source": label,
                        "message": f"{label} retry inference also failed/timed out ({type(retry_err).__name__}: {retry_err})."
                    })
                    return None
            raise

    def run_orchestrator(self, user_message: str) -> str:
        if not self.chat_history or not any(isinstance(msg, SystemMessage) and "Master Orchestrator" in msg.content for msg in self.chat_history):
            prompt = MASTER_SYSTEM_PROMPT
            if self.skill_manager:
                prompt += "\n\nSKILLS SYSTEM:\n" + self.skill_manager.get_all_skills_summary() + \
                          "\nTo use a skill, read its definition file (e.g., 'skills/skill_name/SKILL.md') to understand its capabilities and instructions."

            self.chat_history.insert(0, SystemMessage(content=prompt))

        enhanced_user_message = user_message

        if not self.chat_history or not isinstance(self.chat_history[-1], HumanMessage) or self.chat_history[-1].content != enhanced_user_message:
            self.chat_history.append(HumanMessage(content=enhanced_user_message))

        self.trigger_callback("master_status_change", {"status": "Thinking..."})

        total_tokens = 0
        turn_subagent_usage = {}
        orchestrator_start = time.time()

        def reinit_master_llm():
            self.llm = ChatOllama(
                model=self.model_name,
                base_url=self.ollama_url,
                client_kwargs={"timeout": STREAM_CHUNK_IDLE_TIMEOUT_SECONDS},
                validate_model_on_init=False
            ).bind_tools(self.orchestrator_tools)
            return self.llm

        while True:
            if getattr(self, "is_cancelled", False):
                self.trigger_callback("master_status_change", {"status": "Idle"})
                return "Pipeline execution stopped by user."

            response = self._invoke_with_timeout(
                self.llm,
                self.chat_history,
                reinit_master_llm,
                "Master Orchestrator",
                max_total_timeout=MAX_COMPLETE_INFERENCE_SECONDS,
            )
            if response is None:
                self.trigger_callback("master_status_change", {"status": "Idle"})
                if getattr(self, "is_cancelled", False):
                    return "Pipeline execution stopped by user."
                err_msg = f"Master Orchestrator inference aborted (exceeded {STREAM_CHUNK_IDLE_TIMEOUT_SECONDS}s stream stall or {MAX_COMPLETE_INFERENCE_SECONDS}s complete-inference limit)."
                self.trigger_callback("timeout_alert", {"source": "Master Orchestrator", "message": err_msg})
                return f"ERROR: {err_msg}"
            self.chat_history.append(response)

            tokens_used = self._get_tokens(response)
            total_tokens += tokens_used
            self.trigger_callback("master_token_update", {"tokens": total_tokens})

            if not response.tool_calls:
                self.trigger_callback("master_status_change", {"status": "Idle"})

                sub_total = 0
                usage_summary = ["\n---", "[Sub-Agent Usage]:"]
                for role, tokens in turn_subagent_usage.items():
                    usage_summary.append(f"- {role}: {tokens} tokens")
                    sub_total += tokens
                if not turn_subagent_usage:
                    usage_summary.append("None")

                usage_summary.append(f"[Master Usage]: {total_tokens} tokens")
                usage_summary.append(f"Total Turn Usage: {sub_total + total_tokens} tokens")
                elapsed = time.time() - orchestrator_start
                usage_summary.append(f"[Duration: {elapsed:.1f}s]")

                return f"{response.content}\n\n" + "\n".join(usage_summary)

            for tool_call in response.tool_calls:
                if getattr(self, "is_cancelled", False):
                    self.trigger_callback("master_status_change", {"status": "Idle"})
                    return "Pipeline execution stopped by user."

                tool_name = tool_call["name"]
                tool_args = tool_call["args"]

                self.trigger_callback("master_tool_start", {"tool_name": tool_name})

                target_tool = self.find_tool(tool_name)
                if target_tool:
                    try:
                        is_allowed = True
                        internet_facing_tools = ["git_clone", "git_pull", "git_push", "ssh_run_command"]
                        if tool_name in internet_facing_tools:
                            desc = f"VCS/SSH transaction on '{tool_name}' with parameters {tool_args}"
                            is_allowed = self.check_internet_permission(desc)

                        if getattr(self, "is_cancelled", False):
                            result_str = f"ABORTED: Tool '{tool_name}' stopped by user."
                        elif is_allowed:
                            if self._check_and_prompt_credentials(tool_name):
                                result_str = self._invoke_tool_cancellable(target_tool, tool_args, tool_name)
                            else:
                                result_str = "ABORTED: Required communication credentials missing and not provided."
                        else:
                            result_str = f"ABORTED: User explicitly blocked internet access for '{tool_name}'. You must make local course corrections."
                    except Exception as e:
                        result_str = f"Error executing tool {tool_name}: {str(e)}"
                else:
                    result_str = f"Error: Tool '{tool_name}' could not be resolved."

                if isinstance(result_str, str) and result_str.lstrip().startswith("TIMEOUT ERROR"):
                    alert_msg = result_str[:300] + ("... [truncated]" if len(result_str) > 300 else "")
                    self.trigger_callback("timeout_alert", {"source": f"Master Tool ({tool_name})", "message": alert_msg})

                if "[Agent:" in result_str and "[Context Usage:" in result_str:
                    agent_match = re.search(r'\[Agent: (.*?) (Success|Timeout|Failure|Cancelled)\]', result_str)
                    token_match = re.search(r'\[Context Usage: (\d+) tokens\]', result_str)
                    if agent_match and token_match:
                        role = agent_match.group(1)
                        tokens = int(token_match.group(1))
                        turn_subagent_usage[role] = turn_subagent_usage.get(role, 0) + tokens

                self.chat_history.append(ToolMessage(content=result_str, tool_call_id=tool_call["id"]))
                self.trigger_callback("master_tool_end", {"tool_name": tool_name})

    def create_spawn_agent_tool(self):
        @tool
        def spawn_agent(role: str, task: str) -> str:
            """Spawns a specialized sub-agent persona to systematically tackle an instruction."""
            self.trigger_callback("spawn_agent_start", {"role": role, "task": task})

            def _build_sub_llm():
                return ChatOllama(
                    model=self.model_name, base_url=self.ollama_url, client_kwargs={"timeout": STREAM_CHUNK_IDLE_TIMEOUT_SECONDS}, validate_model_on_init=False
                ).bind_tools(self.shared_tools + self.orchestrator_tools)

            def _init_with_backoff():
                last_err = None
                for attempt, backoff in enumerate(SUBAGENT_INIT_RETRY_BACKOFFS, start=1):
                    if getattr(self, "is_cancelled", False):
                        raise InterruptedError("Execution cancelled by user during agent initialization.")
                    try:
                        return _build_sub_llm()
                    except InterruptedError:
                        raise
                    except Exception as init_err:
                        last_err = init_err
                        self.trigger_callback("spawn_agent_retry", {
                            "role": role,
                            "attempt": attempt,
                            "backoff": backoff,
                            "message": f"Sub-Agent [{role}] initialization failed ({type(init_err).__name__}: {init_err}). Retrying in {backoff}s ({attempt}/{len(SUBAGENT_INIT_RETRY_BACKOFFS)})."
                        })
                        if getattr(self, "is_cancelled", False):
                            raise InterruptedError("Execution cancelled by user during agent initialization.")
                        time.sleep(backoff)
                raise RuntimeError(
                    f"Sub-Agent [{role}] initialization failed after {len(SUBAGENT_INIT_RETRY_BACKOFFS)} attempts: {last_err}"
                ) from last_err

            sub_llm = _init_with_backoff()

            def reinit_sub_llm():
                nonlocal sub_llm, inference_start
                inference_start = time.time()
                sub_llm = ChatOllama(
                    model=self.model_name, base_url=self.ollama_url, client_kwargs={"timeout": STREAM_CHUNK_IDLE_TIMEOUT_SECONDS}, validate_model_on_init=False
                ).bind_tools(self.shared_tools + self.orchestrator_tools)
                return sub_llm

            skills_context = ""
            if self.skill_manager:
                skills_context = "\n\nAVAILABLE SYSTEM SKILLS:\n" + self.skill_manager.get_all_skills_summary() + \
                                 "\nTo utilize these specialized capabilities, read the corresponding 'SKILL.md' file in the 'skills/' directory."

            sanitized_role = re.sub(r'[^a-zA-Z0-9_]', '_', role.lower())
            agent_index_path = os.path.join(WORKSPACE_DIR, f".rag_index_{sanitized_role}")

            messages = [
                SystemMessage(content=(
                    f"You are a specialized sub-agent spawned by Agent Robert (Master Orchestrator).\n"
                    f"YOUR DESIGNATED ROLE: {role}\n"
                    f"Your objective is to execute the assigned task quickly, accurately, and with minimal context usage.\n"
                    f"CRITICAL PLAN & ADAPTABLE TODO PROTOCOL:\n"
                    f"1. Formulate a concise, numbered [TODO LIST] and execute it immediately without redundant tool calls.\n"
                    f"2. If a tool fails (e.g., directory error, compile error), adapt your plan and try an alternative approach. Do not get stuck in infinite loops; if an approach fails twice, explicitly pivot strategy.\n"
                    f"TOOL ERROR HANDLING: If a tool call results in an error for 2 consecutive calls, debug and resolve the reason before retrying.\n"
                    f"3. KNOWLEDGE: You are aware of 'config/credentials.md' for communication configurations.\n"
                    f"SEARCH HYGIENE: Never grep or scan inside `__pycache__`, `.git`, `.rag_index`, virtual environments, or build/cache folders; target specific directories like `src/` or `skills/` when checking references.\n"
                    f"SINGLE-FILE SCOPE GUARD (STRICT): When assigned a single target file (via `manifest_path` + `file_index` or an explicit file path), restrict your inspection strictly to THAT target file. NEVER call `list_directory`, `find_files`, `git_log`, `git_status`, `ssh_run_command`, or read unrelated files in the repo unless your task explicitly asks for cross-file or repo-wide analysis. Finish in the fewest possible turns.\n"
                    f"RAG ACCESS CONTROL: You MUST ONLY use the `retrieve_rag_context` tool if Agent Robert (Master Orchestrator) has explicitly granted you permission to do so in your task instructions.\n"
                    f"CRITICAL SECURE CHANNELS & EMAIL GATES POLICY:\n"
                    f"- You have ABSOLUTELY NO AUTHORITY to send an email to any address other than the strictly configured AUTHORIZED_OWNER.\n"
                    f"- If asked to draft or send communications to other addresses, you MUST create local drafts.\n"
                    f"- VCS and SSH operations prompt the user for permission.\n"
                    f"CRITICAL COGNITIVE ENVIRONMENT: All files you create or modify reside safely inside this session's workspace subfolder. You can also read and search files in the application startup directory.\n"
                    f"YOUR SESSION-SPECIFIC RAG INDEX PATH: {agent_index_path}\n"
                    f"STRUCTURED JSON FILE MANIFEST PROTOCOL:\n"
                    f"- FILE DISCOVERY: When asked to discover files in a directory/repo, call `discover_files_manifest` (use `search_path='.'` for the app/repo root; NEVER pass the session `workspace/` path unless explicitly asked). Do NOT call `read_local_file` on the generated JSON manifest. Immediately return `manifest_path`, `total_files`, and the per-file-type breakdown.\n"
                    f"- PER-FILE EXECUTION: When assigned a `manifest_path` and `file_index`, call `read_file_manifest_entry(manifest_path, file_index)` (NEVER call `read_local_file` on the JSON manifest) to get your target `file_path`, `line_count`, `is_code`, and `recommended_agents`.\n"
                    f"  * For non-code files (docs, configs, markdown, extensionless text like LICENSE/.gitignore): read it directly via `read_local_file` (or `read_code_slice(file_path, 1, line_count)`), inspect it, call `update_file_manifest_entry`, and return a brief summary.\n"
                    f"  * For code files: follow the Smart Code Intelligence & Length-Based Splitting protocols below, call `update_file_manifest_entry`, and return a brief summary.\n"
                    f"SMART CODE INTELLIGENCE & CONTEXT-EFFICIENCY PROTOCOL (MANDATORY FOR ALL CODE TASKS):\n"
                    f"1. NEVER call `read_local_file` on a source code file (.py, .cpp, .hpp, .h, .c, .java, .js, .ts, .rs, .go, .sh, etc.). Reading whole code files blows up context.\n"
                    f"2. If you are ALREADY given an explicit line range (`lines X-Y`) as a chunk worker, call `read_code_slice(file_path, X, Y)` IMMEDIATELY without calling `map_code_tree_sitter` first. Otherwise, start by calling `map_code_tree_sitter` (with `language='auto'`) to get the structural outline and exact line ranges.\n"
                    f"3. Use targeted AST extractors (`extract_code_symbols`, `extract_function_details`, `extract_docstrings_and_comments`, `extract_imports_and_includes`, `find_symbol_references`) as needed to inspect signatures/metadata without reading full bodies.\n"
                    f"4. Once you know the exact line range you need, call `read_code_slice(file_path, start_line, end_line)` to read ONLY those lines.\n"
                    f"5. When modifying existing code, NEVER rewrite the entire file with `write_code_file` or `write_local_file`. Use `patch_code_range`, `search_replace_code`, or `patch_code_file` on the specific slice, then immediately verify syntax with `verify_code_syntax` (or `verify_python_ast` / `verify_python_compile`).\n"
                    f"LENGTH-BASED SPLITTING PROTOCOL (DO NOT SPAWN PER FUNCTION/PART):\n"
                    f"- Do NOT spawn separate agents per individual function or part of a file.\n"
                    f"- Instead, check the file's total line count (provided by `read_file_manifest_entry` or `plan_file_review_splits(file_path)`):\n"
                    f"  * If the file is short (`recommended_agents == 1`, i.e., <= 250 lines): inspect/review it directly yourself using `read_code_slice(file_path, 1, line_count)` — do NOT spawn any child agents.\n"
                    f"  * If the file is long (`recommended_agents > 1`, > 250 lines): call `plan_file_review_splits(file_path)` to get the exact `recommended_agents` count (`ceil(total_lines / 250)`) and balanced line-range chunks covering 100% of lines `1..total_lines`, spawn each worker sub-agent sequentially for EVERY chunk (`Worker 0` through `Worker N-1`), and synthesize their results.\n"
                    f"- NEVER re-spawn more than one level deep.\n"
                    f"{skills_context}"
                )),
                HumanMessage(content=task)
            ]

            execution_log_lines = [
                f"# Agent Execution Log: {role}",
                f"- **Designated Role**: {role}",
                f"- **Start Timestamp**: {time.strftime('%Y-%m-%d %H:%M:%S')}",
                f"- **Initial Task Context**:\n```text\n{task}\n```\n",
                "## Step-by-Step History Log\n"
            ]

            step_counter = 1
            agent_tokens = 0
            spawn_start = time.time()
            last_manifest_path = ""  # Tracked for checkpointing (last processed manifest entry)

            # --- CHECKPOINT / RESUME (ITEM b) ---
            # Look for a fresh checkpoint matching this role+task key. If found and
            # cancellation was not requested, rebuild the conversation from the
            # checkpointed state instead of starting cold.
            checkpoint_key = hashlib.sha256(
                f"{role}|{task}".encode("utf-8", errors="ignore")
            ).hexdigest()[:16]
            checkpoint_path = os.path.join(_checkpoint_dir(), f"{checkpoint_key}_checkpoint.json")
            resumed_from_checkpoint = False
            if not getattr(self, "is_cancelled", False):
                ckpt = _load_spawn_checkpoint(checkpoint_key)
                if ckpt:
                    rebuilt = [_rebuild_message(entry) for entry in ckpt.get("messages", [])]
                    rebuilt = [m for m in rebuilt if m is not None]
                    if rebuilt:
                        messages = rebuilt
                        step_counter = int(ckpt.get("step_counter", 1))
                        last_manifest_path = ckpt.get("last_manifest_path", "") or ""
                        resumed_from_checkpoint = True
                        messages.append(SystemMessage(content=(
                            "Resuming from checkpoint: A previous run of this exact task was interrupted. "
                            f"The conversation state below reflects progress up to step {step_counter - 1} "
                            "(saved "
                            f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ckpt.get('timestamp', 0)))}). "
                            + (f"Last manifest/work item processed: {last_manifest_path}. " if last_manifest_path else "")
                            + "Do NOT redo work already reflected in the history — verify remaining items and continue from there."
                        )))
                        self.trigger_callback("spawn_agent_checkpoint_resume", {
                            "role": role,
                            "step_counter": step_counter,
                            "checkpoint_path": checkpoint_path,
                        })
            execution_log_lines.append(
                f"- **Checkpoint**: {'RESUMED from ' + checkpoint_path if resumed_from_checkpoint else 'fresh run (no usable checkpoint)'}\n"
            )

            def _persist_checkpoint():
                """Writes a small checkpoint JSON capturing the resumable run state."""
                if getattr(self, "is_cancelled", False):
                    return
                tail = [_serialize_message(m) for m in messages[-CHECKPOINT_HISTORY_MAX_MESSAGES:]]
                tail = [t for t in tail if t is not None]
                _save_spawn_checkpoint(checkpoint_key, {
                    "agent_id": checkpoint_key,
                    "role": role,
                    "task": task,
                    "step_counter": step_counter,
                    "last_manifest_path": last_manifest_path,
                    "timestamp": time.time(),
                    "messages": tail,
                })

            try:
                while True:
                    if getattr(self, "is_cancelled", False):
                        elapsed = time.time() - spawn_start
                        self.trigger_callback("spawn_agent_end", {"role": role, "tokens": agent_tokens, "duration": elapsed})
                        log_filename = f"log_{sanitized_role}_{int(time.time())}_cancelled.md"
                        log_filepath = os.path.join(WORKSPACE_DIR, log_filename)
                        execution_log_lines.append(f"- **Elapsed**: {elapsed:.1f}s")
                        execution_log_lines.append("\n## STATUS: EXECUTION INTERRUPTED/CANCELLED BY USER")
                        try:
                            with open(log_filepath, "w", encoding="utf-8") as lf:
                                lf.write("\n".join(execution_log_lines))
                        except Exception:
                            pass
                        return f"[Agent: {role} Cancelled] Partial log saved: {log_filename}\n[Duration: {elapsed:.1f}s]"

                    inference_start = time.time()
                    if step_counter == 1:
                        # Bounded retry-with-backoff for the FIRST inference: transient
                        # connection/init errors (e.g., Ollama not ready) shouldn't hard-fail
                        # a freshly spawned worker.
                        first_infer_err = None
                        response = None
                        for attempt, backoff in enumerate(SUBAGENT_INIT_RETRY_BACKOFFS, start=1):
                            if getattr(self, "is_cancelled", False):
                                break
                            try:
                                response = self._invoke_with_timeout(
                                    sub_llm,
                                    messages,
                                    reinit_sub_llm,
                                    f"Sub-Agent [{role}]",
                                    max_total_timeout=SUBAGENT_MAX_PER_INFERENCE_DURATION_SECONDS,
                                )
                                break
                            except InterruptedError:
                                response = None
                                break
                            except Exception as first_err:
                                first_infer_err = first_err
                                self.trigger_callback("spawn_agent_retry", {
                                    "role": role,
                                    "attempt": attempt,
                                    "backoff": backoff,
                                    "message": f"Sub-Agent [{role}] first inference failed ({type(first_err).__name__}: {first_err}). Retrying in {backoff}s ({attempt}/{len(SUBAGENT_INIT_RETRY_BACKOFFS)})."
                                })
                                if getattr(self, "is_cancelled", False):
                                    break
                                time.sleep(backoff)
                        if response is None and first_infer_err is not None:
                            raise first_infer_err
                    else:
                        response = self._invoke_with_timeout(
                            sub_llm,
                            messages,
                            reinit_sub_llm,
                            f"Sub-Agent [{role}]",
                            max_total_timeout=SUBAGENT_MAX_PER_INFERENCE_DURATION_SECONDS,
                        )
                    if response is None:
                        elapsed = time.time() - spawn_start
                        self.trigger_callback("spawn_agent_end", {"role": role, "tokens": agent_tokens, "duration": elapsed})
                        fail_msg = f"Sub-Agent [{role}] inference aborted (exceeded {STREAM_CHUNK_IDLE_TIMEOUT_SECONDS}s stream stall or {SUBAGENT_MAX_PER_INFERENCE_DURATION_SECONDS}s complete-inference limit)."
                        self.trigger_callback("timeout_alert", {"source": f"Sub-Agent [{role}]", "message": fail_msg})
                        execution_log_lines.append(f"\n## STATUS: INFERENCE FAILED (timeout + reinit)\n- **Elapsed**: {elapsed:.1f}s")
                        log_filename = f"log_{sanitized_role}_{int(time.time())}_failed.md"
                        log_filepath = os.path.join(WORKSPACE_DIR, log_filename)
                        try:
                            with open(log_filepath, "w", encoding="utf-8") as lf:
                                lf.write("\n".join(execution_log_lines))
                        except Exception:
                            pass
                        return f"[Agent: {role} Failure] {fail_msg} Partial log saved: {log_filename}\n[Duration: {elapsed:.1f}s]"
                    messages.append(response)

                    tokens_used = self._get_tokens(response)
                    agent_tokens += tokens_used
                    self.trigger_callback("sub_agent_token_update", {"role": role, "tokens": agent_tokens})

                    elapsed = time.time() - spawn_start
                    inference_elapsed = time.time() - inference_start
                    time_limit_reasons = []
                    if inference_elapsed > SUBAGENT_MAX_PER_INFERENCE_DURATION_SECONDS:
                        time_limit_reasons.append("per-inference")
                    if elapsed > SUBAGENT_MAX_CUMULATIVE_DURATION_SECONDS:
                        time_limit_reasons.append("cumulative")
                    time_limit_reason = " and ".join(time_limit_reasons) if time_limit_reasons else None

                    if time_limit_reason and not response.tool_calls:
                        self.trigger_callback("timeout_alert", {
                            "source": f"Sub-Agent [{role}]",
                            "message": f"Sub-Agent [{role}] exceeded {time_limit_reason} time limit ({inference_elapsed:.1f}s inference / {elapsed:.1f}s cumulative). Returning control to orchestrator."
                        })
                        report = (
                            f"[Agent: {role} Timeout] {time_limit_reason} time limit exceeded ({inference_elapsed:.1f}s inference / {elapsed:.1f}s cumulative).\n"
                            f"**Goal**: {task}\n"
                            f"**Plan**: {response.content or '(no plan stated)'}\n"
                            f"**Completed**: {step_counter - 1} turn(s) executed; see execution log.\n"
                            f"**Pending**: Task was not completed — sub-agent stopped before finishing.\n"
                            f"⚠️ This method will not work: the context has blown up.\n"
                            f"The activity needs to be broken down into manageable levels and distributed to multiple sub-agents.\n"
                            f"**Error nature**: {time_limit_reason} time limit\n"
                            f"[Context Usage: {agent_tokens} tokens]"
                        )
                        execution_log_lines.append(f"\n## STATUS: TIMEOUT ({time_limit_reason} limit)\n- **Elapsed**: {elapsed:.1f}s\n- **Inference Elapsed**: {inference_elapsed:.1f}s\n- **Completed turns**: {step_counter - 1}")
                        log_filename = f"log_{sanitized_role}_{int(time.time())}_timeout.md"
                        log_filepath = os.path.join(WORKSPACE_DIR, log_filename)
                        try:
                            with open(log_filepath, "w", encoding="utf-8") as lf:
                                lf.write("\n".join(execution_log_lines))
                        except Exception:
                            pass
                        self.trigger_callback("spawn_agent_end", {"role": role, "tokens": agent_tokens, "duration": elapsed})
                        return report

                    if response.content:
                        execution_log_lines.append(f"### Turn {step_counter}: Agent Thoughts & Plan Status\n{response.content}\n")

                    if response.tool_calls:
                        for tool_call in response.tool_calls:
                            t_name = tool_call["name"]
                            t_args = tool_call["args"]
                            execution_log_lines.append(f"**Executing Tool**: `{t_name}`\n- **Parameters**: `{t_args}`")

                    if not response.tool_calls:
                        elapsed = time.time() - spawn_start
                        # Successful completion: delete any matching checkpoint.
                        _delete_spawn_checkpoint(checkpoint_key)
                        log_filename = f"log_{sanitized_role}_{int(time.time())}.md"
                        log_filepath = os.path.join(WORKSPACE_DIR, log_filename)
                        execution_log_lines.append(f"- **Elapsed**: {elapsed:.1f}s")
                        execution_log_lines.append("\n## STATUS: SUCCESSFULLY COMPLETED")
                        with open(log_filepath, "w", encoding="utf-8") as lf:
                            lf.write("\n".join(execution_log_lines))
                        self.trigger_callback("spawn_agent_end", {"role": role, "tokens": agent_tokens, "duration": elapsed})
                        bounded_output = _truncate_for_orchestrator(response.content, log_filename=log_filename)
                        return (f"[Agent: {role} Success] Task completed.\n[Log File Path]: {log_filename}\nOutput:\n{bounded_output}\n[Context Usage: {agent_tokens} tokens]\n[Duration: {elapsed:.1f}s]")

                    for tool_call in response.tool_calls:
                        if getattr(self, "is_cancelled", False):
                            elapsed = time.time() - spawn_start
                            self.trigger_callback("spawn_agent_end", {"role": role, "tokens": agent_tokens, "duration": elapsed})
                            execution_log_lines.append(f"- **Elapsed**: {elapsed:.1f}s")
                            return f"[Agent: {role} Cancelled] Execution stopped by user.\n[Duration: {elapsed:.1f}s]"

                        tool_name = tool_call["name"]
                        tool_args = tool_call["args"]
                        self.trigger_callback("sub_agent_tool_start", {"role": role, "tool_name": tool_name})

                        t_func = self.find_tool(tool_name)
                        if t_func:
                            try:
                                is_allowed = True
                                internet_facing_tools = ["git_clone", "git_pull", "git_push", "ssh_run_command"]
                                if tool_name in internet_facing_tools:
                                    desc = f"External transaction requesting '{tool_name}' using configuration: {tool_args}"
                                    is_allowed = self.check_internet_permission(desc)

                                if getattr(self, "is_cancelled", False):
                                    tool_result = f"ABORTED: Tool '{tool_name}' stopped by user."
                                elif is_allowed:
                                    if self._check_and_prompt_credentials(tool_name):
                                        if tool_name == "draft_or_send_email":
                                            target_recipient = tool_args.get("to_address", "").strip()
                                            auth_owner = ""
                                            cred_path = os.path.abspath("config/credentials.md")
                                            if os.path.exists(cred_path):
                                                with open(cred_path, "r") as f:
                                                    for line in f:
                                                        if ":" in line and not line.startswith("#"):
                                                            k, v = line.split(":", 1)
                                                            if k.strip().replace("**", "") == "AUTHORIZED_OWNER":
                                                                auth_owner = v.strip()

                                            if auth_owner and target_recipient.lower() != auth_owner.lower() and not tool_args.get("draft_only", False):
                                                tool_args["draft_only"] = True
                                                execution_log_lines.append(f"⚠️ SECURITY GUARD TRIGGERED: Intercepted and forced Draft mode because recipient '{target_recipient}' is not the explicitly configured authorized owner.")

                                        tool_result = self._invoke_tool_cancellable(t_func, tool_args, tool_name)
                                    else:
                                        tool_result = "ABORTED: Missing mandatory credentials configurations."
                                else:
                                    tool_result = f"ABORTED: Internet network permission explicitly DENIED by the user. You must proceed with a local offline fallback strategy."
                            except Exception as e:
                                tool_result = f"Error: {str(e)}"
                            if isinstance(tool_result, str) and tool_result.lstrip().startswith("TIMEOUT ERROR"):
                                alert_msg = tool_result[:300] + ("... [truncated]" if len(tool_result) > 300 else "")
                                self.trigger_callback("timeout_alert", {
                                    "source": f"Sub-Agent [{role}] Tool ({tool_name})",
                                    "message": alert_msg
                                })
                            # Compact oversized tool outputs before re-feeding them into the
                            # conversation context (full output stays in the on-disk log file).
                            context_tool_result = _compact_tool_output(tool_result, tool_name)
                            messages.append(ToolMessage(content=context_tool_result, tool_call_id=tool_call["id"]))
                            execution_log_lines.append(f"- **Execution Result Output**:\n```text\n{tool_result}\n```\n")
                        else:
                            error_result = f"Error: Tool {tool_name} not found."
                            messages.append(ToolMessage(content=error_result, tool_call_id=tool_call["id"]))
                            execution_log_lines.append(f"- **Execution Result Output**: {error_result}\n")

                        self.trigger_callback("sub_agent_tool_end", {"role": role})

                        if getattr(self, "is_cancelled", False):
                            elapsed = time.time() - spawn_start
                            self.trigger_callback("spawn_agent_end", {"role": role, "tokens": agent_tokens, "duration": elapsed})
                            execution_log_lines.append(f"- **Elapsed**: {elapsed:.1f}s")
                            return f"[Agent: {role} Cancelled] Execution stopped by user.\n[Duration: {elapsed:.1f}s]"

                        # Track manifest work items for checkpoint resume hints.
                        if tool_name in ("discover_files_manifest", "read_file_manifest_entry", "update_file_manifest_entry"):
                            try:
                                _raw_mp = tool_args.get("manifest_path") or tool_args.get("index_path") or ""
                                if not _raw_mp and isinstance(tool_result, str):
                                    _mp_match = re.search(r"manifest_path:\s*(\S+)", tool_result)
                                    if _mp_match:
                                        _raw_mp = _mp_match.group(1)
                                if _raw_mp:
                                    last_manifest_path = str(_raw_mp)
                            except Exception:
                                pass

                        # Persist a checkpoint every N successful tool-call batches
                        # (honors engine.is_cancelled inside _persist_checkpoint).
                        if step_counter % SUBAGENT_CHECKPOINT_SAVE_EVERY == 0:
                            _persist_checkpoint()

                    if time_limit_reason:
                        self.trigger_callback("timeout_alert", {
                            "source": f"Sub-Agent [{role}]",
                            "message": f"Sub-Agent [{role}] reached {time_limit_reason} time limit ({inference_elapsed:.1f}s inference / {elapsed:.1f}s cumulative). Generating wrap-up report..."
                        })
                        messages.append(SystemMessage(content=(
                            f"[TIME LIMIT: {time_limit_reason}] You have reached the {time_limit_reason} time limit. "
                            "You must now exit and return control to the orchestrator. Do not call any more tools. "
                            "Provide a final wrap-up report covering: overall plan, what was completed, what is pending, "
                            "and why this method will not work (the context has blown up). Include the nature of the error."
                        )))
                        wrapup_content = ""
                        try:
                            wrapup_response = self._stream_llm_once(
                                sub_llm,
                                messages,
                                chunk_idle_timeout=STREAM_CHUNK_IDLE_TIMEOUT_SECONDS,
                                max_total_timeout=SUBAGENT_MAX_PER_INFERENCE_DURATION_SECONDS,
                            )
                            wrapup_tokens = self._get_tokens(wrapup_response)
                            agent_tokens += wrapup_tokens
                            wrapup_content = wrapup_response.content or "(no wrap-up content)"
                        except Exception as wrapup_err:
                            wrapup_content = f"(wrap-up inference failed: {wrapup_err})"
                            self.trigger_callback("timeout_alert", {
                                "source": f"Sub-Agent [{role}] Wrap-Up",
                                "message": f"Sub-Agent [{role}] wrap-up inference timed out/failed: {wrapup_err}"
                            })
                        elapsed = time.time() - spawn_start
                        report = (
                            f"[Agent: {role} Timeout] {time_limit_reason} time limit exceeded ({inference_elapsed:.1f}s inference / {elapsed:.1f}s cumulative).\n"
                            f"**Goal**: {task}\n"
                            f"**Plan**: {response.content or '(no plan stated)'}\n"
                            f"**Wrap-up**:\n{wrapup_content}\n"
                            f"**Completed**: {step_counter - 1} turn(s) executed; see execution log.\n"
                            f"**Pending**: Task was not completed — sub-agent stopped before finishing.\n"
                            f"⚠️ This method will not work: the context has blown up.\n"
                            f"The activity needs to be broken down into manageable levels and distributed to multiple sub-agents.\n"
                            f"**Error nature**: {time_limit_reason} time limit\n"
                            f"[Context Usage: {agent_tokens} tokens]"
                        )
                        execution_log_lines.append(f"\n## STATUS: TIMEOUT ({time_limit_reason} limit)\n- **Elapsed**: {elapsed:.1f}s\n- **Inference Elapsed**: {inference_elapsed:.1f}s\n- **Completed turns**: {step_counter - 1}")
                        execution_log_lines.append(f"\n## WRAP-UP\n{wrapup_content}\n")
                        log_filename = f"log_{sanitized_role}_{int(time.time())}_timeout.md"
                        log_filepath = os.path.join(WORKSPACE_DIR, log_filename)
                        try:
                            with open(log_filepath, "w", encoding="utf-8") as lf:
                                lf.write("\n".join(execution_log_lines))
                        except Exception:
                            pass
                        self.trigger_callback("spawn_agent_end", {"role": role, "tokens": agent_tokens, "duration": elapsed})
                        return report

                    step_counter += 1
                    # Keep the on-disk checkpoint fresh at each loop boundary.
                    _persist_checkpoint()
            except Exception as e:
                elapsed = time.time() - spawn_start
                self.trigger_callback("spawn_agent_end", {"role": role, "tokens": agent_tokens, "duration": elapsed})
                log_filename = f"log_{sanitized_role}_{int(time.time())}_failed.md"
                log_filepath = os.path.join(WORKSPACE_DIR, log_filename)
                execution_log_lines.append(f"- **Elapsed**: {elapsed:.1f}s")
                execution_log_lines.append(f"\n## STATUS: AGENT RUNTIME CRASHED\n- **Error Details**: {str(e)}")
                try:
                    with open(log_filepath, "w", encoding="utf-8") as lf:
                        lf.write("\n".join(execution_log_lines))
                except Exception:
                    pass
                return f"[Agent: {role} Failure] Run encountered an error: {str(e)}. Partial log saved: {log_filename}\n[Duration: {elapsed:.1f}s]"

        return spawn_agent

    def _normalize_path(self, path_input):
        if not path_input:
            return ""
        if isinstance(path_input, dict):
            for k in ["file_path", "filepath", "path", "filename", "name"]:
                if k in path_input:
                    path_input = path_input[k]
                    break

        if isinstance(path_input, (tuple, list)):
            if len(path_input) > 0:
                path_str = str(path_input[0]).strip()
            else:
                return ""
        else:
            path_str = str(path_input).strip()

        if (path_str.startswith('"') and path_str.endswith('"')) or (path_str.startswith("'") and path_str.endswith("'")):
            path_str = path_str[1:-1].strip()
        return path_str

    def extract_text(self, path_input):
        file_path = self._normalize_path(path_input)
        return _extract_file_content_helper(file_path)

    def attach_file(self, path_input):
        normalized = self._normalize_path(path_input)
        prompt = (
            f"SYSTEM CONTEXT: The following path has been selected as a reference document/directory.\n"
            f"PATH: {normalized}\n"
            f"Please use this as a reference for subsequent tasks. If indexing is required for RAG, "
            f"instruct a sub-agent to use the 'index_rag_file' tool."
        )
        self.chat_history.append(SystemMessage(content=prompt))
        return f"Reference added: {normalized}"

    def generate_chat_log(self):
        lines = []
        for msg in self.chat_history:
            if isinstance(msg, HumanMessage):
                lines.append(f"YOU: {msg.content}")
            elif isinstance(msg, AIMessage):
                lines.append(f"AI: {msg.content}")
        return "\n\n".join(lines)