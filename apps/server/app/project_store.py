import json
import os
import uuid
from pathlib import Path

from .models import (
    CreateMilestoneRequest,
    CreateProjectRequest,
    Project,
    ProjectLifecycle,
    ProjectMilestone,
    UpdateMilestoneRequest,
    UpdateProjectLifecycleRequest,
    Workspace,
)
from .path_safety import is_path_inside_directory
from .project_repository import ProjectRepositoryError, bootstrap_project_repository
from .product_run_confinement import (
    ProductRunConfinementError,
    auto_workspace_root_for,
    configured_product_root,
    default_workspace_root_for,
    validate_workspace_root,
)


class ProjectStoreError(Exception):
    """Domain-level validation failure raised by ProjectStore -- the
    caller turns this into an HTTP 4xx response, never a partial write.
    Mirrors PlatformRoleError's exact shape (platform_role_store.py).
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class InvalidCurrentStageMilestoneError(ProjectStoreError):
    """`current_stage_milestone_id` does not resolve against this same
    Project's own `lifecycle.milestones` (Project Plan Consistency
    Foundation Phase 1 ADR SS5.3) -- the caller turns this into a 400
    response. The existing Project is left completely untouched.
    """


class UnsafeWorkspacePathError(ProjectStoreError):
    """A manual `request.path` given to `create_project()` is equal to,
    a descendant of, or an ancestor of a protected reference -- the
    CraftCore repository root (R1), the resolved default-Project root
    (R1b), `ADC_WORKSPACE_ROOT` (R2), or an existing Workspace path (R3)
    (Project / Workspace Isolation Hardening Phase 1 ADR SS5.3/SS5.4). The
    caller turns this into an HTTP 400 response; no Project is persisted.
    """


class WorkspacePathNotDirectoryError(UnsafeWorkspacePathError):
    """A manual `request.path` that passed the containment checks does not
    physically exist or is not a directory (Project / Workspace Isolation
    Hardening ADR Revision 3 SS5.4a). CraftCore never creates a custom path
    or its parents; no Project is persisted and no Git repository is
    initialized. Subclasses `UnsafeWorkspacePathError` so the existing
    `POST /api/projects` handler already answers HTTP 400.
    """


class ProjectRepositoryBootstrapError(ProjectStoreError):
    """The standard Project repository could not be bootstrapped or proven
    contained (Project Build Source Foundation ADR SS6.3/SS6.19). No
    Project is persisted. An empty physical Workspace directory may remain,
    exactly as for an auto path rejected after directory creation.
    """

    def __init__(self, message: str, code: str = "repository_bootstrap_failed") -> None:
        super().__init__(message)
        self.code = code


class ProjectStore:
    def __init__(self) -> None:
        repo_root = Path(__file__).resolve().parents[3]
        default_file = repo_root / "storage" / "projects.json"
        self._default_root = repo_root
        self._path = Path(os.getenv("ADC_PROJECTS_FILE", default_file))
        # Existing state may be mounted read-only during surface inspection.
        if not self._path.parent.is_dir():
            self._path.parent.mkdir(parents=True, exist_ok=True)

    def list_projects(self) -> list[Project]:
        if not self._path.exists():
            return [self._default_project()]

        raw = json.loads(self._path.read_text(encoding="utf-8"))
        return [Project.model_validate(item) for item in raw.get("projects", [])]

    def create_project(self, request: CreateProjectRequest) -> Project:
        project_id = str(uuid.uuid4())
        workspace_id = str(uuid.uuid4())
        if request.path and request.path.strip():
            candidate = Path(request.path).expanduser().resolve()
            self._reject_unsafe_manual_path(candidate)
            # Isolation Hardening ADR Revision 3 SS5.4a: a Custom workspace
            # path must already be an existing directory. Checked strictly
            # AFTER the containment checks, and before anything is created,
            # initialized or persisted -- CraftCore never mkdirs it or its
            # parents.
            if not candidate.exists():
                raise WorkspacePathNotDirectoryError(
                    f"Custom workspace path '{candidate}' does not exist. "
                    "It must be an existing directory; CraftCore does not create it."
                )
            if not candidate.is_dir():
                raise WorkspacePathNotDirectoryError(
                    f"Custom workspace path '{candidate}' is not a directory."
                )
            workspace_path = str(candidate)
        else:
            # Generated Product Root & CraftCore Platform Self-Protection ADR
            # SS9: a new auto-generated Workspace's canonical root is
            # <CRAFTCORE_PRODUCT_ROOT>/<workspace-id> -- an external tree,
            # never inside the CraftCore repository. Fails closed if the
            # product root cannot be established (ADR SS10 I3 / SS20).
            workspace = auto_workspace_root_for(workspace_id)
            self._reject_unsafe_generated_path(workspace)
            workspace_path = str(workspace)

        # Project Build Source Foundation ADR SS6.3 + Project-local ADR
        # lifecycle ADR SS7: only after every path-safety check above, make
        # Workspace.path the Project repository root (branch `main`, baseline
        # `.gitignore`, containment probe, NO automatic commit). Fail closed:
        # nothing is persisted if this does not fully succeed.
        try:
            bootstrap_project_repository(workspace_path)
        except ProjectRepositoryError as exc:
            raise ProjectRepositoryBootstrapError(
                f"Project repository could not be established: {exc.message}", code=exc.code
            ) from exc

        project = Project(
            id=project_id,
            name=request.name.strip(),
            workspaces=[
                Workspace(
                    id=workspace_id,
                    name=(request.workspace_name or "Default").strip(),
                    path=workspace_path,
                )
            ],
        )
        projects = self.list_projects()
        projects.append(project)
        self._save(projects)
        return project

    def rename_project(self, project_id: str, new_name: str) -> Project | None:
        """Update only `Project.name`. Mirrors `update_lifecycle()`'s exact
        read-modify-write shape by `project.id` -- `Project.id`,
        `Workspace.id`, and `Workspace.path` are never touched, and no
        other field is affected by `model_copy(update={"name": ...})`.
        """
        projects = self.list_projects()
        updated_project: Project | None = None
        next_projects: list[Project] = []

        for project in projects:
            if project.id != project_id:
                next_projects.append(project)
                continue

            updated_project = project.model_copy(update={"name": new_name.strip()})
            next_projects.append(updated_project)

        if updated_project is None:
            return None

        self._save(next_projects)
        return updated_project

    def remove_project(self, project_id: str) -> bool:
        projects = self.list_projects()
        next_projects = [project for project in projects if project.id != project_id]
        if len(next_projects) == len(projects):
            return False

        self._save(next_projects)
        return True

    def update_lifecycle(self, project_id: str, request: UpdateProjectLifecycleRequest) -> Project | None:
        projects = self.list_projects()
        updated_project: Project | None = None
        next_projects: list[Project] = []

        for project in projects:
            if project.id != project_id:
                next_projects.append(project)
                continue

            # Project Plan Consistency Foundation Phase 1 ADR SS5.3: a
            # non-empty current_stage_milestone_id must resolve against
            # this same Project's own lifecycle.milestones -- enforced
            # here, not only at the main.py HTTP boundary, so the
            # invariant holds for every caller of this store method, not
            # only the one existing endpoint. An empty string (explicit
            # "unset") is always valid and skips this check, exactly like
            # the endpoint-level check it mirrors.
            stage_milestone_id = request.current_stage_milestone_id.strip()
            if stage_milestone_id and not any(
                milestone.id == stage_milestone_id for milestone in project.lifecycle.milestones
            ):
                raise InvalidCurrentStageMilestoneError(
                    "Current Stage must reference an existing Milestone of this Project."
                )

            updated_project = project.model_copy(
                update={
                    "lifecycle": project.lifecycle.model_copy(
                        update={
                            "goal": request.goal.strip(),
                            "architecture_notes": request.architecture_notes.strip(),
                            "current_stage_milestone_id": stage_milestone_id,
                        }
                    )
                }
            )
            next_projects.append(updated_project)

        if updated_project is None:
            return None

        self._save(next_projects)
        return updated_project

    def create_milestone(self, project_id: str, request: CreateMilestoneRequest) -> Project | None:
        projects = self.list_projects()
        updated_project: Project | None = None
        next_projects: list[Project] = []

        for project in projects:
            if project.id != project_id:
                next_projects.append(project)
                continue

            milestone = ProjectMilestone(
                id=str(uuid.uuid4()),
                title=request.title.strip() or "Untitled milestone",
                description=request.description.strip(),
                # `request.status` is `MilestoneStatus` (Project Plan
                # Consistency Foundation Phase 1 ADR SS5.1): Pydantic's
                # `Literal["planned", "completed"]` validation already
                # guarantees a non-empty, conforming value here, so the
                # previous `.strip() or "planned"` fallback -- needed only
                # when this field was free text -- is no longer reachable.
                status=request.status,
                notes=request.notes.strip(),
            )
            lifecycle = project.lifecycle.model_copy(update={"milestones": [*project.lifecycle.milestones, milestone]})
            updated_project = project.model_copy(update={"lifecycle": lifecycle})
            next_projects.append(updated_project)

        if updated_project is None:
            return None

        self._save(next_projects)
        return updated_project

    def update_milestone(self, project_id: str, milestone_id: str, request: UpdateMilestoneRequest) -> Project | None:
        projects = self.list_projects()
        updated_project: Project | None = None
        next_projects: list[Project] = []

        for project in projects:
            if project.id != project_id:
                next_projects.append(project)
                continue

            milestone_exists = any(milestone.id == milestone_id for milestone in project.lifecycle.milestones)
            if not milestone_exists:
                return None

            milestones = [
                milestone.model_copy(
                    update={
                        "title": request.title.strip() or "Untitled milestone",
                        "description": request.description.strip(),
                        # See create_milestone()'s equivalent comment: the
                        # `.strip() or "planned"` fallback is no longer
                        # reachable now that `request.status` is typed
                        # `MilestoneStatus`.
                        "status": request.status,
                        "notes": request.notes.strip(),
                    }
                )
                if milestone.id == milestone_id
                else milestone
                for milestone in project.lifecycle.milestones
            ]
            lifecycle = project.lifecycle.model_copy(update={"milestones": milestones})
            updated_project = project.model_copy(update={"lifecycle": lifecycle})
            next_projects.append(updated_project)

        if updated_project is None:
            return None

        self._save(next_projects)
        return updated_project

    def remove_milestone(self, project_id: str, milestone_id: str) -> Project | None:
        projects = self.list_projects()
        updated_project: Project | None = None
        next_projects: list[Project] = []

        for project in projects:
            if project.id != project_id:
                next_projects.append(project)
                continue

            milestones = [
                milestone for milestone in project.lifecycle.milestones if milestone.id != milestone_id
            ]
            if len(milestones) == len(project.lifecycle.milestones):
                return None

            # Project Plan Consistency Foundation Phase 1 ADR SS5.3: clear
            # Current Stage synchronously, in this same read-modify-write,
            # if it pointed at the Milestone just deleted -- never leaving
            # a dangling `current_stage_milestone_id` readable afterward.
            # No automatic replacement Milestone is chosen (ADR SS3.3
            # point 2): the user must explicitly pick a new Current Stage.
            lifecycle_update: dict[str, object] = {"milestones": milestones}
            if project.lifecycle.current_stage_milestone_id == milestone_id:
                lifecycle_update["current_stage_milestone_id"] = ""

            lifecycle = project.lifecycle.model_copy(update=lifecycle_update)
            updated_project = project.model_copy(update={"lifecycle": lifecycle})
            next_projects.append(updated_project)

        if updated_project is None:
            return None

        self._save(next_projects)
        return updated_project

    def get_workspace(self, project_id: str, workspace_id: str) -> Workspace | None:
        for project in self.list_projects():
            if project.id != project_id:
                continue
            for workspace in project.workspaces:
                if workspace.id == workspace_id:
                    return workspace
        return None

    def get_milestone(self, project_id: str, milestone_id: str) -> ProjectMilestone | None:
        """Resolve `milestone_id` inside the given Project's own
        `lifecycle.milestones` only -- never across Projects, even when a
        real, valid milestone with that id exists elsewhere (Milestone
        Activity Linkage Foundation Phase 1 ADR SS8 step C). Mirrors
        `get_workspace()`'s exact read-the-list/find-by-id shape.
        """
        for project in self.list_projects():
            if project.id != project_id:
                continue
            for milestone in project.lifecycle.milestones:
                if milestone.id == milestone_id:
                    return milestone
        return None

    def list_milestones(self, project_id: str) -> list[ProjectMilestone]:
        """Return every Milestone belonging to `project_id`, in stored
        order, for backend-owned Milestone prompt context (Agent-Proposed
        Artifact->Milestone Link Foundation Phase 1 ADR SS9). Never
        filtered by `status` -- `ProjectMilestone.status` is free text and
        every Milestone is eligible regardless of its current value.

        Returns an empty list, and never raises, for an unknown
        `project_id` -- the same posture `get_workspace()`/`get_milestone()`
        already take for an unmatched id. Like every method in this class,
        this re-derives its result from a fresh `list_projects()` read on
        every call, so the returned list -- and every Milestone inside it
        -- is never a stored or shared reference: mutating either can never
        affect persisted state.
        """
        for project in self.list_projects():
            if project.id != project_id:
                continue
            return list(project.lifecycle.milestones)
        return []

    def _reject_unsafe_manual_path(self, candidate: Path) -> None:
        """Project / Workspace Isolation Hardening Phase 1 ADR SS5.3/SS5.4,
        extended by the Generated Product Root & CraftCore Platform
        Self-Protection ADR SS15.2: reject a manual-path candidate that is
        equal to, a descendant of, or an ancestor of any protected
        reference -- R1 (the CraftCore repository root), R1b (the resolved
        default-Project root, now `<CRAFTCORE_PRODUCT_ROOT>/_default`), R2
        (`CRAFTCORE_PRODUCT_ROOT`), or R3 (any existing Workspace path, read
        fresh on every call, never cached). Called strictly from
        `create_project()`, strictly on the manual-path branch, before any
        `Workspace`/`Project` is constructed and before `self._save()`.
        Uses the existing `path_safety.is_path_inside_directory()` in both
        directions per reference -- equal counts as "inside" already, so no
        separate equality check is needed (Phase 1 ADR SS5.4). Also runs the
        shared canonical-root validation (protected CraftCore trees,
        product-root parent guard, overlap) as defense-in-depth; the runtime
        Product Run pre-flight (I2) re-runs it independently.
        """
        try:
            product_root = configured_product_root()
        except ProductRunConfinementError as exc:
            raise UnsafeWorkspacePathError(str(exc)) from exc

        existing_roots = [
            workspace.path
            for project in self.list_projects()
            for workspace in project.workspaces
        ]
        try:
            validate_workspace_root(
                candidate, other_workspace_roots=existing_roots, require_exists=False
            )
        except ProductRunConfinementError as exc:
            raise UnsafeWorkspacePathError(str(exc)) from exc

        references: list[tuple[str, Path]] = [
            ("R1 (the CraftCore repository root)", self._default_root.resolve()),
            ("R1b (the resolved default-Project root)", default_workspace_root_for().resolve()),
            ("R2 (CRAFTCORE_PRODUCT_ROOT)", product_root),
        ]
        for project in self.list_projects():
            for workspace in project.workspaces:
                references.append(
                    (
                        f"R3 (existing Workspace '{workspace.name}' of Project '{project.name}')",
                        Path(workspace.path).resolve(),
                    )
                )

        for label, reference in references:
            if is_path_inside_directory(candidate, reference) or is_path_inside_directory(reference, candidate):
                raise UnsafeWorkspacePathError(
                    f"Workspace path '{candidate}' is not an independent external path: "
                    f"it is equal to, a subdirectory of, or a parent directory of {label} ('{reference}')."
                )

    def _reject_unsafe_generated_path(self, candidate: Path) -> None:
        """Generated Product Root & CraftCore Platform Self-Protection ADR
        SS15.2: the auto-generated Workspace root
        (`<CRAFTCORE_PRODUCT_ROOT>/<workspace-id>`) also runs the shared
        canonical-root safety + uniqueness validation against every
        existing registered Workspace root, read fresh. A fresh UUID makes
        an exact collision structurally impossible, so this is an explicit
        assertion rather than a load-bearing filter -- but it is now
        actually performed (SS15.2 "тривиально выполняется построением
        UUID, но проверка явная"), and it also fails closed if
        `CRAFTCORE_PRODUCT_ROOT` is itself misconfigured relative to a
        protected CraftCore tree. On the (pathological) rejection path the
        empty directory `auto_workspace_root_for()` just created is left in
        place, exactly as an auto path is expected to exist at creation;
        no Project or Workspace is persisted. Unlike `_reject_unsafe_manual_path` this
        does not apply the R1/R1b/R2 manual-path guards: an auto path is
        *meant* to live under `CRAFTCORE_PRODUCT_ROOT`, and
        `validate_workspace_root` already allows that (only equality with
        or an ancestor of the product root is rejected). Called strictly
        from `create_project()` on the auto-path branch, after
        `auto_workspace_root_for()` and before any `Workspace`/`Project`
        is constructed.
        """
        existing_roots = [
            workspace.path
            for project in self.list_projects()
            for workspace in project.workspaces
        ]
        try:
            validate_workspace_root(
                candidate, other_workspace_roots=existing_roots, require_exists=False
            )
        except ProductRunConfinementError as exc:
            raise UnsafeWorkspacePathError(str(exc)) from exc

    def _save(self, projects: list[Project]) -> None:
        payload = {"projects": [project.model_dump() for project in projects]}
        self._path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _default_project(self) -> Project:
        # Generated Product Root & CraftCore Platform Self-Protection ADR
        # SS10 I1 / SS16: the synthesized default Workspace root is the safe
        # external `<CRAFTCORE_PRODUCT_ROOT>/_default` -- never the
        # repository root and never `ADC_DEFAULT_PROJECT_ROOT`. Best-effort
        # creation here; if the external root cannot be established the path
        # is still reported (so ordinary non-Product listing does not fail),
        # but the runtime Product Run pre-flight fails closed against it
        # (I3) -- there is no silent fallback to a CraftCore-owned root.
        try:
            root = default_workspace_root_for(create=True)
        except ProductRunConfinementError:
            root = default_workspace_root_for(create=False)
        return Project(
            id="default",
            name=os.getenv("ADC_DEFAULT_PROJECT_NAME", "AI Dev Console"),
            lifecycle=ProjectLifecycle(),
            workspaces=[
                Workspace(
                    id="default",
                    name="Default",
                    path=str(root),
                )
            ],
        )
