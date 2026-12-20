#!/usr/bin/env -S uv run --script
# /// script
# requires-python = "==3.12.*"
# dependencies = [
#   "fireredasr2s @ git+https://github.com/FireRedTeam/FireRedASR2S@4e7d9aaf4482a47cec1724807026b9b151926eb5",
#   "torch==2.10.0",
#   "torchaudio==2.10.0",
#   "transformers==5.27.1",
#   "accelerate==1.16.0",
#   "huggingface-hub==2.8.0",
#   "kaldi-native-fbank==1.22.3",  # missing from upstream deps
#   "soundfile==0.13.1",
#   "yt-dlp==2026.10.21",
# ]
#
# [tool.uv]
# # fireredasr2s pins transformers==5.1.0, but only uses it for the BERT in its
# # punctuation model, which runs the same on 5.27. Cohere Transcribe 2 needs >=5.27.
# override-dependencies = ["transformers==5.27.1"]
#
# [[tool.uv.index]]
# name = "pytorch-cu130"
# url = "https://download.pytorch.org/whl/cu130"
# explicit = true
#
# [tool.uv.sources]
# torch = { index = "pytorch-cu130" }
# torchaudio = { index = "pytorch-cu130" }
# ///
"""Speech to text, local GPU. Stateless: models live in the Hugging Face cache.

  stt.py INPUT [-m firered|cohere] [--lang CODE] [--verbatim] [-o PREFIX]

INPUT       audio/video file, or any URL yt-dlp understands (podcast page,
            direct mp3, YouTube, Bilibili...).
-m          firered (default) Chinese/Chinese-English, FireRedASR2-AED + punc
            cohere   Cohere Transcribe 2 (2B): English and 13 more languages,
                     Chinese too. Detects the language unless --lang is given
--lang      cohere only: ar de el en es fr it ja ko nl pl pt vi zh
--verbatim  cohere only: keep fillers and repetitions (default: clean)
-o          output prefix (default: input name in cwd)

Writes PREFIX.txt ("[hh:mm:ss] line" per segment) and PREFIX.srt.
"""
import os
import sys

# A system CUDA on LD_LIBRARY_PATH shadows the pinned pip CUDA libs (cuBLASLt
# mismatch -> CUBLAS_STATUS_NOT_INITIALIZED). The loader reads it only at
# process start, so re-exec once without it, however we were launched.
if os.environ.pop("LD_LIBRARY_PATH", None) is not None:
    os.execv(sys.executable, [sys.executable, *sys.argv])

# Otherwise transformers fetches compiled kernels from the Hub on every load. That costs
# about 8 s and runs code the pins don't cover, and the plain PyTorch layers are as fast here.
os.environ.setdefault("USE_HUB_KERNELS", "NO")

import argparse
import re
import subprocess
import tempfile
import time
from pathlib import Path

from huggingface_hub import snapshot_download

# Pinned model revisions (Hugging Face commit SHAs).
MODELS = {
    "aed": ("FireRedTeam/FireRedASR2-AED", "2304afed56eacfee6256dee5937ed22ffa0b64ec", None),
    "vad": ("FireRedTeam/FireRedVAD", "7990aaccc6b7aec1e527743bd30201f2c4a03b8c", None),
    "punc": ("FireRedTeam/FireRedPunc", "e448fd967f44182a1c323cc30f5d89f2400c28da",
             ["*.txt", "*.yaml", "*.tar", "out_dict", "chinese-lert-base/*.json",
              "chinese-lert-base/*.txt", "chinese-lert-base/*.bin"]),
    "cohere": ("CohereLabs/cohere-transcribe-2.0", "e7a14c47621a0b2f905fe22e42f601ac0e218201",
               ["config.json", "generation_config.json", "processor_config.json",
                "special_tokens_map.json", "tokenizer.json", "tokenizer_config.json",
                "chat_template.jinja", "model.safetensors", "alignment_tokenizer/*"]),
}
COHERE_LANGS = ["ar", "de", "el", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt", "vi", "zh"]


def model(key):
    repo, rev, pats = MODELS[key]
    return snapshot_download(repo, revision=rev, allow_patterns=pats)


def fetch(src, tmp):
    """Return a path to the source audio, downloading if it's a URL."""
    if "://" not in src:
        return Path(src), Path(src).stem
    subprocess.run([sys.executable, "-m", "yt_dlp", "-q", "--no-playlist",
                    "-f", "bestaudio/best", "-o", f"{tmp}/dl.%(ext)s", src], check=True)
    title = subprocess.run([sys.executable, "-m", "yt_dlp", "--no-playlist", "--print",
                            "%(title)s", src], capture_output=True, text=True).stdout.strip()
    stem = "".join(c if c.isalnum() or c in "-_." else "_" for c in title)[:80] or "audio"
    return next(Path(tmp).glob("dl.*")), stem


def to_wav(path, tmp):
    wav = f"{tmp}/in.wav"
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(path),
                    "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", wav], check=True)
    return wav


def firered(wav, lang=None, verbatim=False):
    """-> [(start_s, end_s, text)]. bf16 ASR + length-bucketed batches (~100x RT)."""
    import logging
    logging.disable(logging.INFO)
    import transformers
    transformers.logging.set_verbosity_error()
    from fireredasr2s import FireRedAsr2System, FireRedAsr2SystemConfig

    cfg = FireRedAsr2SystemConfig()
    cfg.vad_model_dir = f"{model('vad')}/VAD"
    cfg.asr_model_dir = model("aed")
    cfg.punc_model_dir = model("punc")
    cfg.enable_lid = False
    cfg.asr_config.use_half = True
    cfg.asr_config.beam_size = 3        # beam 1 is faster but mangles terms
    cfg.asr_batch_size = 10**9          # hand everything to the bucketing wrapper
    cfg.punc_batch_size = 32
    s = FireRedAsr2System(cfg)

    orig = s.asr.transcribe

    def bucketed(uttids, wavs, bs=8):   # sort by length: 133% -> 10% padding
        order = sorted(range(len(wavs)), key=lambda i: len(wavs[i][1]))
        out = {}
        for i in range(0, len(order), bs):
            idx = order[i:i + bs]
            for r in orig([uttids[j] for j in idx], [wavs[j] for j in idx]):
                out[r["uttid"]] = r
        return [out[u] for u in uttids if u in out]  # too-short segs are dropped

    s.asr.transcribe = bucketed
    r = s.process(wav)
    return [(x["start_ms"] / 1000, x["end_ms"] / 1000, x["text"]) for x in r["sentences"]]


# --- Cohere Transcribe 2 -------------------------------------------------------

CJK = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af"
HAN = re.compile(f"[{CJK}]")
IS_CJK = re.compile(f"[{CJK}\u3000-\u303f\uff08\uff09]")  # also 《》「」（）
LOOP = re.compile(r"(.{1,8}?)\1{7,}")      # a unit repeated 8+ times: a decoding loop
FULL = {",": "，", "?": "？", "!": "！", ":": "：", ";": "；", ".": "。"}


def cjk_punct(text):
    """Half-width punctuation next to CJK text -> full-width ("的,我" -> "的，我"); "8.6" stays."""
    def sub(m):
        p, prev, nxt = m.group(2), m.group(1), m.group(3)
        if p == "." and nxt and not IS_CJK.match(nxt):
            return m.group(0)
        if IS_CJK.match(prev) or (nxt and IS_CJK.match(nxt) and not prev.isdigit()):
            return prev + FULL[p] + nxt
        return m.group(0)
    return re.sub(r"(.)([,?!:;.]) ?(.?)", sub, text)


def timed_chars(text, words):
    """Times for every character of `text`, from the timed words.

    The aligner leaves out words it has no label for (in Chinese, characters such as
    羊 鸭 稻), so the words are found in the text in order, and the characters between
    them share the time between their neighbours."""
    t = [None] * len(text)
    pos = 0
    for w, s, e in words:
        i = text.find(w, pos, pos + len(w) + 24)
        if i < 0:
            continue
        n = len(w)
        for k in range(n):
            t[i + k] = (s + (e - s) * k / n, s + (e - s) * (k + 1) / n)
        pos = i + n
    # spread each run of untimed characters evenly over the gap around it
    i = 0
    while i < len(t):
        if t[i] is not None:
            i += 1
            continue
        j = i
        while j < len(t) and t[j] is None:
            j += 1
        p = t[i - 1][1] if i > 0 else (t[j][0] if j < len(t) else None)
        q = t[j][0] if j < len(t) else p
        if p is None:
            for k in range(i, j):
                t[k] = (None, None)
        else:
            step = (q - p) / (j - i)
            for k in range(i, j):
                t[k] = (p + step * (k - i), p + step * (k - i + 1))
        i = j
    return t


def cues(text, times, start, end):
    """Split one chunk into subtitle cues: at sentence ends, at commas once a cue is
    long, and at pauses. A cue that runs too long breaks at its last comma, or (in Chinese
    text without punctuation, which the model sometimes writes) at its longest pause."""
    cjk = bool(HAN.search(text))
    lo, mid, hi = (8, 24, 36) if cjk else (20, 55, 84)

    def gap(k):                           # pause between character k and k+1
        if k + 1 >= len(text) or times[k][1] is None or times[k + 1][0] is None:
            return 0.0
        return times[k + 1][0] - times[k][1]

    def can_break(k):                     # never inside an English word
        return cjk or k + 1 == len(text) or text[k + 1] == " " or text[k] == " "

    out, a, i = [], 0, 0
    while i < len(text):
        n, ch = i + 1 - a, text[i]
        cut = None
        if (i + 1 == len(text) or (ch in "。？！.?!" and n >= lo) or (ch in "，,；;：:" and n >= mid)
                or (gap(i) > 0.8 and can_break(i) and n >= lo)):
            cut = i
        elif n >= hi:
            window = range(a + lo - 1, i + 1)
            commas = [k for k in window if text[k] in "，,；;：:、"]
            if commas:
                cut = commas[-1]
            else:
                ok = [k for k in window if can_break(k)]
                cut = max(ok, key=gap) if ok else None
        if cut is not None:
            piece = text[a:cut + 1].strip()
            if piece:
                s = times[a][0] if times[a][0] is not None else start
                e = times[cut][1] if times[cut][1] is not None else end
                out.append((s, max(e, s), piece))
            a = i = cut + 1
        else:
            i += 1
    return out


def cohere(wav, lang=None, verbatim=False, bs=16):
    """-> [(start_s, end_s, text)]. Chunks of <=30 s split at quiet points, batched,
    word timestamps from the model's own 10 ms head (~300x RT)."""
    import warnings
    warnings.filterwarnings("ignore")
    import soundfile as sf
    import torch
    import transformers
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor
    transformers.logging.set_verbosity_error()

    path = model("cohere")
    proc = AutoProcessor.from_pretrained(path)
    asr = AutoModelForSpeechSeq2Seq.from_pretrained(path, dtype=torch.bfloat16, device_map="cuda").eval()
    mode = "verbatim" if verbatim else "clean"

    audio, sr = sf.read(wav, dtype="float32")
    fe = proc.feature_extractor
    keep = fe.max_audio_clip_s           # the processor re-splits anything over max - overlap
    fe.max_audio_clip_s = keep - fe.overlap_chunk_second
    chunks = [c.numpy() for c in fe._split_audio_chunks_energy(torch.from_numpy(audio))]
    fe.max_audio_clip_s = keep
    starts = [0]
    for c in chunks[:-1]:
        starts.append(starts[-1] + len(c))

    @torch.inference_mode()
    def run(batch, **gen):
        inp = proc.apply_transcription_request(batch, language=lang, transcript_mode=mode)
        inp = inp.to(asr.device, dtype=asr.dtype)
        out = asr.generate(**inp, return_alignment_logits=True, **gen)
        texts = proc.decode(out.sequences, skip_special_tokens=True)
        al = proc.align_word_timestamps(texts, out.alignment_logits, inp["attention_mask"], language=lang)
        return [(t, [(w["text"], *w["timestamp"]) for w in a["chunks"]]) for t, a in zip(texts, al)]

    results = []
    for i in range(0, len(chunks), bs):
        results += run(chunks[i:i + bs])
    for i, (text, _) in enumerate(results):  # rare decoding loops: retry once with a penalty
        if LOOP.search(text):
            retry = run([chunks[i]], repetition_penalty=1.2)[0]
            if not LOOP.search(retry[0]):
                results[i] = retry

    segs = []
    for (text, words), s0, c in zip(results, starts, chunks):
        text = LOOP.sub(lambda m: m.group(1) * 3, text).strip()
        if not text:
            continue
        off, dur = s0 / sr, len(c) / sr
        words = [(w, off + s, off + e) for w, s, e in words]
        for s, e, piece in cues(text, timed_chars(text, words), off, off + dur):
            segs.append((s, e, cjk_punct(piece)))
    return segs


def ts(sec, srt=False):
    ms = round(sec * 1000)
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}" if srt else f"{h:02}:{m:02}:{s:02}"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("input")
    ap.add_argument("-m", "--model", choices=["firered", "cohere"], default="firered")
    ap.add_argument("--lang", choices=COHERE_LANGS)
    ap.add_argument("--verbatim", action="store_true")
    ap.add_argument("-o", "--out")
    a = ap.parse_args()
    if a.model == "firered" and (a.lang or a.verbatim):
        ap.error("--lang and --verbatim are for -m cohere")

    with tempfile.TemporaryDirectory() as tmp:
        src, stem = fetch(a.input, tmp)
        wav = to_wav(src, tmp)
        t0 = time.time()
        segs = (firered if a.model == "firered" else cohere)(wav, lang=a.lang, verbatim=a.verbatim)
        el = time.time() - t0
    if not segs:
        sys.exit("stt: no speech recognized (see errors above)")

    prefix = Path(a.out or stem)
    prefix.with_suffix(".txt").write_text(
        "".join(f"[{ts(s)}] {t}\n" for s, _, t in segs))
    prefix.with_suffix(".srt").write_text(
        "".join(f"{i}\n{ts(s, 1)} --> {ts(e, 1)}\n{t}\n\n"
                for i, (s, e, t) in enumerate(segs, 1)))
    dur = segs[-1][1] if segs else 0
    print(f"{prefix}.txt  {prefix}.srt  ({len(segs)} segs, {dur / 60:.0f} min audio "
          f"in {el:.0f}s)", file=sys.stderr)


if __name__ == "__main__":
    main()
