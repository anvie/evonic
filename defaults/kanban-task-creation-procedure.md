---
description: Kanban task creation standards: full context, explicit dependencies, atomic tasks with write output
created: 2026-12-05T10:40:00+00:00
updated: 2026-12-05T10:40:00+00:00
---

# Kanban Task Creation Procedure

## Principles

1. **Stateless agents**: Agents working from kanban tasks have no memory of prior conversations. Every task description must be self-contained with the full project context.
2. **Dependencies must be explicit**: Always set the `dependencies` parameter when creating tasks that depend on others.
3. **Project identification**: Every project-based task description must identify the project by name. The root directory path should be included if known. Non-project tasks (e.g., creating reminders, schedules) are exempt. If the project is unknown, the agent must ask the user which project this task belongs to before proceeding.
4. **Language**: All Kanban task titles and descriptions must be written in English unless the user explicitly requests another language.
5. **No assignment by default**: When creating a kanban task, do NOT assign it to any agent by default, except user ask explicitly.
6. **Atomic tasks with write output**: Every task must be atomic, meaning it produces exactly one concrete and verifiable outcome, and that outcome must include a write deliverable (code, files, configuration, documents, or other persisted changes).
   - **No purely read-only tasks.** Do not create tasks whose only purpose is investigation, exploration, analysis, review, or audit, with no write output.
   - **Merge read-only work into the write task it serves.** If read-only work belongs to the same piece of work as a write task (e.g., reading code before changing it, reviewing a file before patching it), fold it into that write task. Do not create a separate task for it.
   - **Standalone read-only is an exception only for a genuine parallel spike.** A read-only task is allowed only when its findings gate separate downstream work that cannot yet be written and that work runs in parallel. Such a task must be explicitly marked as read-only and must state the deliverable or gate it unblocks.
   - Note: merging a directly-serving read-only step into its write task is **not** scope creep; it is required by this principle.

## Procedure

### Step 1: Define the main goal

Every task description must start with a `## Main Goal` section that describes the overall project/feature being built. This ensures stateless agents know what the bigger picture is.

### Step 2: Decide on task boundaries

- **Atomic first**: each task must produce one concrete write deliverable. Any read-only step (investigation, analysis, review) that directly serves a write task in the same piece of work must be merged into that write task, not created as its own task.
- If tasks are **independent** (can be done in parallel), create separate kanban tasks.
- If tasks are **correlated** (one depends on another), they should still be separate tasks but linked via `dependencies`.
- If tasks are so tightly coupled that they cannot be worked on independently, they should be **one single kanban task**.

### Step 3: Write a rich description

Each task description must include:

- **Project Scope**: The project name (required for project-based tasks) and root directory path if known. This must be the very first thing in every project-based task description. Skip for non-project tasks like reminders or schedules. If the project is unknown, ask the user.
- **Main Goal**: The complete project context (copy-pasted into each task).
- **This Task scope**: What specific files and changes belong to this task.
- **Technical details**: Code snippets, class/method names, line number references.
- **Critical requirements**: Thread safety, edge cases, error handling.
- **What NOT to do**: Explicitly state out-of-scope work to prevent scope creep. Do not list a directly-serving read-only step as out of scope: merging it into this task is correct and is not scope creep.
- **Dependencies**: Which task IDs this task depends on, and which parts can still be done in parallel.

### Step 4: Set dependencies

Use `kanban_create_task` with the `dependencies` parameter:

```
dependencies: [357]  // array of task IDs this task depends on
```

Or update an existing task:

```
kanban_update_task({task_id: "359", dependencies: [357]})
```

### Step 5: Assign priority

- `high` for blockers or critical-path work
- `medium` for important but not blocking
- `low` for nice-to-haves

### Example Template

```
## Main Goal

[Describe the overall feature/project. Every task gets this same section.]

## This Task (Task N of M)

[Specific scope for this task. Files changed, methods added, behaviors expected.]

### Dependencies

- Depends on: [list of task IDs or "None"]
- Independent of: [list of task IDs that can run in parallel]
```

## Language

All technical kanban task titles and descriptions must be written in English unless the user explicitly requests another language. This keeps tasks self-contained and consistently actionable by agents across the Evonic platform.

A task draft must begin with **Project Scope** and explicitly state the project identity and root path. It must also declare dependencies and whether the work is independent; task descriptions should include a concrete technical scope, relevant integration points or files when validated, critical requirements, verification-oriented Definition of Done, and explicit out-of-scope constraints.
