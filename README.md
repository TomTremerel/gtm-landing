
## Landing page clone generator

This fork reuses the screenshot-to-code engine to generate a **proposal landing page per target company**. Input: a company domain. Output: a link `https://<site>/<uid>` to a page that copies the company's visual style and holds researched content (estimated ICP and buyer persona with the reasoning, public customers, competitors, lookalike prospects) plus a ready-to-send `mailto:` reply button.

### Demo

<!--
  Demo video (sped-up screen recording of how this was built).
  On github.com: edit this file, drag the .mp4 into the editor, and paste the generated
  https://github.com/user-attachments/assets/... URL on its own line right below this comment.
  GitHub renders it as an inline player. (The repository is private: only people with access can play it.)
-->

> Video: coming soon.

### How it was built

The project was built step by step with Claude Code (Sonnet 5.5) steering the work, reusing the existing screenshot-to-code repository instead of starting from scratch. In the order it happened:

1. **Start from the existing engine.** Options were compared (a cloud-hosted Claude Code agent, the Agent SDK, reusing this repo). Reusing the repo won: keep its backend, change the prompts, add the missing pieces around it.
2. **Fix the variable system first.** A fixed list of `{{slots}}` (text, links, three kinds of images) that every generated page must contain, checked by `validate_landing_html`, so that content can be filled in later without touching the code.
3. **Write the researcher, test it on Ramp.** A prompt with one slot table, per-value sources and evidence quotes, and hard rules (short values, no invention). Run on Ramp to see what breaks (see below).
4. **Generate the first template on Ramp**, render it with the researched content, and tighten it: shorter texts, a navigation bar and the brand logo, competitors, a `mailto:` reply button, photos taken from the company's own site.
5. **Store and serve.** Supabase tables for jobs, template versions and content; a Netlify function that merges them at request time at `/<uid>`.
6. **Try other sites.** Perplexity (blocked by Cloudflare, and a chat app rather than a landing page) and ComboHR (French, Webflow), which led to the French option, the measured design tokens and the Playwright "outline" style reference.
7. **Compare two style references on the same site**, and two researchers (a Haiku sub-agent, then Gemini 3.8 Flash with web search).
8. **Productize.** A dedicated API app, an admin front, deployment on Railway, Apollo contacts, captures instead of iframes in the comparison.

### Dead ends and what fixed them

| What happened | What was done |
| --- | --- |
| On Ramp, some "lookalike prospects" were in fact Ramp's own customers (found on its customer pages and logo wall) | A prompt rule, plus a code check against the employer's page source (including logo file names); customer listing pages are fetched first |
| The Haiku researcher ignored length and confidence rules | The rules moved into code (`build_content`): over-length values are dropped, a hypothesis can never be "high" confidence |
| Sonnet refused a forced `tool_choice` | `tool_choice="auto"` |
| ScreenshotOne was blocked by Cloudflare on perplexity.ai (HTTP 500, then a "verifying you are not a bot" page) | No bypass attempted. A manual screenshot can be sent with the request, and a Playwright-rendered outline works as a second style reference |
| Style copied from screenshots drifted on colors and fonts | Fonts, colors and radii measured from the site's own CSS and added to the prompt; four screenshot slices instead of two |
| The Haiku researcher proposed large US chains (Burger King, Cava) as prospects for a small French company | Gemini 3.8 Flash with OpenRouter web search returned French mid-size operators. **But 4 of its 5 cited article URLs were dead links in a test**: the sources are not verified yet |
| `og:image` was missed on Webflow sites (`content` written before `property`), so a page had no photo | Attributes are now read, not matched by order |
| Railway built the original Dockerfile (no start command), so the container exited silently while the deployment still showed `SUCCESS` | `RAILWAY_DOCKERFILE_PATH=Dockerfile.landing`; `railway.json` was not applied in a test |
| Many sites forbid being framed (`X-Frame-Options`), so the "original" pane stayed empty | Two cached captures (ScreenshotOne, one credit each, stored in Supabase Storage) replace the iframes |
| The admin reloaded its preview every 5 seconds and could drop typed text | Redraw only when data changed, never while typing |

### Production architecture

```mermaid
flowchart LR
    ADMIN["Admin front<br/>/admin"] -->|X-Admin-Key| API["FastAPI app on Railway<br/>landing_app.py"]
    API --> OR["OpenRouter<br/>Sonnet: template and retouch<br/>Gemini + web search: research"]
    API --> SS["ScreenshotOne<br/>captures"]
    API --> AP["Apollo<br/>best contact per lookalike"]
    API --> DB[("Supabase<br/>tables + Storage")]
    DB --> NF["Netlify function /uid"]
    V(["Visitor"]) --> NF
```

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

Done: template generation with automatic repair, research on the server (Gemini 3.8 Flash with OpenRouter web search), content processing, Supabase storage, Netlify rendering, French option, logo and photos from the company's site, an admin API (below) with a retouch agent, tests.

Not done yet:

- Verification of the sources the researcher cites (in one test, most cited article URLs did not load).
- The Supabase schema as a SQL file, and responsive checks of generated pages.
- A job queue: jobs run inside the web process, so a restart interrupts the ones in progress (they are marked failed at the next start).

### Production API (`backend/landing_app.py`)

A separate FastAPI app that exposes **only** the routes below, not the original generation routes (which would let anyone use the configured API key). Every `/api/landing` call needs the header `X-Admin-Key`; with `LANDING_ADMIN_KEY` unset the API answers 503.

| Route | Role |
| --- | --- |
| `GET /health` | health check |
| `POST /api/landing` | start a page: `domain`, `language` (`fr`/`en`), `style` (`screenshot`/`outline`), optional `job_posting_url`, `screenshot_data_url` (for sites that block the capture), `author_name`. Answers 202 with the page URL |
| `GET /api/landing`, `GET /api/landing/{id}` | list pages, or one page with its status, template version and content with sources |
| `PATCH /api/landing/{id}/content` | edit one value by hand |
| `POST /api/landing/{id}/retouch` | retouch agent: `instruction` in plain language, produces a new template version, the previous one keeps serving if it fails |

Domains must resolve to public addresses. Statuses: `pending`, `capturing`, `coding`, `researching`, `ready`, `failed`.

### Admin front (`backend/admin/`)

Plain HTML/JS served by the same app at `/admin` (same origin, no build step, no CORS). It asks for the admin key (kept in `sessionStorage`) and offers: create a page (domain, language, style, job posting, optional screenshot for sites that block the capture service), the list with live status, and per page the retouch agent, an editor for every value with its sources, and a preview. Every value from the researcher is inserted as text only, and the page is served with a strict Content-Security-Policy.

### Apollo contacts (optional)

With `APOLLO_API_KEY` set, the researcher gets a `find_best_contact` tool (`backend/landing_apollo.py`). It calls it once per lookalike it keeps, with the company's domain and the persona's job titles. The tool runs Apollo's People Search (documented at 0 credits), ranks the results by title and seniority, then enriches the chosen person **without** the email or phone reveal parameters. The result is rebuilt from a whitelist: **name, job title, photo URL, LinkedIn URL**, and a person whose employer domain does not match is rejected. The page is filled from the tool's results by code, not from what the model writes, so the model cannot invent a contact. At most 8 lookups per job. The generated template shows, in the card of each lookalike, a "Who to contact" button that opens a panel in the site's style (photo, name, title, LinkedIn link). Without a key, or when Apollo has nobody, the panel is hidden. The contact fields are editable from the admin. Pages with contacts show named people: check that this fits your obligations (GDPR) before sending them.

### Image tools

The template and retouch agents get three tools (`backend/landing_images.py`, class `ImageExplorer`) besides `create_file`: `explore_site_images(page)` (fetches a page of the company's own site: https only, host = the domain or a subdomain, public addresses only, redirects re-checked; lists its usable photos as `c1`, `c2`... with size and links to explore next), `look_at_images(ids)` (up to 4 candidates, downscaled, attached in a follow-up user message) and `use_image(id, slot, reason, replace)` (only ids seen on the home page or through explore; slots `image_1_url` to `image_10_url`). Caps per run: 8 explores, 6 looks, 12 tool calls, 14 model turns; a call over a cap returns a text error. The assignments are stored as `image_N_url` rows (source = the page, evidence = size and reason) and logged as an "Image search" usage entry. `IMAGE_TOOLS=0` disables the feature.

### Parallel generation

After the company's pages are read, the **template** (capture or rendered outline, then Sonnet) and the **research** (Gemini with web search, then Apollo contacts) run at the same time instead of one after the other, so a page takes about as long as the slower of the two. The first failure cancels the other branch, so nothing keeps spending after an error, and the job reports the real cause. The status shows "coding" while the template runs and "researching" when only the research is left. The cost log is one row, so its writes are serialized.

### Site photos (up to 10 per page)

Photos come from the company's own site: raster images of at least 40 KB (logo walls and icons are smaller), size variants of the same picture counted once, `og:image` included. The admin sets the maximum for a page when it is created (0 to 10, default 10; `max_images` in the API). Every page gets at least `image_1_url` and `image_2_url`; a site with many photos gets up to `image_10_url`, found **before** the template is written so that the template of that page uses every one it was given (the validator requires the slots of that page's photo count, no more). A retouch must keep every photo slot the page uses. Photos are hotlinked from the company's site, and a value can be replaced from the admin (any `image_N_url`, https only). Before the template is written, each candidate is downloaded (3 MB cap) and measured with Pillow: a shorter side under 400 px, an area under 200,000 px, or a ratio beyond 4:1 or 1:4 (banners, strips) is dropped, as is anything unreadable. The kept photos are renumbered `image_1_url`... in page order and attached to the template call itself (downscaled to 768 px, `detail: low`), each preceded by its natural size and orientation, so the template model looks at them and follows hard rules: a photo goes where its subject fits (product UI never under Customers, Competitors or Lookalikes), never cropped (real aspect ratio, `object-contain` for UI and portraits), never upscaled beyond about 1.5x, and a section with no fitting photo stays without one. The model describes each photo (`kind · subject`) in the optional `image_notes` field; it is stored with the size as the row's `evidence_quote` and shown under the thumbnail in the admin. The retouch agent gets the same images for the photo slots the page uses. Measured on real sites: ComboHR, Notion, HubSpot and Webflow reach the cap of 10, Brevo 8, Linear 0.

### Original vs generated (admin)

The admin has a "Comparison" card per page with two **captures**: the company's real site and the generated page, side by side (no iframe: many sites forbid being framed, e.g. `X-Frame-Options: SAMEORIGIN`). A capture costs one ScreenshotOne credit, so it is taken once and kept in a private Supabase Storage bucket (`lp-captures`, created on first use): opening a page again costs nothing, and "Refresh" takes a new one. The original is shared by every page of the same domain.

### Retouch agent

`POST /api/landing/{id}/retouch` returns at once and the agent answers in a comment shown in the admin (the "Agent" tab): what it changed, and what it could not do and why. It is told which image slots are filled and cannot search for other images. If it changes nothing, no new template version is created. The comment is stored as a `lp_content` row (`agent_note`), so no schema change is needed.

### Deploying the API (Railway)

Deployed as a service built from `backend/Dockerfile.landing`:

1. Create a service whose root is the `backend` directory (`railway up` from `backend/`, or a GitHub source with root directory `backend`).
2. **Set `RAILWAY_DOCKERFILE_PATH=Dockerfile.landing`.** Without it Railway builds the original `backend/Dockerfile`, which has no start command: the container starts, exits at once and logs nothing, while the deployment is still reported as `SUCCESS`. In a test, `backend/railway.json` was **not** applied (the deployment manifest showed `dockerfilePath: /Dockerfile` and no health check), so do not rely on it.
3. Set the variables listed in `backend/.env.landing.example`. Use a random `LANDING_ADMIN_KEY` of 32+ characters.
4. Generate a domain, then check `GET /health` (`{"ok": true}`), that `/api/landing` answers 401 without the header, and that the original routes (`/`, `/api/screenshot`) answer 404.

The Netlify site (`site/`) only serves finished pages and stays separate. Jobs run in the web process, so keep a single replica.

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
