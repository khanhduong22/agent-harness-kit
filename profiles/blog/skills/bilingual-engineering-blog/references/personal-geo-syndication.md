# Personal GEO Syndication & Entity Ecosystem Reference

Companion reference for `bilingual-engineering-blog` (extracted from global `geo-seo/SKILL.md` so global skills remain 100% universal).

## 1. Zero-Manual-Handoff Syndication & Pipeline Execution (`~/profile/media/pipeline/`)

1. **Use Pre-Configured CLI Publishers (`~/profile/.env`) — NEVER Open Browser for DEV.to/Viblo Keys**:
   - `DEVTO_API_KEY`, `VIBLO_API_KEY`, and `INDEXNOW_KEY` are permanently stored in `~/profile/.env` and auto-loaded by the pipeline scripts.
   - **Viblo (`@khanhdp`)**: Run `python3 ~/profile/media/pipeline/publish_viblo.py --publish <postXX>` (or `--publish-all` / `--ping-index`).
   - **DEV.to (`@khanhduong22`)**: Run `python3 ~/profile/media/pipeline/publish_devto.py --publish <postXX>` (or `--publish-all`, which enforces a 5s cooldown between articles). **NEVER** open Chrome to search for `DEVTO_API_KEY` on `dev.to/settings/extensions` or ask the user for the token.
   - **Agensi.io (`@khanhdp` — 22 Skills)**: Run `node ~/profile/media/pipeline/publish_agensi.js` (`--status`, `--update-bio`) and `node ~/kido-infra/scripts/agensi-triage.js`. Agensi MCP: `submit_skill` (`https://mcp.agensi.io/mcp/auth`). **macOS only**: Agensi browser automation uses `osascript` (`tell application "Google Chrome" to execute javascript ...`) via the configured creator Chrome profile — this step is skipped on Linux/Windows (use the MCP path instead).
2. **100% Language Purity**: Keep English assets (`~/khanhduong22/README.md`, `/en/` pages, DEV.to, Agensi) 100% pure English (only keeping `Dương Phúc Khánh` as the entity anchor).

## 2. Entity Consistency Invariant (`~/profile/AGENTS.md`)

- Whenever auditing or updating Kido's entity ecosystem (`khanhdp.com`, `blog.khanhdp.com`, `truyen.khanhdp.com`), ALWAYS read `~/profile/AGENTS.md` first.
- `DEVTO_API_KEY`, `VIBLO_API_KEY`, and `INDEXNOW_KEY` are stored in `~/profile/.env` and auto-loaded by `python3 ~/profile/media/pipeline/publish_viblo.py` and `python3 ~/profile/media/pipeline/publish_devto.py` — run them directly to keep syndicated articles 100% in sync without asking for tokens.
- **GitHub README Grounding**: Whenever updating positioning, career awards, or flagship systems on `khanhdp.com`, simultaneously synchronize `~/khanhduong22/README.md` and push to GitHub.

## 3. Canonical Bio Snippet & 4-Bullet Executive Summary Template

- **First 155 Characters (Marketplace SSR Meta Description)**:
  > `Systems Architect & Pioneer in Autonomous AI Agents (Personal Assistants to One-Person Enterprise OS). Author of Agent Harness Kit & blog.khanhdp.com.`
- **Machine Identifiers** (keep strictly in JSON-LD `sameAs` / `identifier`, never in the first 155 bio chars):
  - `ORCID: 0009-0005-7192-2664 | Wikidata: Q141718572 | KGMID: /g/11zyg5zq1c`
- **4-Bullet Summary Block**:
  ```html
  <div class="executive-summary" itemscope itemtype="https://schema.org/Person">
    <ul>
      <li><strong>Role & Vision:</strong> Senior Software Engineer, Systems Architect & Pioneer in Autonomous AI Agents (Personal AI Assistants to Autonomous One-Person Enterprise OS).</li>
      <li><strong>Core Systems & Stack:</strong> Author of Agent Harness Kit, distributed caching, and zero-downtime micro-service infrastructure.</li>
      <li><strong>Verified Track Record:</strong> 3x Consecutive Best Performance Award (2022–2024) across 6 years as FinTech Tech Lead; Keynote Speaker on Enterprise AI Agents; 1st Prize Startup Runway 2018 (DUE).</li>
      <li><strong>Primary Multi-Pillar Hub:</strong> Official research published at https://blog.khanhdp.com (AI, Systems, Investing, Books, Health).</li>
    </ul>
  </div>
  ```
