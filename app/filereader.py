"""Reads attached text/config/IaC files (Terraform, Kubernetes YAML, Dockerfile, Jenkinsfile, ...) and zipped repos.

Secrets are redacted (best effort) BEFORE any text is sent to a model provider.
"""
import os
import re
import zipfile
from pathlib import Path

from .config import UPLOADS

REDACT = os.getenv("REDACT_SECRETS", "1") != "0"
MAX_FILE, MAX_TOTAL, MAX_ZIP_MEMBER, MAX_ZIP_FILES = 20000, 80000, 2_000_000, 200

TEXT_EXT = {
    ".txt", ".md", ".rst", ".csv", ".tsv", ".json", ".jsonc", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".properties",
    ".xml", ".log", ".sql", ".html", ".css", ".js", ".ts", ".jsx", ".tsx", ".py", ".sh", ".bash", ".zsh", ".ps1", ".bat", ".cmd",
    ".go", ".java", ".kt", ".rb", ".rs", ".c", ".cpp", ".h", ".cs", ".php", ".groovy", ".gradle", ".scala",
    ".tf", ".tfvars", ".hcl", ".tpl", ".tmpl", ".j2", ".jinja", ".bicep", ".rego", ".cue", ".nomad", ".sentinel",
    ".dockerfile", ".mk", ".service", ".timer", ".cnf", ".tfbackend", ".pkr", ".ansible", ".gitignore", ".dockerignore",
}
TEXT_NAMES = {"dockerfile", "jenkinsfile", "makefile", "vagrantfile", "procfile", "gemfile", "pipfile", "caddyfile", "kustomization",
              "chart.yaml", "values.yaml", "requirements.txt", "readme", "license", "codeowners", "taskfile"}
BLOCK_SUFFIX = (".tfstate", ".tfstate.backup", ".pem", ".key", ".pfx", ".p12", ".kdbx", ".jks", ".ppk")
BLOCK_NAMES = {"id_rsa", "id_ed25519", "id_ecdsa", ".htpasswd", "credentials", ".netrc"}
SKIP_DIRS = {".git", ".terraform", "node_modules", "__pycache__", ".venv", "venv", "vendor", ".idea", ".vscode", "dist", "build"}


def is_blocked(name: str) -> bool:
    n = name.lower()
    return n.endswith(BLOCK_SUFFIX) or n in BLOCK_NAMES or n == ".env" or n.startswith(".env.")


def is_text(name: str) -> bool:
    n = name.lower()
    return (Path(n).suffix in TEXT_EXT or n in TEXT_NAMES or n.startswith("dockerfile") or n.startswith("jenkinsfile")
            or n.endswith((".tf.json", ".yaml.j2", ".yml.j2")))


def decode(raw: bytes):
    """Text from bytes (UTF-8, UTF-8 BOM, UTF-16 from PowerShell). None if it looks binary."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    if b"\x00" in raw[:4096]:
        return None
    return raw.decode("utf-8-sig", errors="replace")


# ---------------- secret redaction ----------------
_NAME = r"[\w.\-]*(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|connection[_-]?string|key-data|sas[_-]?token)[\w.\-]*"
KV = re.compile(rf'(?im)^([ \t]*(?:-[ \t]+)?"?)({_NAME})("?[ \t]*[:=][ \t]*)("[^"\n]*"|\'[^\'\n]*\'|[^\s#,\n]+)')
FLAG = re.compile(r"(?i)(--?(?:password|passwd|token|secret|api-key|client-secret)[= ])(\S+)")
PRIV = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")
TOKENS = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|\bghp_[A-Za-z0-9]{36}\b|\bsk-[A-Za-z0-9_\-]{20,}\b|\bAIza[0-9A-Za-z_\-]{35}\b|\bxox[bp]-[A-Za-z0-9\-]{10,}\b")
REF = re.compile(r"""^["']?(\$\{|\$\(|\{\{|<%|var\.|local\.|data\.|module\.|each\.|self\.|aws_|azurerm_|google_|kubernetes_|random_|\*\*\*|<REDACTED)""", re.I)
KEEP_NAMES = {"secretname", "secretkeyref", "secretref", "secrets", "secretproviderclass", "tokenfile", "passwordfile"}
KEEP_SUFFIX = ("name", "ref", "arn", "_id", "_ids", "_path", "_file", "path", "file")


def redact(text: str):
    n = 0

    def kv(m):
        nonlocal n
        name, val = m.group(2), m.group(4)
        low, bare = name.lower(), val.strip("\"'")
        if (low in KEEP_NAMES or low.endswith(KEEP_SUFFIX) or REF.match(val) or len(bare) < 3
                or bare.lower() in {"null", "true", "false", "none", "~", "|", ">", "required", "sensitive"}):
            return m.group(0)
        n += 1
        return f'{m.group(1)}{name}{m.group(3)}"***REDACTED***"'

    def sub(rx, repl, s):
        nonlocal n
        s, k = rx.subn(repl, s)
        n += k
        return s

    text = sub(PRIV, "[PRIVATE KEY REDACTED]", text)
    text = sub(TOKENS, "[TOKEN REDACTED]", text)
    text = KV.sub(kv, text)
    text = sub(FLAG, r"\1***REDACTED***", text)
    return text, n


def _prep(text: str):
    return redact(text) if REDACT else (text, 0)


# ---------------- prompt sections ----------------
def _find(file_id: str) -> Path:
    fid = re.sub(r"[^a-f0-9]", "", str(file_id))
    m = list(UPLOADS.glob(f"{fid}_*")) if fid else []
    if not m:
        raise FileNotFoundError(f"no uploaded file with id {file_id}")
    return m[0]


def _display(path: Path) -> str:
    return path.name.split("_", 1)[-1]


def _text_section(text: str, name: str, fid: str):
    text, n = _prep(text)
    body = text[:MAX_FILE]
    more = (f"\n[... truncated: {len(text) - MAX_FILE} more characters. Call read_attachment(file_id='{fid}', offset={MAX_FILE}) to continue]"
            if len(text) > MAX_FILE else "")
    red = f" [{n} secret value(s) redacted]" if n else ""
    return f"--- {name} (file_id={fid}){red} ---\n{body}{more}", n


def _zip_section(path: Path, name: str, fid: str):
    try:
        z = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        return f"[Attached file: name={name} file_id={fid} - not a valid zip]", 0
    infos = [i for i in z.infolist() if not i.is_dir()]
    if sum(i.file_size for i in infos) > 200_000_000:
        return f"[Attached zip {name}: too large to read]", 0
    def ok(i):
        p = Path(i.filename)
        return (not any(x in SKIP_DIRS for x in p.parts) and is_text(p.name) and not is_blocked(p.name) and i.file_size <= MAX_ZIP_MEMBER)
    keep = sorted([i for i in infos if ok(i)], key=lambda i: (Path(i.filename).suffix not in (".tf", ".yaml", ".yml"), i.filename))
    skipped = len(infos) - len(keep)
    out, used, total_red, shown = [f"--- {name} (zip, file_id={fid}): {len(infos)} files, {skipped} skipped (binary/blocked/vendored) ---",
                                   "Files:\n" + "\n".join(i.filename for i in keep[:150])], 0, 0, 0
    for i in keep[:MAX_ZIP_FILES]:
        if used > MAX_TOTAL:
            break
        text = decode(z.read(i))
        if text is None:
            continue
        text, n = _prep(text)
        total_red += n
        chunk = text[:6000] + (f"\n[... truncated; read_attachment(file_id='{fid}', member='{i.filename}', offset=6000)]" if len(text) > 6000 else "")
        out.append(f"=== {i.filename} ===\n{chunk}")
        used += len(chunk)
        shown += 1
    if shown < len(keep):
        out.append(f"[{len(keep) - shown} more file(s) not shown; use read_attachment(file_id='{fid}', member='<path>')]")
    if total_red:
        out.append(f"[{total_red} secret value(s) redacted]")
    return "\n".join(out), total_red


def prompt_section(path: Path, name: str, fid: str):
    """(text_for_prompt, number_of_secrets_redacted)"""
    low = name.lower()
    if is_blocked(name):
        return (f"[Attached file: {name} (file_id={fid}) was NOT sent to the model: this type usually holds secrets "
                "(state files, private keys, .env). Paste the relevant non-secret parts instead.]"), 0
    if low.endswith(".zip"):
        return _zip_section(path, name, fid)
    if is_text(name):
        text = decode(path.read_bytes()[:5_000_000])
        if text is not None:
            return _text_section(text, name, fid)
    return f"[Attached file: name={name} file_id={fid} (not a readable text file)]", 0


def read_attachment(file_id: str, member: str | None = None, offset: int = 0, length: int = 20000) -> dict:
    """Tool: page through a large text file, or read one file inside an attached zip (omit member to list the zip)."""
    path = _find(file_id)
    name = _display(path)
    length = max(1, min(int(length), 40000))
    if name.lower().endswith(".zip"):
        z = zipfile.ZipFile(path)
        if not member:
            return {"files": [i.filename for i in z.infolist() if not i.is_dir()][:500]}
        if member not in z.namelist():
            return {"error": f"'{member}' not in zip"}
        if is_blocked(Path(member).name):
            return {"error": "that file type is blocked because it usually contains secrets"}
        raw = z.read(member)[:MAX_ZIP_MEMBER]
    else:
        if is_blocked(name):
            return {"error": "that file type is blocked because it usually contains secrets"}
        raw = path.read_bytes()[:5_000_000]
    text = decode(raw)
    if text is None:
        return {"error": "binary file"}
    text, n = _prep(text)
    offset = max(0, int(offset))
    chunk = text[offset:offset + length]
    return {"text": chunk, "total_chars": len(text), "next_offset": offset + len(chunk) if offset + len(chunk) < len(text) else None,
            "secrets_redacted": n}
