"""Fixed output writers; source objects and exception bodies are never accepted."""
from __future__ import annotations
import json
import os
import re
from pathlib import Path
import tempfile
from ..contracts import RunReport
from ..errors import AutoDataGraphError
from .files import replace_staged_file


def atomic_text(path, text):
    from ..construction.paths import io_path
    path = io_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".published-", dir=path.parent)
    tmp_io = io_path(tmp)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            os.chmod(tmp_io, 0o600)
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        replace_staged_file(tmp_io, path)
    finally:
        tmp_io.unlink(missing_ok=True)


def write_report(path, report: RunReport):
    if not isinstance(report, RunReport):
        raise AutoDataGraphError("retention_policy_violation")
    atomic_text(path, report.model_dump_json(indent=2))


def retain_check(roots, markers):
    """Inspect application artifacts only. Deployment and provider retention require separate attestation."""
    from ..construction.paths import io_path
    hits=[];checked=0
    for root in roots:
        root=io_path(root)
        for p in ([root] if root.is_file() else root.rglob('*')):
            if not p.is_file() or p.is_symlink():continue
            checked+=1
            try:
                with p.open('rb') as f:
                    overlap=b''
                    while block:=f.read(1024*1024):
                        data=overlap+block
                        if any(m.encode() in data for m in markers):
                            hits.append(str(p));break
                        overlap=data[-max([len(m.encode()) for m in markers]+[1]):]
            except OSError:raise AutoDataGraphError("retention_scan_incomplete") from None
    return {"files_checked":checked,"violations":len(hits),"paths":hits,"deployment_verified":False}
