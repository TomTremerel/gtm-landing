# screenshot-to-code

Convert screenshots, mockups, Figma designs, and screen recordings into clean, functional code using AI. The easiest way to try this is using [the hosted version at screenshottocode.com](https://screenshottocode.com), independently run by evolvAI LLC (email: screenshottocode@evolvai.biz).

https://github.com/user-attachments/assets/ec08a5e6-9606-41c5-b03a-1bf47dfeba75


## This fork: personalized proposal pages

This fork reuses the screenshot-to-code engine to generate a **proposal landing page per target company**. Input: a company domain. Output: a link `https://<site>/<uid>` to a page that copies the company's visual style and holds researched content (estimated ICP and buyer persona with the reasoning, public customers, competitors, lookalike prospects) plus a ready-to-send `mailto:` reply button.

### Workflow

```mermaid
flowchart LR
    D[Company domain] --> SHOT["Style reference<br/>A: ScreenshotOne capture + CSS tokens<br/>B: Playwright rendered outline"]
    D --> PAGES["Fetch employer pages<br/>homepage, customers, logo, photos"]
    SHOT --> CODE["Sonnet via OpenRouter<br/>HTML + Tailwind template with placeholders"]
    PAGES --> CODE
    CODE --> VAL{"validate_landing_html<br/>every slot, no unsafe attr"}
    VAL --> TPL[("Supabase<br/>lp_templates")]
    D --> RES["Researcher<br/>web search, sources and quotes per value"]
    RES --> BC["build_content<br/>confidence rules, length limits,<br/>lookalike filters"]
    PAGES --> BC
    BC --> CNT[("Supabase<br/>lp_content")]
    TPL --> NET["Netlify function /uid<br/>merge template + content, escape, hide empty blocks"]
    CNT --> NET
    NET --> OUT(["Page at /uid, noindex"])
```

The template is generated once per company; the content lives apart from it, so content can be edited or regenerated without touching the code, and the page is assembled at request time.

### What was added to the original repo

| Path | Role |
| --- | --- |
| `backend/prompts/landing.py` | Slot list (`STATIC_SLOTS`, `RESEARCH_SLOTS`), length limits, the landing prompt (style copy only, placeholders, French option, fidelity and typography rules, image rules), `validate_landing_html` |
| `backend/landing_content.py` | Turns the researcher's JSON into final content: confidence downgrade, over-length values dropped, lookalike filtering (already a customer or competitor, older than 12 months, found on the employer's pages). Also fetches employer pages, logo, photos, design tokens from the site's CSS, and builds the `mailto:` link |
| `backend/landing_snapshot.py` | Playwright: outline of the rendered page with computed styles (style reference without a screenshot) |
| `backend/landing_store.py` | Supabase REST client (jobs, template versions, content upserts) |
| `site/` and `netlify.toml` | Netlify function that serves `/<uid>`: reads Supabase, renders, returns `noindex` pages |
| `backend/tests/test_landing_*.py`, `site/netlify/functions/lib/render.test.mjs` | Tests for the above |

Nothing in the original files was changed except the tests that count slots. Supabase tables: `lp_jobs`, `lp_templates`, `lp_content`, read and written with the service key only.

### Design choices

- **Placeholders only for content.** The template contains `{{slot}}` placeholders (text, `href`, and three allowed `<img src>`); the renderer HTML-escapes every value and only lets `https:` and `mailto:` targets through.
- **Rules enforced in code, not trusted to the model.** The researcher is an LLM and breaks its own rules, so `build_content` enforces lengths, confidence levels and lookalike exclusions.
- **Two style references**, compared on the same site: **A** sends 4 page slices plus fonts, colors and radii measured from the CSS; **B** sends no image, only the Playwright outline of the rendered DOM.
- **Each value keeps its sources**: `kind` (fact, hypothesis, unknown), confidence, source URLs and an evidence quote, stored per slot.

### Status

Done: template generation and validation, content processing, Supabase storage, Netlify rendering, French language option, logo and photos from the company's site, tests.

Not done yet, so the pipeline is run step by step with scripts and not through an API:

- The `/api/landing` route that chains capture, template, research and storage, and the authentication it needs. Deploying the backend as it is would expose the OpenRouter key through the original generation routes.
- The researcher inside the backend. It was run as a Claude subagent (Haiku) and as a Gemini 3.8 Flash call with OpenRouter web search. `researcher_prompt.md` is not in this repository.
- Verification of the sources the researcher cites (in a test, most cited article URLs of one run did not load).
- The admin front, the Supabase schema as a SQL file, and responsive checks of generated pages.

### Configuration

`backend/.env`: `OPENAI_API_KEY` and `OPENAI_BASE_URL=https://openrouter.ai/api/v1` (code generation and research go through OpenRouter), `SCREENSHOTONE_ACCESS_KEY`, `SUPABASE_URL`, `SUPABASE_SECRET_KEY`. On Netlify: `SUPABASE_URL` and `SUPABASE_SECRET_KEY`, branch `feat/proposal-pages`. Never commit `.env`.

Tests: `cd backend && poetry run pytest tests/test_landing_*.py` and `cd site && npm test`.

### Cost observed

Measured on one site: about $0.11 to $0.12 for the code generation call (Sonnet 5.5 on OpenRouter) and about $0.30 for one research call (Gemini 3.8 Flash, 19 web searches at $0.014 each).

---

Supported stacks:

- HTML + Tailwind
- HTML + CSS
- React + Tailwind
- Vue + Tailwind
- Bootstrap
- Ionic + Tailwind

Default AI models:

- Gemini 3 Flash Preview and Gemini 3.1 Pro Preview - the best models
- GPT-5.5 and GPT-5.4 Mini
- Claude Opus 4.6, Claude Opus 4.8
- z-image-turbo (using Replicate) for image generation

See the [Examples](#-examples) section below for more demos.

Screenshot to Code also supports taking a screen recording of a website in action and turning that into a functional prototype.

![google in app quick 3](https://github.com/abi/screenshot-to-code/assets/23818/8758ffa4-9483-4b9b-bb66-abd6d1594c33)

## 🛠 Getting Started

Choose the path that fits what you want to do:

- **Run locally:** best if you want to customize, self-host, or contribute.
- **Use the hosted app:** the fastest way to try Screenshot to Code with no local setup. <a href="https://screenshottocode.com/?utm_source=github&utm_medium=readme&utm_campaign=oss_readme&utm_content=getting_started_cta" target="_blank" rel="noopener noreferrer">Open the hosted app →</a>

Running locally requires API keys and a backend/frontend setup. The app has a React/Vite frontend and a FastAPI backend.

### API keys

You need **at least one** model provider key (OpenAI, Anthropic, or Gemini).
**Gemini and Replicate are strongly recommended for the best quality of
screenshot-to-code accuracy** — Gemini powers asset extraction (reusing the
real logos/images from your screenshot) and Replicate powers image
generation, background removal, and image editing. Adding all four keys gives
the best results and lets you compare multiple models per generation.

| Key | Required? | What it unlocks |
|-----|-----------|-----------------|
| `OPENAI_API_KEY` | One of these three | GPT code-gen variants (GPT-5.5, GPT-5.4 Mini) |
| `ANTHROPIC_API_KEY` | One of these three | Claude code-gen variants (Opus 5, Opus 4.8, Fable 5, Sonnet 4.6) |
| `GEMINI_API_KEY` | One of these three — **strongly recommended** | Gemini code-gen variants (3 Flash, 3.1 Pro); extracts real assets from the screenshot; required for video mode |
| `REPLICATE_API_KEY` | **Strongly recommended** | Image editing, background removal, and Replicate-backed image generation — without it, `edit_images` and `remove_backgrounds` are unavailable |

With more keys, the app automatically picks a stronger mix of models per
variant; with a single key it uses that provider's models only.

If you'd like to run the app with Ollama open-source models (not recommended due to poor-quality results), [follow this comment](https://github.com/abi/screenshot-to-code/issues/354#issuecomment-2435479853).

Run the backend (I use Poetry for package management; run `pip install --upgrade poetry` if you don't have it):

```bash
cd backend
echo "OPENAI_API_KEY=sk-your-key" > .env
echo "ANTHROPIC_API_KEY=your-key" >> .env
echo "GEMINI_API_KEY=your-key" >> .env
echo "REPLICATE_API_KEY=r8_your-key" >> .env
poetry install
# Install the Chromium browser used by the screenshot preview tool.
# On Linux, use `poetry run playwright install --with-deps chromium` to also
# install the required system libraries (needs sudo/apt).
poetry run playwright install chromium
poetry env activate
# run the printed command, e.g. source /path/to/venv/bin/activate
poetry run uvicorn main:app --reload --port 7001
```

You can also set up OpenAI, Anthropic, and Gemini keys using the settings dialog in the frontend (click the gear icon after loading the app). Replicate must be configured in `backend/.env` as `REPLICATE_API_KEY`. The Settings dialog also shows whether **screenshot preview** is available on your backend.

> **Screenshot preview** (optional) lets the agent render its own generated page in a headless browser and visually check its work. It's enabled automatically once Chromium is installed (the `playwright install chromium` step above, or automatically in the Docker image). If Chromium is missing, the app just skips the tool — the Settings dialog shows whether it's available.

Run the frontend:

```bash
cd frontend
pnpm install
pnpm dev
```

Open http://localhost:5173 to use the app.

If you prefer to run the backend on a different port, update `VITE_WS_BACKEND_URL` in `frontend/.env.local`.

## Docker

If you have Docker installed, run this from the root directory:

```bash
echo "OPENAI_API_KEY=sk-your-key" > .env
docker-compose up -d --build
```

The app will be up and running at http://localhost:5173. Note that you can't develop the application with this setup, as file changes won't trigger a rebuild.

## 🙋‍♂️ FAQs

- **I'm running into an error when setting up the backend. How can I fix it?** [Try this](https://github.com/abi/screenshot-to-code/issues/3#issuecomment-1814777959). If that still doesn't work, open an issue.
- **How do I get an OpenAI API key?** See https://github.com/abi/screenshot-to-code/blob/main/Troubleshooting.md
- **How can I configure an OpenAI proxy?** If you're not able to access the OpenAI API directly, for example because of country restrictions, you can try a VPN or configure the OpenAI base URL to use a proxy. Set `OPENAI_BASE_URL` in `backend/.env` or directly in the UI in the settings dialog. Make sure the URL has `v1` in the path, for example: `https://xxx.xxxxx.xxx/v1`.
- **How can I update the backend host that my frontend connects to?** Configure `VITE_HTTP_BACKEND_URL` and `VITE_WS_BACKEND_URL` in `frontend/.env.local`. For example, set `VITE_HTTP_BACKEND_URL=http://124.10.20.1:7001`.
- **Seeing UTF-8 errors when running the backend?** On Windows, open the `.env` file with Notepad++, then go to Encoding and select UTF-8.
- **How can I provide feedback?** For feedback, feature requests, and bug reports, open an issue or ping me on [Twitter](https://twitter.com/_abi_).

## 📚 Examples

**NYTimes**

| Original                                                                                                                                                        | Replica                                                                                                                                                         |
| --------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| <img width="1238" alt="Screenshot 2023-11-20 at 12 54 03 PM" src="https://github.com/user-attachments/assets/6b0ae86c-1b0f-4598-a578-c7b62205b3e2"> | <img width="1435" height="737" alt="Screenshot 2026-06-15 at 3 06 37 PM" src="https://github.com/user-attachments/assets/48f0ab94-5fdc-41e7-ad6e-b4ad7ef69ae1" /> |


**Instagram**

https://github.com/user-attachments/assets/a335a105-f9cc-40e6-ac6b-64e5390bfc21

**Hacker News**


https://github.com/user-attachments/assets/205cb5c7-9c3c-438d-acd4-26dfe6e077e5
