import json
import os
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock

_LANGUAGES = {
    ".py": "python", ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript",
    ".ts": "typescript", ".tsx": "tsx",
}
_DECLARATIONS = {
    "function_definition", "class_definition", "function_declaration",
    "generator_function_declaration", "class_declaration", "abstract_class_declaration",
    "method_definition", "method_signature", "abstract_method_signature", "function_signature",
}


@dataclass
class Symbol:
    path: str
    name: str
    signature: str
    line: int
    end: int
    context: str

    @property
    def document(self):
        return f"{self.name} {self.signature} {self.path} {self.context}"


def _symbols(parser, path, source):
    def read(node, end=None):
        return source[node.start_byte:end if end is not None else node.end_byte].decode("utf-8", "replace")

    stack = [(parser.parse(source).root_node, ())]
    while stack:
        node, parents = stack.pop()
        name_node = node.child_by_field_name("name")
        body = node.child_by_field_name("body")
        value = node.child_by_field_name("value") if node.type == "variable_declarator" else None
        if value is not None and value.type in {"arrow_function", "function_expression", "class"}:
            body = value.child_by_field_name("body")
        if name_node is not None and (node.type in _DECLARATIONS or body is not None and value is not None):
            name = read(name_node)
            signature = " ".join(read(node, body.start_byte if body else None).split())[:400]
            if body is not None and body.type not in {"block", "statement_block", "class_body"}:
                signature += "…"
            previous = node.prev_named_sibling
            comment = read(previous)[:400] if previous is not None and previous.type == "comment" else ""
            excerpt = read(body, min(body.end_byte, body.start_byte + 400)) if body else ""
            parents = (*parents, name)
            yield Symbol(path, ".".join(parents), signature, node.start_point.row + 1,
                         node.end_point.row + bool(node.end_point.column), comment + " " + excerpt)
        stack.extend((child, parents) for child in reversed(node.named_children))


def _git_files(root):
    out = subprocess.check_output(["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"])
    return [os.fsdecode(name) for name in out.split(b"\0") if name]


class RepoMap:
    def __init__(self, root, files=None):
        self.root = root.resolve()
        self.files = files or (lambda: _git_files(self.root))
        self.path = self.root / ".agent" / "repomap.json"
        self._lock = RLock()
        self._parsers = {}
        self.records = {}
        if self.path.is_file():
            if not self.path.resolve().is_relative_to(self.root):
                raise ValueError(f"RepoMap path leaves the project: {self.path}")
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self.records = {name: (tuple(record[0]), [Symbol(**item) for item in record[1]]) for name, record in raw.items()}

    def refresh(self):
        from tree_sitter_language_pack import get_parser

        with self._lock:
            current = {}
            for name in sorted(set(self.files())):
                path = self.root / name
                grammar = _LANGUAGES.get(path.suffix)
                if grammar is None or path.is_symlink() or not path.is_file() or path.resolve() != path:
                    continue
                stat = path.stat()
                stamp = (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
                if name in self.records and self.records[name][0] == stamp:
                    current[name] = self.records[name]
                    continue
                if grammar not in self._parsers:
                    self._parsers[grammar] = get_parser(grammar)
                current[name] = (stamp, list(_symbols(self._parsers[grammar], name, path.read_bytes())))
            unchanged = current.keys() == self.records.keys() and all(
                record is self.records[name] for name, record in current.items()
            )
            if unchanged and self.path.is_file():
                return self.records
            if not self.path.parent.resolve().is_relative_to(self.root):
                raise ValueError(f"RepoMap directory leaves the project: {self.path.parent}")
            self.path.parent.mkdir(exist_ok=True)
            # 临时文件与索引同目录，读取者只会看见一次完整的替换。
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as file:
                temp = Path(file.name)
            try:
                temp.write_text(json.dumps({name: [stamp, [asdict(item) for item in items]]
                                            for name, (stamp, items) in current.items()}), encoding="utf-8")
                os.replace(temp, self.path)
            finally:
                temp.unlink(missing_ok=True)
            self.records = current
            return self.records

    def overview(self, limit=24):
        with self._lock:
            paths = [(name, items) for name, (_, items) in self.records.items() if items]
            lines = [f"{name}: {', '.join(f'{symbol.name}@{symbol.line}' for symbol in items[:4])}"[:240]
                     for name, items in paths[:limit]]
            if len(paths) > limit:
                lines.append(f"… {len(paths) - limit} more files; use code_search or grep.")
            return "\n".join(lines)


class ProjectMemory:
    def __init__(self, root: Path, repo_map, workspace_map=None, *, index_changes=False):
        root = root.resolve()
        rules = root / ".agent" / "project_rules.md"
        if not rules.resolve().is_relative_to(root):
            raise ValueError(f"Project rules path leaves the project: {rules}")
        self.rules = rules.read_text(encoding="utf-8") if rules.is_file() else ""
        self.repo_map = repo_map
        self.workspace_map = workspace_map
        self.index_changes = index_changes
        self._last_revision = None

    def render(self, revision=None):
        if self.index_changes and revision != self._last_revision:
            (self.workspace_map or self.repo_map).refresh()
            self._last_revision = revision
        # 新沙盒从项目索引起步，有副本索引后以副本为准。
        index = self.workspace_map if self.workspace_map and self.workspace_map.path.is_file() else self.repo_map
        parts = []
        if self.rules:
            parts.append("# Project rules\n" + self.rules)
        if overview := index.overview():
            parts.append("# RepoMap\n" + overview)
        return "\n\n".join(parts)
