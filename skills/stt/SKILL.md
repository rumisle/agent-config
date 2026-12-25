---
name: stt
description: Transcribe audio or video to timestamped text and SRT on the local GPU. Takes a file or any URL (podcast episode page, direct mp3, YouTube, Bilibili). Qwen3-ASR for Chinese, Chinese mixed with English, and dialects (default), Cohere Transcribe 2 for English. Use when the user wants a transcript of a podcast, talk, interview, or video.
---

# Speech to text

```bash
{baseDir}/stt.py INPUT [-m qwen|cohere|firered] [--lang CODE] [--context TEXT] [--verbatim] [--json] [-o PREFIX]
```

- `INPUT`: a local file (any format ffmpeg reads) or a URL that yt-dlp understands.
  For a podcast, the episode page usually works. If it doesn't, take the `<audio src>`
  or the feed's enclosure URL.
- `-m qwen` (the default): Qwen3-ASR 1.7B, with Qwen3-ForcedAligner for the timestamps.
  Use it for Chinese, Chinese with English mixed in, Cantonese and other dialects.
  It writes numbers as Chinese characters (LP70X → LP七零X, 1799 → 幺七九九).
- `-m cohere`: Cohere Transcribe 2 (2B). Use it for English and for ar, de, el, es, fr, it,
  ja, ko, nl, pl, pt, vi. It writes numbers as digits.
- `-m firered`: FireRedASR2, the previous Chinese default, kept for comparison.
- `--lang`: qwen or cohere. The language is detected by default. Pass it for clips under ~4 s.
- `--context`: qwen only. Names and terms the audio contains, as free text
  ("Guests: 李峰, 杨斌. Terms: LPU, HBM"). It biases the spelling of those words.
- `--verbatim`: cohere only. Keeps fillers (um, uh, 呃) and repeated words, which the default
  leaves out.
- `--json`: also write `PREFIX.json`, with the start time of every character of every segment.
- Writes `PREFIX.txt` (one `[hh:mm:ss] text` line per segment) and `PREFIX.srt`.
  PREFIX defaults to the input's name, or the URL's title, in the cwd.

Self-contained: dependencies are pinned in the script header plus `stt.py.lock`, and
models are pinned by revision and downloaded on first use into the Hugging Face cache.
The first run of a model downloads several GB (about 6 GB for Qwen, 4.3 GB for Cohere,
5.5 GB for FireRed), so run it as a bgjob. After that, an hour of audio takes about
30 s with Qwen and 15 s with Cohere, plus a few seconds to load the model.

Output is raw ASR: expect homophone errors in names and technical terms
(for example, cannon → 开弄). Say so when quoting it.
