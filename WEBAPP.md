# Phone-friendly web app

A small FastAPI wrapper around the OMRChecker engine. Open it on a phone, take a photo of a sheet (or pick a photo/PDF), and get the marked answers and score — or open **Templates** to adapt a template to your own OMR sheet and preview the bubble boxes on a real sheet.

- **Auto-detect by default:** take or choose a photo and press **Check sheet**. The app finds the bubbles, works out the grid/field blocks from that photo, saves a matching `template.json` + `config.json`, and checks the sheet in one step. No template setup needed; the result shows a preview of the detected boxes and links to the generated template.
- Mobile-first UI with camera capture (`capture="environment"`), drag-and-drop, and optional tilt auto-alignment
- PDF uploads with an optional page range (e.g. `1-3` or `1, 4`)
- Layout preview: the headless equivalent of OMRChecker's `--setLayout`, drawn over a test sheet
- Template editor for `template.json`, `config.json`, `evaluation.json`, `meta.json` and assets (marker images, CSV answer keys), with schema validation before saving
- Optional HTTP Basic password via `APP_PASSWORD`
- Two bundled demo templates so you can try it immediately

Everything below assumes the repository root as the working directory.

## Run it locally

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
source .venv/bin/activate
pip install -r requirements-web.txt
uvicorn webapp.app:app --host 0.0.0.0 --port 8000
```

Open <http://localhost:8000>. To try it from a phone on the same Wi-Fi, open `http://<your-computer-ip>:8000` (allow port 8000 through the firewall if prompted).

The bundled demo templates work out of the box:

| Template | Sample sheet | What it shows |
| --- | --- | --- |
| `demo-mobile` | `samples/sample1/MobileCamera/sheet1.jpg` | Corner-marker crop, roll number + 20 questions, no scoring |
| `demo-mcq4` | `samples/sample4/IMG_20201116_143512.jpg` | 11 four-option questions scored against `evaluation.json` (+3 / −1 / 0) |

Press **Try a demo sheet** and then **Grade sheet**. The app selects the matching scored demo layout when available. Adding your own file returns you to automatic detection if you started there.

For a score, review the detected boxes and click **Add answer key** in the result. Enter the correct answers and choose **Save and grade sheet** to grade the same upload. The key is saved on the server for that layout. **Check another sheet** clears the upload and result while keeping your selected layout. After a reload, choose the file again to grade it.

### Reviewing a graded sheet

The score includes counts of correct, wrong and unanswered questions and the marks deducted for wrong answers. On multi-page uploads, the summary combines graded pages and each page has its own breakdown. **Answer review** shows the mark for each question and the accepted answers for mistakes and blanks. Select **Wrong only** to filter the list, then select it again to show all graded questions. **Not graded** contains other fields, including questions beyond a shorter key. Saved jobs include the grading decisions and corrections from the time of the check. Older jobs need a new check to show the breakdown.

To test the password gate locally, set `APP_PASSWORD=secret` before starting uvicorn (any username works in the browser prompt).

## Deploy to Render.com

The repo contains a [Render Blueprint](https://render.com/docs/blueprint-spec): [`render.yaml`](render.yaml).

This is a Python server, so GitHub itself is only the code host — the GitHub Pages URL (`https://<user>.github.io/<repo>/`) cannot run it, and the public repository page is not the app either. A Render web service has to be created once; after that Render redeploys automatically whenever you push to `main`.

1. For this repo (`playobayed2006/omr-checker`), the code is already pushed to `main`. Either open the one-click Blueprint link <https://render.com/deploy?repo=https://github.com/playobayed2006/omr-checker> or go to the [Render dashboard](https://dashboard.render.com) → **New → Blueprint**, connect GitHub and select the repository. Render reads `render.yaml`.
   To deploy a different copy from scratch: create an empty GitHub repo, push this project to it (`git remote set-url origin https://github.com/<you>/<your-repo>.git` then `git push -u origin HEAD`), then use the same Blueprint flow.
2. When prompted for `APP_PASSWORD`, enter a password (recommended) or leave it blank to keep the app open. You can change it later under the service's **Environment** tab.
3. Apply the Blueprint and wait for the first build (a few minutes). Open the service URL shown at the top of the Render dashboard (expected: `https://obayed-omr-checker.onrender.com`; check the dashboard if Render adds a suffix). Free instances sleep after 15 minutes idle, so the first visit can take up to a minute to wake up — reload if you see a loading error.

What the Blueprint sets up:

| Setting | Value |
| --- | --- |
| Runtime / plan | Python (`3.12` from `.python-version`), Free |
| Region | `singapore` (edit `render.yaml` before the first deploy if you prefer another region — it can't be changed afterwards) |
| Build command | `pip install -r requirements-web.txt` |
| Start command | `uvicorn webapp.app:app --host 0.0.0.0 --port $PORT` |
| Health check | `/healthz` |
| Env vars | `APP_PASSWORD` (`sync: false`, asked during setup) |

Optional environment variables:

| Variable | Purpose |
| --- | --- |
| `APP_PASSWORD` | Enables HTTP Basic auth for every route except `/healthz`. Unset or empty = open app. |
| `OMR_TEMPLATES_DIR` | Folder that holds templates. Defaults to `templates/` in the repo. |
| `OMR_DATA_DIR` | Folder for job output. Defaults to `runtime/` in the repo. |

### Things to know about the free plan

- **Cold starts.** A free service spins down after 15 minutes without traffic. The next visit takes about a minute to wake it up (the browser tab may show a loading state or a 502 briefly; reload).
- **Ephemeral disk.** Templates created or edited in the UI are written to the instance's local disk. That disk is reset on redeploy and when the instance spins down. Treat UI edits as drafts: copy what you want to keep into `templates/<id>/` in the GitHub repo (same file names the editor shows) and push. The repo version is what comes back after every deploy.
- **One check at a time.** Requests are serialised behind a global lock, which is the right fit for 0.1 CPU / 512 MB. Keep uploads modest (25 MB limit on the server and in the UI).
- `runtime/jobs/` keeps the last 24 hours (at most 30 jobs) so the page can restore your last result after a reload; older jobs are pruned automatically.

## Using your own OMR sheet

### Auto mode (default)

On the **Check** screen, **Detect automatically** is selected by default. Add a photo (or PDF) of the whole sheet and press **Check sheet**. The server:

1. Decodes the image, resizes to the processing size and runs the same `CropPage` preprocessor OMRChecker uses.
2. Finds the dominant bubble shapes and clusters them into rows/columns and field blocks (digit columns detect vertical 0–9 blocks; wider grids detect horizontal A/B/C/… MCQ blocks).
3. Writes a new template folder `templates/auto-<hash>/` with the inferred `template.json`, `config.json` and `meta.json` (an identical layout is reused instead of duplicated).
4. Runs the check on that template and returns the normal result plus an `auto_config` block with a preview image and block/field summary.

The result card shows the detected boxes drawn on the photo, with **Edit layout** (edit the layout, config or answer key) and **Use this layout** (pin it in the template dropdown for later checks). Auto-detected fields read in order (`d1…` for digit columns, `q1…` for question rows); add an `evaluation.json` under **Answer key** if you want scoring. Generated templates live on the server like any other UI-created template, so on Render's free plan they reset on redeploy/sleep unless copied into the repo. If auto-detection fails (sheet cut off, glare, very low contrast, or a non-grid layout), the app returns a readable message — retake the photo with all four corners visible.

### Manual templates

A template is a folder under `templates/<id>/`:

| File | Required | Purpose |
| --- | --- | --- |
| `template.json` | yes | Where fields and bubbles sit: `pageDimensions`, `bubbleDimensions`, `fieldBlocks`, `preProcessors`, `outputColumns` |
| `config.json` | no | Detection settings (thresholds, alignment, PDF DPI/page range). Display/save image levels are always forced to `0` on the server so nothing tries to open a window. |
| `evaluation.json` | no | Answer key and marking scheme. Without it the app reads responses and shows no score. |
| `meta.json` | no | Display name and description used by the UI. |
| assets | no | `omr_marker.jpg` (for `CropOnMarkers`), `answer_key.csv` (for CSV evaluation), etc. Referenced by relative path from the template folder. |

A typical workflow for a custom sheet:

1. Open **Templates**. Either press **New template → Copy an existing template** (e.g. copy `demo-mobile` if your sheet has the four corner markers like sample 1, or `demo-mcq4` for a plain sheet) or start from the **Blank starter** (one 5-option MCQ block).
2. Open the **Layout** tab and shape `template.json` to your sheet. The upstream [OMRChecker wiki](https://github.com/Udayraj123/OMRChecker/wiki) explains each option; the field-block geometry is the same. Save.
3. Open the **Preview** tab, upload a real photo of your sheet, and press **Render layout preview**. A headless twin of `--setLayout` draws every bubble box on top of the sheet. Adjust the numbers until the boxes sit on your bubbles.
4. To score answers, open **Answer key** and select a numbered box under **Correct answers**. Type to replace its answer and press Enter to move to the next box. For 12 or more fields, use **Go to question** to jump directly to a number. Leave only trailing boxes blank for a shorter key. To paste a whole key, open **Paste or edit a list of answers** — for example `a,b,c,d,a` (commas, spaces or new lines all work; use `BC` for multiple correct marks). The app generates the JSON under **Advanced scoring and JSON** automatically: enter 1 to 50 answers on a 50-question sheet. For example, 30 answers grade only the first 30 questions in numerical order. Later marks remain visible but do not affect the score. Without numbered question labels, the app uses layout order. A full key covering all fields including IDs still uses layout order. Existing section weights are preserved for the questions included in the saved key. Press **Save answer key** to validate and store it. You can also edit the JSON directly, press **Fill example**, or use a CSV key.
5. For negative marking, choose **None**, **−0.25**, **−0.5** or **−1** under **Marks deducted per wrong answer**, or enter a custom amount. Both `0.25` and `-0.25` deduct a quarter mark. Fractions like `1/3` work too. Save the key to apply the default penalty. Correct answers, blanks and sections with separate scoring keep their existing rules.
6. Go back to **Check**, choose your template and upload a photo (or press **Try a demo sheet** only for the bundled demos — it loads the matching sample sheet).

`evaluation.json` generated by typing `a,b,c,d,a` on a five-question template (answers in order, with weights):

```json
{
  "source_type": "custom",
  "options": {
    "questions_in_order": ["q1", "q2", "q3", "q4", "q5"],
    "answers_in_order": ["A", "B", "C", "D", "A"],
    "should_explain_scoring": false
  },
  "marking_schemes": {
    "DEFAULT": { "correct": "1", "incorrect": "0", "unmarked": "0" }
  }
}
```

For a CSV answer key use `"source_type": "csv"` with `"answer_key_csv_path": "answer_key.csv"` and upload that CSV under **Assets**.

Other template actions:

- **Duplicate** (icon on the card) copies every file and asset.
- **Delete** removes the folder from disk; the last remaining template can't be deleted.
- Uploaded assets must be JPG, PNG or CSV up to 10 MB and keep a simple file name. Deleting an asset that the template references makes checks fail with a clear "missing file" message until it is uploaded again.
- Saving a JSON file validates it first (JSON syntax, schema, and template pre-processor names) and returns a readable error with line/column when something is off.

### Making UI-edited templates permanent

The repository layout is the source of truth on Render. If you tuned a template in the UI and like the result, copy each editor tab's text into `templates/<id>/<file>` locally (plus any uploaded assets), commit and push. `demo-mobile/` and `demo-mcq4/` are good reference folders, and `webapp/starters/basic/` is the blank starter.

## How it is put together

```
webapp/
  app.py              FastAPI routes, auth guard, security headers, error mapping
  omr_engine.py       Engine wrapper, template store, job store, layout preview, auto-check persistence
  auto_config.py      Bubble/grid detector that infers template.json + config.json from a photo
  starters/basic/     Blank starter used by "New template"
  static/             index.html, styles.css, app.js, favicon
templates/            Template folders (demo-mobile, demo-mcq4, your own)
render.yaml           Render Blueprint
requirements-web.txt  Engine requirements + headless OpenCV + FastAPI stack
```

- **Concurrency:** OMRChecker keeps module-level state, so every engine call runs under `RUN_LOCK` in a worker thread (`run_in_threadpool`).
- **Per-request temp dirs:** each check gets a fresh work dir with the template files copied in, so user templates can never write outside `runtime/`. Template uploads are limited to the four JSON files plus image/CSV assets, and asset reads are restricted to the template folder.
- **Outputs:** the server forces `outputs.show_image_level` and `save_image_level` to `0`, then derives the marked sheet paths and CSV URL itself. Results are stored in `runtime/jobs/<job_id>/` and served from there.
- **Headless upstream patches** (kept small so they are easy to rebase):
  - `src/utils/interaction.py`: monitor/GUI calls become no-ops without a display, `ImageMetrics` falls back to 1920×1080, `InteractionUtils.show` returns early when headless.
  - `src/utils/image.py`, `src/core.py`: select the `Agg` matplotlib backend before pyplot is imported.
  - `src/evaluation.py`: exclude the answer-key image itself when it lives inside the template folder.
- **Layout preview** runs the upstream template pre-processors on the uploaded test sheet and draws the field rectangles, returning the image as a data URL. Nothing is kept on the server.

### API summary

| Method & path | Purpose |
| --- | --- |
| `GET /healthz` | Liveness probe (no auth). |
| `GET /api/templates` | List templates (name, description, demo flag, answer-key flag, assets). |
| `POST /api/templates` | Create from the blank starter or copy an existing template (`{name, description?, from_template?}`). |
| `GET /api/templates/{id}` | Template detail with files and assets. |
| `PUT /api/templates/{id}/files/{file}` | Validate and save `template.json`, `config.json`, `evaluation.json` or `meta.json`. |
| `PUT /api/templates/{id}/meta` | Update display name/description. |
| `POST /api/templates/{id}/duplicate` | Copy a template. |
| `DELETE /api/templates/{id}` | Delete a template (not the last one). |
| `POST /api/templates/{id}/assets` | Upload a JPG/PNG/CSV asset. |
| `GET` / `DELETE /api/templates/{id}/assets/{name}` | Download or remove an asset. |
| `POST /api/templates/{id}/layout-preview` | Render layout boxes over a test sheet (returns `{image: "data:image/png;base64,..."}`). |
| `POST /api/check` | Run a sheet: form fields `template_id`, `file`, optional `auto_align=true|false`, optional `pdf_pages`. |
| `POST /api/auto-check` | Auto-configure from the photo and check it in one step: form fields `file`, optional `auto_align=true|false`, optional `pdf_pages`. Result includes `auto_config` (`template`, `summary`, `preview`, `created`). |
| `GET /api/jobs/{job_id}` | Reload a stored result (used to restore the last result after a refresh). |
| `GET /api/jobs/{job_id}/image/{name}` | Marked sheet image. |
| `GET /api/jobs/{job_id}/csv` | Results CSV download. |
| `GET /api/demo-sheet/{id}` | Sample sheet used by **Try a demo sheet**. |

Errors are JSON: `{"error": "<friendly message>", "logs": "<trimmed engine log>"}`.

## Troubleshooting

- **Auto-detect didn't find the layout:** make sure the whole sheet is in frame, in focus, in good light and on a contrasting background. Straight-on photos work best; use **Straighten a tilted scan** for slight skew. The preview image on the result shows which boxes were detected.
- **"Corner markers not found" / the preview boxes are far off:** the template doesn't match the sheet. Compare against the bundled demo for the same kind of sheet; the Preview tab shows immediately where the boxes land.
- **HEIC photos:** not supported by the engine. On iPhone use *Camera → Formats → Most Compatible*, or share/export the photo as JPG.
- **Blank results on a PDF:** set the page range in the form (or `pdf_params.pdf_page` in `config.json`). Pages start at 1.
- **Password forgotten:** update `APP_PASSWORD` in the Render dashboard (or restart locally with a new value). Clear the browser's saved Basic auth if it keeps sending the old one.
- **First request after a quiet period is slow:** the free Render instance is waking up; see above.

## Licences

OMRChecker is MIT licensed (see `LICENSE`). The UI uses system fonts only and loads no third-party assets.
