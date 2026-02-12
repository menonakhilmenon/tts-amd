---
name: investigate
description: Technical research with 3-phase discovery/expansion/consolidation, auto-saves to docs/ai/investigate/
license: MIT
compatibility: opencode
metadata:
  workflow: research
  audience: technical-users
  complexity: intermediate
  max-subagents: 50
  retry-policy: automatic
  retry-delay: 5s
  max-retries: 3
  timeout: none
  report-naming: kebab-case
---

# Investigation Skill

## What I Do

- Conduct structured technical research with 3-phase methodology
- **Discovery:** Identify primary topic and relevant subtopics
- **Expansion:** Parallel research on each subtopic using subagents (max 50 concurrent)
- **Consolidation:** Synthesize findings into concise markdown report with inline citations
- **Reference Preservation:** Save comprehensive source references to separate file for later stages
- Auto-save research artifacts to `docs/ai/investigate/.temp/<report-name>/`
- Preserve expansion research files in `docs/ai/investigate/<report-name>.sources/` for future reference
- Automatic retry on subagent failure (5s delay, max 3 attempts)
- Integrate `opencode-docs` skill when researching opencode capabilities
- Semantic report naming inferred from research topic (kebab-case)
- Alert user of failed research with details

## When to Use Me

**Use this skill when:**

- Evaluating technical solutions (libraries, frameworks, tools, APIs)
- Understanding architecture patterns and design choices
- Researching deployment and infrastructure options
- Investigating performance characteristics and benchmarks
- Analyzing compatibility and version requirements
- Comparing technical approaches

**Do NOT use for:**

- Implementation guidance (how-to guides)
- Business analysis or competitive intelligence
- Simple documentation lookups (use webfetch directly)
- Code debugging or troubleshooting

## Investigation Methodology

### Phase 1: Discovery (Primary Subagent)

**Goal:** Understand primary topic and identify relevant subtopics

**Actions:**

1. Research primary topic from authoritative sources
2. Identify key technical dimensions/aspects
3. Generate list of subtopics (unlimited, will be processed in batches of 50)
4. Formulate base research questions for each subtopic

**Output:**

- Write discovery findings to `docs/ai/investigate/.temp/<report-name>/discovery.md`
- Return subtopic list and research questions to parent agent

### Phase 2: Expansion (Parallel Subagents)

**Goal:** Deep dive on each subtopic

**Concurrency Management:**

- Unlimited subtopics supported
- Hard limit: 50 concurrent subagents
- If subtopics > 50, process in batches of 50

**Actions per subagent:**

- Launch separate subagent via Task tool (`subagent_type: "general"`)
- **Retry Policy:** Automatic retry on failure (max 3 attempts with 5s delay)
- Each subagent:
  1. Research subtopic using webfetch, opencode-docs (if applicable)
  2. Analyze technical details, trade-offs, constraints
  3. Identify key findings and limitations
  4. **Capture comprehensive source metadata** for each claim/finding (URL, title, date accessed, relevance)
  5. **Link findings to sources** using inline citations `[1]`, `[2]`, etc.
- Save each subagent's findings to `docs/ai/investigate/.temp/<report-name>/expansion_<sanitized-subtopic>.md`

**Failure Handling:**

- Log retry attempts
- After 3 failures, log error and continue
- Note missing information in final report

### Phase 3: Consolidation (Parent Agent)

**Goal:** Synthesize all findings into concise report with citable references

**Actions:**

1. Read all expansion files and discovery file
2. Cross-reference and eliminate redundancy
3. Prioritize information by relevance
4. **Extract and consolidate all source references** into structured bibliography
5. **Create inline citations** for each finding linking to sources `[1]`, `[2]`, etc.
6. Create structured, concise markdown report
7. Write final report to `docs/ai/investigate/<semantic-report-name>.md`
8. **Write comprehensive references** to `docs/ai/investigate/<semantic-report-name>.references.md`
9. **Preserve expansion research** by moving to `docs/ai/investigate/<semantic-report-name>.sources/` (not deleting)
10. Clean up: Delete only the temporary `docs/ai/investigate/.temp/<report-name>/` directory
11. Alert user of any failed research with specific subtopics
12. Present final report location, references location, and executive summary

## Semantic Report Naming

**Naming Rules:**

- Convert topic to lowercase kebab-case
- Replace spaces and special characters with hyphens
- Remove consecutive hyphens
- Trim leading/trailing hyphens
- Keep under 64 characters

**Examples:**

- "AMD GPU TTS solutions" → `amd-gpu-tts-solutions.md`
- "Real-time speech synthesis" → `real-time-speech-synthesis.md`
- "Docker with ROCm" → `docker-with-rocm.md`

## Reference Management

**Source Capture in Expansion:**

Each subagent must capture comprehensive source metadata for each finding:

```markdown
## Source [N]
**URL:** https://example.com/path
**Title:** Source Title
**Accessed:** YYYY-MM-DD
**Relevance:** High/Medium/Low
**Type:** Documentation/GitHub/Blog/Research Paper
**Claims Supported:** [list of findings this source supports]
```

**References File Format** (`<report-name>.references.md`):

```markdown
# References: [Report Name]

## Table of Contents
1. Subtopic 1 Sources
2. Subtopic 2 Sources
...

## Sources by Subtopic

### Subtopic 1: [Name]
#### Source 1
- **URL:** https://example.com/path
- **Title:** Source Title
- **Accessed:** YYYY-MM-DD
- **Type:** Documentation
- **Key Findings:**
  - Finding 1
  - Finding 2

...

### Subtopic 2: [Name]
...

## All Sources (Citation Index)
[1] - Source 1: URL
[2] - Source 2: URL
...
```

**Preserved Sources Directory** (`<report-name>.sources/`):

- All expansion research files preserved
- Organized by subtopic
- Available for future investigation phases
- Not deleted after consolidation

**Citation Linking:**

- Findings in main report use inline citations: `[1]`, `[2]`, etc.
- Citations map to reference numbers in comprehensive references file
- Multiple sources per finding: `[2,3]` or `[2][3]`
- Easy to trace claim to source

## Integration with opencode-docs

**Trigger Conditions:**

- Researching opencode capabilities, features, or workflows
- Understanding opencode tool usage and best practices
- Investigating opencode configuration or agent behaviors
- Learning about opencode ecosystem integrations

**Usage Pattern:**

```bash
bun ~/.config/opencode/scripts/fetch-docs.ts search <query>
bun ~/.config/opencode/scripts/fetch-docs.ts get <url>
```

## Output Format

**Structure:**

```markdown
# Technical Investigation: [Primary Topic]

## Overview
[Brief 2-3 sentence summary]

## Key Findings
### [Subtopic 1]
- Finding1 [1]
- Finding 2 [2,3]

### [Subtopic 2]
- Finding 1 [4]

## Technical Considerations
- Important constraint [5]
- Version requirement [6]

## Failed Research
- [Subtopic X]: Failed to research after 3 retry attempts

## Quick References
[1] - Source Title (URL)
[2] - Source Title (URL)
...

---

*Full references available in: <report-name>.references.md*
*Detailed research sources preserved in: <report-name>.sources/*
```

**Style Guidelines:**

- Bullet points for lists
- Avoid excessive detail
- Prioritize actionable information
- Keep sections under 10 lines when possible
- Use code blocks only for essential examples
- **Inline citations** for each finding pointing to sources `[1]`, `[2]`, etc.
- **Quick References** section in main report with minimal info
- **Separate references file** with comprehensive details

## Subagent Prompt Templates

### Discovery Subagent Prompt Template

```
You are conducting Phase 1 (Discovery) of a technical investigation.

Primary Topic: {topic}
Report Name: {semantic_report_name}

Your tasks:
1. Research {topic} from authoritative technical sources
2. Identify relevant subtopics covering key technical dimensions
3. Formulate 1-3 research questions for each subtopic

Write your findings to docs/ai/investigate/.temp/{semantic_report_name}/discovery.md in this format:

```markdown
# Discovery: {topic}

## Subtopics Identified
1. {subtopic1} - {brief description}
2. {subtopic2} - {brief description}
...

## Research Questions by Subtopic
### {subtopic1}
- Question 1
- Question 2

### {subtopic2}
- Question 1
```

Return: A list of subtopics and research questions to parent agent.
```

### Expansion Subagent Prompt Template

```
You are conducting Phase 2 (Expansion) research on a specific subtopic.

Primary Topic: {primary_topic}
Subtopic: {subtopic}
Research Questions: {questions}
Report Name: {semantic_report_name}

Your tasks:
1. Use webfetch to research {subtopic} in context of {primary_topic}
2. If this involves opencode capabilities, use opencode-docs skill:
   - Run: bun ~/.config/opencode/scripts/fetch-docs.ts search "{query}"
   - Run: bun ~/.config/opencode/scripts/fetch-docs.ts get "{url}"
3. Answer research questions with technical accuracy
4. Identify key findings, constraints, and trade-offs
5. **CAPTURE COMPREHENSIVE SOURCE METADATA** for each finding:
   - URL (full link)
   - Title (document title)
   - Date accessed (YYYY-MM-DD)
   - Type (Documentation/GitHub/Blog/Research Paper)
   - Relevance (High/Medium/Low)
   - Specific claims this source supports
6. **Link findings to sources** using inline citations

Write your findings to docs/ai/investigate/.temp/{semantic_report_name}/expansion_{sanitized_subtopic}.md in this format:

```markdown
# Expansion: {subtopic}

## Key Findings
- Finding 1 [1]
- Finding 2 [2,3]

## Technical Details
- Detail 1 [1]
- Detail 2 [4]

## Constraints & Considerations
- Constraint 1 [2]
- Constraint 2 [5]

## Sources

### Source 1
- **URL:** https://example.com/path
- **Title:** Source Title
- **Accessed:** YYYY-MM-DD
- **Type:** Documentation
- **Relevance:** High
- **Claims Supported:** Finding 1, Detail 1

### Source 2
...

## Additional Resources
- [Resource 1](url) - Brief description
- [Resource 2](url) - Brief description
```

Return: Confirmation that research is complete.
```
You are conducting Phase 2 (Expansion) research on a specific subtopic.

Primary Topic: {primary_topic}
Subtopic: {subtopic}
Research Questions: {questions}
Report Name: {semantic_report_name}

Your tasks:
1. Use webfetch to research {subtopic} in context of {primary_topic}
2. If this involves opencode capabilities, use opencode-docs skill:
   - Run: bun ~/.config/opencode/scripts/fetch-docs.ts search "{query}"
   - Run: bun ~/.config/opencode/scripts/fetch-docs.ts get "{url}"
3. Answer research questions with technical accuracy
4. Identify key findings, constraints, and trade-offs

Write your findings to docs/ai/investigate/.temp/{semantic_report_name}/expansion_{sanitized_subtopic}.md in this format:

```markdown
# Expansion: {subtopic}

## Key Findings
- Finding 1
- Finding 2

## Technical Details
- Detail 1
- Detail 2

## Constraints & Considerations
- Constraint 1
- Constraint 2

## Sources
- [Source 1](url)
- [Source 2](url)
```

Return: Confirmation that research is complete.
```

### Consolidation Instructions (for Parent Agent)

```
You are conducting Phase 3 (Consolidation) of a technical investigation.

Primary Topic: {topic}
Report Name: {semantic_report_name}
Temp Directory: docs/ai/investigate/.temp/{semantic_report_name}/
Final Report Path: docs/ai/investigate/{semantic_report_name}.md
References Path: docs/ai/investigate/{semantic_report_name}.references.md
Sources Directory: docs/ai/investigate/{semantic_report_name}.sources/

Your tasks:
1. Read discovery.md from temp directory
2. Read all expansion_*.md files from temp directory
3. **Extract all source metadata** from expansion files
4. **Create comprehensive references file** at {references_path} with:
   - Organized sources by subtopic
   - Complete source metadata (URL, title, date, type, relevance)
   - Citation index mapping [1], [2], etc.
   - Claims supported by each source
5. Synthesize findings into a concise, structured report with **inline citations**
6. Add "Quick References" section to main report with minimal info
7. Link to references file in main report footer
8. Write final report to docs/ai/investigate/{semantic_report_name}.md
9. Write comprehensive references to docs/ai/investigate/{semantic_report_name}.references.md
10. **Preserve expansion research** by moving files to {sources_directory}:
    - Move all expansion_*.md from temp to sources directory
    - This preserves detailed research for later stages
11. Clean up: Delete only the temporary temp directory docs/ai/investigate/.temp/{semantic_report_name}/
12. Alert user of any failed research
13. Present final report location, references location, sources location, and executive summary

Format: Use concise markdown format defined in "Output Format" section with inline citations.

Citation Guidelines:
- Assign sequential citation numbers [1], [2], [3]...
- Link findings to citations inline: "Finding [1]"
- Multiple sources for one finding: "Finding [2,3]"
- Same source used multiple times: Use same citation number [1]

Failed Research Handling:
- Include "Failed Research" section with specific subtopics
- Note: "Failed to research [subtopic] after 3 retry attempts"
```

## Batch Processing for >50 Subtopics

**Algorithm:**

```
subtopics = [...all subtopics...]
processed = []
current_batch = []

for subtopic in subtopics:
    current_batch.append(subtopic)

    if len(current_batch) >= 50 or subtopic == subtopics[-1]:
        # Launch batch of subagents
        results = launch_parallel_subagents(current_batch)
        processed.extend(results)
        current_batch = []
```

**Benefits:**

- Supports unlimited subtopics
- Resource-efficient (max 50 concurrent)
- No manual batching needed
- Automatic cleanup after each batch

## Retry Logic

**Retry Strategy:**

```
max_retries = 3
retry_delay = 5s

for attempt in range(max_retries):
    try:
        subagent_result = launch_subagent(subtopic)
        save_result(expansion_file, subagent_result)
        break
    except Exception as e:
        if attempt < max_retries - 1:
            sleep(5)
            log(f"Retrying {subtopic}, attempt {attempt + 2}")
        else:
            log(f"Failed after {max_retries} attempts: {subtopic}")
            mark_as_failed(subtopic)
```

**Logging:**

- Each retry attempt logged to discovery.md
- Final failures noted in consolidation phase
- No data loss from partial failures

## Failure Alerting

**User Alert Format:**

```
⚠️ Investigation completed with failures:
- Failed to research: [subtopic1], [subtopic2], [subtopic3]
- See final report at: docs/ai/investigate/{report-name}.md
```

**In Final Report:**

Include dedicated "Failed Research" section:

```markdown
## Failed Research
- [Subtopic 1]: Failed to research after 3 retry attempts
- [Subtopic 2]: Failed to research after 3 retry attempts
```

## Error Handling

**If subagent fails:**

- Log error to investigation log
- Continue with available subtopics
- Note missing information in final report

**If webfetch fails:**

- Try alternative sources
- Note source unavailability
- Proceed with available information

**If opencode-docs returns no results:**

- Fall back to web search
- Note that official docs may not cover this topic
