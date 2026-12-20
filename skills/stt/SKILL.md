---
name: stt
description: Transcribe audio or video to timestamped text and SRT on the local GPU. Takes a file or any URL (podcast episode page, direct mp3, YouTube, Bilibili). FireRedASR2 for Chinese (default), Cohere Transcribe 2 for English and 13 other languages, Chinese mixed with English included. Use when the user wants a transcript of a podcast, talk, interview, or video.
---

# Speech to text

```bash
{baseDir}/stt.py INPUT [-m firered|cohere] [--lang CODE] [--verbatim] [-o PREFIX]
```

- `INPUT`: a local file (any format ffmpeg reads) or a URL that yt-dlp understands.
  For a podcast, the episode page usually works. If it doesn't, take the `<audio src>`
  or the feed's enclosure URL.
- `-m firered` (the default): Chinese, including Chinese with English mixed in. Adds punctuation.
- `-m cohere`: Cohere Transcribe 2 (2B). Use it for English and for ar, de, el, es, fr, it,
  ja, ko, nl, pl, pt, vi. It also does Chinese: about as accurate as FireRed on long talks,
  better on English terms, numbers and mixed Chinese-English speech (a talk full of
  English jargon, a work meeting), worse on Chinese names, idioms and rare words.
  It writes Chinese in simplified characters, Taiwanese speech too.
- `--lang`: cohere only. The language is detected by default. Pass it for clips under ~4 s.
- `--verbatim`: cohere only. Keeps fillers (um, uh, 呃) and repeated words, which the default
  leaves out.
- Writes `PREFIX.txt` (one `[hh:mm:ss] text` line per segment) and `PREFIX.srt`.
  PREFIX defaults to the input's name, or the URL's title, in the cwd.

Self-contained: dependencies are pinned in the script header plus `stt.py.lock`, and
models are pinned by revision and downloaded on first use into the Hugging Face cache.
The first run downloads several GB (about 5.5 GB for FireRed, 4.3 GB for Cohere), so run it as a bgjob.
After that, an hour of audio takes about a minute with FireRed and about 15 s with Cohere,
plus a few seconds to load the model.

Output is raw ASR: expect homophone errors in names and technical terms
(for example, cannon → 开弄). Say so when quoting it.
