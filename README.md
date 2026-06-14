# ts2hls_stream_server

A lightweight HTTP server that converts live MPEG-TS streams into HLS (HTTP Live Streaming) format on the fly using **ffmpeg**. Clients request a master playlist via a simple URL and the server handles the rest — launching ffmpeg, generating segments, and cleaning up inactive streams automatically.

## Features

- **On-demand transcoding**: starts an ffmpeg process per unique source URL, only when requested.
- **Stream reuse**: multiple clients requesting the same source share a single ffmpeg process.
- **Automatic cleanup**: streams inactive for more than 3 minutes are stopped and their files deleted.
- **Thread-safe**: concurrent requests are handled safely with per-stream and global locks.
- **Zero external dependencies**: uses only the Python standard library (plus ffmpeg in `PATH`).

## Requirements

- Python 3.8+
- [ffmpeg](https://ffmpeg.org/) available in `PATH`

## Usage

```bash
python ts2hls_stream_server.py
```

The server starts on `0.0.0.0:8080`.

### Endpoints

#### `GET /stream.m3u8`

Starts (or reuses) an HLS stream for the given source and returns the master M3U8 playlist.

| Parameter    | Required | Description                                              |
|--------------|----------|----------------------------------------------------------|
| `source`     | ✅        | Full URL of the MPEG-TS source stream (http/https).      |
| `output_dir` | ✅        | Server-side directory where HLS segments will be stored. |

**Example:**

```
http://localhost:8080/stream.m3u8?source=http://example.com/live.ts&output_dir=/tmp/hls
```

Play the returned URL directly in any HLS-compatible player (VLC, ffplay, Safari, etc.):

```bash
ffplay "http://localhost:8080/stream.m3u8?source=http://example.com/live.ts&output_dir=/tmp/hls"
```

#### `GET /hls/<stream_id>/<segment>`

Serves individual HLS segments and sub-playlists. These URLs are referenced automatically inside the master playlist returned by `/stream.m3u8` — you do not need to call this endpoint directly.

## Configuration

The following constants at the top of `ts2hls_stream_server.py` can be adjusted:

| Constant             | Default | Description                                               |
|----------------------|---------|-----------------------------------------------------------|
| `HOST`               | `0.0.0.0` | Interface to listen on.                                 |
| `PORT`               | `8080`  | TCP port.                                                 |
| `INACTIVITY_SECONDS` | `180`   | Seconds of inactivity before a stream is stopped.         |
| `CLEANUP_INTERVAL`   | `30`    | How often (in seconds) the cleanup worker runs.           |

## How it works

1. A client requests `/stream.m3u8?source=<url>&output_dir=<path>`.
2. The server computes a short SHA-1-based ID for the source URL.
3. If no stream exists for that ID, a `StreamContext` is created and ffmpeg is launched:
   - Video and audio are remuxed (copied) without re-encoding.
   - HLS segments of 4 seconds each are written to `<output_dir>/<stream_id>/`.
   - A sliding window of the last 5 segments is kept (`hls_list_size=5`).
4. The server waits up to 30 seconds for the master playlist file to appear, then returns it with segment URLs rewritten to point back to the server's `/hls/` endpoint.
5. A background thread periodically checks all active streams and stops/deletes any that have not been accessed within `INACTIVITY_SECONDS`.

## License

This project is provided as-is without an explicit license. Contact the repository owner for usage terms.
