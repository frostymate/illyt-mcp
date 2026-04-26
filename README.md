# illyt MCP Server

A [Model Context Protocol](https://modelcontextprotocol.io/) server that downloads music from YouTube with correct metadata and album art. Works with GitHub Copilot, Claude Desktop, or any MCP client.

## Tools

| Tool | Description |
|------|-------------|
| `download_song` | Search by song title (+ optional artist), download with iTunes/Deezer metadata and album art |
| `download_album` | Search by album name, download all tracks with track numbers, metadata, and cover art |
| `download_youtube` | Download audio from a YouTube video or playlist URL |

## Setup

Requires Python 3.10+ and [ffmpeg](https://ffmpeg.org/).

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### VS Code / GitHub Copilot

Add to `.vscode/mcp.json`:

```json
{
  "servers": {
    "illyt-downloader": {
      "type": "stdio",
      "command": "${workspaceFolder}/.venv/bin/python",
      "args": ["${workspaceFolder}/server.py"]
    }
  }
}
```

### Claude Desktop

Add to `~/Library/Application Support/Claude/claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "illyt-downloader": {
      "command": "/path/to/illyt-mcp/.venv/bin/python",
      "args": ["/path/to/illyt-mcp/server.py"]
    }
  }
}
```

## Usage Examples

> download Stranger album by Yung Lean

> download Kyoto by Yung Lean

> download https://www.youtube.com/watch?v=...

Downloads are saved to `../downloads/downloads/` by default. Set `ILLYT_DOWNLOAD_ROOT` to change the location.

## Features

- iTunes + Deezer metadata lookup with artist verification
- YouTube Music fallback when albums aren't on iTunes/Deezer
- Square-cropped album art embedded in audio files
- Track numbers in filenames for correct sort order (`01 - Artist - Title.mp3`)
- Supports mp3, m4a, flac, opus, and wav
- Skips already-downloaded files
- Age-restricted video support via cookies
