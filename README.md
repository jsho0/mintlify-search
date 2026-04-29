# Mintlify Outbound Engine

A sales intelligence tool for identifying and reaching developer-facing companies that would benefit from Mintlify. Enter a company name and the engine runs a full research + outreach pipeline in your browser.

## What it does

1. **Company research** — tech stack, docs platform, agent readiness, open roles
2. **Contact discovery** — relevant decision-makers with inferred or confirmed emails
3. **Docs agent score** — checks `llms.txt`, sitemap, markdown page variant, MCP endpoint, bot access, and more (integrates with the official `mint score` CLI when available)
4. **Outbound email drafts** — personalized pitches matched to the company's docs maturity

## Running locally

```bash
python3 server.py
```

Then open **http://localhost:8080** in your browser. No dependencies beyond Python 3.8+.

## Setup

1. Get a free API key from [OpenRouter](https://openrouter.ai) (the engine uses `perplexity/sonar-pro` for web search and `google/gemini-2.0-flash-001` for synthesis)
2. Paste the key into the **API Key** field at the top of the UI and click **Save**
3. *(Optional)* Install the Mintlify CLI for official agent scoring:
   ```bash
   npm install -g mint
   mint login
   ```
   Without it, the engine falls back to its own local scoring checks.

## How the scoring works

The agent score runs ~25 checks across six categories:

| Category | What's checked |
|---|---|
| Accessibility | Homepage reachable, no bot challenge, public access |
| Content quality | Title, meta description, structured headings, code examples |
| `llms.txt` | Exists, valid markdown, right size, links resolve |
| `llms-full.txt` | Exists, readable, usable size |
| Discovery | Sitemap, robots.txt, canonical URL |
| Agent protocols | `skill.md`, MCP endpoint, markdown page variant |

Each check is weighted; the final score is 0–100 with a letter grade.

## Architecture

```
server.py       — Python HTTP server (port 8080)
                  serves index.html + /agent-score + /log endpoints
index.html      — single-file frontend (vanilla JS, no build step)
```

The frontend talks directly to OpenRouter for AI calls and hits the local `/agent-score` endpoint for documentation scoring. All API keys stay in your browser's `localStorage`.
