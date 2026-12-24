import os
import ast
import re
import math
import shutil
import subprocess
import py_compile
import traceback
from typing import Optional
from langchain_core.tools import tool

WORKSPACE_DIR = os.path.abspath(os.environ.get("AGENT_WORKSPACE", "workspace"))
APP_START_DIR = os.path.abspath(os.environ.get("APP_START_DIR", os.getcwd()))

EXT_TO_LANG = {
    ".py": "python",
    ".pyw": "python",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".hxx": "cpp",
    ".h": "cpp",
    ".c": "c",
    ".java": "java",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".rs": "rust",
    ".go": "go",
    ".sh": "bash",
    ".bash": "bash",
    ".v": "verilog",
    ".vh": "verilog",
    ".sv": "verilog",
    ".vhdl": "vhdl",
    ".vhd": "vhdl",
    ".tcl": "tcl",
    ".pl": "perl",
}


def _resolve_code_path(file_path: str) -> str:
    """Resolves a code path against the isolated workspace first, falling back to app start dir."""
    if isinstance(file_path, dict):
        file_path = file_path.get("file_path", file_path.get("filepath", file_path.get("path", str(file_path))))
    cleaned = str(file_path).strip().strip("'").strip('"')
    if not cleaned:
        return cleaned
    if os.path.isabs(cleaned):
        return cleaned
    ws = os.path.abspath(os.environ.get("AGENT_WORKSPACE", WORKSPACE_DIR))
    ws_path = os.path.abspath(os.path.join(ws, cleaned))
    if os.path.exists(ws_path):
        return ws_path
    start_path = os.path.abspath(os.path.join(APP_START_DIR, cleaned))
    if os.path.exists(start_path):
        return start_path
    return ws_path


def _detect_language(file_path: str, language: Optional[str] = None) -> str:
    if language and str(language).strip() and str(language).strip().lower() != "auto":
        lang = str(language).strip().lower()
        if lang == "c++":
            return "cpp"
        return lang
    ext = os.path.splitext(file_path)[1].lower()
    return EXT_TO_LANG.get(ext, "python")


def _get_ts_parser(language: str):
    from tree_sitter import Parser
    import tree_sitter_language_pack as tslp
    lang_instance = tslp.get_language(language)
    return Parser(lang_instance)


def _node_text(source_bytes: bytes, node) -> str:
    return source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def _extract_identifier_name(source_bytes: bytes, node) -> str:
    """Recursively locates the primary identifier / declarator name for Python, C++, Java, JS/TS, Rust, Go."""
    if node is None:
        return "Unknown"

    if node.type in (
        "identifier",
        "field_identifier",
        "type_identifier",
        "namespace_identifier",
        "destructor_name",
        "operator_name",
    ):
        return _node_text(source_bytes, node)

    if node.type == "qualified_identifier":
        return _node_text(source_bytes, node)

    if node.type in (
        "function_declarator",
        "pointer_declarator",
        "reference_declarator",
        "array_declarator",
        "init_declarator",
        "parenthesized_declarator",
    ):
        declarator = node.child_by_field_name("declarator")
        if declarator is not None:
            return _extract_identifier_name(source_bytes, declarator)

    name_field = node.child_by_field_name("name")
    if name_field is not None:
        return _extract_identifier_name(source_bytes, name_field)

    declarator_field = node.child_by_field_name("declarator")
    if declarator_field is not None:
        return _extract_identifier_name(source_bytes, declarator_field)

    for child in node.children:
        if child.type in (
            "identifier",
            "field_identifier",
            "type_identifier",
            "namespace_identifier",
            "qualified_identifier",
            "destructor_name",
            "operator_name",
        ):
            return _node_text(source_bytes, child)
        if child.type in ("function_declarator", "pointer_declarator", "reference_declarator", "init_declarator"):
            found = _extract_identifier_name(source_bytes, child)
            if found != "Unknown":
                return found

    return "Unknown"


def _extract_signature_line(source_lines: list[str], node) -> str:
    """Extracts the header/signature text of a declaration up to ':' or '{' or ';'."""
    start_row = node.start_point[0]
    end_row = min(len(source_lines) - 1, start_row + 6)
    collected = []
    for r in range(start_row, end_row + 1):
        line = source_lines[r].strip()
        collected.append(line)
        if line.endswith(":") or "{" in line or line.endswith(";"):
            break
    sig = " ".join(collected)
    if "{" in sig:
        sig = sig.split("{", 1)[0].strip()
    return sig


def _extract_parameters_text(source_bytes: bytes, node) -> str:
    """Extracts the parameter list node text from a function/method AST node."""
    params = node.child_by_field_name("parameters")
    if params is not None:
        return _node_text(source_bytes, params)

    stack = list(node.children)
    while stack:
        curr = stack.pop(0)
        if curr.type in ("parameters", "parameter_list", "formal_parameters"):
            return _node_text(source_bytes, curr)
        if curr.type in (
            "function_declarator",
            "pointer_declarator",
            "reference_declarator",
            "parenthesized_declarator",
        ):
            stack.extend(curr.children)
    return "()"


def _extract_return_type(source_bytes: bytes, node) -> str:
    ret = node.child_by_field_name("return_type")
    if ret is not None:
        return _node_text(source_bytes, ret).lstrip("->:").strip()
    t_node = node.child_by_field_name("type")
    if t_node is not None:
        return _node_text(source_bytes, t_node).strip()
    return ""


def _extract_docstring_from_node(source_bytes: bytes, node, source_lines: list[str], language: str) -> str:
    """Extracts Python docstring or preceding C/C++/Java/JS doc comment for a symbol node."""
    if language == "python":
        body = node.child_by_field_name("body")
        if body and body.children:
            first_stmt = body.children[0]
            if first_stmt.type == "expression_statement" and first_stmt.children:
                expr = first_stmt.children[0]
                if expr.type == "string":
                    raw = _node_text(source_bytes, expr).strip()
                    for q in ('"""', "'''", '"', "'"):
                        if raw.startswith(q) and raw.endswith(q) and len(raw) >= 2 * len(q):
                            return raw[len(q):-len(q)].strip()
                    return raw
        return ""

    start_row = node.start_point[0]
    comments = []
    r = start_row - 1
    in_block = False
    while r >= 0:
        line = source_lines[r].strip()
        if not line:
            if comments:
                break
            r -= 1
            continue
        if line.endswith("*/"):
            in_block = True
            comments.append(line)
            if line.startswith("/*"):
                in_block = False
                break
            r -= 1
            continue
        if in_block:
            comments.append(line)
            if line.startswith("/*"):
                in_block = False
                break
            r -= 1
            continue
        if line.startswith(("//", "#", "--")):
            comments.append(line)
            r -= 1
            continue
        break
    comments.reverse()
    return "\n".join(comments)


CLASS_NODE_TYPES = {
    "class_definition",
    "class_specifier",
    "struct_specifier",
    "union_specifier",
    "enum_specifier",
    "class_declaration",
    "interface_declaration",
    "struct_item",
    "enum_item",
    "trait_item",
    "impl_item",
    "namespace_definition",
}

FUNC_NODE_TYPES = {
    "function_definition",
    "function_declaration",
    "method_definition",
    "method_declaration",
    "function_item",
    "constructor_declaration",
    "destructor_declaration",
}

DECL_NODE_TYPES = {
    "declaration",
    "field_declaration",
    "type_definition",
    "type_alias_declaration",
    "template_declaration",
}

IMPORT_NODE_TYPES = {
    "import_statement",
    "import_from_statement",
    "preproc_include",
    "using_declaration",
    "import_declaration",
    "use_declaration",
}


def _collect_ast_symbols(source_code: str, language: str) -> list[dict]:
    """Parses source code with Tree-sitter and returns structured symbol descriptors."""
    parser = _get_ts_parser(language)
    source_bytes = source_code.encode("utf-8", errors="replace")
    source_lines = source_code.splitlines()
    tree = parser.parse(source_bytes)
    root = tree.root_node

    symbols = []

    def walk(node, scope_stack: list[str]):
        ntype = node.type

        if ntype == "template_declaration":
            for child in node.children:
                if child.type in CLASS_NODE_TYPES or child.type in FUNC_NODE_TYPES:
                    walk(child, scope_stack)
                    return

        if ntype in CLASS_NODE_TYPES:
            name = _extract_identifier_name(source_bytes, node)
            kind = "Namespace" if ntype == "namespace_definition" else (
                "Struct" if "struct" in ntype else (
                    "Enum" if "enum" in ntype else "Class"
                )
            )
            qualified = "::".join(scope_stack + [name]) if scope_stack else name
            symbols.append({
                "kind": kind,
                "name": name,
                "qualified_name": qualified,
                "start_line": node.start_point[0] + 1,
                "end_line": node.end_point[0] + 1,
                "signature": _extract_signature_line(source_lines, node),
                "parameters": "",
                "return_type": "",
                "docstring": _extract_docstring_from_node(source_bytes, node, source_lines, language),
                "depth": len(scope_stack),
            })
            next_scope = scope_stack + ([name] if name != "Unknown" else [])
            for child in node.children:
                walk(child, next_scope)
            return

        if ntype in FUNC_NODE_TYPES:
            name = _extract_identifier_name(source_bytes, node)
            kind = "Method" if scope_stack else "Function"
            qualified = f"{'.'.join(scope_stack)}.{name}" if (scope_stack and language == "python") else (
                f"{'::'.join(scope_stack)}::{name}" if scope_stack else name
            )
            symbols.append({
                "kind": kind,
                "name": name,
                "qualified_name": qualified,
                "start_line": node.start_point[0] + 1,
                "end_line": node.end_point[0] + 1,
                "signature": _extract_signature_line(source_lines, node),
                "parameters": _extract_parameters_text(source_bytes, node),
                "return_type": _extract_return_type(source_bytes, node),
                "docstring": _extract_docstring_from_node(source_bytes, node, source_lines, language),
                "depth": len(scope_stack),
            })
            next_scope = scope_stack + ([name] if name != "Unknown" else [])
            for child in node.children:
                walk(child, next_scope)
            return

        if ntype in ("declaration", "field_declaration") and language in ("c", "cpp"):
            text_one_line = " ".join(_node_text(source_bytes, node).split())
            has_func_decl = any(
                c.type in ("function_declarator", "pointer_declarator", "reference_declarator")
                for c in node.children
            )
            if has_func_decl and "(" in text_one_line and text_one_line.endswith(";"):
                name = _extract_identifier_name(source_bytes, node)
                qualified = f"{'::'.join(scope_stack)}::{name}" if scope_stack else name
                symbols.append({
                    "kind": "Declaration",
                    "name": name,
                    "qualified_name": qualified,
                    "start_line": node.start_point[0] + 1,
                    "end_line": node.end_point[0] + 1,
                    "signature": text_one_line.rstrip(";").strip(),
                    "parameters": _extract_parameters_text(source_bytes, node),
                    "return_type": _extract_return_type(source_bytes, node),
                    "docstring": _extract_docstring_from_node(source_bytes, node, source_lines, language),
                    "depth": len(scope_stack),
                })
                return

        for child in node.children:
            walk(child, scope_stack)

    walk(root, [])
    return symbols


@tool
def verify_python_ast(file_path: str) -> str:
    """Verifies Python code syntax using ast.parse(). Use this after patching a file to ensure syntax remains valid."""
    resolved = _resolve_code_path(file_path)
    try:
        if not os.path.exists(resolved):
            return f"ERROR: File not found at {resolved}"

        with open(resolved, "r", encoding="utf-8") as f:
            source = f.read()

        ast.parse(source)
        return f"SUCCESS: {resolved} parsed successfully with no syntax errors. The patch is syntactically sound."
    except SyntaxError:
        return f"SYNTAX ERROR in {resolved}:\n{traceback.format_exc()}\nPlease review and fix the syntax."
    except Exception as e:
        return f"ERROR reading or parsing {resolved}: {str(e)}"


@tool
def verify_python_compile(file_path: str) -> str:
    """Verifies Python code by attempting to compile it to bytecode using py_compile. Use for deep verification."""
    resolved = _resolve_code_path(file_path)
    try:
        if not os.path.exists(resolved):
            return f"ERROR: File not found at {resolved}"

        py_compile.compile(resolved, doraise=True)
        return f"SUCCESS: {resolved} compiled successfully into bytecode."
    except py_compile.PyCompileError as e:
        return f"COMPILE ERROR in {resolved}:\n{str(e)}\nThe code contains compilation errors."
    except Exception as e:
        return f"ERROR compiling {resolved}: {str(e)}"


@tool
def verify_code_syntax(file_path: str, language: str = "auto") -> str:
    """Verifies syntax of Python, C, C++, or Shell source files without full execution.
    Uses ast.parse + py_compile for Python, g++/clang++ -fsyntax-only for C/C++, and bash -n for shell scripts."""
    resolved = _resolve_code_path(file_path)
    if not os.path.exists(resolved):
        return f"ERROR: File not found at {resolved}"

    lang = _detect_language(resolved, language)
    try:
        if lang == "python":
            with open(resolved, "r", encoding="utf-8") as f:
                source = f.read()
            ast.parse(source)
            py_compile.compile(resolved, doraise=True)
            return f"SUCCESS: Python file '{resolved}' passed AST and bytecode compilation checks."

        if lang in ("cpp", "c"):
            compiler = None
            candidates = ["g++", "clang++"] if lang == "cpp" else ["gcc", "clang", "g++"]
            for c in candidates:
                if shutil.which(c):
                    compiler = c
                    break
            if not compiler:
                return f"WARNING: No C/C++ compiler ({', '.join(candidates)}) found on PATH to syntax-check '{resolved}'."
            std_flag = "-std=c++17" if lang == "cpp" else "-std=c11"
            cmd = [compiler, "-fsyntax-only", std_flag, "-Wall", resolved]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if res.returncode == 0:
                return f"SUCCESS: {lang.upper()} file '{resolved}' passed '{compiler} -fsyntax-only' with zero errors."
            return f"SYNTAX/COMPILE ERROR in '{resolved}' ({compiler}):\n{res.stderr.strip()}"

        if lang == "bash":
            res = subprocess.run(["bash", "-n", resolved], capture_output=True, text=True, timeout=30)
            if res.returncode == 0:
                return f"SUCCESS: Shell script '{resolved}' passed 'bash -n' syntax check."
            return f"SYNTAX ERROR in '{resolved}':\n{res.stderr.strip()}"

        parser = _get_ts_parser(lang)
        with open(resolved, "rb") as f:
            data = f.read()
        tree = parser.parse(data)
        if tree.root_node.has_error:
            return f"SYNTAX ERROR: Tree-sitter detected syntax error nodes in '{resolved}' ({lang})."
        return f"SUCCESS: Tree-sitter parsed '{resolved}' ({lang}) with zero syntax error nodes."
    except SyntaxError:
        return f"SYNTAX ERROR in {resolved}:\n{traceback.format_exc()}"
    except py_compile.PyCompileError as e:
        return f"COMPILE ERROR in {resolved}:\n{str(e)}"
    except Exception as e:
        return f"ERROR verifying syntax for '{resolved}': {str(e)}"


@tool
def map_code_tree_sitter(file_path: str, language: str = "auto") -> str:
    """Maps a code file using Tree-sitter to extract classes, structs, functions, methods, declarations, and line ranges without reading the whole file body.
    Supports Python, C, C++, Java, JavaScript, TypeScript, Rust, Go, Bash, and more (use language='auto' to detect from file extension).
    Each returned line includes '<kind>: <name> (lines <start>-<end>)' plus signature preview so callers can parse line ranges directly for targeted reads or length-based chunk splitting."""
    try:
        import tree_sitter_language_pack  # noqa: F401
        from tree_sitter import Parser  # noqa: F401
    except ImportError:
        return "ERROR: 'tree_sitter' or 'tree_sitter_language_pack' not installed. Please run 'pip install tree-sitter tree-sitter-language-pack' first."

    resolved = _resolve_code_path(file_path)
    if not os.path.exists(resolved):
        return f"ERROR: File not found at {resolved}"

    lang = _detect_language(resolved, language)
    try:
        with open(resolved, "r", encoding="utf-8", errors="replace") as f:
            source_code = f.read()

        total_lines = len(source_code.splitlines())
        symbols = _collect_ast_symbols(source_code, lang)

        if not symbols:
            return f"Mapped {resolved} (language={lang}, total_lines={total_lines}): File parsed, but no classes, functions, or declarations were found."

        lines_out = [f"Code Architecture Map for {resolved} (language={lang}, total_lines={total_lines}):"]
        for sym in symbols:
            indent = "  " * sym["depth"]
            sig_preview = f" | sig: `{sym['signature']}`" if sym["signature"] else ""
            lines_out.append(
                f"{indent}{sym['kind']}: {sym['qualified_name']} (lines {sym['start_line']}-{sym['end_line']}){sig_preview}"
            )
        return "\n".join(lines_out)
    except Exception as e:
        return f"ERROR mapping {resolved} with Tree-sitter (language={lang}): {str(e)}"


@tool
def extract_code_symbols(file_path: str, symbol_type: str = "all", language: str = "auto") -> str:
    """Extracts a structured inventory of functions, methods, classes, structs, or declarations with their line numbers and parameter signatures.
    Parameters:
    - file_path: Path to source file.
    - symbol_type: Filter by 'all', 'functions', 'classes', or 'declarations'.
    - language: Language name or 'auto' (default)."""
    resolved = _resolve_code_path(file_path)
    if not os.path.exists(resolved):
        return f"ERROR: File not found at {resolved}"

    lang = _detect_language(resolved, language)
    filter_mode = str(symbol_type).strip().lower()
    try:
        with open(resolved, "r", encoding="utf-8", errors="replace") as f:
            source_code = f.read()

        symbols = _collect_ast_symbols(source_code, lang)
        filtered = []
        for s in symbols:
            k = s["kind"].lower()
            if filter_mode in ("function", "functions", "methods") and k not in ("function", "method"):
                continue
            if filter_mode in ("class", "classes", "structs") and k not in ("class", "struct", "enum", "namespace"):
                continue
            if filter_mode in ("declaration", "declarations") and k != "declaration":
                continue
            filtered.append(s)

        if not filtered:
            return f"No symbols matching filter '{symbol_type}' found in {resolved} ({lang})."

        out = [f"Extracted Symbols ({symbol_type}) in {resolved} [{lang}]:"]
        for s in filtered:
            params_part = f" | args: {s['parameters']}" if s["parameters"] else ""
            ret_part = f" | returns: {s['return_type']}" if s["return_type"] else ""
            out.append(
                f"- [{s['kind']}] {s['qualified_name']} (lines {s['start_line']}-{s['end_line']}){params_part}{ret_part}"
            )
        return "\n".join(out)
    except Exception as e:
        return f"ERROR extracting symbols from {resolved}: {str(e)}"


@tool
def extract_function_details(file_path: str, function_name: str = "", language: str = "auto") -> str:
    """Extracts detailed function/method metadata: exact line range, arguments/parameters, return type annotation, signature, and docstring.
    If function_name is empty, returns details for ALL functions/methods in the file; otherwise filters to matching function/method names."""
    resolved = _resolve_code_path(file_path)
    if not os.path.exists(resolved):
        return f"ERROR: File not found at {resolved}"

    lang = _detect_language(resolved, language)
    target = str(function_name).strip()
    try:
        with open(resolved, "r", encoding="utf-8", errors="replace") as f:
            source_code = f.read()

        symbols = _collect_ast_symbols(source_code, lang)
        funcs = [s for s in symbols if s["kind"] in ("Function", "Method", "Declaration")]
        if target:
            funcs = [
                s for s in funcs
                if s["name"] == target or s["qualified_name"] == target or s["qualified_name"].endswith(f".{target}") or s["qualified_name"].endswith(f"::{target}")
            ]

        if not funcs:
            return f"No matching function/method '{target}' found in {resolved} ({lang})."

        blocks = [f"Function Details for {resolved} [{lang}]:"]
        for s in funcs:
            doc_str = s["docstring"] if s["docstring"] else "(none)"
            blocks.append(
                f"### {s['qualified_name']} ({s['kind']}, lines {s['start_line']}-{s['end_line']})\n"
                f"- Signature: `{s['signature']}`\n"
                f"- Arguments: `{s['parameters']}`\n"
                f"- Return Type: `{s['return_type'] or 'unspecified'}`\n"
                f"- Docstring/Comments:\n{doc_str}"
            )
        return "\n\n".join(blocks)
    except Exception as e:
        return f"ERROR extracting function details from {resolved}: {str(e)}"


@tool
def extract_docstrings_and_comments(file_path: str, language: str = "auto") -> str:
    """Extracts the module docstring and all class/function docstrings or doc-comments with line ranges, without returning implementation bodies."""
    resolved = _resolve_code_path(file_path)
    if not os.path.exists(resolved):
        return f"ERROR: File not found at {resolved}"

    lang = _detect_language(resolved, language)
    try:
        with open(resolved, "r", encoding="utf-8", errors="replace") as f:
            source_code = f.read()

        source_bytes = source_code.encode("utf-8", errors="replace")
        parser = _get_ts_parser(lang)
        tree = parser.parse(source_bytes)
        root = tree.root_node

        entries = []

        if lang == "python" and root.children:
            first = root.children[0]
            if first.type == "expression_statement" and first.children and first.children[0].type == "string":
                raw = _node_text(source_bytes, first.children[0]).strip()
                entries.append(f"[Module Docstring] (lines {first.start_point[0]+1}-{first.end_point[0]+1}):\n{raw}")

        symbols = _collect_ast_symbols(source_code, lang)
        for s in symbols:
            if s["docstring"]:
                entries.append(
                    f"[{s['kind']}: {s['qualified_name']}] (lines {s['start_line']}-{s['end_line']}):\n{s['docstring']}"
                )

        if not entries:
            return f"No docstrings or structured doc-comments found in {resolved} ({lang})."

        return f"Docstrings & Doc-Comments in {resolved} [{lang}]:\n\n" + "\n\n---\n\n".join(entries)
    except Exception as e:
        return f"ERROR extracting docstrings from {resolved}: {str(e)}"


@tool
def extract_imports_and_includes(file_path: str, language: str = "auto") -> str:
    """Extracts all import statements (Python/JS/TS/Java/Rust/Go) or #include / using directives (C/C++) with line numbers."""
    resolved = _resolve_code_path(file_path)
    if not os.path.exists(resolved):
        return f"ERROR: File not found at {resolved}"

    lang = _detect_language(resolved, language)
    try:
        with open(resolved, "r", encoding="utf-8", errors="replace") as f:
            source_code = f.read()

        source_bytes = source_code.encode("utf-8", errors="replace")
        parser = _get_ts_parser(lang)
        tree = parser.parse(source_bytes)

        imports = []

        def walk(node):
            if node.type in IMPORT_NODE_TYPES:
                txt = " ".join(_node_text(source_bytes, node).split())
                imports.append(f"Line {node.start_point[0]+1}: {txt}")
                return
            for child in node.children:
                walk(child)

        walk(tree.root_node)

        if not imports:
            return f"No imports or #include directives found in {resolved} ({lang})."

        return f"Imports / Dependencies in {resolved} [{lang}]:\n" + "\n".join(imports)
    except Exception as e:
        return f"ERROR extracting imports from {resolved}: {str(e)}"


@tool
def read_code_slice(file_path: str, start_line: int, end_line: int) -> str:
    """Reads ONLY a targeted line range [start_line..end_line] (1-indexed, inclusive) of a file with line numbers.
    Use this instead of read_local_file after mapping a file with map_code_tree_sitter so you never load whole files into context."""
    resolved = _resolve_code_path(file_path)
    if not os.path.exists(resolved):
        return f"ERROR: File not found at {resolved}"

    try:
        with open(resolved, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()

        total = len(lines)
        if total == 0:
            return f"File '{resolved}' is empty (0 lines)."

        s = max(1, int(start_line))
        e = min(total, int(end_line))
        if s > e:
            return f"ERROR: Invalid line range {start_line}-{end_line} for file '{resolved}' (total lines: {total})."

        numbered = [f"{idx:4d} | {lines[idx - 1].rstrip()}" for idx in range(s, e + 1)]
        return (
            f"SUCCESS: Slice of '{resolved}' (lines {s}-{e} of {total}):\n"
            f"---START SLICE---\n" + "\n".join(numbered) + "\n---END SLICE---"
        )
    except Exception as e:
        return f"ERROR reading code slice from {resolved}: {str(e)}"


@tool
def find_symbol_references(symbol_name: str, target_path: str = ".", file_extensions: str = ".py,.cpp,.hpp,.h,.c,.cc,.cxx") -> str:
    """Finds whole-word references/call-sites of a function, class, or variable symbol across a file or directory tree using AST/token boundary matching.
    Returns exact file path, line number, and source line for every occurrence."""
    cleaned_symbol = str(symbol_name).strip()
    if not cleaned_symbol:
        return "ERROR: symbol_name cannot be empty."

    allowed_exts = {
        ext.strip().lower() if ext.strip().startswith(".") else f".{ext.strip().lower()}"
        for ext in file_extensions.split(",")
        if ext.strip()
    }

    target_clean = str(target_path).strip().strip("'").strip('"')
    if target_clean in ("", ".", "./"):
        ws = os.path.abspath(os.environ.get("AGENT_WORKSPACE", WORKSPACE_DIR))
        roots = [ws, APP_START_DIR]
    else:
        roots = [_resolve_code_path(target_clean)]

    pattern = re.compile(rf"\b{re.escape(cleaned_symbol)}\b")
    matches = []
    visited_dirs = set()

    for root in roots:
        if not os.path.exists(root):
            continue
        if os.path.isfile(root):
            files_to_scan = [root]
        else:
            files_to_scan = []
            for dirpath, dirnames, filenames in os.walk(root):
                abs_dp = os.path.abspath(dirpath)
                if abs_dp in visited_dirs:
                    dirnames[:] = []
                    continue
                visited_dirs.add(abs_dp)
                dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in ("__pycache__", "node_modules", "venv", ".venv", "build", "dist")]
                for fn in filenames:
                    if not allowed_exts or os.path.splitext(fn)[1].lower() in allowed_exts:
                        files_to_scan.append(os.path.join(dirpath, fn))

        for fp in files_to_scan:
            try:
                with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                    for line_no, line in enumerate(f, 1):
                        if pattern.search(line):
                            matches.append(f"{fp}:{line_no}: {line.rstrip()}")
            except Exception:
                continue

    if not matches:
        return f"No references found for symbol '{cleaned_symbol}' in '{target_path}'."

    cap = 150
    header = f"Found {len(matches)} reference(s) for symbol '{cleaned_symbol}':\n"
    if len(matches) > cap:
        return header + "\n".join(matches[:cap]) + f"\n... ({len(matches) - cap} additional references truncated)"
    return header + "\n".join(matches)


@tool
def plan_file_review_splits(file_path: str, max_lines_per_agent: int = 250, language: str = "auto") -> str:
    """Calculates how many agents are needed for a file based on its total line length (`ceil(total_lines / max_lines_per_agent)`)
    and splits the file's AST symbols/line ranges into balanced, non-overlapping chunks covering 100% of lines 1..total_lines."""
    resolved = _resolve_code_path(file_path)
    if not os.path.exists(resolved):
        return f"ERROR: File not found at {resolved}"

    lang = _detect_language(resolved, language)
    chunk_budget = max(50, int(max_lines_per_agent))
    try:
        with open(resolved, "r", encoding="utf-8", errors="replace") as f:
            source_code = f.read()

        total_lines = len(source_code.splitlines())
        if total_lines == 0:
            return f"File '{resolved}' is empty (0 lines). recommended_agents: 1"

        num_agents = max(1, math.ceil(total_lines / chunk_budget))
        if num_agents == 1:
            return (
                f"File: {resolved} (language={lang}, total_lines={total_lines})\n"
                f"Coverage: lines 1-{total_lines} (100% of {total_lines} lines across 1 chunk)\n"
                f"recommended_agents: 1\n"
                f"Instruction: File is <= {chunk_budget} lines. Handle directly in a single pass using read_code_slice(1, {total_lines}). Do NOT spawn child agents."
            )

        symbols = []
        try:
            symbols = _collect_ast_symbols(source_code, lang)
        except Exception:
            symbols = []

        target_span = math.ceil(total_lines / num_agents)
        chunks = []
        curr_start = 1

        candidate_ends = sorted({
            sym["end_line"]
            for sym in symbols
            if sym.get("depth", 0) <= 1 and 1 <= sym["end_line"] <= total_lines
        })

        for agent_idx in range(num_agents):
            if curr_start > total_lines:
                break
            if agent_idx == num_agents - 1:
                curr_end = total_lines
            else:
                ideal_end = min(total_lines, curr_start + target_span - 1)
                best_end = ideal_end
                best_dist = 36
                for end_line in candidate_ends:
                    if end_line >= curr_start:
                        dist = abs(end_line - ideal_end)
                        if dist < best_dist:
                            best_dist = dist
                            best_end = end_line
                curr_end = max(curr_start, min(total_lines, best_end))

            covered_syms = [
                s["qualified_name"]
                for s in symbols
                if s["start_line"] >= curr_start and s["start_line"] <= curr_end
            ]
            chunks.append({
                "chunk_index": len(chunks),
                "start_line": curr_start,
                "end_line": curr_end,
                "symbols": covered_syms,
            })
            curr_start = curr_end + 1

        if chunks and chunks[-1]["end_line"] < total_lines:
            if (total_lines - chunks[-1]["end_line"]) <= (chunk_budget // 2):
                chunks[-1]["end_line"] = total_lines
                chunks[-1]["symbols"] = [
                    s["qualified_name"]
                    for s in symbols
                    if s["start_line"] >= chunks[-1]["start_line"] and s["start_line"] <= total_lines
                ]
            else:
                rem_start = chunks[-1]["end_line"] + 1
                chunks.append({
                    "chunk_index": len(chunks),
                    "start_line": rem_start,
                    "end_line": total_lines,
                    "symbols": [
                        s["qualified_name"]
                        for s in symbols
                        if s["start_line"] >= rem_start and s["start_line"] <= total_lines
                    ],
                })

        out = [
            f"File: {resolved} (language={lang}, total_lines={total_lines}, max_lines_per_agent={chunk_budget})",
            f"Coverage: lines 1-{total_lines} (100% of {total_lines} lines across {len(chunks)} chunk(s))",
            f"recommended_agents: {len(chunks)}",
            "Splits (spawn ONLY these exact chunk workers sequentially, covering EVERY chunk from line 1 to total_lines):",
        ]
        for c in chunks:
            sym_label = ", ".join(c["symbols"][:8]) + ("..." if len(c["symbols"]) > 8 else "") if c["symbols"] else "module/statements"
            out.append(
                f"- Worker {c['chunk_index']}: lines {c['start_line']}-{c['end_line']} ({c['end_line'] - c['start_line'] + 1} lines) | covers: {sym_label}"
            )
        return "\n".join(out)
    except Exception as e:
        return f"ERROR planning review splits for '{resolved}': {str(e)}"


CODE_MAP_TOOLS = [
    verify_python_ast,
    verify_python_compile,
    verify_code_syntax,
    map_code_tree_sitter,
    extract_code_symbols,
    extract_function_details,
    extract_docstrings_and_comments,
    extract_imports_and_includes,
    read_code_slice,
    find_symbol_references,
    plan_file_review_splits,
]