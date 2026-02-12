# Investigation Skill

## Overview

The `investigate` skill conducts structured technical research with a 3-phase methodology:

1. **Discovery** - Identify subtopics relevant to the research topic
2. **Expansion** - Parallel research on each subtopic using subagents with comprehensive source capture
3. **Consolidation** - Synthesize findings into a concise markdown report with inline citations

Reports are automatically saved to `docs/ai/investigate/` with:
- Main report (`<topic>.md`) with concise findings and citations
- References file (`<topic>.references.md`) with comprehensive source metadata
- Sources directory (`<topic>.sources/`) with detailed research preserved for later stages

## Usage

### Basic Usage

```
skill({name: "investigate"})
```

The skill will prompt you for:
- Research topic
- Any specific areas to focus on (optional)

### Example Investigation

**Topic:** "AMD GPU TTS solutions"

**Process:**
1. **Discovery:** Identifies subtopics like ROCm compatibility, TTS libraries, Docker setup, voice cloning
2. **Expansion:** Launches 4 subagents in parallel (one per subtopic)
3. **Consolidation:** Synthesizes into `docs/ai/investigate/amd-gpu-tts-solutions.md`

**Result:** Comprehensive technical report with key findings and references.

## Features

- ✅ **Unlimited subtopics** with 50 concurrent subagent limit
- ✅ **Automatic retry** (5s delay, max 3 attempts) on subagent failure
- ✅ **Semantic report naming** (kebab-case) inferred from topic
- ✅ **Inline citations** linking findings to sources `[1]`, `[2]`, etc.
- ✅ **Comprehensive references** file with full source metadata
- ✅ **Preserved research sources** in `.sources/` directory for later stages
- ✅ **Source traceability** - every finding linked to its source
- ✅ **User alerts** on failed research with specific subtopics
- ✅ **Concise markdown** output format
- ✅ **opencode-docs integration** when researching opencode capabilities
- ✅ **Batch processing** for >50 subtopics (groups of 50)
- ✅ **No timeout** - runs until completion

## Report Structure

Reports are generated in 3 files for comprehensive documentation:

### 1. Main Report (`<topic>.md`)

```markdown
# Technical Investigation: [Topic]

## Overview
[Brief 2-3 sentence summary]

## Key Findings
### [Subtopic 1]
- Finding 1 [1]
- Finding 2 [2,3]

### [Subtopic 2]
- Finding 1 [4]

## Technical Considerations
- Important constraint [5]
- Version requirement [6]

## Failed Research
- [Failed subtopic]: Failed to research after 3 retry attempts

## Quick References
[1] - Source Title (URL)
[2] - Source Title (URL)
...

---

*Full references available in: <topic>.references.md*
*Detailed research sources preserved in: <topic>.sources/*
```

### 2. References File (`<topic>.references.md`)

```markdown
# References: [Topic]

## Sources by Subtopic

### Subtopic 1: [Name]
#### Source 1
- **URL:** https://example.com/path
- **Title:** Source Title
- **Accessed:** YYYY-MM-DD
- **Type:** Documentation
- **Relevance:** High
- **Claims Supported:** Finding 1, Finding 2

...

### Subtopic 2: [Name]
...

## All Sources (Citation Index)
[1] - Source 1: URL
[2] - Source 2: URL
...
```

### 3. Sources Directory (`<topic>.sources/`)

```
<topic>.sources/
├── expansion_subtopic1.md      # Detailed research from subagent
├── expansion_subtopic2.md      # Detailed research from subagent
└── expansion_subtopic3.md      # Detailed research from subagent
```

**Preserved for:** Future investigation phases, deep dives, verification

**Style Guidelines:**

- Bullet points for lists
- Avoid excessive detail
- Prioritize actionable information
- Keep sections under 10 lines when possible
- Use code blocks only for essential examples
- **Inline citations** for each finding pointing to sources
- **Quick References** section in main report with minimal info
- **Separate references file** with comprehensive details

## Configuration

Settings are defined in SKILL.md frontmatter:

```yaml
metadata:
  max-subagents: 50        # Maximum concurrent subagents
  retry-delay: 5s           # Delay between retry attempts
  max-retries: 3            # Maximum retry attempts per subagent
  timeout: none              # No timeout, run until completion
  report-naming: kebab-case   # Report filename format
```

**Hard Limit:** 50 concurrent subagents (unlimited via batching for >50 subtopics)

## Investigation Phases

### Phase 1: Discovery

A primary subagent:
1. Researches the primary topic from authoritative sources
2. Identifies 3-7+ relevant subtopics covering key technical dimensions
3. Formulates 1-3 research questions for each subtopic
4. Saves findings to `docs/ai/investigate/.temp/<report-name>/discovery.md`
5. Returns subtopic list to parent agent

### Phase 2: Expansion

For each subtopic:
1. Launches separate subagent via Task tool (`subagent_type: "general"`)
2. **Retry Policy:** Automatic retry on failure (3 attempts, 5s delay)
3. Subagent researches using webfetch, opencode-docs (if applicable)
4. Saves findings to `docs/ai/investigate/.temp/<report-name>/expansion_<subtopic>.md`

**Concurrency:**

- Unlimited subtopics supported
- Max 50 concurrent subagents
- If >50 subtopics, processed in batches of 50
- Each batch waits for completion before starting next batch

### Phase 3: Consolidation

Parent agent:
1. Reads `discovery.md` and all `expansion_*.md` files from temp directory
2. Synthesizes findings into concise, structured report
3. Removes redundancy and cross-references information
4. Writes final report to `docs/ai/investigate/<kebab-case-report-name>.md`
5. Deletes entire temp directory (`docs/ai/investigate/.temp/<report-name>/`)
6. Alerts user of any failed research with specific subtopics
7. Presents final report location and executive summary

## Report Naming

**Rules:**

- Convert topic to lowercase kebab-case
- Replace spaces and special characters with hyphens
- Remove consecutive hyphens
- Trim leading/trailing hyphens
- Keep under 64 characters

**Examples:**

| Original Topic | Report Filename |
|---------------|-----------------|
| "AMD GPU TTS solutions" | `amd-gpu-tts-solutions.md` |
| "Real-time speech synthesis" | `real-time-speech-synthesis.md` |
| "Docker with ROCm" | `docker-with-rocm.md` |
| "FastAPI deployment strategies" | `fastapi-deployment-strategies.md` |

## File Structure During Investigation

```
docs/ai/investigate/
├── .temp/                        # Temporary research artifacts
│   └── <report-name>/
│       ├── discovery.md
│       ├── expansion_subtopic1.md
│       ├── expansion_subtopic2.md
│       └── expansion_subtopicN.md
└── <report-name>.md              # Final consolidated report (with citations)
```

## Final File Structure After Consolidation

```
docs/ai/investigate/
├── <report-name>.md              # Main report with concise findings and citations
├── <report-name>.references.md      # Comprehensive references file
│                                  # - All sources with full metadata
│                                  # - Organized by subtopic
│                                  # - Citation index mapping
└── <report-name>.sources/           # Preserved detailed research
    ├── expansion_subtopic1.md       # - Full research from subagents
    ├── expansion_subtopic2.md       # - Source metadata for each finding
    └── expansion_subtopicN.md      # - Available for later stages
```

**Cleanup:**
- Temporary `.temp/<report-name>/` directory is deleted
- Expansion files are **preserved** in `<report-name>.sources/` directory
- References file provides comprehensive source metadata
- Main report remains concise with inline citations

## Reference Management & Citation Usage

### Source Capture

Each expansion subagent captures comprehensive metadata for every source:

- **URL** - Full link to source
- **Title** - Document or page title
- **Date Accessed** - YYYY-MM-DD format
- **Type** - Documentation, GitHub, Blog, Research Paper, etc.
- **Relevance** - High, Medium, or Low priority
- **Claims Supported** - Which findings this source backs

### Citation System

**Main Report Citations:**
```markdown
- Finding 1 [1]
- Finding 2 [2,3]
```
- Sequential numbers: `[1]`, `[2]`, `[3]`, etc.
- Multiple sources for one finding: `[2,3]` or `[2][3]`
- Same source reused: Keep same citation number

**References File:**
```markdown
### Source 1
- **URL:** https://example.com/path
- **Title:** Source Title
- **Accessed:** 2025-02-07
- **Type:** Documentation
- **Relevance:** High
- **Claims Supported:** Finding 1, Finding 3
```

### Using Preserved Sources

**For Later Investigation Phases:**

1. **Deep Dives:** Access `<report-name>.sources/expansion_<subtopic>.md` for full research context
2. **Verification:** Cross-verify claims with preserved source metadata
3. **Follow-up Research:** Use same sources or find updated versions
4. **Reference Mining:** Extract additional insights from preserved research

**Accessing Sources:**
```bash
# View preserved research for a subtopic
cat docs/ai/investigate/<report-name>.sources/expansion_subtopic1.md

# View comprehensive references
cat docs/ai/investigate/<report-name>.references.md

# Track a finding to its source
grep "\[1\]" docs/ai/investigate/<report-name>.references.md
```

### Citation Benefits

1. **Traceability** - Every finding links to its source
2. **Verification** - Easy to verify claims against sources
3. **Credibility** - Transparent about information origin
4. **Reusability** - Preserved research for future phases
5. **Context** - Full source metadata available in references file
6. **Updateability** - Check if sources have been updated

## Troubleshooting

### Skill Not Showing Up

Verify:
- File path is correct: `.opencode/skills/investigate/SKILL.md`
- YAML frontmatter includes `name` and `description`
- Skill name matches directory name (`investigate`)
- SKILL.md file exists and is valid

**Solution:** Restart OpenCode to reload skills

### Failed Research

If subtopics fail after 3 retry attempts:
- Check final report's "Failed Research" section
- Verify network connectivity
- Check if sources are accessible
- Try re-running investigation

**Note:** Failed subtopics are clearly marked in the final report.

### Temporary Files Not Cleaning Up

Manual cleanup:
```bash
rm -rf docs/ai/investigate/.temp/<report-name>
```

Or clean all temp files:
```bash
rm -rf docs/ai/investigate/.temp/
```

### Subagent Timeouts

**No timeouts by default** - subagents run until completion.

If investigations seem stuck:
1. Check system resources (CPU, memory)
2. Reduce concurrent subagents by modifying `max-subagents` in SKILL.md
3. Verify network connectivity

### opencode-docs Integration Issues

If opencode-docs returns no results:
1. Cache may be expired - run `bun ~/.config/opencode/scripts/fetch-docs.ts fetch`
2. Query may not match documentation - try broader terms
3. Fallback to web search (automatic)

## Best Practices

### Effective Investigations

1. **Be specific** with research topics
   - "Docker for machine learning" → Better than "Docker"
   - "Real-time TTS with AMD GPU" → Better than "TTS"

2. **Allow sufficient time** for large investigations
   - More subtopics = more parallel work = longer total time
   - Each batch of 50 subagents processes sequentially

3. **Check failed research** section
   - Provides context on incomplete information
   - Guides follow-up investigation if needed

4. **Verify report location** in `docs/ai/investigate/`
   - Reports use semantic naming (kebab-case)
   - Easy to locate and reference later

### Research Quality

1. **Authoritative sources** are prioritized
   - Official documentation
   - Maintainer GitHub repos
   - Technical blogs with dates

2. **Cross-reference** findings
   - Multiple sources verify claims
   - Contradictions are noted
   - Version-specific info is highlighted

3. **Concise output** focuses on:
   - Key findings
   - Actionable information
   - Constraints and caveats
   - References for deep dives

### Using References Effectively

1. **Verify Claims**
   - Use citation numbers to locate sources
   - Check references file for full metadata
   - Verify findings against original sources

2. **Deep Dives**
   - Access `<report-name>.sources/` for full research context
   - Each expansion file has detailed source metadata
   - Find additional insights not included in main report

3. **Follow-up Investigations**
   - Check if sources have been updated since access date
   - Use preserved research as starting point
   - Leverage identified gaps from failed research

4. **Cross-Reference**
   - Multiple citations indicate stronger consensus
   - Contradictory findings prompt deeper investigation
   - Version-specific notes help with compatibility

5. **Update Strategy**
   - Monitor sources for updates
   - Re-run investigation on major source updates
   - Use citation timestamps to prioritize updates

## opencode-docs Integration

**When Used:**

- Researching opencode capabilities
- Understanding opencode tool usage
- Investigating opencode configuration
- Learning about opencode ecosystem

**Pattern:**

```bash
# Search cached documentation
bun ~/.config/opencode/scripts/fetch-docs.ts search <query>

# Get specific page from cache
bun ~/.config/opencode/scripts/fetch-docs.ts get <url>
```

## Example Investigations

### Example 1: Technology Selection

**Topic:** "Real-time TTS libraries for Python"

**Discovery Phase Identifies:**
- Coqui TTS
- OpenVoice
- RVC
- Whisper (for reference)

**Expansion Phase Researches:**
- Latency benchmarks
- Language support
- License information
- AMD GPU compatibility

**Consolidation Produces:**
- Comparison matrix
- Recommendations
- Technical considerations
- References

### Example 2: Infrastructure Research

**Topic:** "Docker deployment for machine learning models"

**Discovery Phase Identifies:**
- Base images (Ubuntu, Python, ML-specific)
- GPU passthrough (NVIDIA, AMD/ROCm)
- Orchestration (Docker Compose, Kubernetes)
- Optimization (layer caching, multi-stage builds)

**Expansion Phase Researches:**
- Each topic with technical details
- Performance considerations
- Configuration examples
- Best practices

**Consolidation Produces:**
- Architecture recommendations
- Configuration templates
- Performance tips
- Troubleshooting guide

## Limitations

- **Technical research only** - No implementation strategies or how-to guides
- **Authoritative sources** - Prioritizes docs, repos, technical content
- **No debugging** - Use debugging skills for code issues
- **No business analysis** - Focused on technical aspects only

## Support

For issues or questions:

1. Check this README for troubleshooting
2. Review SKILL.md for detailed methodology
3. Verify opencode-docs integration if investigating opencode features
4. Check final report's "Failed Research" section for context

## License

MIT License - Free for commercial and research use.
