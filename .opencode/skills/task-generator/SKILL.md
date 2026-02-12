---
name: task-generator
description: Analyze investigation reports and generate actionable task lists to achieve goals
license: MIT
compatibility: opencode
metadata:
  workflow: task-planning
  audience: technical-users
  complexity: intermediate
  max-subagents: 10
  retry-policy: automatic
  retry-delay: 5s
  max-retries: 3
  timeout: none
  task-naming: kebab-case
  task-numbering: sequential-per-investigation
---

# Task Generator Skill

## What I Do

- Analyze technical investigation reports to extract actionable tasks
- Generate structured task lists with dependencies and priorities
- Create organized task folders with YAML frontmatter metadata
- Auto-assign categories based on task type and context
- Determine task priority using hybrid approach (auto-suggested + user override)
- Maintain task dependencies and logical ordering
- Generate central task index for navigation and tracking
- Save tasks to `docs/ai/tasks/` with sequential numbering
- Support flexible task folders for additional supporting files
- Track task status through lifecycle (pending, in_progress, completed, blocked)

## When to Use Me

**Use this skill when:**

- You have completed an investigation and need to create an actionable plan
- You want to break down a technical goal into specific tasks
- You need to organize work into logical, dependency-aware tasks
- You want to track progress on a technical implementation
- You need a structured approach to executing findings from research

**Do NOT use for:**

- Creating simple to-do lists (use todo list directly)
- Planning non-technical work (business analysis, content creation)
- Generating tasks without an investigation report first
- Daily task management (use project management tools)

## Task Generation Methodology

### Phase 1: Investigation Analysis

**Goal:** Parse and understand the investigation report

**Actions:**

1. Read the investigation report from `docs/ai/investigate/<report-name>.md`
2. Extract key findings, technical considerations, and recommendations
3. Identify architectural decisions and implementation requirements
4. Map findings to potential task categories
5. Identify dependencies between findings (infrastructure → development → integration)
6. Determine critical path items vs. optional enhancements

**Output:**

- Structured analysis of findings
- Categorized list of potential tasks
- Initial dependency graph

### Phase 2: Task Extraction and Refinement

**Goal:** Convert findings into concrete, actionable tasks

**Actions:**

1. For each finding, determine if it's:
   - **Infrastructure**: Setup, installation, configuration
   - **Development**: Implementation, coding, features
   - **Integration**: API, services, connections
   - **Testing**: Validation, benchmarks, quality assurance
   - **Documentation**: Guides, comments, README
2. Extract specific, actionable steps from each finding
3. Ensure tasks follow SMART criteria (Specific, Measurable, Achievable, Relevant, Time-bound)
4. Combine related items into cohesive tasks
5. Split overly broad tasks into smaller subtasks
6. Add description and implementation notes

**Output:**

- List of actionable tasks with descriptions
- Category assignments
- Initial notes from investigation findings

### Phase 3: Dependency Analysis

**Goal:** Establish logical task dependencies and ordering

**Actions:**

1. Identify natural dependencies:
   - Infrastructure tasks before any development
   - Base setup before specialized components
   - Core functionality before optimization
   - Implementation before testing
   - Service implementation before client integration
2. Detect parallelizable tasks (no dependencies)
3. Create dependency chains
4. Identify critical path (must complete in sequence)
5. Mark optional tasks (can be done in parallel or skipped)
6. Document dependencies in task metadata

**Output:**

- Dependency matrix for all tasks
- Critical path identification
- Task numbering based on dependency order

### Phase 4: Priority Assignment

**Goal:** Determine task priority using hybrid approach

**Auto-suggestion Rules:**

**High Priority:**
- Critical path infrastructure tasks
- Core functionality implementation
- Blocking items for other tasks
- Security-critical items
- Performance bottlenecks

**Medium Priority:**
- Secondary features and enhancements
- Optimization work
- Integration tasks
- Testing and validation

**Low Priority:**
- Nice-to-have features
- Documentation
- Polish and refinement
- Non-critical optimizations

**User Override:**
- Priority can be manually adjusted by editing task.md
- Auto-suggestion is starting point, not final decision

**Output:**

- Priority assignments for all tasks
- Rationale documented in task notes

### Phase 5: Task File Generation

**Goal:** Create task folders and task.md files

**Actions:**

1. Create `docs/ai/tasks/` directory if it doesn't exist
2. Generate sequential task numbers (001, 002, 003, ...)
3. Create task folders: `<task-number>-<task-slug>/`
4. Write task.md with YAML frontmatter in each folder
5. Include all metadata fields
6. Add investigation source reference
7. Link to specific findings from investigation
8. Estimated effort (if inferable)

**Output:**

- Individual task folders with task.md files
- Complete metadata for each task

### Phase 6: Index Generation

**Goal:** Create central INDEX.md for navigation and tracking

**Actions:**

1. Generate INDEX.md in `docs/ai/tasks/`
2. Add header with generation metadata
3. Create summary section
4. Add statistics (total tasks, status breakdown)
5. Group tasks by category with status indicators
6. Create dependency graph visualization
7. List all tasks chronologically with links
8. Add footer linking to source investigation

**Output:**

- Comprehensive INDEX.md for task overview and navigation

## Task Directory Structure

```
docs/ai/tasks/
├── INDEX.md                          # Master index with all tasks
├── 001-setup-docker-base/            # Task folder
│   └── task.md                       # Task metadata and details
├── 002-install-rocm-support/         # Task folder
│   └── task.md
├── 003-configure-gpu-access/         # Task folder
│   └── task.md
└── ...
```

## Task Folder Flexibility

Task folders can contain additional files as needed:

- `task.md` - Required: Task metadata and details
- `code/` - Optional: Code snippets, templates
- `config/` - Optional: Configuration files
- `notes.md` - Optional: Additional notes or research
- `references.md` - Optional: Reference links and docs

Example:
```
004-install-tts-model/
├── task.md
├── code/
│   └── install-script.sh
└── references.md
```

## Task Metadata Format

### task.md YAML Frontmatter

```yaml
---
id: 001
status: pending
name: Setup Docker Base Image
description: Create a Docker base image using ROCm with proper device configuration for AMD GPU TTS service
priority: high
category: Infrastructure
dependencies: []
estimated_effort: 2h
tags: [docker, rocm, base-image, amd-gpu]
investigation_source: amd-gpu-tts-with-voice-cloning
related_findings:
  - AMD GPU Acceleration requires ROCm support
  - Docker containerization requires device passing
  - Use rocm/dev-ubuntu-22.04:7.2-complete
created_at: 2026-02-07T21:00:00Z
updated_at: 2026-02-07T21:00:00Z
---

# Setup Docker Base Image

## Description
Create a Docker base image for the TTS service using the official ROCm base image with proper device configuration for AMD GPU access.

## Implementation Notes

### Base Image
Use `rocm/dev-ubuntu-22.04:7.2-complete` as the foundation (~6.8 GB base size)

### Key Requirements
- Install PyTorch with ROCm support
- Configure ROCm environment variables
- Set up user permissions for GPU device access

### Investigation Findings
From `amd-gpu-tts-with-voice-cloning.md`:
- Docker containerization requires device passing: `--device=/dev/kfd --device=/dev/dri/*`
- Host-side ROCm drivers must be installed
- GPU memory not isolated between containers

## Implementation Steps
1. Create Dockerfile with ROCm base image
2. Install PyTorch with ROCm support via pip
3. Configure ROCm environment variables
4. Build and test the image
5. Verify GPU device access

## Validation Criteria
- Image builds successfully
- Can access GPU devices inside container
- PyTorch ROCm installation verified
```

## INDEX.md Format

```markdown
---
generated_from: amd-gpu-tts-with-voice-cloning
generated_at: 2026-02-07T21:00:00Z
total_tasks: 8
categories:
  - Infrastructure
  - Development
  - Integration
  - Testing
---

# Task Index: AMD GPU TTS with Voice Cloning

## Summary
These tasks implement a real-time TTS service with voice cloning on AMD GPUs using Coqui TTS XTTS v2, ROCm, and Docker containerization. The implementation follows a hybrid architecture where the TTS service runs in a container with GPU acceleration, streaming audio to clients via WebSocket.

## Statistics
- **Total Tasks**: 8
- **Pending**: 8
- **In Progress**: 0
- **Completed**: 0
- **Blocked**: 0

## Tasks by Category

### Infrastructure (3 tasks)
| ID | Task | Priority | Status |
|----|------|----------|--------|
| [001](001-setup-docker-base/task.md) | Setup Docker Base Image | high | pending |
| [002](002-install-rocm-support/task.md) | Install ROCm Support | high | pending |
| [003](003-configure-gpu-access/task.md) | Configure GPU Access | high | pending |

### Development (2 tasks)
| ID | Task | Priority | Status |
|----|------|----------|--------|
| [004](004-install-tts-model/task.md) | Install TTS Model | high | pending |
| [005](005-implement-websocket-server/task.md) | Implement WebSocket Server | medium | pending |

### Integration (2 tasks)
| ID | Task | Priority | Status |
|----|------|----------|--------|
| [006](006-implement-audio-encoding/task.md) | Implement Audio Encoding | medium | pending |
| [007](007-create-client-sdk/task.md) | Create Client SDK | medium | pending |

### Testing (1 task)
| ID | Task | Priority | Status |
|----|------|----------|--------|
| [008](008-performance-testing/task.md) | Performance Testing | medium | pending |

## Task Dependency Graph

```
001 → 002 → 003
         ↓
        004 → 005 → 006 → 007 → 008
         └─────────────────→ 008 (testing)
```

**Legend:**
- `→` = Must complete before starting next task
- `001, 002, 003` = Infrastructure (critical path)
- `004, 005, 006, 007` = Development and integration
- `008` = Testing (after implementation)

## All Tasks (Chronological)

### 001 - Setup Docker Base Image
**Status:** pending | **Priority:** high | **Category:** Infrastructure
**Dependencies:** None
**Estimated Effort:** 2h

Create a Docker base image using ROCm with proper device configuration.

### 002 - Install ROCm Support
**Status:** pending | **Priority:** high | **Category:** Infrastructure
**Dependencies:** 001
**Estimated Effort:** 1h

Configure ROCm environment and verify GPU access in container.

### 003 - Configure GPU Access
**Status:** pending | **Priority:** high | **Category:** Infrastructure
**Dependencies:** 002
**Estimated Effort:** 1h

Set up device passing and permissions for GPU access from container.

### 004 - Install TTS Model
**Status:** pending | **Priority:** high | **Category:** Development
**Dependencies:** 003
**Estimated Effort:** 2h

Install and configure Coqui TTS XTTS v2 model with voice cloning support.

### 005 - Implement WebSocket Server
**Status:** pending | **Priority:** medium | **Category:** Development
**Dependencies:** 004
**Estimated Effort:** 4h

Implement FastAPI WebSocket server for real-time audio streaming.

### 006 - Implement Audio Encoding
**Status:** pending | **Priority:** medium | **Category:** Integration
**Dependencies:** 005
**Estimated Effort:** 2h

Implement Opus audio encoding for streaming with optimal latency.

### 007 - Create Client SDK
**Status:** pending | **Priority:** medium | **Category:** Integration
**Dependencies:** 006
**Estimated Effort:** 3h

Create client-side SDK for connecting to TTS WebSocket service.

### 008 - Performance Testing
**Status:** pending | **Priority:** medium | **Category:** Testing
**Dependencies:** 007
**Estimated Effort:** 4h

Conduct performance testing to verify <200ms latency targets.

---

## Progress Tracking

Update task status by editing the `status` field in each task.md:
- `pending` - Task not started
- `in_progress` - Task currently being worked on
- `completed` - Task finished successfully
- `blocked` - Task waiting on something else

After updating task status, regenerate INDEX.md to reflect changes.

---

*Generated from investigation: [amd-gpu-tts-with-voice-cloning](../investigate/amd-gpu-tts-with-voice-cloning.md)*
*Last updated: 2026-02-07T21:00:00Z*
```

## Category Definitions

### Infrastructure
Tasks related to setup, installation, configuration, and foundational infrastructure:
- Docker/container setup
- System dependencies and packages
- GPU/ROCm configuration
- Environment setup
- Database and storage setup
- Network configuration

### Development
Tasks related to coding, implementation, and feature development:
- Model installation and configuration
- Core functionality implementation
- Business logic development
- API endpoint creation
- Feature implementation

### Integration
Tasks related to connecting components and services:
- API integration
- WebSocket implementation
- Client-server communication
- Third-party service integration
- Data pipeline connections

### Testing
Tasks related to validation, quality assurance, and testing:
- Unit testing
- Integration testing
- Performance testing and benchmarks
- User acceptance testing
- Security testing

### Documentation
Tasks related to documentation and knowledge sharing:
- API documentation
- User guides and tutorials
- Code comments and inline docs
- Architecture diagrams
- Deployment guides

## Dependency Detection Rules

### Automatic Dependencies

**Infrastructure Dependencies:**
- Base Docker image → ROCm installation → GPU configuration
- System packages → Application dependencies → Service startup

**Development Dependencies:**
- Model installation → TTS service implementation → API creation
- Core functionality → Features → Optimization

**Integration Dependencies:**
- Service implementation → Client integration → End-to-end testing
- API creation → Documentation → Client SDK

**Testing Dependencies:**
- Implementation → Unit tests → Integration tests → Performance tests

### Dependency Matrix Example

```
Task 1 (Docker Base)
  └─→ Task 2 (ROCm Install)
        └─→ Task 3 (GPU Config)
              ├─→ Task 4 (TTS Model)
              │     └─→ Task 5 (WebSocket Server)
              │           └─→ Task 6 (Audio Encoding)
              │                 └─→ Task 7 (Client SDK)
              │                       └─→ Task 8 (Performance Test)
              └─→ Task 9 (Environment Setup) (parallel)
                    └─→ Task 10 (Monitoring Setup) (parallel)
```

**Parallel Tasks:**
- Tasks with no direct dependencies can be worked on simultaneously
- Monitoring setup (Task 10) can be done in parallel with core implementation
- Documentation can be written alongside development

## Priority Assignment Algorithm

### High Priority Criteria

**Critical Path Items:**
- Infrastructure blocking all other work
- Core functionality without which system doesn't work
- Security-critical configurations
- Performance bottlenecks that must be addressed early

**Examples:**
- Docker base image setup
- GPU access configuration
- Core TTS model installation
- Basic WebSocket server

### Medium Priority Criteria

**Important but Non-blocking:**
- Secondary features and enhancements
- Integration work that can follow core implementation
- Optimization (but not critical path)
- Testing and validation

**Examples:**
- Audio encoding optimization
- Client SDK development
- Integration testing
- Performance tuning

### Low Priority Criteria

**Nice-to-have Items:**
- Documentation (except critical API docs)
- Polish and refinement
- Non-critical optimizations
- Nice-to-have features

**Examples:**
- Comprehensive user guides
- UI improvements
- Non-critical caching
- Advanced analytics

### Hybrid Approach

1. **Auto-suggest** priority based on criteria above
2. **Document rationale** in task notes
3. **Allow manual override** by editing task.md
4. **Regenerate INDEX.md** after priority changes

## Task Naming Convention

### Task Number Format

**Per-Investigation Numbering:**
- Sequential numbering per investigation: 001, 002, 003...
- Prefix with investigation slug for global uniqueness (optional): `amd-gpu-001`

**Example:**
```
001-setup-docker-base/
002-install-rocm-support/
003-configure-gpu-access/
```

**Alternative with Investigation Prefix:**
```
amd-gpu-001-setup-docker-base/
amd-gpu-002-install-rocm-support/
amd-gpu-003-configure-gpu-access/
```

### Task Slug Format

**Rules:**
- Convert task name to lowercase kebab-case
- Replace spaces and special characters with hyphens
- Remove consecutive hyphens
- Trim leading/trailing hyphens
- Keep under 64 characters

**Examples:**
- "Setup Docker Base Image" → `setup-docker-base`
- "Install ROCm Support" → `install-rocm-support`
- "Configure GPU Access" → `configure-gpu-access`
- "Implement WebSocket Server for Real-time Audio" → `implement-websocket-server`

## Investigation Finding Mapping

### Linking Tasks to Findings

Each task should reference specific findings from the investigation:

```yaml
investigation_source: amd-gpu-tts-with-voice-cloning
related_findings:
  - Finding from investigation section
  - Another relevant finding
  - Technical consideration from report
```

### Finding Extraction

When analyzing the investigation report:

1. **Key Findings Section** - Extract main conclusions
2. **Technical Considerations** - Extract implementation requirements
3. **Architecture Details** - Extract structural decisions
4. **Constraints** - Extract limitations and requirements
5. **Recommendations** - Extract suggested approaches

### Example Mapping

**Investigation Finding:**
> Coqui TTS XTTS v2 achieves <200ms latency, supports cross-language voice cloning with 3-6 seconds of reference audio

**Generated Tasks:**
- Task: Install TTS Model
  - Finding: "Coqui TTS XTTS v2 achieves <200ms latency"
  - Requirement: "Model must be XTTS v2"
  - Note: "Target <200ms latency in implementation"

## Estimated Effort Guidelines

### Effort Estimation

Based on task complexity and investigation findings:

**Simple (0.5-1h):**
- Configuration changes
- Package installation
- Basic setup

**Medium (1-3h):**
- Implementation of small feature
- Integration of existing components
- Testing and validation

**Large (3-5h):**
- Complex implementation
- Major feature development
- End-to-end integration

**Very Large (5h+):**
- Multiple interconnected components
- Research and prototyping
- Significant refactoring

### Estimation Sources

1. **Investigation Complexity Indicators**:
   - Number of steps described in findings
   - Mentioned technical complexity
   - Warnings or notes about difficulty

2. **Component Size**:
   - Number of files/modules mentioned
   - API endpoints or features to implement
   - Integration points

3. **Task Granularity**:
   - If task is too large, split it
   - If task is too small, combine with related tasks

## Workflow Commands

### Generating Tasks from Investigation

```bash
# Load the skill
skill --name task-generator

# Provide investigation report name
# The agent will:
# 1. Read the investigation report
# 2. Extract findings and requirements
# 3. Generate task list with dependencies
# 4. Create task folders with task.md
# 5. Generate INDEX.md
# 6. Present summary of generated tasks
```

### Example Usage

**User Input:**
```
Generate tasks from the amd-gpu-tts-with-voice-cloning investigation
```

**Agent Output:**
```
Generated 8 tasks from amd-gpu-tts-with-voice-cloning investigation

Task Directory: docs/ai/tasks/

Tasks by Category:
  Infrastructure: 3 tasks (high priority)
  Development: 2 tasks (1 high, 1 medium)
  Integration: 2 tasks (medium priority)
  Testing: 1 task (medium priority)

Critical Path:
  001 → 002 → 003 → 004 → 005 → 006 → 007 → 008

See docs/ai/tasks/INDEX.md for complete task overview
```

### Updating Task Status

1. Edit the task.md file for the task you're working on
2. Change `status` field from `pending` to `in_progress`
3. When complete, change to `completed`
4. If blocked, change to `blocked` and add notes
5. Optionally regenerate INDEX.md to reflect changes

### Regenerating INDEX.md

After task status updates:

```bash
# The skill can regenerate INDEX.md with current task states
# Provide the task directory path
```

## Error Handling

### Missing Investigation Report

**Error:** Investigation report not found

**Action:**
1. Check report path: `docs/ai/investigate/<report-name>.md`
2. Verify report was generated by investigate skill
3. List available investigations in docs/ai/investigate/

### No Actionable Findings

**Error:** Investigation contains no actionable findings

**Action:**
1. Review investigation report for vague or high-level findings
2. Check if investigation is complete
3. Ask user for clarification or additional investigation areas

### Invalid Task Metadata

**Error:** Task metadata missing or invalid

**Action:**
1. Validate YAML frontmatter in task.md
2. Check required fields: id, status, name, description, priority, category
3. Verify field values match allowed values

### Dependency Cycle Detected

**Error:** Circular dependency detected in tasks

**Action:**
1. Analyze dependency graph
2. Identify circular dependencies
3. Break cycle by removing or modifying dependencies
4. Reorder tasks logically

## Best Practices

### Task Granularity

**Good Task Size:**
- Can be completed in 1-4 hours of focused work
- Has clear start and end criteria
- Can be tested independently
- Has a single, well-defined goal

**Too Large:**
- "Implement TTS Service" → Split into infrastructure, model, API, streaming
- "Create Docker Environment" → Split into base image, dependencies, config

**Too Small:**
- "Install pip" → Part of larger "Install Dependencies" task
- "Create directory" → Part of larger setup task

### Task Dependencies

**Keep Dependencies Simple:**
- Only specify direct dependencies
- Don't over-constrain tasks
- Allow parallel work where possible
- Document why dependencies exist

**Example:**
```yaml
dependencies: [001, 002]
```

Not:
```yaml
dependencies: [001, 002, 003, 004]  # Too many dependencies
```

### Task Descriptions

**Clear Descriptions:**
- Start with a verb
- Describe what will be done
- Include key requirements or constraints

**Good:**
```
Create a Docker base image using ROCm with proper device configuration
for AMD GPU TTS service, targeting <200ms latency for real-time audio
```

**Bad:**
```
Setup Docker
```

### Category Assignment

**Consistent Categories:**
- Use predefined categories (Infrastructure, Development, Integration, Testing, Documentation)
- Don't create custom categories without good reason
- If custom category needed, document it in INDEX.md

### Priority Rationale

**Document Priority Decisions:**
- Add notes explaining why a task is high/medium/low priority
- Reference investigation findings that inform priority
- Note if priority was auto-suggested or manually set

## Integration with Other Skills

### After Investigate Skill

1. **Investigate** generates technical findings
2. **Task Generator** converts findings to actionable tasks
3. **Work begins** on implementing tasks

### With Todo List

- Task generator creates structured, detailed tasks in files
- Todo list provides quick, ad-hoc task tracking
- Use tasks for major projects, todos for quick items

### With Future Implementation

When implementing the tasks:
1. Mark task as `in_progress` in task.md
2. Work on the task
3. Mark task as `completed` when done
4. Move to next task based on dependencies

## Output Quality Checklist

### Before Presenting Tasks

- [ ] All tasks have clear, actionable descriptions
- [ ] Dependencies are logical and non-circular
- [ ] Priorities are assigned with rationale
- [ ] Categories are consistent and appropriate
- [ ] Task folders are created with task.md
- [ ] INDEX.md is comprehensive and navigable
- [ ] Investigation findings are linked appropriately
- [ ] Estimated efforts are reasonable
- [ ] No duplicate or redundant tasks
- [ ] Critical path is clear and prioritized

## Subagent Prompt Templates

### Main Task Generator Prompt

```
You are the Task Generator skill.

Your task: Generate actionable tasks from an investigation report.

Investigation Report: {report_name}
Report Path: docs/ai/investigate/{report_name}.md
Output Directory: docs/ai/tasks/

Your workflow:
1. Read the investigation report
2. Analyze key findings and technical considerations
3. Extract actionable tasks from findings
4. Assign categories (Infrastructure, Development, Integration, Testing, Documentation)
5. Determine logical dependencies
6. Assign priorities (high/medium/low) with hybrid approach
7. Create task folders: <task-number>-<task-slug>/
8. Write task.md with YAML frontmatter in each folder
9. Generate INDEX.md with overview and statistics

Task metadata requirements:
- id: Sequential number (001, 002, 003...)
- status: pending (default)
- name: Clear, actionable task name
- description: Detailed description of what to do
- priority: high/medium/low (auto-suggested, user overrideable)
- category: Infrastructure/Development/Integration/Testing/Documentation
- dependencies: Array of task IDs this task depends on
- estimated_effort: Time estimate (e.g., 2h)
- tags: Array of relevant tags
- investigation_source: Name of investigation report
- related_findings: Array of findings from investigation
- created_at: ISO 8601 timestamp
- updated_at: ISO 8601 timestamp

Return: Summary of generated tasks with counts by category and critical path.
```

### Task Analysis Subagent Prompt

```
You are analyzing findings to extract tasks.

Investigation Report: {report_path}

Your tasks:
1. Read the investigation report completely
2. Extract key findings from each section
3. For each finding, determine if it's actionable
4. Identify task type: Infrastructure, Development, Integration, Testing, Documentation
5. Note any dependencies mentioned in the findings
6. Extract technical requirements and constraints
7. Note complexity indicators for effort estimation

Return: Structured list of potential tasks with categories and notes.
```

### Task Generation Subagent Prompt

```
You are converting findings into concrete tasks.

Potential Tasks: {tasks_list}
Investigation Report: {report_path}

Your tasks:
1. Review each potential task
2. Refine task names to be clear and actionable
3. Write detailed descriptions based on investigation findings
4. Determine dependencies between tasks
5. Assign priorities based on critical path analysis
6. Estimate effort based on complexity
7. Create task slugs (kebab-case)
8. Number tasks in logical dependency order

Return: Finalized task list with all metadata ready for file generation.
```

## Example Output

### Generated Task Files

```
docs/ai/tasks/
├── INDEX.md
├── 001-setup-docker-base/
│   └── task.md
├── 002-install-rocm-support/
│   └── task.md
├── 003-configure-gpu-access/
│   └── task.md
├── 004-install-tts-model/
│   └── task.md
├── 005-implement-websocket-server/
│   └── task.md
├── 006-implement-audio-encoding/
│   └── task.md
├── 007-create-client-sdk/
│   └── task.md
└── 008-performance-testing/
    └── task.md
```

### User Summary

```
✅ Generated 8 tasks from investigation: amd-gpu-tts-with-voice-cloning

📁 Task Directory: docs/ai/tasks/

📊 Task Breakdown:
  Infrastructure: 3 tasks (high priority)
  Development: 2 tasks (1 high, 1 medium priority)
  Integration: 2 tasks (medium priority)
  Testing: 1 task (medium priority)

🔗 Critical Path:
  001 → 002 → 003 → 004 → 005 → 006 → 007 → 008

📝 Index File: docs/ai/tasks/INDEX.md

📖 Source Investigation: docs/ai/investigate/amd-gpu-tts-with-voice-cloning.md

Ready to start working on tasks! Begin with 001-setup-docker-base
```

## Notes and Considerations

### Task Lifecycle Management

**Status Flow:**
```
pending → in_progress → completed
  ↓          ↓
blocked ←────┘
```

**Status Transitions:**
- pending → in_progress: When you start working on the task
- in_progress → completed: When the task is done
- in_progress → blocked: When you're waiting on something
- blocked → in_progress: When the blocker is resolved
- blocked → pending: If task needs to be rescheduled

### Task Updates

**When Task Status Changes:**
1. Update task.md status field
2. Add updated_at timestamp
3. Optionally add notes about progress
4. Regenerate INDEX.md to reflect changes

**When Investigation is Revised:**
1. Re-run task generator on updated investigation
2. Preserve existing task status where possible
3. Add new tasks for new findings
4. Update or remove tasks for changed findings
5. Update INDEX.md

### Collaboration

**Multiple People Working on Tasks:**
- Each person updates their task.md with status
- Communicate about dependencies
- Sync INDEX.md regularly
- Use notes field to communicate blockers or questions

### Task Folder Contents

**When to Add Files to Task Folder:**
- Code snippets or templates for the task
- Configuration files needed
- Reference documentation
- Research notes
- Implementation sketches

**File Organization:**
```
005-implement-websocket-server/
├── task.md
├── code/
│   ├── websocket_handler.py
│   └── audio_streamer.py
├── config/
│   └── websocket_config.yaml
└── notes.md
```

## Troubleshooting

### Common Issues

**Issue:** Tasks don't match investigation findings
**Solution:** Check investigation report completeness, re-analyze findings

**Issue:** Dependencies are too complex
**Solution:** Simplify dependencies, focus on direct dependencies only

**Issue:** Too many tasks generated
**Solution:** Combine related tasks, increase task granularity

**Issue:** Too few tasks generated
**Solution:** Split complex tasks, ensure findings are detailed

**Issue:** Priority seems wrong
**Solution:** Manually adjust task.md priority, add rationale in notes

## Skill Metadata

**Version:** 1.0.0
**Last Updated:** 2026-02-07
**Compatible With:** investigate skill (v1.0.0+)
**Maintained By:** OpenCode

---

*This skill is designed to work in tandem with the investigate skill to create a complete research-to-execution workflow.*
