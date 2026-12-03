# TEMdb Proxy

Use a local Ceph object store with a TEMdb instance hosted on AWS or elsewhere
in the cloud. TEMdb continues to manage image metadata, while this service
generates presigned URLs for local, S3-compatible Ceph storage.

Clients upload and download image bytes directly from Ceph using those URLs.
The cloud TEMdb instance does not need access to the local Ceph endpoint or its
credentials.

## Architecture

```text
Client -> Gateway -> NGINX router
                       |-- Image API requests -> FastAPI proxy -> Cloud TEMdb metadata API
                       |                              |
                       |                              +-> Local Ceph S3 API
                       |
                       +-- Other requests -> Cloud TEMdb over HTTPS

Client <-------------------- presigned URL ---------------- FastAPI proxy
Client <-------------------- image bytes -----------------> Local Ceph
```

For images whose storage server matches `TEMDB_S3_SERVER`, the FastAPI proxy
signs local S3 requests and updates the corresponding TEMdb metadata. Requests
for other storage servers are delegated to TEMdb.

NGINX resolves the remote TEMdb hostname using the pod's DNS servers and refreshes
the result every 30 seconds. NGINX Gateway Fabric does not need an external DNS
resolver configured.

## Requirements

- Python 3.11 or newer, or Docker.
- A TEMdb deployment compatible with
  [TEMdb PR #85](https://github.com/TilEM-project/TEMdb/pull/85). Client and model
  dependencies are currently pinned to a commit from that PR.
- A Ceph RADOS Gateway exposing the S3 API, an existing bucket, and credentials
  with the required object permissions.
- Network access from the proxy to TEMdb and Ceph, and from clients to the Ceph
  endpoint embedded in presigned URLs.

## Configuration

Set these environment variables before starting the application:

| Variable | Purpose | Default |
| --- | --- | --- |
| `TEMDB_BASE_URL` | Cloud TEMdb origin, without `/api/v2` | `https://temdb.tilem.org` |
| `TEMDB_S3_SERVER` | Local Ceph S3 endpoint, including the scheme | Unset |
| `TEMDB_DEFAULT_PRESIGNED_URL_EXPIRATION` | Default URL lifetime in seconds; must be positive | `3600` |
| `TEMDB_DEFAULT_STORAGE` | Optional JSON storage defaults | Unset |
| `AWS_ACCESS_KEY_ID` | Ceph S3 access key | Standard boto3 credential lookup |
| `AWS_SECRET_ACCESS_KEY` | Ceph S3 secret key | Standard boto3 credential lookup |
| `AWS_DEFAULT_REGION` | Region used by the S3 client | Standard boto3 configuration |

For example:

```bash
export TEMDB_BASE_URL=https://temdb.example.org
export TEMDB_S3_SERVER=https://ceph.example.internal
export AWS_DEFAULT_REGION=us-east-1
export TEMDB_DEFAULT_STORAGE='{"protocol":"s3","server":"https://ceph.example.internal","bucket":"temdb-images","expiration":3600}'
```

Supply credentials through your environment or a secret manager; do not commit
them. In Kubernetes, use Secret references in the proxy Deployment.

The storage `server` recorded in TEMdb must exactly match `TEMDB_S3_SERVER` for
local handling. Upload defaults come from the section's block or the tile's
dataset, followed by the configured application defaults.

## Run locally

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev,test]'
uvicorn temdb_proxy.app:app --host 127.0.0.1 --port 8000 --reload
```

Interactive API documentation is available at <http://127.0.0.1:8000/docs>.
The `temdb-proxy` command and `python -m temdb_proxy` instead bind to
`0.0.0.0:8080`.

## Image API

Both paths support `GET`, `POST`, and `DELETE`:

```text
/sections/{section_id}/image
/acquisitions/{acquisition_id}/tiles/{tile_id}/image
```

- `GET` returns a presigned download URL. An optional `expiration` query
  parameter overrides the default lifetime.
- `POST` returns a presigned upload URL and records the storage location in
  TEMdb. The JSON body is optional if an image location already exists.
- `DELETE` deletes the object and clears its location in TEMdb.

For example, request an upload URL:

```bash
curl -X POST http://127.0.0.1:8000/sections/SECTION_ID/image \
  -H 'Content-Type: application/json' \
  -d '{"protocol":"s3","server":"https://ceph.example.internal","bucket":"temdb-images","key":"/sections/SECTION_ID.tif"}'
```

Upload the image with an HTTP `PUT` to the returned `url`. A download URL is
used with HTTP `GET`. Treat presigned URLs as temporary credentials.

An existing image must be deleted before changing its storage location.

## Container

```bash
docker build -t temdb-proxy:latest .
docker run --rm -p 8000:8080 --env-file /path/to/proxy.env temdb-proxy:latest
```

The environment file should contain the configuration and credentials described
above and must not be committed.

## Kubernetes

The manifests in `k8s_manifests/` define the FastAPI proxy, the NGINX router,
their Services, and an HTTPRoute attached to `nginx-gateway`.

Before deploying:

1. Configure the existing Gateway's HTTP/HTTPS listeners and TLS certificate.
2. Update the route hostname (`temdb.local`) and Gateway reference as needed.
3. Update the remote hostname in `router-config.yaml`, including its upstream,
   Host header, and TLS verification hostname, to match `TEMDB_BASE_URL`.
4. Add proxy environment variables and Secret references to
   `proxy-deployment.yaml`.
5. Set the proxy image and pull policy. The supplied manifest uses
   `temdb-proxy:latest` with `imagePullPolicy: Never`, requiring the image to be
   loaded on the node. For GHCR images, use the published tag and a suitable
   pull policy and registry credentials.

```bash
kubectl apply -f k8s_manifests/
```

After changing the NGINX ConfigMap, restart the router to render its template:

```bash
kubectl rollout restart deployment/temdb-router
```

Remote DNS changes do not require a restart.

### Current limitations

- Bulk tile-image endpoints (`/acquisitions/{id}/tiles/images`) are not yet
  implemented, although the router currently forwards them to FastAPI.
- Local handling supports S3 storage only.
- The proxy currently does not forward client authentication to its internal
  TEMdb client. Deploy behind appropriate access controls; do not expose it
  as an unauthenticated public image-signing service.

## Development and releases

```bash
python -m pytest -q
```

GitHub Actions runs tests on Python 3.11-3.13 for every push and pull request.
After tests pass, every push builds and publishes
`ghcr.io/<owner>/<repo>:<short-sha>` (the first 7 characters of the commit
hash). Pushing a `vX.Y.Z` tag additionally publishes
`ghcr.io/<owner>/<repo>:X.Y.Z` and `:latest`.

To create a release from a clean Git working tree:

```bash
pip install -e '.[dev]'
bump-my-version bump patch  # or minor / major
git push --follow-tags
```

This updates the package and API versions, creates a commit, and tags the release
as `vX.Y.Z`.

## License

[BSD-3-Clause](LICENSE). Copyright (c) 2026, Allen Institute.
