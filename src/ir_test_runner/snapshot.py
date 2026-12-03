"""Immutable RunSnapshot with SHA-256 integrity verification (zero Qt)."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from ir_test_designer.core.project import ProjectSpec, load_project


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class RunSnapshot:
    """Frozen, immutable snapshot of a validated project for headless execution."""

    manifest_json: str
    manifest_bytes: bytes
    script_contents: Mapping[str, str]
    manifest_sha256: str
    script_digests: Mapping[str, str]
    root_dir: Path | None = None

    @property
    def project(self) -> ProjectSpec:
        """Return a fresh, isolated ProjectSpec copy reconstructed from frozen bytes."""
        spec = ProjectSpec.from_dict(json.loads(self.manifest_json))
        for scr in spec.scripts:
            if scr.path in self.script_contents:
                scr.content = self.script_contents[scr.path]
        return spec

    def verify_digests(self) -> bool:
        """Verify frozen in-memory contents and (when present) on-disk files match SHA-256."""
        if _sha256_bytes(self.manifest_bytes) != self.manifest_sha256:
            return False
        for rel_path, expected in self.script_digests.items():
            if _sha256_bytes(self.script_contents.get(rel_path, "").encode("utf-8")) != expected:
                return False
        if self.root_dir is None:
            return True
        manifest = self.root_dir / "project.json"
        if not manifest.is_file() or _sha256_bytes(manifest.read_bytes()) != self.manifest_sha256:
            return False
        for rel_path, expected in self.script_digests.items():
            p = (self.root_dir / rel_path).resolve()
            if not p.is_file() or _sha256_bytes(p.read_bytes()) != expected:
                return False
        return True


def snapshot_from_project(project: ProjectSpec) -> RunSnapshot:
    """Create an in-memory immutable snapshot from a ProjectSpec."""
    manifest_json = json.dumps(project.to_manifest_dict(), ensure_ascii=False, sort_keys=True)
    manifest_bytes = manifest_json.encode("utf-8")
    scripts = {scr.path: scr.content for scr in project.scripts}
    digests = {path: _sha256_bytes(content.encode("utf-8")) for path, content in scripts.items()}
    return RunSnapshot(
        manifest_json=manifest_json,
        manifest_bytes=manifest_bytes,
        script_contents=MappingProxyType(scripts),
        manifest_sha256=_sha256_bytes(manifest_bytes),
        script_digests=MappingProxyType(digests),
    )


def load_snapshot(project_dir: Path | str) -> RunSnapshot:
    """Load an immutable RunSnapshot from a project directory with SHA-256 digests."""
    root = Path(project_dir).resolve()
    project = load_project(root)
    manifest_raw = (root / "project.json").read_bytes()
    manifest_json = manifest_raw.decode("utf-8-sig")
    manifest_sha = _sha256_bytes(manifest_raw)
    scripts: dict[str, str] = {}
    digests: dict[str, str] = {}
    for scr in project.scripts:
        p = (root / scr.path).resolve()
        p.relative_to(root)
        raw = p.read_bytes() if p.is_file() else b""
        scripts[scr.path] = raw.decode("utf-8")
        digests[scr.path] = _sha256_bytes(raw)
    return RunSnapshot(
        manifest_json=manifest_json,
        manifest_bytes=manifest_raw,
        script_contents=MappingProxyType(scripts),
        manifest_sha256=manifest_sha,
        script_digests=MappingProxyType(digests),
        root_dir=root,
    )
