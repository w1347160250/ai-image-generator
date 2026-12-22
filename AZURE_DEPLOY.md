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
- Enter prompt and click generate
- Image appears and can be downloaded
- Request two images and check that both remain downloadable after reload.

### GPT Image 2.6 Flare and Sunburst

Use the **deployment name** configured in Azure, not necessarily the model ID.
Install the updated backend requirements and use the `/openai/v1` endpoint.
Keep `AZURE_OPENAI_DEPLOYMENT` for Flare. In App Service → Environment variables
→ App settings, optionally add `AZURE_OPENAI_DEPLOYMENT_SUNBURST` with the
actual Sunburst deployment name (for example `gpt-image-2.6-sunburst`). Apply
the change. Both deployments must be accessible with the same endpoint and API key.
`GET /api/health` reports `sunburst_configured`, not a live model access check.
`POST /api/generate` accepts `model=flare` (default) or `model=sunburst` for
both generation and edits. Without the optional setting, Sunburst is disabled
and explicit Sunburst requests are rejected rather than rerouted.

See the [Azure generation](https://learn.microsoft.com/en-us/azure/foundry/reference/rest/images-create-image),
[edit](https://learn.microsoft.com/en-us/azure/foundry/reference/rest/images-create-image-edit-multipart-images-create-image-edit-json)
and [OpenAI image guides](https://developers.openai.com/api/docs/guides/image-generation).

`POST /api/generate` accepts `n` (1–10, default 1), `size`, `quality`, `complexity`,
`background`, `moderation` and `output_format`. Use `output_compression` only for
JPEG/WebP. For edits, send up to 8 `images` (10 MB each) and optionally one
transparent PNG `mask` or `markup` matching the first image as multipart data.
GIF uses `frame_count` and `frame_duration_ms`, not masks. SVG uses `n=1`
and the default SVG author. GIF, SVG and advanced settings depend on Azure
access and pixel quotas. Start with low quality and one output to limit costs.

`GET /api/task/<task_id>` returns `images` in order (each has `image_url`
and `image_name`); the original top-level fields describe the first image.
Check `status` and `error` even when some images were saved. For one PNG,
JPEG or WebP, `partial_images` (1–3) requests billable previews. The latest
`preview` data URL is only available while processing. Tasks remain in-process.

## 4) Update deployment (same app)

Run the script again. It redeploys current code to the same app if `APP_NAME` and `RESOURCE_GROUP` are unchanged.

## 5) Notes

- Keep API key in app settings, not in code.
- For production, consider moving to `S1` or above for better performance.
