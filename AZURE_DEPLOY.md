# Azure Deployment (Frontend Entry + Backend API)

This project can be deployed as a single Azure Web App.
The Flask backend serves both API and frontend static files.

## 1) Prerequisites

- Azure CLI installed
- Logged in with `az login`
- Valid Azure subscription selected with `az account set --subscription "<SUBSCRIPTION_ID_OR_NAME>"`

## 2) Deploy

Pushes to `main` automatically deploy to `tepmimages` (Production) via
[GitHub Actions OIDC](.github/workflows/main_tepmimages.yml). To redeploy,
select **AIG - Deploy Azure (OIDC)** → **Run workflow** on `main`.
The manual Publish Profile workflow requires `AZURE_WEBAPP_PUBLISH_PROFILE`;
it does not run on push.

For a separate Azure CLI deployment, run from the project root:

```bash
chmod +x deploy_azure_appservice.sh
export AZURE_OPENAI_API_KEY="<YOUR_AZURE_OPENAI_KEY>"
# Optional overrides:
# export RESOURCE_GROUP="rg-ai-image-generator"
# export LOCATION="eastasia"
# export APP_NAME="ai-image-gen-prod-001"
# export AZURE_OPENAI_ENDPOINT="https://<your-resource>.openai.azure.com/openai/v1"
# export AZURE_OPENAI_DEPLOYMENT="gpt-image-2.6-flare"
./deploy_azure_appservice.sh
```

After deployment, open:

- `https://<APP_NAME>.azurewebsites.net/`

## 3) Verify

- Home page loads
- Sign in or enter the access code. Enter a prompt and generate without changing settings.
- Image appears and can be downloaded
- Request two images. Reload during generation and verify the same task resumes
  without a second submission. After completion, switch tabs and verify both
  images remain downloadable. Reload again: the canvas should be empty and
  no previous thumbnails should be requested.

### GPT Image 2.6 Flare, Sunburst and GPT Image 2

Use the **deployment name** configured in Azure, not necessarily the model ID.
Install the updated backend requirements and use the `/openai/v1` endpoint.
In App Service → Environment variables → App settings, keep the existing
Flare and Sunburst settings and add the optional Image-2 setting, then apply.
All deployments must be accessible with the same endpoint and API key.

| 更多设置 → 生成模型 | `POST /api/generate` model | App setting | Example deployment name |
| --- | --- | --- | --- |
| Flare (default) | `flare` | `AZURE_OPENAI_DEPLOYMENT` | `gpt-image-2.6-flare` |
| Sunburst (optional) | `sunburst` | `AZURE_OPENAI_DEPLOYMENT_SUNBURST` | `gpt-image-2.6-sunburst` |
| Image-2 (optional) | `image-2` | `AZURE_OPENAI_DEPLOYMENT_IMAGE2` | `gpt-image-2` |

`GET /api/health` reports `sunburst_configured` and `image2_configured`.
These check configuration, not live model access. Missing optional deployments
are disabled in the UI and rejected on both generation and edit requests.

Image-2 supports `low`, `medium`, `high` and `auto` quality, existing sizes
(including 4K), batch generation, single-image previews and mask edits.
It does not use `complexity` or `markup`. The app leaves transparent backgrounds
off for Image-2 because Azure lists this feature as preview. When switching
to Image-2, the UI changes `xhigh`/`max` to `high`, resets transparency to
`auto`, and clears any markup layer. The API rejects incompatible requests
before creating a task.

See the [Azure generation](https://learn.microsoft.com/en-us/azure/foundry/reference/rest/images-create-image),
[edit](https://learn.microsoft.com/en-us/azure/foundry/reference/rest/images-create-image-edit-multipart-images-create-image-edit-json)
and [OpenAI image guides](https://developers.openai.com/api/docs/guides/image-generation).

Set `ACCESS_CODE` explicitly to enable access codes; there is no built-in fallback.
Any authenticated Microsoft session or valid access code grants the same
generation and editing options, regardless of email domain. Available options
depend on the selected model, not the authentication method.

The UI starts with **均衡** (Flare, medium quality, model-default complexity),
automatic sizing and one PNG. **快速** uses Flare with low quality and low
complexity. Both use standard dimensions when a ratio is selected. **精细**
requires Sunburst and uses high quality, high complexity and 2K (square if
switching from automatic sizing). Choosing **自动** explicitly sends `size=auto`
instead of fixed dimensions. Changing **更多设置** selects custom settings;
choosing a preset restores its defaults, while **恢复推荐设置** also resets
the ratio and count. **精细重绘** confirms a new, billable single-image edit
using only the selected result, with automatic sizing for non-preset ratios.

`POST /api/generate` accepts `n` (1–10, default 1), `size`, `quality`, `complexity`,
`background`, `moderation` and `output_format`. Use `output_compression` only for
JPEG. For edits, send up to 8 `images` (10 MB each) and optionally one
transparent PNG `mask` or `markup` matching the first image as multipart data.
WebP, GIF and SVG are marked “coming soon” and rejected before generation for all
accounts. The UI asks for confirmation when the longest edge is 3840 or `n >= 3`.

The UI adds a fresh optional `submission_id` (32 lowercase hexadecimal characters)
to each JSON or multipart submission. If the submission response is lost, it
only retries `GET /api/task/by-submission/<submission_id>` (up to three reads),
never the generation request. The lookup returns just `task_id` for the same
Microsoft user or guest session, or 404. A repeated ID from the same owner
returns HTTP 409 with the existing task ID while that record is available.
This uses the same process-local task store, so a restart or a different worker
can prevent recovery. The UI then asks the user to retry manually. Reading an
original for editing or refinement retries once on a transient error; the
refinement submission is not repeated.

`GET /api/task/<task_id>` returns `images` in order (each has `image_url`
and `image_name`); the original top-level fields describe the first image.
Check `status` and `error` even when some images were saved. For one PNG or
JPEG, `partial_images` (1–3) requests billable previews. The latest
`preview` data URL is only available while processing. Tasks remain in-process.
Finished tasks report `elapsed_seconds`. New image URLs are signed same-origin
downloads (30 days for results, 2 hours for references). Anyone with the link
can download it until expiry; rotating `SESSION_SECRET` invalidates links.
`thumbnail_url` points to a Pillow-generated WebP (longest edge ≤640) when
available. Use `?preview=1` for inline viewing. `archive_url` downloads a ZIP
of multiple originals. Keep storage lifecycle policies for `thumbnails/` aligned
with `generated/`. SVG is download-only.

`stage` reports reference uploads, generation and saving. One process accepts
one active job per Microsoft user ID or guest browser session. HTTP 409 returns
the existing `task_id`. Completed/failed records expire after 24 hours and are
cleaned lazily. This is not cross-worker coordination: restarts lose running
jobs. The browser stores only a pending task for recovery. Finished results
stay on the current page until reload; download them before refreshing.

## 4) Update deployment (same app)

Run the script again. It redeploys current code to the same app if `APP_NAME` and `RESOURCE_GROUP` are unchanged.

## 5) Notes

- Keep API key in app settings, not in code.
- For production, consider moving to `S1` or above for better performance.
