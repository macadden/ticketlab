# 0021 · SeaweedFS as the local object store

- Status: proposed (accepted in principle; image and version are confirmed at the start of Day 4C)
- Date: 2026-12-30

## Context

The specs name MinIO as the local stand-in for S3. On 2026-12-30 `minio/minio` answered "access denied" on Docker Hub, and
the two tags tried on quay.io (`latest` and one release of September 2025) did not exist. The project
[has reached end of life](https://www.docker.com/blog/minio-end-of-life-how-to-stay-patched-and-audit-ready-with-docker-els/).

Three replacements ran the same checks through boto3: presigned GET with a download name; tampered, expired and anonymous
requests (403); presigned POST with size and content type limits (S-07); and CORS for `http://localhost:5173` only. All three
passed.

| Image | Memory | Size | Notes |
| --- | --- | --- | --- |
| `chrislusf/seaweedfs:4.59` | 92 MiB | 826 MB | Versioned tag. Root by default; every check also passed as uid 1000, with a tmpfs and with a new named volume. CORS set through the S3 API, as in AWS |
| `cgr.dev/chainguard/minio` | 72 MiB | 170 MB | Built from MinIO's source, not root. Only `latest` is confirmed as free, so it would be pinned by digest. CORS only through a variable |
| `rustfs/rustfs` | 46 MiB | 811 MB | Not root. Only `latest` was tested |

## Decision

SeaweedFS, pinned by version and run with `user: 1000:1000`, published on `127.0.0.1:9000`. Local only: AWS uses S3, and both
sides go through the `FileStorage` port.

## Alternatives considered

- **MinIO from Chainguard:** the smallest change, but a digest does not say which version it is.
- **RustFS:** the least memory, but no versioned tag was tested.
- **An unofficial copy of the MinIO image:** unknown publisher, no fixes.

## Consequences

- The largest image of the three, and one more container in the local stack; nothing changes in AWS.
- The specs, `CLAUDE.md` and the rules that name MinIO change in Day 4C, not before.
- To confirm at the start of Day 4C: that the tag still exists, its digest, and the checks above on the chosen version. The
  contract test of `FileStorage` keeps them afterwards.
