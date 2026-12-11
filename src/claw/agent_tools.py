"""Tool protocol and execution for CodeAgent."""

from __future__ import annotations

import glob
import fnmatch
import json
import os
import re
import shlex
import urllib.request
import urllib.error
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, AsyncIterator

from .bash_security import validate_bash_command, SecurityResult
from .sandbox_backend import (
    SandboxBackend,
    SandboxBackendError,
    SandboxHandle,
    execute_with_backend,
    stream_with_backend,
)


@dataclass
class AgentTool:
    """A tool available to the agent."""
    name: str
    description: str
    parameters: Dict[str, Any]
    handler: Callable[..., Any]
    tags: Optional[List[str]] = None
    max_result_chars: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }


@dataclass
class ToolExecutionContext:
    """Context passed to tool execution."""
    cwd: str
    runtime_context: Optional[Dict[str, Any]] = None
    permissions: Optional[Dict[str, Any]] = None
    command_runner: Optional[Any] = None
    sandbox_backend: Optional[SandboxBackend] = None
    sandbox_handle: Optional[SandboxHandle] = None
    tool_registry: Optional["ToolRegistry"] = None


@dataclass
class ToolRegistry:
    """Registry of available tools."""
    tools: Dict[str, AgentTool] = field(default_factory=dict)

    def register(self, tool: AgentTool) -> None:
        self.tools[tool.name] = tool

    def get(self, name: str) -> Optional[AgentTool]:
        return self.tools.get(name)

    def list_tools(self) -> List[AgentTool]:
        return list(self.tools.values())

    def list_tool_names(self) -> List[str]:
        return list(self.tools.keys())


# Global registry
_global_registry: Optional[ToolRegistry] = None


def default_tool_registry() -> ToolRegistry:
    """Get or create the default tool registry with built-in tools."""
    global _global_registry
    if _global_registry is None:
        _global_registry = _build_default_registry()
    return _global_registry


def _build_default_registry() -> ToolRegistry:
    """Build the default tool registry with built-in tools."""
    registry = ToolRegistry()

    # list_dir tool
    registry.register(AgentTool(
        name="list_dir",
        description="List directory contents",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Directory path to list"},
            },
            "required": ["path"],
        },
        handler=_list_dir,
    ))

    # read_file tool
    registry.register(AgentTool(
        name="read_file",
        description=(
            "Read a bounded page of file contents. Results include total_lines, "
            "truncated, and next_offset; continue from next_offset when needed."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path to read"},
                "limit": {
                    "type": "integer",
                    "description": "Lines to read (default 120, maximum 500)",
                },
                "offset": {"type": "integer", "description": "Line offset to start from"},
            },
            "required": ["path"],
        },
        handler=_read_file,
    ))

    # code_outline tool
    registry.register(AgentTool(
        name="code_outline",
        description=(
            "Return a compact code structure outline (classes/functions with line numbers) "
            "without reading the full file. When the issue names a class or function, pass "
            "that literal name as query so late-file symbols are not lost to truncation. "
            "Use read_file with offset/limit around the returned line."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path to outline"},
                "includeDocstrings": {"type": "boolean", "description": "Include first docstring line"},
                "query": {
                    "type": "string",
                    "description": "Optional case-insensitive literal class/function-name filter",
                },
            },
            "required": ["path"],
        },
        handler=_code_outline,
    ))

    # write_file tool
    registry.register(AgentTool(
        name="write_file",
        description="Write content to a file",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path to write"},
                "content": {"type": "string", "description": "Content to write"},
            },
            "required": ["path", "content"],
        },
        handler=_write_file,
    ))

    # edit_file tool
    registry.register(AgentTool(
        name="edit_file",
        description="Edit a file with replacements",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path to edit"},
                "old_string": {"type": "string", "description": "String to replace"},
                "new_string": {"type": "string", "description": "Replacement string"},
                "count": {"type": "integer", "description": "Number of replacements (-1 = all, default 1)"},
            },
            "required": ["path", "old_string", "new_string"],
        },
        handler=_edit_file,
    ))

    # glob_search tool
    registry.register(AgentTool(
        name="glob_search",
        description="Search for files matching a pattern",
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Glob pattern to match"},
                "cwd": {"type": "string", "description": "Working directory"},
            },
            "required": ["pattern"],
        },
        handler=_glob_search,
    ))

    # grep_search tool
    registry.register(AgentTool(
        name="grep_search",
        description=(
            "Search source text with a regex and return a bounded, deterministic page of "
            "matches. Prefer exact class/function/error names from the task over broad short "
            "terms; use offset to request the next page when truncated."
        ),
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Regex pattern to search"},
                "path": {"type": "string", "description": "Directory or file to search"},
                "recursive": {"type": "boolean", "description": "Search recursively"},
                "file_pattern": {
                    "type": "string",
                    "description": "Optional glob for files, for example '*.py' or 'src/**/*.py'",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum matches returned in one page (default 10, maximum 50)",
                },
                "offset": {
                    "type": "integer",
                    "description": "Number of earlier matches to skip for pagination (default 0)",
                },
                "context_lines": {
                    "type": "integer",
                    "description": "Lines of context before and after each match (default 0, maximum 3)",
                },
            },
            "required": ["pattern"],
        },
        handler=_grep_search,
    ))

    # bash tool
    registry.register(AgentTool(
        name="bash",
        description="Execute a bash command",
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Command to execute"},
            },
            "required": ["command"],
        },
        handler=_bash,
    ))

    # web_search tool
    registry.register(AgentTool(
        name="web_search",
        description="Search the web for information using configured search providers (SearXNG, Brave, Tavily)",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query"},
                "provider": {"type": "string", "description": "Search provider name (optional, uses first available)"},
                "max_results": {"type": "integer", "description": "Maximum number of results to return (default 5)"},
            },
            "required": ["query"],
        },
        handler=_web_search,
        tags=["search", "web"],
    ))

    # web_fetch tool
    registry.register(AgentTool(
        name="web_fetch",
        description="Fetch and extract content from a URL",
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "URL to fetch"},
                "extract_text": {"type": "boolean", "description": "Extract readable text from HTML (default true)"},
                "max_length": {"type": "integer", "description": "Maximum length of returned content (default 10000)"},
            },
            "required": ["url"],
        },
        handler=_web_fetch,
        tags=["web", "fetch"],
    ))

    # use_skill tool — description dynamically updated when skills change
    _use_skill_tool = AgentTool(
        name="use_skill",
        description=_build_use_skill_description(),
        parameters={
            "type": "object",
            "properties": {
                "skill": {"type": "string", "description": "Skill name to invoke"},
                "code": {"type": "string", "description": "Code or goal to apply the skill to"},
                "language": {"type": "string", "description": "Programming language (for generate-tests)"},
            },
            "required": ["skill"],
        },
        handler=_use_skill,
        tags=["skill"],
    )
    registry.register(_use_skill_tool)

    return registry


# Tool handlers

def _list_dir(path: str, **kwargs) -> Dict[str, Any]:
    """List directory contents."""
    path = _resolve_cwd_path(path, kwargs)
    try:
        entries = os.listdir(path)
        result = []
        for entry in entries:
            full_path = os.path.join(path, entry)
            try:
                stat = os.stat(full_path)
                result.append({
                    "name": entry,
                    "type": "dir" if os.path.isdir(full_path) else "file",
                    "size": stat.st_size,
                })
            except OSError:
                result.append({"name": entry, "type": "unknown", "size": 0})
        return {"ok": True, "entries": result}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _resolve_cwd_path(path: str, kwargs: Dict[str, Any]) -> str:
    """Resolve *path* against the agent's cwd if it was provided in kwargs.

    The agent runtime injects ``_cwd`` via ToolExecutionContext. Tools that
    operate on filesystem paths must honor it so sandboxed agents (training
    rollouts, worktrees) write into the correct directory rather than the
    Python process's getcwd().
    """
    cwd = kwargs.get("_cwd")
    resolved = os.path.join(cwd, path) if cwd and not os.path.isabs(path) else path
    permissions = kwargs.get("permissions") or {}
    if cwd and permissions.get("restrict_workspace", False):
        workspace = os.path.realpath(os.path.abspath(cwd))
        candidate = os.path.realpath(os.path.abspath(resolved))
        try:
            inside_workspace = os.path.commonpath([workspace, candidate]) == workspace
        except ValueError:
            inside_workspace = False
        if not inside_workspace:
            raise PermissionError(
                f"Path is outside the configured workspace: {path}"
            )
    return resolved


def _enforce_allowed_write_path(
    resolved_path: str, requested_path: str, kwargs: Dict[str, Any]
) -> None:
    """Reject explicit file mutations outside an optional runtime allowlist."""
    permissions = kwargs.get("permissions") or {}
    patterns = permissions.get("allowed_write_paths")
    if patterns is None:
        return
    cwd = kwargs.get("_cwd")
    if not cwd:
        raise PermissionError(
            "Write-path enforcement requires a configured workspace"
        )
    workspace = os.path.realpath(os.path.abspath(cwd))
    candidate = os.path.realpath(os.path.abspath(resolved_path))
    relative = os.path.relpath(candidate, workspace).replace(os.sep, "/")
    normalized_patterns = []
    for raw_pattern in patterns:
        pattern = str(raw_pattern).replace("\\", "/")
        if pattern.startswith("./"):
            pattern = pattern[2:]
        if pattern:
            normalized_patterns.append(pattern)
    if any(
        relative == pattern or fnmatch.fnmatchcase(relative, pattern)
        for pattern in normalized_patterns
    ):
        return
    raise PermissionError(
        "Write path is outside the configured mutation allowlist: "
        f"{requested_path}"
    )


def _read_file(path: str, limit: Optional[int] = None, offset: Optional[int] = None, **kwargs) -> Dict[str, Any]:
    """Read one bounded, explicitly pageable section of a file.

    ``offset`` is a 0-based line offset, matching the tool schema.
    """
    path = _resolve_cwd_path(path, kwargs)
    try:
        start_line = int(offset or 0)
        max_lines = 120 if limit is None else int(limit)
        if start_line < 0:
            raise ValueError("offset must be non-negative")
        if max_lines <= 0 or max_lines > 500:
            raise ValueError("limit must be between 1 and 500")
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            all_lines = f.read().splitlines()
        selected = all_lines[start_line : start_line + max_lines]
        next_offset = start_line + len(selected)
        truncated = next_offset < len(all_lines)
        return {
            "ok": True,
            "path": path,
            "offset": start_line,
            "limit": max_lines,
            "returned_lines": len(selected),
            "total_lines": len(all_lines),
            "truncated": truncated,
            "next_offset": next_offset if truncated else None,
            "content": "\n".join(selected),
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _code_outline(
    path: str,
    includeDocstrings: bool = False,
    query: Optional[str] = None,
    **kwargs,
) -> Dict[str, Any]:
    """Return a compact outline of classes/functions in a source file."""
    resolved = _resolve_cwd_path(path, kwargs)
    if not os.path.isfile(resolved):
        return {"ok": False, "error": f"File not found: {path}"}

    try:
        with open(resolved, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError as e:
        return {"ok": False, "error": str(e)}

    ext = os.path.splitext(resolved)[1].lower()
    if ext == ".py":
        outline_lines = _python_outline(lines, includeDocstrings)
    elif ext in (".js", ".jsx", ".ts", ".tsx"):
        outline_lines = _js_outline(lines)
    else:
        outline_lines = _generic_outline(lines)

    normalized_query = str(query or "").strip()
    if normalized_query:
        query_lower = normalized_query.casefold()
        filtered: List[str] = []
        for index, line in enumerate(outline_lines):
            if query_lower not in line.casefold():
                continue
            filtered.append(line)
            if (
                includeDocstrings
                and index + 1 < len(outline_lines)
                and outline_lines[index + 1].lstrip().startswith("→")
            ):
                filtered.append(outline_lines[index + 1])
        outline_lines = filtered

    if not outline_lines:
        if normalized_query:
            outline = (
                f"No class/function definitions matching {normalized_query!r} "
                f"found in {path} ({len(lines)} lines total)."
            )
        else:
            outline = f"No structural elements found in {path} ({len(lines)} lines total)."
    else:
        outline = f"# Outline: {path} ({len(lines)} lines total)\n" + "\n".join(outline_lines)
    return {
        "ok": True,
        "path": _model_visible_path(resolved, kwargs),
        "outline": outline,
        "line_count": len(lines),
        "query": normalized_query or None,
        "match_count": len(outline_lines),
        "filtered": bool(normalized_query),
    }


def _python_outline(lines: List[str], include_docs: bool = False) -> List[str]:
    result: List[str] = []
    keywords = ("class ", "def ", "async def ")
    for i, line in enumerate(lines, 1):
        stripped = line.rstrip()
        lstripped = stripped.lstrip()
        if any(lstripped.startswith(kw) for kw in keywords):
            indent = len(stripped) - len(lstripped)
            prefix = "  " * (indent // 4)
            signature = lstripped.split(":", 1)[0] + ":"
            result.append(f"L{i:>4}: {prefix}{signature}")
            if include_docs and i < len(lines):
                doc = lines[i].strip()
                if doc.startswith("\"\"\"") or doc.startswith("'''"):
                    doc = doc.strip("\"'").strip()
                    if doc:
                        result.append(f"       {prefix}  → {doc[:80]}")
    return result


def _js_outline(lines: List[str]) -> List[str]:
    result: List[str] = []
    patterns = [
        r"^\s*(export\s+)?class\s+\w+",
        r"^\s*(export\s+)?(async\s+)?function\s+\w+",
        r"^\s*(export\s+)?(const|let|var)\s+\w+\s*=\s*(async\s*)?\(",
    ]
    compiled = [re.compile(p) for p in patterns]
    for i, line in enumerate(lines, 1):
        if any(p.search(line) for p in compiled):
            result.append(f"L{i:>4}: {line.rstrip()[:120]}")
    return result


def _generic_outline(lines: List[str]) -> List[str]:
    result: List[str] = []
    keywords = ("class ", "function ", "def ", "fn ", "pub fn ", "func ")
    for i, line in enumerate(lines, 1):
        if any(line.lstrip().startswith(kw) for kw in keywords):
            result.append(f"L{i:>4}: {line.rstrip()[:120]}")
    return result


def _write_file(path: str, content: str, **kwargs) -> Dict[str, Any]:
    """Write content to a file.

    Respects permissions.allow_write — if False, the write is blocked.
    """
    permissions = kwargs.get("permissions", {})
    if not permissions.get("allow_write", False):
        return {"ok": False, "error": "Write permission denied. Current phase does not allow file writes."}

    requested_path = path
    path = _resolve_cwd_path(path, kwargs)
    try:
        _enforce_allowed_write_path(path, requested_path, kwargs)
        # Ensure directory exists
        dir_path = os.path.dirname(path)
        if dir_path:
            os.makedirs(dir_path, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return {"ok": True, "path": path}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _edit_file(path: str, old_string: str, new_string: str, count: int = 1, **kwargs) -> Dict[str, Any]:
    """Edit a file by replacing text.

    Respects permissions.allow_write — if False, the edit is blocked.

    Args:
        path: File path to edit
        old_string: String to replace
        new_string: Replacement string
        count: Number of occurrences to replace (-1 = replace all, default 1)
    """
    permissions = kwargs.get("permissions", {})
    if not permissions.get("allow_write", False):
        return {"ok": False, "error": "Write permission denied. Current phase does not allow file edits."}

    requested_path = path
    path = _resolve_cwd_path(path, kwargs)
    try:
        _enforce_allowed_write_path(path, requested_path, kwargs)
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()

        if old_string not in content:
            return {"ok": False, "error": f"old_string not found in file"}

        if count == -1:
            # Replace all occurrences
            new_content = content.replace(old_string, new_string)
            replaced = content.count(old_string)
        else:
            # Replace first N occurrences
            new_content = content.replace(old_string, new_string, count)
            replaced = min(count, content.count(old_string))

        with open(path, "w", encoding="utf-8") as f:
            f.write(new_content)

        return {"ok": True, "path": path, "replaced": replaced}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _glob_search(pattern: str, cwd: Optional[str] = None, **kwargs) -> Dict[str, Any]:
    """Search for files matching a pattern."""
    try:
        # Honor agent _cwd: if model passes a relative cwd, resolve it;
        # if None, default to agent's _cwd, then process cwd.
        agent_cwd = kwargs.get("_cwd")
        search_dir = _resolve_cwd_path(cwd or ".", kwargs)
        matches = glob.glob(os.path.join(search_dir, pattern), recursive=True)
        return {"ok": True, "matches": matches, "pattern": pattern}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _model_visible_path(path: str, kwargs: Dict[str, Any]) -> str:
    """Return a stable relative path when a result is inside the Agent workspace."""
    agent_cwd = os.path.abspath(kwargs.get("_cwd") or os.getcwd())
    resolved = os.path.abspath(path)
    try:
        if os.path.commonpath([agent_cwd, resolved]) == agent_cwd:
            return os.path.relpath(resolved, agent_cwd).replace("\\", "/")
    except (OSError, ValueError):
        pass
    return resolved.replace("\\", "/")


def _grep_search(
    pattern: str,
    path: Optional[str] = None,
    recursive: bool = False,
    file_pattern: Optional[str] = None,
    max_results: int = 10,
    offset: int = 0,
    context_lines: int = 0,
    **kwargs,
) -> Dict[str, Any]:
    """Search for text in files using regex."""
    try:
        if not 1 <= int(max_results) <= 50:
            return {"ok": False, "error": "max_results must be within [1, 50]"}
        if int(offset) < 0:
            return {"ok": False, "error": "offset must be non-negative"}
        if not 0 <= int(context_lines) <= 3:
            return {"ok": False, "error": "context_lines must be within [0, 3]"}
        max_results = int(max_results)
        offset = int(offset)
        context_lines = int(context_lines)
        search_path = _resolve_cwd_path(path or ".", kwargs)
        results = []

        if os.path.isfile(search_path):
            files_to_search = [search_path]
        elif os.path.isdir(search_path):
            if recursive:
                files_to_search = []
                for root, dirs, files in os.walk(search_path):
                    # Skip hidden directories
                    dirs[:] = sorted(d for d in dirs if not d.startswith("."))
                    for file in sorted(files):
                        if not file.startswith("."):
                            files_to_search.append(os.path.join(root, file))
            else:
                files_to_search = sorted([
                    os.path.join(search_path, f)
                    for f in os.listdir(search_path)
                    if os.path.isfile(os.path.join(search_path, f)) and not f.startswith(".")
                ])
        else:
            return {"ok": False, "error": f"Invalid path: {search_path}"}

        if file_pattern:
            pattern_root = search_path if os.path.isdir(search_path) else os.path.dirname(search_path)
            files_to_search = [
                filepath
                for filepath in files_to_search
                if fnmatch.fnmatch(
                    os.path.relpath(filepath, pattern_root).replace("\\", "/"),
                    file_pattern,
                )
                or fnmatch.fnmatch(os.path.basename(filepath), file_pattern)
            ]

        regex = re.compile(pattern)
        seen_matches = 0
        has_more = False
        for filepath in files_to_search:
            try:
                with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
                    lines = f.readlines()
                    for line_index, line in enumerate(lines):
                        if regex.search(line):
                            if seen_matches < offset:
                                seen_matches += 1
                                continue
                            if len(results) >= max_results:
                                has_more = True
                                break
                            match = {
                                "file": _model_visible_path(filepath, kwargs),
                                "line": line_index + 1,
                                "text": line.rstrip()[:300],
                            }
                            if context_lines:
                                before_start = max(0, line_index - context_lines)
                                after_end = min(len(lines), line_index + context_lines + 1)
                                match["before"] = [
                                    item.rstrip()[:300]
                                    for item in lines[before_start:line_index]
                                ]
                                match["after"] = [
                                    item.rstrip()[:300]
                                    for item in lines[line_index + 1:after_end]
                                ]
                            results.append(match)
                            seen_matches += 1
            except (IOError, OSError):
                continue
            if has_more:
                break

        return {
            "ok": True,
            "count": len(results),
            "offset": offset,
            "max_results": max_results,
            "truncated": has_more,
            "next_offset": offset + len(results) if has_more else None,
            "file_pattern": file_pattern,
            "matches": results,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _bash(command: str, **kwargs) -> Dict[str, Any]:
    """Execute a bash command with security validation."""
    permissions = kwargs.get("permissions", {})

    # Shell permission check — applies to ALL commands regardless of security level.
    # Must come BEFORE security validation so allow_shell=False actually blocks execution.
    if not permissions.get("allow_shell", False):
        if permissions.get("_has_permission_callback"):
            return {"ok": False, "need_permission": True, "command": command, "security": "ASK"}
        return {"ok": False, "error": f"Shell access not permitted. Set allow_shell=True to run: {command}"}

    command_runner = kwargs.get("_command_runner")
    if permissions.get("allowed_write_paths") is not None and (
        command_runner is None
        or getattr(command_runner, "persistent_workspace_mutations", True)
    ):
        return {
            "ok": False,
            "error": (
                "Shell requires a disposable-workspace command runner when a "
                "mutation allowlist is active"
            ),
            "error_type": "unsafe_shell_workspace",
            "retryable": True,
        }

    # Security validation must run before backend dispatch.
    security_result = validate_bash_command(command)
    if security_result == SecurityResult.DENY:
        return {"ok": False, "error": f"Command blocked by security policy: {command}"}

    try:
        if command_runner is not None:
            result = command_runner.run(
                command, cwd=kwargs.get("_cwd"), timeout=60
            )
            payload = {
                "ok": result.returncode == 0,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "returncode": result.returncode,
            }
            if hasattr(command_runner, "result_metadata"):
                payload.update(command_runner.result_metadata(result))
            return payload
        result = execute_with_backend(
            command,
            cwd=kwargs.get("_cwd") or os.getcwd(),
            backend=kwargs.get("_sandbox_backend"),
            handle=kwargs.get("_sandbox_handle"),
            timeout_seconds=60,
        )
        return result.to_dict()
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Command timed out"}
    except SandboxBackendError as exc:
        return {
            "ok": False,
            "error": exc.detail,
            "sandbox_error_code": exc.code.value,
            "retryable": exc.retryable,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _non_tool_call(content: str, **kwargs) -> Dict[str, Any]:
    """Respond without calling a tool."""
    return {"ok": True, "content": content}


def _web_search(query: str, provider: Optional[str] = None, max_results: int = 5, **kwargs) -> Dict[str, Any]:
    """Search the web using configured search providers.

    Uses SearchRuntime to dispatch to SearXNG, Brave, or Tavily.
    """
    try:
        from .search_runtime import SearchRuntime
        cwd = kwargs.get("_cwd", os.getcwd())
        search_runtime = SearchRuntime(cwd=cwd)

        result = search_runtime.search(query, provider_name=provider)

        # Truncate to max_results
        results = result.get("results", [])[:max_results]
        result["results"] = results

        return {
            "ok": True,
            "query": query,
            "provider": result.get("provider"),
            "results": results,
            "count": len(results),
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _web_fetch(url: str, extract_text: bool = True, max_length: int = 10000, **kwargs) -> Dict[str, Any]:
    """Fetch content from a URL.

    Args:
        url: The URL to fetch
        extract_text: If True, attempt to extract readable text from HTML
        max_length: Maximum length of returned content
    """
    try:
        req = urllib.request.Request(
            url,
            method="GET",
            headers={
                "User-Agent": "ClawCodeAgent/1.0",
                "Accept": "text/html,text/plain,application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            content_type = resp.headers.get("Content-Type", "")
            raw_data = resp.read()

            # Decode
            charset = "utf-8"
            if "charset=" in content_type:
                charset = content_type.split("charset=")[-1].split(";")[0].strip()
            text = raw_data.decode(charset, errors="replace")

            # Simple HTML text extraction
            if extract_text and ("text/html" in content_type or text.strip().startswith("<")):
                text = _extract_text_from_html(text)

            # Truncate
            if len(text) > max_length:
                text = text[:max_length] + f"... [truncated {len(text) - max_length} chars]"

            return {
                "ok": True,
                "url": url,
                "content_type": content_type,
                "content": text,
                "status": resp.status,
            }
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"HTTP {e.code}: {e.reason}", "url": url}
    except Exception as e:
        return {"ok": False, "error": str(e), "url": url}


def _extract_text_from_html(html: str) -> str:
    """Simple HTML text extraction without external dependencies."""
    import re
    # Remove scripts and styles
    text = re.sub(r'<script[^>]*>.*?</script>', '', html, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'<style[^>]*>.*?</style>', '', text, flags=re.DOTALL | re.IGNORECASE)
    # Remove HTML tags
    text = re.sub(r'<[^>]+>', ' ', text)
    # Collapse whitespace
    text = re.sub(r'\s+', ' ', text)
    # Decode common entities
    text = text.replace('&amp;', '&').replace('&lt;', '<').replace('&gt;', '>')
    text = text.replace('&quot;', '"').replace('&#39;', "'").replace('&nbsp;', ' ')
    return text.strip()


def _build_use_skill_description() -> str:
    """Build a dynamic description listing all available skills."""
    try:
        from .bundled_skills import list_skills
        from .skill_registry import get_skill_registry
        registry = get_skill_registry()
        names = registry.list_names()
        if names:
            return f"Invoke a skill. Available: {', '.join(names)}"
    except Exception:
        pass
    return "Invoke a skill. Use this to access specialized prompt templates."


def _use_skill(skill: str, code: str = "", language: str = "python", **kwargs) -> Dict[str, Any]:
    """Invoke a skill by name, returning its formatted prompt.

    Supports both built-in skills (with {param} template substitution) and
    external skills (verbatim markdown, or {param} substitution if they
    declare parameters in YAML frontmatter).
    """
    try:
        from .bundled_skills import get_skill

        skill_def = get_skill(skill)
        if not skill_def:
            from .bundled_skills import list_skills
            available = ", ".join(s.name for s in list_skills())
            return {"ok": False, "error": f"Unknown skill: {skill}. Available: {available}"}

        # Determine parameters support
        has_params = getattr(skill_def, "parameters", None)

        if has_params:
            # Built-in skill or external skill with declared parameters:
            # do {param} template substitution
            format_args = {k: v for k, v in kwargs.items() if v}
            format_args.setdefault("code", code)
            format_args.setdefault("language", language)
            prompt = skill_def.prompt.format(**format_args)
        else:
            # External skill with no parameters: verbatim
            prompt = skill_def.prompt

        return {
            "ok": True,
            "skill": skill,
            "description": skill_def.description,
            "prompt": prompt,
        }
    except KeyError as e:
        return {"ok": False, "error": f"Missing parameter in skill template: {e}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _mcp_tool(tool_name: str, server_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Execute an MCP tool by forwarding to the appropriate MCP server client.

    Args:
        tool_name: The MCP tool name (without mcp__ prefix)
        server_name: The MCP server name
        arguments: Tool arguments
    """
    try:
        from .mcp_runtime import get_mcp_client
        client = get_mcp_client(server_name)
        if not client:
            return {"ok": False, "error": f"MCP server '{server_name}' is not running"}
        if not client.is_running:
            return {"ok": False, "error": f"MCP server '{server_name}' has stopped"}
        return client.call_tool(tool_name, arguments)
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _virtual_tool_handler(tool_name: str, config: Dict[str, Any], arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Execute a virtual tool defined by a plugin.

    Supports two modes:
    1. **Command mode**: if config has `command`, run it through the sandbox backend
       - `command`: shell command string (supports {arg} placeholder substitution)
       - `cwd`: optional working directory for the command
    2. **Prompt mode** (fallback): return tool description and arguments as context
       for the model to use in its next reasoning step.

    Args:
        tool_name: The virtual tool name
        config: The full virtual tool config dict from plugin.json
        arguments: Tool call arguments from the model
    """
    command_template = config.get("command")
    if command_template:
        # Command mode: execute through the same backend as built-in shell.
        permissions = arguments.get("permissions", {})
        if not permissions.get("allow_shell", False):
            if permissions.get("_has_permission_callback"):
                return {
                    "ok": False,
                    "need_permission": True,
                    "command": command_template,
                    "security": "ASK",
                }
            return {
                "ok": False,
                "error": "Shell access not permitted for virtual tool command: "
                + tool_name,
            }
        try:
            cmd = command_template
            for key, value in arguments.items():
                if key.startswith("_"):
                    continue
                cmd = cmd.replace(f"{{{key}}}", shlex.quote(str(value)))
            if validate_bash_command(cmd) == SecurityResult.DENY:
                return {
                    "ok": False,
                    "error": f"Command blocked by security policy: {cmd}",
                }
            result = execute_with_backend(
                cmd,
                cwd=config.get("cwd") or arguments.get("_cwd") or os.getcwd(),
                backend=arguments.get("_sandbox_backend"),
                handle=arguments.get("_sandbox_handle"),
                timeout_seconds=60,
            )
            return result.to_dict()
        except SandboxBackendError as exc:
            return {
                "ok": False,
                "error": exc.detail,
                "sandbox_error_code": exc.code.value,
                "retryable": exc.retryable,
            }
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # Prompt mode: return context for the model
    return {
        "ok": True,
        "tool": tool_name,
        "description": config.get("description", ""),
        "arguments": arguments,
        "message": f"Virtual tool '{tool_name}' executed. Use this context in your next response.",
    }


@dataclass
class ToolExecutionResult:
    """Result of a tool execution."""
    ok: bool
    tool_name: str
    result: Optional[Any] = None
    error: Optional[str] = None
    stdout: Optional[str] = None
    stderr: Optional[str] = None
    selection_valid: bool = True
    arguments_valid: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "tool_name": self.tool_name,
            "result": self.result,
            "error": self.error,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "selection_valid": self.selection_valid,
            "arguments_valid": self.arguments_valid,
        }


def execute_tool(
    tool_name: str,
    arguments: Dict[str, Any],
    context: Optional[ToolExecutionContext] = None,
) -> ToolExecutionResult:
    """Execute a tool by name with arguments."""
    registry = context.tool_registry if context and context.tool_registry is not None else default_tool_registry()
    tool = registry.get(tool_name)

    if not tool:
        return ToolExecutionResult(
            ok=False,
            tool_name=tool_name,
            error=f"Unknown tool: {tool_name}",
            selection_valid=False,
            arguments_valid=False,
        )

    try:
        # Pass permissions and cwd from context to handler
        kwargs = dict(arguments)
        if context:
            kwargs["_cwd"] = context.cwd
            if context.permissions:
                kwargs["permissions"] = context.permissions
            if context.command_runner is not None:
                kwargs["_command_runner"] = context.command_runner
            if context.sandbox_backend is not None:
                kwargs["_sandbox_backend"] = context.sandbox_backend
            if context.sandbox_handle is not None:
                kwargs["_sandbox_handle"] = context.sandbox_handle
        result = tool.handler(**kwargs)

        # Normalize result to dict
        if isinstance(result, dict):
            if result.get("need_permission"):
                return ToolExecutionResult(
                    ok=False,
                    tool_name=tool_name,
                    result=result,
                    error=result.get("error", "Permission required"),
                    stderr=result.get("stderr"),
                )
            if result.get("ok", True) is False:
                error = result.get("error")
                if not error and result.get("returncode") is not None:
                    error = f"Command exited with code {result['returncode']}"
                error = error or "Unknown error"
                diagnostics = []
                if result.get("stdout"):
                    diagnostics.append(f"stdout:\n{result['stdout']}")
                if result.get("stderr"):
                    diagnostics.append(f"stderr:\n{result['stderr']}")
                if diagnostics:
                    error = error + "\n" + "\n".join(diagnostics)
                return ToolExecutionResult(
                    ok=False,
                    tool_name=tool_name,
                    result=result,
                    error=error,
                    stdout=result.get("stdout"),
                    stderr=result.get("stderr"),
                )
            return ToolExecutionResult(
                ok=True,
                tool_name=tool_name,
                result=result,
                stdout=result.get("stdout"),
                stderr=result.get("stderr"),
            )
        else:
            return ToolExecutionResult(
                ok=True,
                tool_name=tool_name,
                result=result,
            )
    except TypeError as e:
        return ToolExecutionResult(
            ok=False,
            tool_name=tool_name,
            error=str(e),
            selection_valid=True,
            arguments_valid=False,
        )
    except Exception as e:
        return ToolExecutionResult(
            ok=False,
            tool_name=tool_name,
            error=str(e),
        )


def execute_tool_streaming(
    tool_name: str,
    arguments: Dict[str, Any],
    context: Optional[ToolExecutionContext] = None,
) -> AsyncIterator[Dict[str, Any]]:
    """Execute a tool with streaming output (for bash)."""
    if tool_name != "bash":
        # Non-streaming fallback
        result = execute_tool(tool_name, arguments, context)
        yield result.to_dict()
        return

    command = arguments.get("command", "")

    # Security validation before streaming execution
    security_result = validate_bash_command(command)
    permissions = context.permissions if context else {}

    if not permissions.get("allow_shell", False):
        yield {
            "ok": False,
            "tool_name": "bash",
            "error": f"Shell access not permitted. Set allow_shell=True to run: {command}",
        }
        return

    if security_result == SecurityResult.DENY:
        yield {"ok": False, "tool_name": "bash", "error": f"Command blocked by security policy: {command}"}
        return
    if context and context.command_runner is not None:
        try:
            result = context.command_runner.run(
                command, cwd=context.cwd, timeout=60
            )
            payload = {
                "ok": result.returncode == 0,
                "tool_name": "bash",
                "stdout": result.stdout,
                "stderr": result.stderr,
                "returncode": result.returncode,
            }
            if hasattr(context.command_runner, "result_metadata"):
                payload.update(context.command_runner.result_metadata(result))
            yield payload
        except subprocess.TimeoutExpired:
            yield {"ok": False, "tool_name": "bash", "error": "Command timed out"}
        except Exception as exc:
            yield {"ok": False, "tool_name": "bash", "error": str(exc)}
        return

    try:
        for event in stream_with_backend(
            command,
            cwd=context.cwd if context else os.getcwd(),
            backend=context.sandbox_backend if context else None,
            handle=context.sandbox_handle if context else None,
            timeout_seconds=60,
        ):
            if event.result is not None:
                yield {"tool_name": "bash", **event.result.to_dict()}
            elif event.stdout:
                yield {"ok": True, "stdout": event.stdout, "tool_name": "bash"}
            elif event.stderr:
                yield {"ok": True, "stderr": event.stderr, "tool_name": "bash"}
    except SandboxBackendError as exc:
        yield {
            "ok": False,
            "tool_name": "bash",
            "error": exc.detail,
            "sandbox_error_code": exc.code.value,
            "retryable": exc.retryable,
        }
    except Exception as e:
        yield {"ok": False, "tool_name": "bash", "error": str(e)}
