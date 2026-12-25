# Files: port 6000 tunnel, internal storage, FTPS

The server's file tools use **FTPS (port 990)**, which reaches the USB stick or SD card only. No server tool
lists or writes the internal storage or speaks the tunnel. The facts below explain what you cannot see and why.
Behaviour is measured on an H2D with firmware 01.03.00.00 unless stated; other models and firmware can differ.

## Port 6000 by model

| Series | Port 6000 is | Camera |
|---|---|---|
| A1, P1 | camera stream | port 6000 |
| H2, P2S, X2D | LAN file tunnel | RTSPS on 322 |

## Storage on H2 series, P2S and X2D

These have no SD slot. There are two separate filesystems.

| | External (USB stick) | Internal (eMMC model cache) |
|---|---|---|
| Path | `/media/usb0/...`, the FTPS root | `/userdata/model/history/` (jobs), `/userdata/model/bbl/` (samples) |
| Listed by | FTPS and tunnel | tunnel only |
| Written by | FTPS or tunnel upload, Bambu Studio "Send" to external | Bambu Studio "Print Plate", "Send" to internal, automatic caching of jobs |
| Capacity | size of the stick | 500 MB or 8 files; the oldest is deleted first, same name overwrites |

So a job started by Bambu Studio can be **invisible to every file tool here**, and project details for it can be
empty. A file with the same name on the stick may be a different file. To read such a job, export the plate from
the slicer onto the stick. A printer reads internal storage for its own screen reprints, so a reprint URL under
`/userdata` cannot be fetched over FTPS.

## What the tunnel can do (H2D)

| Operation | External | Internal |
|---|---|---|
| List, page | yes | yes |
| Download | yes | no (`result 2`) |
| Read one member of a 3MF | yes, small members only (243,560 bytes works, 259,145 bytes or more fails with `14`, by uncompressed size) | no |
| Upload | yes | yes, but it silently evicts the oldest of the 8 jobs |
| Delete | yes, by full path | no (a name form reports success and removes nothing) |
| Rename | no command | no |

X2D owners report internal downloads working. Bambu lists internal storage on the H2 series as under development,
and newer H2D firmware has been reported to refuse even the listing (`17`).

## Tunnel wire format

Implicit TLS; the printer's certificate key is weak, so a client needs a lowered security level
(`DEFAULT@SECLEVEL=0`) and no verification. Frame: 16-byte little-endian header `payload_len, magic, seq, 0`,
then the payload.

| Step | Magic | Payload |
|---|---|---|
| Login | `0x0101013F` | `bblp` padded with NUL to 8 bytes, then the access code padded to 8 bytes |
| Setup | `0x0102013F` | `{"sequence":0,"mtype":12291,"req":{"t_av":1,"mtype":12289,"peer_t":3,"pid":"x","ver":"02.03.00.00"}}` |
| Requests | `0x0102013F` | `{"mtype":12289,"cmdtype":N,"sequence":S,"req":{...}}`, optionally a blank line and binary data |

Replies are `{"cmdtype","result","sequence","reply"}`, optionally a blank line and bytes. Match on `sequence`.
`result 1` means more frames follow. The printer starts resetting connections after about seven sessions are opened
within a minute, so reuse one.

## Tunnel commands

| `cmdtype` | Name | Request | Notes |
|---|---|---|---|
| 1 | `LIST_INFO` | `type` (`model`, `timelapse`, `video`), `api_version` 2, `notify` `DETAIL`, optional `storage`, `start`, `count` | `storage` absent or `external` is the stick; any other string is internal. `start` and `count` must be integers. Returns `file_lists` of `name`, `path`, `size`, `time`; flat, indexed `.3mf` models only |
| 2 | `SUB_FILE` | `paths` with `<path>#<member>` | member bytes, for example `Metadata/slice_info.config` |
| 3 | `FILE_DEL` | `paths` | can report `0` without deleting: list again |
| 4 | `FILE_DOWNLOAD` | `path` | 20,480-byte chunks, final reply has `file_md5` and `total`; no resume. `mem:/16` returns a few members (configs, plate images) of the current or last job's project |
| 5 | `FILE_UPLOAD` | `type`, `storage` (`udisk` or `emmc`), `path`, `total`, then fragments | init `19` means the name exists and will be overwritten |
| 7 | `REQUEST_MEDIA_ABILITY` | `peer`, `api_version` up to 3 | no reply at all without `peer` |
| 0x1000 | `TASK_CANCEL` | `tasks` | cancels earlier requests |

An unknown `cmdtype` gets no reply. Never send one, or an upload or delete, without the user's explicit words.

## Tunnel result codes

| Code | Meaning | Code | Meaning |
|---|---|---|---|
| 0 | success | 14 | read or write error (also: member too large or missing) |
| 1 | more to come | 15 | check error (also: file not found on the stick) |
| 2 | JSON error (also: path outside the stick) | 16 | bad `type` |
| 3 | pipe error | 17 | storage unavailable |
| 4 | cancelled | 18 | `api_version` unsupported |
| 5 | busy | 19 | file exists |
| 6 | timed out | 20 | no space |
| 10 | no such file | 21 | create error |
| 11 | bad name | 22 | write error |
| 12 | size error | 23 | md5 mismatch |
| 13 | open error | 24, 25 | rename error, send error |

## Storage capability bits (MQTT `push_status`)

`fun` and `fun2` are hex strings; `home_flag` is a separate signed integer. H2D values on 01.03.00.00.

| Field and bit | Meaning | H2D |
|---|---|---|
| `fun` 31 | tunnel and upload protocol exists | 1 |
| `fun` 28 | internal timelapse storage | 0 |
| `fun` 49 | part skip (uses `mem:/16`) | 1 |
| `fun2` 0 | printing from internal storage supported | 1 |
| `fun2` 17 | Bambu Studio shows the internal files tab (likely gate for internal reads, unproven) | 0 |
| `home_flag` 8-9 | SD or USB state | 1 |
| `aux` 12-13 | SD state | 1 |

No live field says what the tunnel will actually serve. The bits under-report: internal listing works on the H2D
with `fun2` 17 clear. The server's tools do not decode these storage bits.

## A1 and P1 camera protocol (port 6000)

Use `get_snapshot` and the stream tools. On the wire: TLS, then an 80-byte login: four little-endian uint32
(`0x40`, `0x3000`, 0, 0), the user name padded to 32 bytes and the access code padded to 32 bytes. Each frame is a
16-byte header whose first uint32 is the JPEG length, followed by the JPEG (`FF D8` to `FF D9`).
