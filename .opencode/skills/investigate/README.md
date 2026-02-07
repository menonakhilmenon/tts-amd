# Investigation Skill

## Overview

The `investigate` skill conducts structured technical research with a 3-phase methodology:

1. **Discovery** - Identify subtopics relevant to the research topic
2. **Expansion** - Parallel research on each subtopic using subagents
3. **Consolidation** - Synthesize findings into a concise markdown report

Reports are automatically saved to `docs/ai/investigate/` with semantic naming.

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
- ✅ **Auto-cleanup** of temporary files after consolidation
- ✅ **User alerts** on failed research with specific subtopics
- ✅ **Concise markdown** output format
- ✅ **opencode-docs integration** when researching opencode capabilities
- ✅ **Batch processing** for >50 subtopics (groups of 50)
- ✅ **No timeout** - runs until completion

## Report Structure

Reports follow this format:

```markdown
# Technical Investigation: [Topic]

## Overview
[Brief 2-3 sentence summary]

## Key Findings
### [Subtopic 1]
- Finding 1
- Finding 2

### [Subtopic 2]
- Finding 1
- Finding 2

## Technical Considerations
- Important constraint 1
- Version requirement 2

## Failed Research
- [Failed subtopic]: Failed to research after 3 retry attempts

## References
- [Source 1](url)
- [Source 2](url)
```

**Style Guidelines:**

- Bullet points for lists
- Avoid excessive detail
- Prioritize actionable information
- Keep sections under 10 lines when possible
- Use code blocks only for essential examples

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
└── <report-name>.md              # Final consolidated report
```

**Cleanup:** After consolidation, entire `.temp/<report-name>/` directory is removed, leaving only final report.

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
