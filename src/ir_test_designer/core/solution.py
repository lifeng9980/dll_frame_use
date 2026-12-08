"""WS-1000 style multi-project *solution* model (pure Python, zero Qt).

一个解决方案（``SolutionSpec``）可容纳多个相互独立的工程（``ProjectSpec``）：
每个工程拥有自己的页面/画布、流程、变量、资源与脚本。设计器只对“当前激活工程”
进行编辑，切换工程不会丢失其余工程的内存编辑结果。

本模块禁止导入 ``PySide6`` / ``silx`` / ``ir_test_designer.gui``。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ir_test_designer.core.project import (
    FlowSpec,
    PageSpec,
    ProjectSpec,
    ResourceSpec,
    new_default_project,
    new_id,
)


#: 空白工程的默认逻辑仪器（中文名, kind），与配置页“资源管理”的 6 类标准仪器一致。
DEFAULT_RESOURCES: tuple[tuple[str, str], ...] = (
    ("探测器电源", "power_supply"),
    ("黑体", "blackbody"),
    ("探测器", "detector"),
    ("图像采集卡", "camera"),
    ("数字万用表", "dmm"),
    ("工位串口", "serial"),
)

#: 空白工程的默认页面标题。
DEFAULT_PAGE_TITLE = "主操作页"

#: 空白工程的默认流程名称。
DEFAULT_FLOW_NAME = "主流程"

#: 新建解决方案的默认名称。
DEFAULT_SOLUTION_NAME = "未命名解决方案"


def create_blank_project(name: str = "未命名工程") -> ProjectSpec:
    """Build a fresh blank project: 1 page + 1 flow + 6 default logical resources."""
    return ProjectSpec(
        project_id=new_id("proj"),
        name=name or "未命名工程",
        description="空白工程",
        pages=[PageSpec(id=new_id("page"), title=DEFAULT_PAGE_TITLE)],
        flows=[FlowSpec(id=new_id("flow"), name=DEFAULT_FLOW_NAME)],
        scripts=[],
        resources=[ResourceSpec(id=new_id("res"), name=res_name, kind=res_kind) for res_name, res_kind in DEFAULT_RESOURCES],
        parameters=[],
    )


@dataclass
class SolutionSpec:
    """A WS-1000 solution: an ordered set of independent projects."""

    name: str = DEFAULT_SOLUTION_NAME
    projects: list[ProjectSpec] = field(default_factory=list)
    active_project_id: str = ""
    project_dirs: dict[str, Path] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.active_project_id and self.projects:
            self.active_project_id = self.projects[0].project_id

    # ------------------------------------------------------------------ 查询
    def get_project(self, project_id: str) -> ProjectSpec | None:
        """Return the project with ``project_id`` or ``None``."""
        return next((p for p in self.projects if p.project_id == project_id), None)

    def active_project(self) -> ProjectSpec:
        """Return the currently active project (falls back to the first one)."""
        project = self.get_project(self.active_project_id)
        if project is not None:
            return project
        if not self.projects:
            raise ValueError("解决方案中没有工程")
        project = self.projects[0]
        self.active_project_id = project.project_id
        return project

    def project_dir(self, project_id: str) -> Path | None:
        """Return the on-disk directory bound to ``project_id`` (``None`` for unsaved)."""
        return self.project_dirs.get(project_id)

    def set_project_dir(self, project_id: str, project_dir: Path | str | None) -> None:
        """Bind (or unbind, when ``None``) the disk directory of a project."""
        if project_dir is None:
            self.project_dirs.pop(project_id, None)
        else:
            self.project_dirs[project_id] = Path(project_dir).resolve()

    def project_by_dir(self, project_dir: Path | str) -> ProjectSpec | None:
        """Return the project already bound to ``project_dir`` (case-insensitive on Windows)."""
        try:
            target = Path(project_dir).resolve()
        except OSError:  # pragma: no cover - defensive
            return None
        for project in self.projects:
            bound = self.project_dirs.get(project.project_id)
            if bound is not None and bound == target:
                return project
        return None

    # ------------------------------------------------------------------ 变更
    def add_project(self, project: ProjectSpec, project_dir: Path | None = None) -> ProjectSpec:
        """Add (or replace by ``project_id``) a project and make it active."""
        for index, existing in enumerate(self.projects):
            if existing.project_id == project.project_id:
                self.projects[index] = project
                break
        else:
            self.projects.append(project)
        if project_dir is not None:
            self.set_project_dir(project.project_id, project_dir)
        self.active_project_id = project.project_id
        return project

    def create_blank_project(self, name: str = "未命名工程") -> ProjectSpec:
        """Create a blank project, add it to the solution, and activate it."""
        return self.add_project(create_blank_project(name))

    def remove_project(self, project_id: str) -> None:
        """Drop a project (and its directory binding); active falls back to the first left."""
        if self.get_project(project_id) is None:
            return
        self.projects = [p for p in self.projects if p.project_id != project_id]
        self.project_dirs.pop(project_id, None)
        if self.active_project_id == project_id:
            self.active_project_id = self.projects[0].project_id if self.projects else ""

    def set_active(self, project_id: str) -> ProjectSpec:
        """Switch the active project, raising ``KeyError`` for unknown ids."""
        project = self.get_project(project_id)
        if project is None:
            raise KeyError(f"解决方案中不存在工程: {project_id}")
        self.active_project_id = project_id
        return project

    # ------------------------------------------------------------------ 便捷构造
    @classmethod
    def with_project(cls, project: ProjectSpec | None = None, *, name: str = DEFAULT_SOLUTION_NAME) -> SolutionSpec:
        """Build a single-project solution (used when the Designer boots)."""
        first = project or new_default_project()
        return cls(name=name, projects=[first], active_project_id=first.project_id)
