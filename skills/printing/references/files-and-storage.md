# Files and storage

## Where files live

| Printers | Listings and uploads reach | Not reachable |
|---|---|---|
| A1, P1, X1 | the microSD card (`/cache`, `/model`, `/timelapse` and so on) | |
| H2D, H2S, H2C, P2S, X2D | the USB stick (for example `/_jobs/`, `/timelapse/`) | the printer's internal model storage |

`/cache` and `/model` are X1-era folders; an H2D does not have them. With no USB stick in, listings are empty and uploads fail. List first and use folders that exist.

No tool reports free space, and the server sets no upload size limit of its own.

## Listing

- `list_sdcard_files(name, path)`: folder ids end with `/`. `"/cache/"` or `"cache"` match; `"/cache"` gives `Path not found`.
- A large reply arrives as `{"compressed": true, "encoding": "gzip+base64", "data": ...}`: base64 decode, then gunzip.
- `cached=True` reads the last listing without contacting the printer; `refresh_sdcard` renews it.
- A failed listing is an error, never an empty tree.

## Upload from another machine

`upload_file` reads only the server's disk. From elsewhere, use the server's REST API (port from `get_server_info`; use the server's host name in place of localhost). Both calls are writes and, when the server has an admin token, need `Authorization: Bearer <token>`.

1. `POST /api/upload_file_to_host`, multipart field `myFile`. It returns `filename`.
2. `POST /api/upload_file_to_printer?printer=<name>&src=<filename>&dest=<path on printer>`. This writes to the printer, so get the user's go-ahead.

## Writes

| Tool | Traps |
|---|---|
| `upload_file` | replaces an existing file at `remote_path`. For a `.3mf`, metadata is parsed and the card re-listed after the transfer, so an error can come back with the file already there: check `get_file_info` before retrying |
| `download_file` | `local_path` is on the server's disk and is emptied BEFORE the transfer, so a failed download destroys what was there. Use a new path |
| `delete_file` | permanent. A trailing `/` deletes the folder and everything in it; `"/"` would take the whole card |
| `rename_sdcard_file` | a move. An error can come from the re-listing after a rename that worked: check before retrying |
| `create_folder` | makes one folder |

To fetch a file to your own machine: `GET /api/download_file_from_printer?printer=<name>&src=<path>` (needs the token; it also leaves a copy in the server's upload folder).

## Errors

| What you see | Likely cause and recovery |
|---|---|
| `Printer '<name>' not connected` | wrong name or no session: `get_configured_printers`, then see `printer-state` |
| `Failed to retrieve SD card contents` | the live listing failed (timeout, dropped link, one folder unreadable). Wait and retry once |
| `Error uploading file: 553 ...` | the printer would not create the file: no USB stick or card, or (likely) a missing folder |
| `550` on download, delete or listing | the path does not exist on this storage |
| `EOFError`, SSL EOF, connection reset, no route | the printer dropped the file connection. Seen on the A1 around the start of a print. Retry when it is idle |
| Timeout while connecting | the connect wait defaults to 15 seconds; the server setting `BAMBU_MCP_FTPS_TIMEOUT` raises it |

Do not make a print start depend on a fresh listing right after an upload on a printer that drops connections: upload, confirm with `get_file_info`, then start.
