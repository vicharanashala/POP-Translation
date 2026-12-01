# Job System

## `PopRequest` fields

`PopRequest` (defined in `pop_server.py`) holds the pipeline options for a translation job; `dashboard/routes_translation.py` builds one for each job.

| Field | Type | Default | Description |
|---|---|---|---|
| `state` | string | required | State folder name under `Data/` |
| `crop` | string | required | Crop folder name under `Data/<state>/` |
| `docs` | string[] \| null | null | Specific PDF filenames; null = all PDFs in the crop folder |
| `concurrency` | int | 1 | Parallel Gemini translation workers per document |
| `overwrite` | bool | false | Re-run completed stages |
| `skip_translation` | bool | false | Skip Gemini translation; reuse `translated.html` |
| `skip_image_injection` | bool | false | Skip image injection; reuse `final_with_images.html` |
| `model` | string | `gemini-3.1-pro-preview` | Gemini model ID |
| `max_retries` | int | 5 | Retries per page on Gemini failure |
| `retry_wait_seconds` | int | 15 | Seconds between retries |
| `disable_google_search` | bool | false | Disable Google Search grounding |

---

## Stdout capture

`pop_server.py` replaces `sys.stdout` with `_ThreadLocalStdout` at module load time. This wrapper checks `threading.local()` for a `buf` list:

- If `buf` is set (job thread): all `print()` output is appended to the buffer.
- Otherwise: forwarded to the real stdout.

This means pipeline log output is isolated per job and never interleaved in the server's stdout.

---

## Cancellation

`_job_ctl.py` provides:

| Function | Description |
|---|---|
| `make_event(job_id)` | Creates a `threading.Event` keyed to the job |
| `cancel(job_id)` | Sets the event; kills any registered subprocess |
| `check_cancel()` | Raises `JobCancelled` if the event is set |
| `is_cancelled(job_id)` | Returns bool without raising |
| `register_proc(proc)` | Associates a `subprocess.Popen` with the current job |
| `deregister_proc()` | Removes the subprocess association |
| `cleanup(job_id)` | Removes event and proc records |

`JobCancelled` inherits from `BaseException` (not `Exception`) so it bypasses broad `except Exception` handlers in the pipeline.
