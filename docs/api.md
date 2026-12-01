# REST API Reference

Base URL: `http://<host>:8032`  
Interactive docs: `http://<host>:8032/api-docs` (Swagger UI)  
ReDoc: `http://<host>:8032/api-redoc`

---

## Health

### `GET /`

Returns service status.

```json
{ "status": "ok", "service": "pop-server" }
```

### `GET /test-zoho`

End-to-end Zoho connectivity test. Creates a temp file, verifies it is findable, then deletes it.

**Response:**

```json
{
  "status": "ok",
  "results": {
    "ensure_path": "ok",
    "upload": "ok",
    "find_after_upload": "ok",
    "resolve_path": "ok",
    "delete": "ok",
    "cleanup_folder": "ok"
  }
}
```

`status` is `"partial"` if any step failed.

---

## Data browsing

### `GET /output/tree`

Full recursive tree of the `Workdir/` folder in Zoho. Cached for 60 seconds.

---

## File operations

### `GET /download/{path}`

Stream any file from Zoho by path.

**Response:** `application/octet-stream` with `Content-Disposition: attachment`

---

## Error responses

| HTTP status | Condition |
|---|---|
| `400` | Bad request — invalid path, missing required field |
| `404` | Resource not found in Zoho |
| `503` | Zoho WorkDrive unreachable (connection/retry error) |

All error responses have the shape: `{ "detail": "..." }`

---

## Path validation

All Zoho paths passed through endpoints are validated by `_validate_zoho_path()`:

- Empty paths → `400`
- Absolute paths (starting with `/`) → `400`
- Path traversal segments (`..`) → `400`
- Null bytes → `400`
